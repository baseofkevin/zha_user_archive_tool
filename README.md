# zha_user_archive_tool

把知乎账号（以 token 标识）的**回答 / 文章 / 想法**归档进一个本地 SQLite 文件，支持增量更新、旧项目迁移、跨账号检索。
就是一个普通命令行程序：`./zhihu_archive.py <子命令>`，不产出 markdown 目录树，正文、图片、元数据、运行记录全在库里。

当前版本：**3.6.0**

---

## 30 秒上手

```bash
cd ~/MyData/zha_user_archive_tool
bash setup.sh                 # 只需一次：建 .venv 并装依赖

./zhihu_archive.py accounts   # 看库里有哪些账号
./zhihu_archive.py run    -t <token>          # 首次全量
./zhihu_archive.py update -t <token>          # 以后每次增量
```

数据库固定在 `./data/archive.db`，**所有账号共用这一个文件**，靠 `items.owner` 列区分。

---

## 目录结构

```
zha_user_archive_tool/
├── zhihu_archive.py        # 唯一入口（CLI，19 个子命令）
├── zha_core.py             # 定位账号 / SQLite schema / API 会话 / 错误码
├── zha_cookie.py           # 从本机浏览器取登录 Cookie（headless Chrome + CDP，纯标准库）
├── zha_crawl.py            # probe / crawl / fetch / comments / diff
├── zha_render.py           # HTML、想法 JSON → Markdown，图片按 sha1 入 BLOB
├── zha_verify.py           # 8 项校验 + stats
├── zha_import.py           # 旧 md 项目 → 数据库迁移
├── zha_import_docx.py      # docx 导出包 → 数据库（标准库解析 + 判重）
├── zha_import_odt.py       # odt 汇编 → 数据库（逐段拆条 + 判重）
├── zha_import_pdf.py       # 单个 pdf → 数据库（文字版拆篇 / 图片版 OCR 切帖）
├── refresh_ids.py          # 兼容壳 → crawl --force
├── incremental_update.py   # 兼容壳 → update / diff / verify
├── setup.sh                # 建 .venv + 装依赖
├── requirements.txt
├── web/                    # 网页阅读站（Flask，阅读只读 + 单条删除）
│   ├── webapp.py           # 入口：列表 / 详情 / 图片 / 删除四个路由
│   ├── templates/          # base / list / detail / 404 / empty
│   └── static/app.css      # 样式（跟随系统浅色/深色）
├── data/archive.db         # 唯一的数据库（.gitignore 已排除）
└── .venv/                  # 项目自带虚拟环境
```

---

## 网页阅读

```bash
./web/webapp.py                  # 起服务并自动打开浏览器（127.0.0.1:8765）
./web/webapp.py --port 9000      # 换端口
./web/webapp.py --no-open        # 不自动开浏览器
./web/webapp.py --db other.db    # 看另一个库
```

- 左侧按**账号 / 类型 / 排序**筛选，顶部搜索标题与正文（按 `/` 聚焦搜索框）
- 详情页渲染 Markdown 正文，图片走 `/img/<sha1>`，直接从 `images` 表的 BLOB 出，不落盘
- 正文下方是**评论区**：只展示作者本人的讨论（作者的话左侧有强调色 + 「作者」徽标），
  被作者回复的那层楼作为上下文一并显示；右上角可切「只看作者」
- **删除**：列表每张卡片右上角、详情页右上角各有一个删除按钮 → 弹窗确认 → 删库
  - 正文、元数据、图片引用一起清掉，没人再引用的图片 BLOB 顺手回收
  - 同时在 `deleted_items` 留一条**墓碑**：以后再跑 `update` 重新枚举到它，会直接跳过，
    不会再下载回来（这是"删了就真不想再见到"的实现方式）
  - 删除是唯一会写库的入口，走独立短连接；阅读连接始终 `PRAGMA query_only=1`
  - 删完回到**原来的页码与滚动位置**：卡片详情链接会带上 `page`，删除提交前把当前滚动位置
    记进 `sessionStorage`（相对 `.layout` 顶部，提示条撑高页面也不会错位），跳回后自动复位
- 除此之外**页面怎么点都不会改库**；默认只监听 127.0.0.1

> 想撤销删除，只能手动删掉 `deleted_items` 里那行，再等下次 `update` 重新抓。
> 所以确认框里写明"不可撤销"，动手前想清楚。

---

## 为什么是「一个 CLI + 一个库」

v1 的形态是「每个归档项目自带一套 `_tools/*.py`，再由文档教人分步跑、手工躲坑」。
坑都在流程里（编号撞车、批量删除被拦、断点续传被误跳过），靠文档提醒迟早会漏。现在流程固化进代码：

