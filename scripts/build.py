#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
影视仓 / TVBox 源聚合构建器

做三件事：
1. 把 config/sources.json 里登记的所有源拉下来（支持单仓、多仓、单个 CMS 接口）
2. 去重、清洗名字、探测失效线路、按关键词过滤
3. 输出 docs/tvbox.json（单仓，直接填进影视仓）+ docs/storehouse.json（多仓入口）+ docs/status.json（体检报告）

只用标准库，Actions 里无需 pip install。
"""

import argparse
import json
import os
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin
from urllib.request import Request, urlopen

UA = (
    "Mozilla/5.0 (Linux; Android 12; Pixel 5) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)
TZ = timezone(timedelta(hours=8))


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def log(msg):
    print(msg, flush=True)


def fetch(url, timeout=15):
    """拉文本。http(s) 走网络，其余当本地路径（方便本地调试）。"""
    if url.startswith(("http://", "https://")):
        req = Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    else:
        path = url[7:] if url.startswith("file://") else url
        with open(path, "rb") as f:
            raw = f.read()
    for enc in ("utf-8", "utf-8-sig", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


def load_json(url, timeout=15):
    txt = fetch(url, timeout).lstrip("\ufeff \r\n\t")
    # 容忍部分源在 JSON 前塞了注释行
    if txt.startswith("//"):
        txt = "\n".join(l for l in txt.splitlines() if not l.strip().startswith("//"))
    return json.loads(txt)


def clean_name(name):
    """去掉 emoji、旗帜、特殊符号，只留文字/数字/少量标点。"""
    if not isinstance(name, str):
        return ""
    keep, buf = [], []
    for ch in name:
        if ord(ch) > 0xFFFF:          # 各种平面外的 emoji
            continue
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N") or cat in ("Zs", "Nd"):
            buf.append(ch)
        elif cat[0] == "P" and ch in "-·—_/()（）[]【】.、,:：":
            buf.append(ch)
    s = re.sub(r"\s+", " ", "".join(buf)).strip(" -·—_/.,:：")
    return s[:40]


def norm_api(api):
    a = (api or "").strip().lower()
    a = a.split(";md5;")[0].rstrip("/")
    return a


def looks_http(url):
    return isinstance(url, str) and url.startswith(("http://", "https://"))


# --------------------------------------------------------------------------
# 采集
# --------------------------------------------------------------------------
class Stats:
    def __init__(self):
        self.repos = []      # 每个源的体检结果
        self.removed = []    # 被剔除的线路

    def note(self, name, status, detail="", count=0):
        self.repos.append(
            {"name": name, "status": status, "detail": detail, "sites": count}
        )


def pick_from_json(d, base):
    """从一个 JSON 里提炼 sites / lives / parses / spider。"""
    sites = d.get("sites") or []
    lives = d.get("lives") or []
    parses = d.get("parses") or []
    spider = d.get("spider") or ""
    sites = [s for s in sites if isinstance(s, dict)]
    lives = [l for l in lives if isinstance(l, dict)]
    parses = [p for p in parses if isinstance(p, dict)]
    return sites, lives, parses, spider


def collect_repo(repo, stats, timeout):
    """依次尝试主地址/备用地址；若是多仓则向下展开一层。"""
    name = repo.get("name") or repo.get("id")
    urls = repo.get("urls") or []
    if not urls:
        stats.note(name, "skip", "未配置 urls")
        return [], [], [], ""

    data, used = None, ""
    for u in urls:
        try:
            data = load_json(u, timeout)
            used = u
            break
        except Exception as e:  # noqa: BLE001
            log(f"  ! {name}: {u} 失败（{type(e).__name__}: {e}）")
            continue
    if data is None:
        stats.note(name, "fail", "所有地址都无法访问")
        return [], [], [], ""
    if not isinstance(data, dict):
        stats.note(name, "fail", "返回的不是 JSON 对象")
        return [], [], [], ""

    all_sites, all_lives, all_parses, spider = [], [], [], data.get("spider") or ""

    if "urls" in data and data.get("urls"):        # 多仓
        subs = []
        for item in data["urls"]:
            u = item.get("url") if isinstance(item, dict) else item
            if isinstance(u, str) and u.strip():
                subs.append(urljoin(used, u.strip()))
        log(f"  · {name} 是多仓，展开 {len(subs)} 个子仓库")
        ok = 0
        for su in subs:
            try:
                sub = load_json(su, timeout)
            except Exception:                      # noqa: BLE001
                continue
            if not isinstance(sub, dict):
                continue
            s, l, p, sp = pick_from_json(sub, su)
            all_sites += s
            all_lives += l
            all_parses += p
            spider = spider or sp
            ok += 1
        stats.note(name, "ok", f"多仓 {ok}/{len(subs)}，地址 {used}", len(all_sites))
    else:
        all_sites, all_lives, all_parses, sp = pick_from_json(data, used)
        spider = spider or sp
        stats.note(name, "ok", f"单仓，地址 {used}", len(all_sites))

    return all_sites, all_lives, all_parses, spider


def cms_site(entry):
    api = (entry.get("api") or "").strip()
    name = clean_name(entry.get("name") or "CMS源") or "CMS源"
    return {
        "key": "",
        "name": name,
        "type": 1,
        "api": api,
        "searchable": 1,
        "quickSearch": 1,
        "filterable": 1,
    }


# --------------------------------------------------------------------------
# 线路体检
# --------------------------------------------------------------------------
def probe(site, timeout):
    """只有苹果CMS/XML 这类标准接口能探活；爬虫类需要 jar，跳过。"""
    api = site.get("api") or ""
    if site.get("type") not in (0, 1) or not looks_http(api):
        return None
    if re.search(r"(pan|夸克|阿里|uc|115|pansou)", (site.get("name") or "").lower()):
        return None
    q = "ac=videolist&wd=" + quote("测试")
    base = api.split(";md5;")[0]
    candidates = [base + ("&" if "?" in base else "?") + q]
    if base.endswith("/"):
        candidates.append(base.rstrip("/") + "?" + q)
    last = ""
    for url in candidates:
        try:
            req = Request(url, headers={"User-Agent": UA})
            with urlopen(req, timeout=timeout) as resp:
                status = resp.getcode()
                body = resp.read(4096).decode("utf-8", "ignore").strip()
        except Exception as e:  # noqa: BLE001
            last = str(getattr(e, "reason", e)).split("] ")[-1]
            continue
        if status not in (200, 206):
            last = f"HTTP {status}"
            continue
        if len(body) < 20:
            last = "空响应"
            continue
        if body.startswith("<"):
            last = "返回了 HTML"
            continue
        return True, "ok"
    return False, last or "不可用"


def run_probe(sites, workers, timeout):
    result = {}
    targets = [s for s in sites if s.get("type") in (0, 1)]
    if not targets:
        return result
    log(f"  · 探测 {len(targets)} 条标准接口线路（{workers} 并发，单条 {timeout}s 超时）")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(probe, s, timeout): s for s in targets}
        for fut in as_completed(futs):
            s = futs[fut]
            try:
                res = fut.result()
            except Exception:  # noqa: BLE001
                res = None
            if res:
                result[id(s)] = res
    return result


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def build(cfg_path, out_dir):
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    filters = cfg.get("filters") or {}
    probe_on = bool(filters.get("probe", True))
    p_timeout = int(filters.get("probe_timeout", 8))
    p_workers = int(filters.get("probe_workers", 16))
    max_sites = int(filters.get("max_sites", 400))
    block_kw = [k for k in (filters.get("block_keywords") or []) if k]
    fetch_timeout = int(filters.get("fetch_timeout", 15))

    stats = Stats()
    raw_sites, raw_lives, raw_parses, spiders = [], [], [], []

    # 1) 自己登记的 CMS（排最前面）
    for entry in cfg.get("cms") or []:
        api = (entry.get("api") or "").strip()
        if not api:
            continue
        raw_sites.append(cms_site(entry))
    if cfg.get("cms"):
        stats.note("自有CMS", "ok", f"{len(cfg['cms'])} 条", len(raw_sites))

    # 2) 第三方仓库
    for repo in cfg.get("repos") or []:
        if repo.get("enabled") is False:
            stats.note(repo.get("name") or repo.get("id"), "skip", "enabled=false")
            continue
        log(f"· 处理 {repo.get('name') or repo.get('id')}")
        s, l, p, sp = collect_repo(repo, stats, fetch_timeout)
        raw_sites += s
        raw_lives += l
        raw_parses += p
        if sp:
            spiders.append(sp)

    # 3) 清洗 + 去重
    seen, sites = set(), []
    for s in raw_sites:
        api = (s.get("api") or "").strip()
        raw_name = s.get("name") or s.get("key") or ""
        name = clean_name(raw_name)
        if not name or (not api and s.get("type") != 3):
            stats.removed.append({"name": name or "?", "reason": "缺名字或 api"})
            continue
        if any(k in name or k in str(raw_name) for k in block_kw):
            stats.removed.append({"name": name, "reason": "命中屏蔽词"})
            continue
        sig = (s.get("type"), norm_api(api), (s.get("ext") or "")[:120])
        if sig in seen:
            stats.removed.append({"name": name, "reason": "重复线路"})
            continue
        seen.add(sig)
        item = dict(s)
        item["name"] = name
        item["api"] = api
        item.pop("key", None)
        sites.append(item)

    # 4) 体检
    health = run_probe(sites, p_workers, p_timeout) if probe_on else {}
    alive, dead = [], []
    for s in sites:
        res = health.get(id(s))
        if res is None:
            alive.append(s)                       # 没法探的（爬虫/网盘）保留
        elif res[0]:
            alive.append(s)
        else:
            dead.append({"name": s["name"], "api": s["api"], "reason": res[1]})
    for d in dead:
        stats.removed.append({"name": d["name"], "reason": f"失效：{d['reason']}"})

    if len(alive) > max_sites:
        log(f"  · 线路 {len(alive)} 条超过上限 {max_sites}，截断")
        alive = alive[:max_sites]

    # 5) 直播 / 解析去重
    lives, lseen = [], set()
    for l in raw_lives + (cfg.get("lives") or []):
        u = (l.get("url") or "").strip()
        if not u or u in lseen:
            continue
        lseen.add(u)
        item = dict(l)
        item["name"] = clean_name(l.get("name") or "直播") or "直播"
        lives.append(item)

    parses, pseen = [], set()
    for p in raw_parses + (cfg.get("parses") or []):
        u = (p.get("url") or "").strip()
        if not u or u in pseen:
            continue
        pseen.add(u)
        item = dict(p)
        item["name"] = clean_name(p.get("name") or "解析") or "解析"
        parses.append(item)

    # 6) spider：配置里写死的优先，其次用源里带的第一个
    spider = (cfg.get("spider") or "").strip() or (spiders[0] if spiders else "")
    if spider and ";md5;" not in spider:
        log("  ! spider 没有 md5 校验，建议补上 ';md5;xxx'，否则源更新后容易加载旧 jar")

    need_jar = [s["name"] for s in alive if s.get("type") == 3]
    if need_jar and not spider:
        log(f"  ! {len(need_jar)} 条线路是爬虫源（type=3）但没有 spider，影视仓里会全部不可用")
        log(f"    例如：{'、'.join(need_jar[:5])}")

    # 7) 组装输出
    out = {}
    if spider:
        out["spider"] = spider
    out["sites"] = []
    for i, s in enumerate(alive):
        s["key"] = s.get("key") or f"s{i}"
        out["sites"].append(s)
    if lives:
        out["lives"] = lives
    if parses:
        out["parses"] = parses

    now = datetime.now(TZ)
    os.makedirs(out_dir, exist_ok=True)

    tvbox_path = os.path.join(out_dir, "tvbox.json")
    with open(tvbox_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2, separators=(",", ": "))

    # 仓库地址：优先配置，其次用 Actions 环境变量拼
    base = (cfg.get("base_url") or "").strip()
    if not base:
        repo_slug = os.environ.get("GITHUB_REPOSITORY", "")
        if repo_slug:
            base = f"https://raw.githubusercontent.com/{repo_slug}/main/docs/"
        else:
            base = ""
    if not base.endswith("/"):
        base += "/" if base else ""

    store_path = os.path.join(out_dir, "storehouse.json")
    with open(store_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "urls": [
                    {
                        "url": (base + "tvbox.json") if base else "tvbox.json",
                        "name": cfg.get("storehouse_name") or "我的仓库",
                    }
                ]
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    status = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S %z"),
        "sites": len(out["sites"]),
        "lives": len(lives),
        "parses": len(parses),
        "spider": spider,
        "sources": stats.repos,
        "removed": stats.removed,
    }
    with open(os.path.join(out_dir, "status.json"), "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)

    # 8) 控制台报告
    log("")
    log("─" * 46)
    for r in stats.repos:
        log(f"  {r['status']:>4}  {r['name']:<14} {r['detail']}  ({r['sites']})")
    log("─" * 46)
    log(f"  输出线路 {len(out['sites'])} 条 / 直播 {len(lives)} 个 / 解析 {len(parses)} 个")
    log(f"  剔除 {len(stats.removed)} 条（详见 {out_dir}/status.json）")
    log(f"  → {tvbox_path}")
    log(f"  → {store_path}")


def main():
    ap = argparse.ArgumentParser(description="影视仓/TVBox 源聚合构建器")
    ap.add_argument("-c", "--config", default="config/sources.json")
    ap.add_argument("-o", "--out", default="docs")
    args = ap.parse_args()

    if not os.path.exists(args.config):
        log(f"找不到配置文件：{args.config}")
        sys.exit(1)
    try:
        build(args.config, args.out)
    except Exception as e:  # noqa: BLE001
        log(f"构建失败：{type(e).__name__}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
