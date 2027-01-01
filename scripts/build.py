#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
影视仓 / TVBox 源聚合构建器

做四件事：
1. 把 config/sources.json 里登记的所有源拉下来（支持单仓、多仓、单个 CMS 接口）
2. 解决 jar 冲突：影视仓只认一个 spider，所以只保留与选定 jar 配套的爬虫线路
3. 去重、清洗名字、探测失效线路、按关键词过滤
4. 输出 docs/tvbox.json（单仓）+ docs/storehouse.json（多仓入口）+ docs/status.json（体检报告）

只用标准库，Actions 里无需 pip install。
"""

import argparse
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin
from urllib.request import Request, urlopen

UA = (
    "Mozilla/5.0 (Linux; Android 12; Pixel 5) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)
TZ = timezone(timedelta(hours=8))


def log(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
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
    if txt.startswith("//"):
        txt = "\n".join(l for l in txt.splitlines() if not l.strip().startswith("//"))
    return json.loads(txt)


def clean_name(name):
    """去掉 emoji、旗帜、特殊符号，只留文字/数字/少量标点。"""
    if not isinstance(name, str):
        name = str(name or "")
    buf = []
    for ch in name:
        if ord(ch) > 0xFFFF:
            continue
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N") or cat in ("Zs", "Nd"):
            buf.append(ch)
        elif cat[0] == "P" and ch in "-·—_/()（）[]【】.、,:：":
            buf.append(ch)
    s = re.sub(r"\s+", " ", "".join(buf)).strip(" -·—_/.,:：")
    return s[:40]


def norm_api(api):
    return str(api or "").strip().lower().split(";md5;")[0].rstrip("/")


def clean_api(api):
    """去掉源里自带的 ?ac=list 之类的尾巴，否则 app 再拼 ?ac=videolist&wd= 就废了。"""
    a = str(api or "").strip()
    a = re.sub(r"[?&]ac=(list|videolist|detail).*$", "", a, flags=re.I)
    return a.rstrip("/") + "/" if a.endswith("/") else a


def looks_http(url):
    return isinstance(url, str) and url.startswith(("http://", "https://"))


def resolve(base, val):
    """把 ./jar/xx.jar、./lib/token.json 这类相对路径补成绝对地址。"""
    if not isinstance(val, str) or not val.strip():
        return val
    if val.startswith(("http://", "https://", "assets://", "file://")):
        return val
    if val.startswith(("./", "../")):
        try:
            return urljoin(base, val)
        except Exception:  # noqa: BLE001
            return val
    return val


def resolve_ext(base, ext):
    """ext 可能是 a$$$b$$$c 的多段结构，逐段补全。"""
    if not isinstance(ext, str) or not ext:
        return ext
    return "$$$".join(resolve(base, part) for part in ext.split("$$$"))


# --------------------------------------------------------------------------
# 采集
# --------------------------------------------------------------------------
class Stats:
    def __init__(self):
        self.repos = []
        self.removed = []

    def note(self, name, status, detail="", count=0):
        self.repos.append({"name": name, "status": status, "detail": detail, "sites": count})


def pick_from_json(d, base):
    """从一个 JSON 里提炼 sites / lives / parses / spider，并补全相对路径。"""
    sites = [s for s in (d.get("sites") or []) if isinstance(s, dict)]
    lives = [l for l in (d.get("lives") or []) if isinstance(l, dict)]
    parses = [p for p in (d.get("parses") or []) if isinstance(p, dict)]
    spider = resolve(base, d.get("spider") or "")
    for s in sites:
        for k in ("api", "ext", "jar", "logo"):
            if k in s:
                s[k] = resolve_ext(base, s[k]) if k == "ext" else resolve(base, s[k])
    for l in lives:
        for k in ("url", "logo"):
            if k in l:
                l[k] = resolve(base, l[k])
    for p in parses:
        if "url" in p:
            p["url"] = resolve(base, p["url"])
        t = p.get("type")
        if isinstance(t, str) and t.strip().isdigit():
            p["type"] = int(t.strip())
    return sites, lives, parses, spider


def collect_repo(repo, stats, timeout):
    """依次尝试主地址/备用地址；若是多仓则向下展开一层。返回 (sites, lives, parses, spiders)"""
    name = repo.get("name") or repo.get("id") or "?"
    urls = repo.get("urls") or []
    if not urls:
        stats.note(name, "skip", "未配置 urls")
        return [], [], [], [], ""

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
        return [], [], [], [], ""
    if not isinstance(data, dict):
        stats.note(name, "fail", "返回的不是 JSON 对象")
        return [], [], [], [], ""

    all_sites, all_lives, all_parses, spiders = [], [], [], []

    if data.get("urls"):                      # 多仓：向下展开一层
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
            except Exception:                 # noqa: BLE001
                continue
            if not isinstance(sub, dict):
                continue
            s, l, p, sp = pick_from_json(sub, su)
            for x in s:
                x["_jar"] = sp
            all_sites += s
            all_lives += l
            all_parses += p
            if sp and sp not in spiders:
                spiders.append(sp)
            ok += 1
        stats.note(name, "ok", f"多仓 {ok}/{len(subs)}，地址 {used}", len(all_sites))
    else:
        s, l, p, sp = pick_from_json(data, used)
        for x in s:
            x["_jar"] = sp
        all_sites, all_lives, all_parses = s, l, p
        if sp:
            spiders.append(sp)
        stats.note(name, "ok", f"单仓，地址 {used}", len(all_sites))

    return all_sites, all_lives, all_parses, spiders, used


def cms_site(entry):
    return {
        "key": "",
        "name": clean_name(entry.get("name") or "CMS源") or "CMS源",
        "type": 1,
        "api": (entry.get("api") or "").strip(),
        "searchable": 1,
        "quickSearch": 1,
        "filterable": 1,
    }


# --------------------------------------------------------------------------
# 线路体检
# --------------------------------------------------------------------------
def probe(site, timeout):
    """只有 type 0/1 的标准接口能探活；爬虫类需要 jar，跳过。返回 (ok, 说明, 耗时秒)。"""
    api = str(site.get("api") or "")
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
    t0 = time.time()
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
        return True, "ok", round(time.time() - t0, 2)
    return False, last or "不可用", 0


def run_probe(sites, workers, timeout):
    result = {}
    targets = [s for s in sites if s.get("type") in (0, 1)]
    if not targets:
        return result
    log(f"  · 探测 {len(targets)} 条标准接口（{workers} 并发，单条 {timeout}s 超时）")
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


def check_jar(jar, timeout=25):
    """下载 jar，核对 md5。下载不到或校验不符都算不可用——这是最容易被上游坑的地方。"""
    if not jar:
        return False, "未声明 jar"
    url, _, md5 = jar.partition(";md5;")
    if not looks_http(url):
        return False, "jar 不是 http 地址"
    try:
        req = Request(url, headers={"User-Agent": UA})
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except Exception as e:  # noqa: BLE001
        return False, f"下载失败：{str(getattr(e, 'reason', e)).split('] ')[-1]}"
    if len(raw) < 20000:
        return False, f"文件只有 {len(raw)} 字节，不像是 jar"
    if md5:
        import hashlib
        actual = hashlib.md5(raw).hexdigest()
        if actual != md5.strip().lower():
            return False, f"md5 不符（声明 {md5[:8]}…，实际 {actual[:8]}…）"
    return True, f"{len(raw) // 1024}KB"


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
    max_jar = int(filters.get("max_jar_sites", 200))
    fetch_timeout = int(filters.get("fetch_timeout", 15))
    block_kw = [k for k in (filters.get("block_keywords") or []) if k]
    compat = bool(cfg.get("compat"))   # 兼容模式：去掉 ;md5;、补齐字段，适配猫影视/老版壳
    # 改线路名：把上游的线路名换成你想要的名字（按清洗后的名字匹配）
    renames = {}
    for _k, _v in (cfg.get("renames") or {}).items():
        _from, _to = clean_name(_k), clean_name(_v)
        if _from and _to:
            renames[_from] = _to

    stats = Stats()
    raw_sites, raw_lives, raw_parses, spiders = [], [], [], []
    upstreams = []          # [(显示名, 实际地址)]，用于生成多仓入口
    repo_jar = {}           # 仓库 id -> 它声明的 jar

    # 1) 自己登记的 CMS（排最前面，不需要 jar）
    for entry in cfg.get("cms") or []:
        if (entry.get("api") or "").strip():
            raw_sites.append(cms_site(entry))
    if cfg.get("cms"):
        stats.note("自有CMS", "ok", f"{len(cfg['cms'])} 条", len(cfg["cms"]))

    # 2) 第三方仓库
    for repo in cfg.get("repos") or []:
        if repo.get("enabled") is False:
            stats.note(repo.get("name") or repo.get("id"), "skip", "enabled=false")
            continue
        log(f"· 处理 {repo.get('name') or repo.get('id')}")
        s, l, p, sp, used = collect_repo(repo, stats, fetch_timeout)
        if used and s:
            upstreams.append((repo.get("name") or repo.get("id"), used))
            if sp:
                repo_jar[repo.get("id")] = sp[0]
        raw_sites += s
        raw_lives += l
        raw_parses += p
        for x in sp:
            if x not in spiders:
                spiders.append(x)

    # 3) 解决 jar 冲突：只留与选定 spider 配套的爬虫线路
    jar_votes = Counter(x.get("_jar") for x in raw_sites if x.get("type") == 3 and x.get("_jar"))
    chosen_jar = (cfg.get("spider") or "").strip()

    if not chosen_jar and jar_votes:
        # 候选顺序：指定仓库优先，其余按线路数量从多到少；逐个校验，选第一个真正能下载的
        order = list(jar_votes.most_common())
        forced = repo_jar.get(cfg.get("spider_repo") or "")
        if forced and forced in jar_votes:
            order = [(forced, jar_votes[forced])] + [x for x in order if x[0] != forced]
        for jar, cnt in order:
            ok, detail = check_jar(jar, fetch_timeout + 15)
            if ok:
                chosen_jar = jar
                log(f"  · 选定 jar（{cnt} 条线路配套，{detail}）：{jar[:60]}")
                break
            log(f"  ! 跳过不可用的 jar（{detail}）：{jar[:60]}")
        if not chosen_jar:
            log("  ! 所有 jar 都不可用，爬虫线路将被全部剔除，只保留标准接口")
    if len(jar_votes) > 1:
        log(f"  · 共发现 {len(jar_votes)} 个不同 jar，只保留与选定 jar 配套的爬虫线路")

    kept = []
    for s in raw_sites:
        if s.get("type") == 3 and s.get("_jar") != chosen_jar:
            stats.removed.append({"name": clean_name(s.get("name") or "?") or "?",
                                  "reason": "jar 不匹配（需要另一个 spider）"})
            continue
        kept.append(s)

    # 4) 清洗 + 去重
    seen, sites = set(), []
    for s in kept:
        api = clean_api(s.get("api") or "")
        raw_name = s.get("name") or s.get("key") or ""
        name = clean_name(raw_name)
        if name in renames:
            name = renames[name]
        if not name or (not api and s.get("type") != 3):
            stats.removed.append({"name": name or "?", "reason": "缺名字或 api"})
            continue
        if any(k in name or k in str(raw_name) for k in block_kw):
            stats.removed.append({"name": name, "reason": "命中屏蔽词"})
            continue
        sig = (s.get("type"), norm_api(api), str(s.get("ext") or "")[:120])
        if sig in seen:
            stats.removed.append({"name": name, "reason": "重复线路"})
            continue
        seen.add(sig)
        item = dict(s)
        item.pop("_jar", None)
        item.pop("key", None)
        item["name"] = name
        item["api"] = api
        sites.append(item)

    # 5) 体检
    health = run_probe(sites, p_workers, p_timeout) if probe_on else {}
    alive, dead = [], []
    for s in sites:
        res = health.get(id(s))
        if res is None:
            alive.append(s)
        elif res[0]:
            alive.append(s)
        else:
            dead.append((s, res[1]))
    for s, why in dead:
        stats.removed.append({"name": s["name"], "reason": f"失效：{why}"})

    # 6) 排序与截断：标准接口优先，爬虫线路单独设上限
    alive.sort(key=lambda s: 0 if s.get("type") in (0, 1) else 1)
    plain = [s for s in alive if s.get("type") in (0, 1)]
    jar_all = [s for s in alive if s.get("type") not in (0, 1)]
    jars = jar_all[:max_jar]
    truncated = (len(jar_all) > max_jar) or (len(plain) + len(jars) > max_sites)
    alive = (plain + jars)[:max_sites]
    if truncated:
        log(f"  · 超过上限已截断：标准 {len(plain)}，爬虫 {len(jars)}（候选 {len(jar_all)}）")

    # 7) 直播 / 解析去重
    lives, lseen = [], set()
    for l in raw_lives + list(cfg.get("lives") or []):
        u = str(l.get("url") or "").strip()
        if not u or u in lseen:
            continue
        lseen.add(u)
        item = dict(l)
        item["name"] = clean_name(l.get("name") or "直播") or "直播"
        lives.append(item)

    parses, pseen = [], set()
    for p in raw_parses + list(cfg.get("parses") or []):
        u = str(p.get("url") or "").strip()
        if not u or u in pseen:
            continue
        pseen.add(u)
        item = dict(p)
        item["name"] = clean_name(p.get("name") or "解析") or "解析"
        parses.append(item)

    # 8) 组装输出
    out = {}
    if chosen_jar:
        spider_out = chosen_jar
        if compat:
            spider_out = spider_out.split(";md5;")[0]
            log("  · 兼容模式：spider 去掉 ;md5; 校验后缀")
        elif ";md5;" not in chosen_jar:
            log("  ! spider 没有 md5 校验，建议补 ';md5;xxx'，否则源更新后可能加载旧 jar")
        out["spider"] = spider_out
    out["sites"] = []
    for i, s in enumerate(alive):
        s["key"] = s.get("key") or f"s{i}"
        if compat:
            s.setdefault("searchable", 1)
            s.setdefault("quickSearch", 1)
            s.setdefault("filterable", 0)
            s.setdefault("changeable", 0)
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

    base = (cfg.get("base_url") or "").strip()
    if not base:
        slug = os.environ.get("GITHUB_REPOSITORY", "")
        base = f"https://raw.githubusercontent.com/{slug}/main/docs/" if slug else ""
    if base and not base.endswith("/"):
        base += "/"

    # 8.5) 精简版：给猫影视这类旧内核用——条数少、标准接口按实测速度排前面
    lite_info = None
    if cfg.get("include_lite", True) and alive:
        lite_cap = max(10, int(cfg.get("lite_sites", 60)))
        pop = Counter()
        for s in raw_sites:
            if s.get("type") not in (0, 1):
                pop[norm_api(s.get("api") or "")] += 1

        def speed(s):
            r = health.get(id(s))
            return r[2] if r else 99.0

        std = sorted([s for s in alive if s.get("type") in (0, 1)], key=speed)[:12]
        jar_lines = sorted([s for s in alive if s.get("type") not in (0, 1)],
                           key=lambda s: -pop.get(norm_api(s.get("api") or ""), 0))
        keep = (std + jar_lines)[:lite_cap]
        lite = {}
        if out.get("spider"):
            lite["spider"] = out["spider"]
        lite["sites"] = []
        for i, s in enumerate(keep):
            item = dict(s)
            item["key"] = f"s{i}"
            lite["sites"].append(item)
        ll = lives[: max(0, int(cfg.get("lite_lives", 6)))]
        lp = parses[: max(0, int(cfg.get("lite_parses", 5)))]
        if ll:
            lite["lives"] = ll
        if lp:
            lite["parses"] = lp
        with open(os.path.join(out_dir, "tvbox_lite.json"), "w", encoding="utf-8") as f:
            json.dump(lite, f, ensure_ascii=False, indent=2, separators=(",", ": "))
        lite_info = {"sites": len(lite["sites"]), "lives": len(ll), "parses": len(lp)}
        log(f"  · 另出精简版 {len(lite['sites'])} 条 / 直播 {len(ll)} / 解析 {len(lp)} → tvbox_lite.json")
    entries = [{"url": (base + "tvbox.json") if base else "tvbox.json",
                "name": cfg.get("storehouse_name") or "我的仓库"}]
    if lite_info and base:
        entries.append({"url": base + "tvbox_lite.json",
                        "name": (cfg.get("storehouse_name") or "我的仓库") + "·精简"})
    for name, url in upstreams[: max(0, int(cfg.get("max_upstreams", 4)))]:
        entries.append({"url": url, "name": clean_name(name) or "其他仓库"})
    store_path = os.path.join(out_dir, "storehouse.json")
    with open(store_path, "w", encoding="utf-8") as f:
        json.dump({"urls": entries}, f, ensure_ascii=False, indent=2)

    status = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S %z"),
        "sites": len(out["sites"]),
        "by_type": dict(Counter(s.get("type") for s in out["sites"])),
        "lives": len(lives),
        "parses": len(parses),
        "spider": chosen_jar,
        "other_jars": [j for j in jar_votes if j != chosen_jar],
        "sources": stats.repos,
        "removed": stats.removed,
    }
    if lite_info:
        status["lite"] = lite_info
    with open(os.path.join(out_dir, "status.json"), "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)

    log("")
    log("─" * 46)
    for r in stats.repos:
        log(f"  {r['status']:>4}  {r['name']:<14} {r['detail']}  ({r['sites']})")
    log("─" * 46)
    log(f"  输出线路 {len(out['sites'])} 条 {status['by_type']} / 直播 {len(lives)} / 解析 {len(parses)}")
    log(f"  剔除 {len(stats.removed)} 条（详见 {out_dir}/status.json）")
    log(f"  → {tvbox_path}")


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