| 以前的坑 | 现在的处理 |
| --- | --- |
| 重建时新旧编号撞车，文件翻倍 | 没有文件，`(kind, id)` 是主键 |
| 批量删除 ≥50 被安全策略拦 | 不再需要删除，消失条目只标 `status='gone'` |
| 增量前必须记得「强制重枚举」 | `update` 内部自动重枚举 |
| 只比 ID 漏掉「静默编辑」 | 比对 `updated`，变更条目自动重抓 |
| `_raw/ids_*.json` 的 `items` 是 dict | 迁移层同时兼容 dict 与 list |
| 详情接口被封（40362/10003） | 正文统一走列表接口 `include=data[*].content` |
| 图片懒加载 / 公式图 / 占位图 | 渲染层处理，图片按 sha1 入 BLOB，公式还原 `$$...$$` |
| 想法 content 是结构化数组 | 单独转换，纯转发自动回落 `origin_pin` |
| 多个账号各存一个库，搜不全 | 单库多账号，`search` 默认跨账号 |

---

## 环境

| 项 | 说明 |
| --- | --- |
| Python | 3.9+，依赖 `requests` / `beautifulsoup4` / `lxml` / `markdownify` |
| 解释器 | 用 `./zhihu_archive.py` 直接跑；缺依赖会自动切到项目 `.venv`，再缺就提示跑 `setup.sh` |
| 网络 | 需能访问 `www.zhihu.com/api/v4` 与 `api.zhihu.com`（双通道轮换） |
| 凭证 | 登录 Cookie `z_c0`，放 `{项目}/.secrets/cookie.txt`；用 `grab-cookie` 自动取，或 `--cookie-file` 传 |

---

## 使用

### 登录 Cookie（首次 / 过期后）

`z_c0` 是 httpOnly，`document.cookie` 读不到；磁盘上又是加密的（Chrome 128+ 在 Linux
上走 portal/keyring，密钥不在库文件里）。所以别手抄，让浏览器自己交出来：

```bash
./zhihu_archive.py grab-cookie
```

它会复制一份浏览器 profile **副本**（不碰你正在用的那个），用副本起一个无头 Chrome，
再通过 CDP 的 `Storage.getCookies` 把明文读出来，只挑知乎域下 7 个必要字段写进
`.secrets/cookie.txt`（权限 600），最后打一次 `/api/v4/me` 告诉你「登录的是谁」。

| 参数 | 用途 |
| --- | --- |
| `--browser chrome\|chromium\|edge\|brave` | 装了多个浏览器时指定一个（默认自动探测） |
| `--profile "Profile 1"` | 浏览器有多用户配置时指定 |
| `--user-data-dir <目录>` | 数据目录不在默认位置时直接指过去 |
| `--no-verify` | 跳过接口校验 |
| `--show` | 打印明文（默认只显示掩码，方便贴日志不泄露） |

Cookie 大约半年到期（到期日在输出里），届时所有命令都会报 `602 / 40362`，重跑这条命令即可。
`grab-cookie` 只用标准库，所以就算 `setup.sh` 还没跑过、依赖缺着，它也能用。

### 首次全量

```bash
./zhihu_archive.py init -t <token> --cookie-file <cookie.txt>
./zhihu_archive.py run  -t <token>
```

`init` 建库 + 存 cookie + 探测账号；`run` = probe → crawl → fetch → render → verify。

### 增量更新

```bash
./zhihu_archive.py update                       # 多账号库：逐个账号全部更新
./zhihu_archive.py update --all                 # 同上，写得更明确
./zhihu_archive.py update -t <token>            # 只更新一个账号
./zhihu_archive.py update --all --dry-run       # 全账号预演，不动真库
./zhihu_archive.py update -t <token> -k pin     # 只更想法（answer,article,pin）
./zhihu_archive.py update --with-comments       # 更新时顺带抓评论区里作者的讨论
./zhihu_archive.py diff   -t <token>            # 只看新增/消失/被编辑
./zhihu_archive.py verify -t <token>            # 只校验
```

`update` 对每个账号跑同一条流水线：**重枚举 → 与快照比对 → 失效改动项 → 补抓正文 → 重渲染 → 校验**。
- 新增条目：抓到正文并渲染
- 知乎标记 `updated` 变化的条目：清正文重抓，图片按 sha1 复用
- 本次枚举没出现的条目：标 `gone`，正文保留不删
- 多账号模式下单个账号失败不拖累其他账号，末尾打汇总表（新增/改动/消失/校验/耗时）；中途 Ctrl-C 不丢进度
- 加 `--with-comments` 会在补抓正文后顺手把评论区里作者本人的讨论也抓一遍（见下节）

