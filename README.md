# BookStack 知识库 MCP 原型

按《BookStack AI 知识库与 MCP 服务方案》实现：
- V1 只读：检索、读页、看图、带引用的回答。
- V2 在对话里修改（方案第 3 节）：编辑工具在同一次调用里弹确认框，用户同意才写入；能撤销；每次写入有记录。

## 里面有什么

```
kb_mcp/
  config.py       环境变量和 keys.json（MCP key -> BookStack 账号）
  bookstack.py    BookStack REST API 客户端
  blocks.py       页面 -> 带类型的段落块（heading/md/html/image/drawio/include/media）
  chunking.py     段落块 -> 检索单元，保留每块的锚点
  embeddings.py   向量：任意 OpenAI 兼容接口；hash 只用于离线测试
  db.py           Postgres 全文检索 + pgvector，RRF(k=60) 混合
  sync.py         webhook 增量同步 + 定时全量对账
  citations.py    <cite src q> 协议、解析、原文校验
  llm.py          kb_answer 用的回答模型（任意 OpenAI 兼容接口，可不配）
  server.py       MCP 服务（Streamable HTTP，/mcp）、/webhook、/healthz、读工具
  writes.py       编辑计划：按块改 / 整页替换 / 新建页、保护规则、给用户看的改动
  edits.py        编辑工具：确认框、版本检查、写入、写入记录、撤销、页面历史
docker-compose.yml          生产用：kb-db + kb-mcp
docker-compose.testbed.yml  本地测试用：BookStack + MariaDB + 模拟回答模型
testbed/seed.py             往测试 BookStack 里放示例内容、账号、受限书、webhook
tests/e2e_test.py           读工具端到端测试（41 项）
tests/edit_test.py          编辑工具端到端测试（49 项，自己建测试页，结束时删掉）
tests/writes_test.py        编辑计划的离线测试（13 项，不用 BookStack）
tests/scenarios_test.py     每个写入工具的使用场景（82 项，自己建测试页，结束时删掉）
```

## MCP 工具

