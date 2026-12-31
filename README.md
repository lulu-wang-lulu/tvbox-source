# 影视仓源聚合器（tvbox-source-builder）

把多个现成的单仓/多仓接口、若干苹果CMS采集站合并成**一份属于自己的源**，GitHub Actions 每天自动去重、探活、剔除失效线路，输出固定不变的接口地址，填进影视仓就能用。

不用写爬虫，不用买服务器，不依赖第三方库。

## 目录结构

```
tvbox-source-builder/
├── config/
│   └── sources.json          ← 唯一需要改的文件
├── scripts/
│   └── build.py              ← 合并/去重/探活/生成
├── .github/workflows/
│   └── build.yml             ← 每天定时构建 + 发布 Pages
└── docs/                     ← 构建产物（自动生成，不要手改）
    ├── tvbox.json            ← 单仓接口，填这个
    ├── storehouse.json       ← 多仓入口，带仓库名
    └── status.json           ← 体检报告：哪条挂了、为什么剔
```

## 部署：fork 之后 5 步

1. **建仓库**：新建一个 public 仓库（私有仓库 Pages 要付费），把本目录全部内容推上去，默认分支叫 `main`。
2. **改配置**：编辑 `config/sources.json`，把 `repos` 里的示例地址换成你能打开的真实地址，`cms` 里填你自己的采集接口，然后 `enabled` 改 `true`。
3. **开写权限**：仓库 `Settings → Actions → General → Workflow permissions` 选 **Read and write permissions**，保存。否则每天跑完提交不了。
4. **开 Pages**：`Settings → Pages → Build and deployment → Source` 选 **GitHub Actions**。
5. **跑一次**：`Actions → build-tvbox-source → Run workflow`。绿勾后进 `docs/` 看 `status.json`，确认线路数量和剔除原因符合预期。

跑通后拿到两个地址：

```
单仓：https://raw.githubusercontent.com/<你的用户名>/<仓库名>/main/docs/tvbox.json
多仓：https://raw.githubusercontent.com/<你的用户名>/<仓库名>/main/docs/storehouse.json
Pages：https://<你的用户名>.github.io/<仓库名>/tvbox.json
```

影视仓 → 设置 → 配置地址，把 **多仓** 那个地址填进去（想显示仓库名就用它，它是入口，里面已经指向单仓文件）。

国内直连 raw 经常超时，前面套一层加速前缀即可，例如：

```
https://ghproxy.net/https://raw.githubusercontent.com/xxx/yyy/main/docs/storehouse.json
```

> 建议在配置里把 `base_url` 写成你实际使用的那个前缀，`storehouse.json` 里的内链就会自动带上它，省得再手工拼。

## 配置字段

| 字段 | 作用 |
|---|---|
| `storehouse_name` | 影视仓里显示的仓库名 |
| `base_url` | 产物公网前缀（留空则用 GitHub 自动推断） |
| `spider` | 爬虫 jar 地址，`url;md5;哈希`。留空则用第一个源里带的 |
| `repos[].urls` | 依次尝试，**主地址在前、备用在后**，第一个成功的生效 |
| `repos[].enabled` | `false` 临时停用，不用删条目 |
| `cms[]` | 单个苹果CMS接口，直接进源，排在最前面 |
| `lives[]` | 直播 txt/m3u 列表 |
| `parses[]` | 网页解析接口 |
| `filters.probe` | 是否探活（关掉会快很多，但失效线路也留着） |
| `filters.max_sites` | 线路上限，超出截断，防止接口太大加载慢 |
| `filters.block_keywords` | 名字命中就剔除，默认屏蔽福利/成人类 |

构建脚本会自动做这些事：

- 多仓自动向下展开一层，取出其中所有 `sites`
- 按 `type + api + ext` 去重，重复线路只留第一条
- 去掉名字里的 emoji、旗帜、乱码符号
- 对 type 0/1 的标准接口发一次 `?ac=videolist&wd=测试` 探活，403/404/空响应/HTML 报错页都判死
- 爬虫类（type 3）、网盘类不探活，原样保留
- 名字去重后重排 `key`，避免 key 冲突导致筛选错乱
- 有 type 3 线路却没配 spider 时给出告警（这种进了影视仓也是全灰）

## 本地跑

```bash
python3 scripts/build.py -c config/sources.json -o docs
```

只用标准库，Python 3.8+ 即可。想调试可以先在 `config/sources.json` 里只留一个源，跑完看 `docs/status.json`。

## 几个坑

- **改了配置没生效**：Actions 只在 `config/`、`scripts/`、workflow 文件有变更时自动触发，光改 README 不会跑。手动 Run workflow 也行。
- **每天都提交一次空 commit**：脚本只在产物内容有变化时才提交，没变化会跳过。
- **接口能打开但影视仓加载失败**：多半是 JSON 里少了 `sites`，或者返回的是 403 的 HTML 页面（GitHub raw 被限流）。换加速前缀重试。
- **spider jar 等于装了个程序**：它有完整执行权限，来源不明的 jar 不要加。只留一两个长期维护的作者，并核对 `md5`。
- **采集站随时会挂**：这就是为什么要自动更新。挂了不用改影视仓，改 `config/sources.json` 换一条，第二天自动生效。

## 说明

本仓库只做「把别人已经公开的接口整理成一份更干净的 json」这一件事，不抓取、不存储、不分发任何影视内容。采集站和直播源绝大多数没有版权授权，自用属于灰色地带，公开传播接口地址有下架和侵权风险，请自行判断。爬虫 jar 的代码来源请自行核实。