### 抓评论区的作者讨论

```bash
./zhihu_archive.py comments -t <token>              # 增量抓：回答 + 文章（默认）
./zhihu_archive.py comments -t <token> -k pin       # 连想法一起抓
./zhihu_archive.py comments --all                   # 库里所有账号一起
./zhihu_archive.py comments -t <token> --items 20   # 先抓 20 条看看效果（试跑）
./zhihu_archive.py comments -t <token> --force      # 已抓完的也重抓
./zhihu_archive.py comments -t <token> --child-pages 0   # 不展开楼中楼，最快
```

抓的是**作者本人在评论区说的话**，落库里不是整条评论流：
- 根评论一条条翻到底，只留 `url_token` 命中账号的那些；作者在某层楼里回复别人的，会把那层楼的根评论一起留下（`is_context=1`）当上下文，否则回复读不懂
- 作者常回在别人的子评论下，那条路人子评论不入库，作者的回复会挂回该层根评论下面
- 楼中楼默认**逐层翻完**（`--child-pages N` 可限制每层页数，`0` = 干脆不翻，只吃接口内联的前 2 条）

评论接口有四个坑，代码里都绕过了（改动前先读 `zha_crawl.py` 顶部注释）：
1. 根评论**每页固定 10 条**，`limit` 传 20/30 也只给 10
2. 首屏必须 `offset=""`（空串），传 `0` 会返回空 `data` 但 `totals` 照给 —— 看着像"没评论"
3. `is_author` 字段**不可信**（作者自己的评论也返回 False），作者身份只能拿 `author.url_token` 比对账号
4. 楼中楼只在根评论里内联前 2 条，要全得逐层再请求 `comment_v5/comment/{cid}/child_comment`

成本（按本库现状 8.9k 条内容 / 12.9 万条评论实测估算）：根评论约 1.5 万次请求、
楼中楼再约 6 千次，`pace` 1~2.6 秒/次 → 一个账号差不多 2~8 小时。可以 Ctrl-C，
进度记在 `items.comment_state`，重跑只补没抓完的；评论数为 0 的条目直接记账跳过，不浪费请求。

### 迁移旧项目

```bash
./zhihu_archive.py import ~/MyData/知乎爬取牛人文章/zhihu-ebeijiu
```

读旧项目的 `_raw/` 与 `answers|posts|pins/*.md`，把 md 正文、`.assets/` 图片、原始 JSON 灌进统一的 `data/archive.db`。
**只读旧文件，不删不改**；迁完自动 `verify`。

### 导入 docx / pdf 导出包

```bash
./zhihu_archive.py import-docs "<导出包目录>"              # 账号取文档里的作者名
./zhihu_archive.py import-docs "<导出包目录>" -t <token>    # 指定账号
./zhihu_archive.py import-docs "<导出包目录>" --dry-run     # 只解析与判重，不写库
```

支持 `知乎文章/*.docx`、`知乎想法/**/*.docx`、`知乎问答.docx`（一个文件装多条）三种布局：
- 纯标准库解析 docx（zip + ElementTree），不装 python-docx；同名 pdf 视为排版副本忽略
- 文档里有「知乎链接」就用真实 id/URL，没有则生成稳定合成 id（`doc-<sha1 前 12 位>`）
- 去重三重：同 id / 正文指纹（含图片 sha1）/ 同日期标题相似度 ≥0.85；跳过项逐条打印原因
- 图片按 sha1 入 BLOB，正文引用改写为 `zhimg:<sha1>.<ext>`；导入后自动 `stats` + `verify`
- 可重复执行：同一目录第二次跑应显示「将导入 0 条」

### 导入 odt 汇编

```bash
./zhihu_archive.py import-odt "<文件.odt>"                     # 账号取文档首行的作者名
./zhihu_archive.py import-odt "<目录>"                         # 目录下所有 odt 一起导
./zhihu_archive.py import-odt "<文件.odt>" -t <token>          # 指定账号
./zhihu_archive.py import-odt "<文件.odt>" -k pin              # 统一记为想法（默认 article）
./zhihu_archive.py import-odt "<文件.odt>" --dry-run           # 只解析与判重
```