| 工具 | 参数 | 返回 |
|---|---|---|
| kb_search | query, top_k=8, book_id?, mode=hybrid\|keyword\|native | 段落块列表，每块带 src；文本形式是 `<source src=…>` |
| kb_browse | book_id? / chapter_id? | 书架、书、章节、页面目录 |
| read_page | page_id 或 url, view_range? | page 元数据 + blocks[{id, src, type, editable, content}] + images |
| view_image | image_ref (kb://img/N), max_size=1568 | 图片内容（给多模态模型） |
| kb_answer | question, top_k=8, book_id? | 配了回答模型：答案 + 校验过的引用 + 被拒的引用；没配：context_only（来源 + 协议，调用方自己写再交 kb_cite） |
| kb_cite | answer（带 `<cite>` 标记） | 带 [n] 的正文、citations（页面链接#段落锚点、版本、原文）、rejected |

另有 prompt `citation_protocol`，任何模型都能取到引用规则。

编辑工具：

| 工具 | 参数 | 做什么 |
|---|---|---|
| edit_page | page_id, base_revision, reason, ops[] | 按块改：replace / insert(after\|before) / delete（每次最多 5 块）/ str_replace（块里唯一的一段原文）。md 和标题块收 Markdown，html 块收 HTML |
| replace_page | page_id, base_revision, reason, content | 整页重写（Markdown）。不变的块写一行 `<!-- kb:keep bN -->`，只读块必须这样保留 |
| create_page | book_id 或 chapter_id, name, markdown, reason, tags? | 新建页面（新建的页不能用 undo_change 撤销，要删去 BookStack 删） |
| upload_image | image(base64), mime_type, name, alt | 先暂存图片，返回 `kb://upload/…`，写进内容里；用户同意那次修改时才传到 BookStack |
| undo_change | change_id | 撤销自己保存的一次修改；页面之后又被改过就返回 undo_conflict 和修订历史链接 |
| kb_page_history | page_id, limit=10 | 这一页的 AI 修改记录（谁、为什么、状态）和当前版本 |

一次编辑的流程（edit_page / replace_page / create_page 都一样）：
1. 检查：版本号对不对、块在不在、只读块、格式、图片、改动会不会删掉一半以上文字。不通过直接报错，不打扰用户。
2. 弹确认框（MCP elicitation）：页面、链接、原因、提出人、按块的“- 改前 / + 改后”。
3. 用户同意后重新读页面，版本变了就报 revision_conflict，不写。
4. 写入 BookStack：修订说明是 `[AI] 原因 · 员工`，加 `ai-edited` 标签。
5. 立刻重建这一页的索引，写一条记录（kb-db 的 changes 表 + stdout 一行 JSON），返回 change_id、新版本号、链接。

拒绝、关掉确认框、超过 `KB_CONFIRM_MINUTES`（默认 30 分钟）没回答：返回 status=declined，页面不变，不算出错。

确认框怎么弹出来：
- 支持 elicitation 的客户端（Claude Code 等）：服务器自己弹。旧协议（2025-11-25 及以前）走 elicitation/create 请求，新协议（2026-07-28）走 InputRequiredResult 往返，两种都测过。超时只在旧协议上生效，新协议的等待由客户端控制。
- 不支持 elicitation 的客户端：返回 confirmation_unavailable，不写。如果这个客户端自己会在每次调用工具前问用户（LibreChat 的 toolApproval），在 keys.json 里给它的 key 加 `"client_approval": true`，服务器就不再弹框、直接写。
- 员工身份：请求头 `X-KB-User`（LibreChat 里填 `{{LIBRECHAT_USER_EMAIL}}`），没有就用 key 的名字。只用于记录和“只能撤销自己的修改”，不用来判断权限。

错误码：revision_conflict、block_not_found、format_mismatch、readonly_block、no_match、multiple_matches、shrink_guard、unknown_image、confirmation_unavailable、not_permitted（BookStack 账号没有编辑权限）、undo_conflict、change_not_found、cannot_undo_create、bookstack_busy（BookStack 接口限流）。

权限：每个 MCP key 绑定一个 BookStack 账号的 API token。检索先按这个账号能看到的页面过滤（用它自己的 token 调 BookStack 列表接口，缓存 60 秒），读页、看图、校验引用都直接用它的 token 调 BookStack。

## 本地跑起来（测试环境）

需要 Docker 和 Python 3.11+（跑 seed 和测试用）。

```bash
cp .env.example .env          # 测试只需填 BOOKSTACK_* 三项和 KB_DB_PASSWORD、WEBHOOK_SECRET
                              # APP_KEY 用: echo "base64:$(head -c32 /dev/urandom | base64)"
                              # testbed 的 WEBHOOK_SECRET 要和 testbed/seed.py 里的一致（dev-webhook-secret）
                              # EMBEDDING_PROVIDER=hash，EMBEDDING_DIM=384
docker compose -f docker-compose.yml -f docker-compose.testbed.yml up -d bookstack-db bookstack kb-db
# 等 http://localhost:6875 能打开（admin@admin.com / password），然后建一个 admin API token：
#   在 BookStack 里 头像 > My Account > Access & Security > API Tokens 新建，
#   写到 config/.seed-admin-token.json: {"token_id": "...", "token_secret": "..."}
pip install -r requirements.txt
python testbed/seed.py        # 示例内容、Contractor 账号、受限书、token、webhook，写出 config/keys.json
docker compose -f docker-compose.yml -f docker-compose.testbed.yml up -d --build
python tests/e2e_test.py --expect-llm --webhook
```

## 接到公司 BookStack

1. 在 BookStack 建一个 `kb-indexer` 账号，角色只给“查看”权限和 API 访问，能看到所有要进知识库的书；建它的 API token。
2. 每个 agent（或每个用户）对应一个 BookStack 账号和 token，权限就按这个账号算。`python -m kb_mcp new-key` 生成 MCP key，把 key 的 sha256 和 token 填进 `config/keys.json`（格式见 `keys.example.json`）。要用编辑工具，这个账号在要改的书上需要“编辑”和“上传图片”权限，不给“删除”。LibreChat 这类自己会问用户的客户端，key 加 `"client_approval": true`。
   BookStack 默认每个账号每分钟只能调 180 次 API（`API_REQUESTS_PER_MIN`，全站一个设置）。很多人共用一个 AI 账号时会不够，超了工具返回 bookstack_busy；上线前按人数调高。
3. `.env` 里填 `BOOKSTACK_URL`、`BOOKSTACK_PUBLIC_URL`，以及 embedding 和回答模型（建议前面放 LiteLLM，任何厂商的模型都走同一个 OpenAI 兼容接口）。
4. 在 BookStack 设置 > Webhooks 新建一个，事件选 All，地址 `http://<kb-mcp 内网地址>:8080/webhook?secret=<WEBHOOK_SECRET>`。
5. `docker compose up -d --build`，然后 `docker compose exec kb-mcp python -m kb_mcp reindex` 建第一次索引。
6. 前面加 Nginx 做 HTTPS（方案第 8 节），注意 `proxy_buffering off`。

只用 `docker-compose.yml`，不要带 testbed 文件。

## agent 怎么连

Streamable HTTP，地址 `https://<域名>/mcp`，请求头 `Authorization: Bearer <MCP key>`。

```bash
claude mcp add --transport http bookstack-kb https://kb.example.internal/mcp \
  --header "Authorization: Bearer kb_xxx"
```

在 Claude Code 里试编辑：连上后说“把第 9 页的最长搁置时间改成 4 小时”。AI 会先 read_page，再调 edit_page；Claude Code 弹出确认框，显示改前改后，选同意才写入。说“撤销刚才的修改”会调 undo_change。要记录员工身份，加 `--header "X-KB-User: 你的邮箱"`。

其他客户端（Cursor、OpenAI Agents SDK、LangChain 的 MCP 适配器、自写程序）填同样的 URL 和请求头即可；不用 SDK 也能直接发 JSON-RPC（见测试记录里的 curl 例子）。

## 测试结果（2026-12-04，本地 Docker Compose 全套）

```bash
python tests/e2e_test.py --expect-llm --webhook   # 41 passed
python tests/edit_test.py                          # 49 passed
python tests/writes_test.py                        # 13 passed
python tests/scenarios_test.py                     # 82 passed
```

使用场景（scenarios_test.py）82 项，按工具逐个过一遍：
- edit_page：在块前后插入（同一块后插两段，顺序正确）；一段改成两段（第一段保留锚点）；改标题；一次调用里改列表、改一句、删一段（只弹一次框、只多一个版本）；callout 换成新 HTML（script 和 onclick 被去掉，class 保留）；合并单元格表格里改字（colspan 不丢）；复用页面自己的外部图片 `kb://ext/1` 和图库图片 `kb://img/N`；暂存图片插进已有页面（上传到这页的图库）；不存在的 ext/img、base64 内嵌图片被拒；原有标签保留、ai-edited 只加一次；确认框开着时同事改了页面，同意后返回 revision_conflict、同事的内容还在；关掉确认框算拒绝；删 6 块、同一块两个操作、空内容、缺内容、空 old、没有操作、原因太短、块号格式错、页面不存在都被拒，且都不弹框；原因很长时修订说明截到 180 字。
- replace_page：调整结构（详情移到前面，保留 callout、合并表格、外部图片和各段锚点，新增一张照片）；不存在的保留块、同一块保留两次被拒；全部保留时确认框写“内容没有变化”；拒绝后不写、暂存图片也不上传；改动很长时确认框截短并注明，页面完整写入；Markdown 页面整页替换后还是 Markdown。
- create_page：建在章节里（书和章节都对，确认框写“书 > 章节”）；用图库已有图片；建好马上能搜到、历史里有 create_page；拒绝后不建页；书和章节都给、都不给、书不存在、内容为空、外部图片都被拒；没有建页权限的账号被拒。
- upload_image：PNG、JPEG、GIF、WebP、带 data: 前缀都能收；格式和类型不符、不是图片、超过 5 MB、SVG 被拒；接近 5 MB 的照片能传上去并写进页面；别人暂存的图片不能用；拒绝的编辑不上传图片，下次同意时同一引用还能用。
- undo_change：撤销加图删段的修改、撤销整页替换，内容一字不差，标签保留，重新索引后删掉的那段又能搜到；client_approval 的 key 能撤销自己的修改；页面在 BookStack 里被删后撤销返回 page_not_found；失败的写入不能撤销。
- kb_page_history：limit、新的在前、撤销记录带撤销版本号、修订历史链接、limit 0 被拒、没有 AI 修改的页面、不存在的页面。

这轮测试发现并修好两个问题：一是 MCP SDK 默认只收 4 MiB 的请求，5 MB 图片转成 base64 后超过这个数，会直接被拒（413），现在上限调到 8 MiB；二是有人在 BookStack 里新建、恢复、移动页面或改权限后，搜索要等可见页面缓存过期（最多 60 秒）才看到，现在收到 webhook 就清掉缓存。

编辑工具（edit_test.py）覆盖：同意后保存（版本号 +1、锚点不变、马上能搜到新内容）、拒绝（页面不变）、版本过期、找不到原文、原文出现多次、外部图片、不存在的块、删太多、只读块、html 块收到 Markdown，这些都在弹框之前就拦下；整页替换保留块和锚点；撤销、重复撤销、后来又被改过的撤销冲突、别人不能撤销你的修改、新建页不能撤销；不支持确认框的客户端被拒、client_approval 的 key 直接写；没有编辑权限的账号返回 not_permitted 并记为 failed；新协议 2026-07-28 的确认和拒绝；Markdown 编辑器页面改完还是 Markdown，撤销后原文一字不差；BookStack 修订说明里有 `[AI] 原因 · 员工`；每次写入都有一行 JSON 日志。另外单独测过超时：把 KB_CONFIRM_MINUTES 设成 0.05，3 秒后返回 declined（timeout），页面不变。

读工具（e2e_test.py）41 项，包括：
- 无 key / 错 key 返回 401；工具和 prompt 列表正确。
- 混合检索：备份问题第一条命中备份页，关键词和向量两路都命中；按书过滤；BookStack 原生标签搜索。
- 权限：Contractor 账号搜不到、读不到、也引用不了受限书里的页面；管理员可以。
- read_page：标题、Markdown、callout（html 块）、Markdown 表格、合并单元格表格（html 块）、代码块、图片 `kb://img/1`、draw.io（只读）、页面引用 `{{@…}}`（只读、不展开）、Markdown 编辑器页面、按 URL 读、view_range。
- view_image 返回缩小后的 PNG；不存在的图片报 unknown_image。
- kb_cite：真实原文通过并链接到段落锚点；编造的原文被拒；锚点失效时按原文重新定位。
- kb_answer：没配模型时返回 context_only；配了（测试用模拟模型）时保留真实引用、拒掉模型编造的那条。
- webhook：在 BookStack 改页面后 0.5 秒内索引更新。

## 已知限制

- `hash` 向量只是离线测试用的字符哈希，没有语义能力。正式使用要配真正的 embedding 模型；测试环境连不到外部模型 API，所以回答模型用的是模拟服务。
- 可见页面列表按账号缓存 60 秒；收到页面新建、恢复、移动或权限变更的 webhook 会马上清掉缓存，webhook 没送到时最多晚 60 秒生效；页面多到上万时要换成方案里的“索引存可见角色”做预过滤。
- Markdown 编辑器页面：改一块时整页 Markdown 会按块重新生成，没改的块写法可能被规范化（比如列表符号），内容和显示不变。
- 确认框超时只在旧协议上由服务器控制；新协议（2026-07-28）的等待时间由客户端决定。
- 账号没有编辑权限时，要到用户同意之后写入那一步才知道（BookStack API 不能提前查权限），会返回 not_permitted。
- 新建带图片的页面会产生两个版本（先建页，再传图、补上图片地址）。
- upload_image 暂存在服务进程内存里，一小时过期；多副本部署时要换成共享存储。