- 面向「一位作者的帖子汇编」：首行是作者名（当作账号），之后**一段一条内容**；段内图片按 sha1 入 BLOB，正文引用写 `zhimg:<sha1>.<ext>`
- 单独占一段的图片会并入相邻正文段，不会多出「只有一张图」的空条目
- 文档里没有日期和原文链接：`created` 留空，标题取首句（最多 60 字，优先在句末 / 逗号处断开）
- 合成 id 为 `odt-<正文 sha1 前 12 位>`，可重复执行；判重四重：同 ID / 正文指纹 / 一段被已有正文包含 / 相似度 ≥0.85（同账号内）
- **谁更完整以长的为准**：库里或本批只存了开头一小段时，完整版照常入库，并把本批那条短版本换掉
- 同一文件重跑应显示「将导入 0 条」

### 导入单个 pdf（导出稿 / 截屏集）

```bash
./zhihu_archive.py import-pdf "<文件.pdf>" -t <token>
./zhihu_archive.py import-pdf "<文件.pdf>" -t <token> --dry-run   # 只解析与判重
./zhihu_archive.py import-pdf "<文件.pdf>" -t <token> --ocr       # 强制走 OCR
./zhihu_archive.py import-pdf "<文件.pdf>" -t <token> --pages 49-52  # 只处理部分页（调试）
```

- **有文字层**：用 `pdftotext -layout` 取文本，按开头的「…… 页码」目录行拆成条目，标题与正文粘在一起的会自动切开；无目录时整份作为一条
- **纯图片**（截屏/照片）：逐页 `pdftoppm` 渲染 + `tesseract` OCR（需 `chi_sim` 语言包），按「N 人赞同了该想法/回答/文章」切出帖子，截屏里的发布时间、赞数一并入库
- 判重与 `import-docs` 同思路：正文指纹、正文重合度 ≥60%、首行标题撞车，三者任一命中即跳过并打印原因
- 合成 id 前缀：文字版 `book-`、OCR 版 `shot-`；OCR 文本在 `meta_json` 里标注来源文件、页码与「OCR 识别」
- 依赖：`poppler-utils`；OCR 另需 `tesseract-ocr` 与 `chi_sim`

### 查询

```bash
./zhihu_archive.py accounts                 # 所有账号 + 条目数一览
./zhihu_archive.py stats  -t <token>        # 单账号概览（--json 机器可读）
./zhihu_archive.py search 半导体 --limit 10  # 跨账号全文检索，-t 可限定账号
./zhihu_archive.py show   2097100759204630718
```

---

## 数据库

单文件 `data/archive.db`（WAL 模式）。

| 表 | 内容 |
| --- | --- |
| `items` | 条目主体：`owner`/kind/id/title/url/created/updated/voteup/comments/excerpt、`content_raw`、`content_md`、`md_chars`、`status`、`seen_run`、评论抓取进度（`comment_state`/`comment_seen`/`comment_saved`/`comment_scan_at`） |
| `comments` | 评论区里**作者本人**的讨论：`cid`/`parent_cid`（挂在哪层楼）/`is_author`/`is_context`（仅为读得懂而留的路人上下文）/`content_html`/`content_text`/`like_count` |
| `images` | 图片 BLOB，按 `sha1` 全局去重（正文引用写作 `zhimg:<sha1>.<ext>`） |
| `item_images` | 条目 → 图片映射（含序号与原 url） |
| `members` | 每个账号的昵称、签名、账面内容量、粉丝数 |
| `harvest_state` | 枚举进度，主键 `(owner, kind)` —— 每个账号独立续传 |
| `items_snapshot` | 每次增量前的状态快照（diff 基准），按 `owner` 隔离 |
| `deleted_items` | 网页上删掉的内容墓碑（`owner`/kind/id/title/删除时间）；枚举时按它跳过，不再回填 |
| `runs` | 每次运行的账号、阶段、统计、状态 |

`content_md` 是**不带标题**的正文：标题在 `items.title`，避免 `show`/导出时重复。

---

## 校验（8 项，任何一项不过即退出码 3）

1. 条目字段缺失（kind/id/标题）
2. 正文未渲染（有 `content_raw` 但 `content_md` 空）
3. 正文截断嫌疑（回答正文去标签后 < 摘要 70% 且差 >30 字）
4. 图片引用未登记（`zhimg:` 引用在 `item_images` 找不到）
5. 悬空图片引用（sha1 在 `images` 不存在）
6. 图片 BLOB 为空
7. 远端图链（正文里仍有 `http(s)://` 图片）
8. 公式图片残留（`equation` 图未还原）

账面数与实抓数的差异只提示不判失败：`answer_count` 有缓存延迟，已删除/折叠/私有内容接口不下发。

评论**不进这 8 项**：作者回不回帖不归我们决定，评论区抓不到只影响页面上的那一块，不影响正文校验结论。

---

## 退出码

| 码 | 含义 |
| --- | --- |
| 0 | 成功 |
| 1 | 多账号批量里有账号异常（其他账号已完成） |
| 2 | 登录态失效（602 / 40362 / 401），需重新取 `z_c0` |
| 3 | 数据已入库，但校验未通过（批量模式下至少一个账号未过） |
| 4 | 参数或环境问题（如 `--all` 与 `-t` 同用） |

---

## 常见问题

| 现象 | 原因与处理 |
| --- | --- |
| 602 / 40362 | Cookie 失效。跑 `./zhihu_archive.py grab-cookie` 续期（浏览器登录着就行，不用手抄 `z_c0`） |
| 提示「库里有多个账号，必须用 -t」 | 除 `update` 外的命令在多账号库下都要指明账号，先 `accounts` 看一眼；`update` 省略 `-t` 即更新全部 |
| 偶发 `SSLError` / `ReadTimeout` | 网络抖动，双通道轮换 + 指数退避会自动续；连续失败才需冷却重跑 |
| 中断了怎么办 | 原命令直接重跑。枚举进度在 `harvest_state`，正文按 `content_raw` 是否为空续传 |
| 图片变少/缺失 | `render --force` 重渲染；图片按 sha1 复用，不会重复下载 |
| 迁移后字数比旧 md 少 | 旧 md 的 `# 标题` 行被去掉了（标题已在 `title` 字段），约每条少「标题长度 + 4」字 |
| 想把内容导出成文件 | 从 `items.content_md` 取，配合 `item_images`/`images` 写图片 |
| 评论区是空的 | 作者没在评论区说过话（多数内容如此），不是抓漏了。想确认跑 `show <id>` 看有没有 `[作者]` 行 |
| 评论只抓到一部分 | 上次中断了。重跑 `comments -t <token>` 只补 `comment_state<>'done'` 的条目 |

---

## 版本

- **3.6.0** — 新增 `comments` 与 `run/update --with-comments`：把每条回答/文章评论区里**作者本人的讨论**抓进 `comments` 表（含所在楼层与上下文），详情页正文下方展示、作者回复高亮、可只看作者；顺带修掉三个接口坑（每页固定 10 条、首屏必须空游标、`is_author` 不可信需用 `url_token` 比对）；删除条目时级联清评论
- **3.5.0** — 新增 `grab-cookie`：从本机浏览器自动取登录 Cookie。复制 profile 副本 → 无头 Chrome → CDP `Storage.getCookies` 读明文，自动挑知乎必要字段写入 `.secrets/cookie.txt`（0600）并校验登录身份；不碰正在用的 profile、明文不落日志、退出即清临时目录；纯标准库实现，缺依赖的环境也能跑
- **3.4.0** — 网页端新增**删除**：列表卡片与详情页各一个删除按钮 → 弹窗确认 → 物理删除条目、图片引用与孤儿 BLOB；删除记入 `deleted_items` 墓碑，`update` / `import` 重新枚举时自动跳过硬删过的条目（不再下载回来）；删除走独立写连接，阅读连接仍严格只读
- **3.3.0** — 新增 `import-odt`：把「一位作者的帖子汇编」odt 逐段拆条入库（标准库解析、图片入 BLOB、四重判重、短版本自动让位给完整版）
- **3.2.0** — 新增 `import-pdf`：单个 pdf 入库。有文字层的按目录拆篇，纯图片的逐页 OCR、按帖子切开，带发布时间/赞数，统一与库内判重（正文指纹 / 重合度 / 标题）
- **3.1.0** — 新增 `web/` 网页阅读站（Flask）：账号/类型/排序筛选、全文搜索、Markdown 详情、图片直接从 BLOB 出，只读访问；`update` 支持 `--all` 跨账号批量更新；新增 `import-docs` 直接导入 docx/pdf 导出包（标准库解析、按 id/正文/标题三重去重）
- **3.0.0** — 从「技能」形态改为独立脚本程序：平铺目录、自带 `.venv`、单库多账号（`items.owner`）、新增 `accounts`、跨账号 `search`
- **2.0.0** — 收敛为单一 CLI；内容全部入库 SQLite；新增 `import` 迁移、`search`/`show`、`--dry-run`、8 项校验
- **1.1.0** — 增量更新（`refresh_ids.py` + `incremental_update.py`）
- **1.0.0** — 首次全量归档

---

## 免责声明

本项目用于**个人内容备份**，仅归档你有权访问的公开内容。使用时请遵守知乎用户协议与 `robots.txt`，控制请求频率（内置 1~3s 随机间隔），不要用于批量采集他人数据或商业分发。归档内容版权归原作者所有。
