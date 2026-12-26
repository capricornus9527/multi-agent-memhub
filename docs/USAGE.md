# 使用手册

## 接入前

先阅读 [V1 安装与迁出指南](V1-GUIDE.md)。下文数据路径相对用户根。

在项目根目录用 PowerShell 设置本页示例所用的解释器。

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -B -u -X utf8 hub.py preflight --json
# 确认 empty 或 ready 后继续
& $py -B -u -X utf8 hub.py init
& $py -B -u -X utf8 hub.py doctor --json
& $py -B -u -X utf8 hub.py config generate
```

`init` 可重复执行。默认用户根为 `%LOCALAPPDATA%\MemHub`，`--root <用户目录绝对路径>` 放在子命令前。程序与用户根不能互相包含。`config generate` 生成两个内置接入片段，`--all` 使用登记的偏好，均携带实际用户根。

**首次从 v3 升到 v4 前，先关闭所有客户端中正在运行的旧版 v3 MCP 进程。** v3 没有架构守卫，继续写入会触发 SQL 错误。V1 在迁移暂存副本逐级升级并核验恢复点。原有 `mid` 和 `vid` 保留，每版补齐跨机标识 `vuid`。升级后用新版重启各客户端的忆桥 MCP。

自 v4 起，常驻进程检测到架构版本不匹配时会拒绝写入并返回 `SCHEMA_MISMATCH`。遇到此提示，请核对客户端版本并重启对应的忆桥 MCP 进程。

### 平台接入

新接入默认服务键为 `capricornus_memobridge`。旧服务先核对来源再切换，第三方同名段保持原样。在「平台接入」中可直接使用内置的 Antigravity、Codex 模板，或自由新增任意自定义 AI 平台（支持 MCP JSON、MCP TOML 或通用 CLI 预览）。复制配置到对应客户端，或导出到程序内 `integrations/generated/`。同名内容不同会停下供核对，绝不修改客户端全局配置。展开「协作规则模板」可一键复制通用的查阅、续写和隐私约定，按需粘贴到客户端规则中。

```powershell
& $py -B -u -X utf8 hub.py config generate --platform codex
& $py -B -u -X utf8 hub.py config generate --all
```

`--platform` 可重复，与 `--all` 互斥。两者都使用当前平台设置。展开「调整平台设置」可保存偏好、恢复预置平台或删除自定义平台。仅差异和自定义项写入用户根 `integrations/platforms.json`，重置或删除不会清理已导出文件。

`hub.py mcp --agent <name>` 设置该服务进程的默认操作者，缺省为 `user`。生成的两个片段分别附带 `--agent antigravity` 和 `--agent codex`。写工具显式提供的 `actor` 优先，Markdown 人工导入仍记为 `human`。这个名字只标记来源，不提供身份认证。跨进程重试若默认身份不同，须显式沿用首次写入的 `actor`。

## 一次完整交接

下面的例子会写入 `演示项目` 作用域。先将决定保存到唯一槽位，再把返回的版本号作为下一次修改的前提。

```powershell
$entry = & $py -B -u -X utf8 hub.py record --scope 演示项目 --kind decision --slot storage --title 存储选型 --body 'SQLite WAL' --tag 数据库 --actor A --request-id demo-storage-1 --json | ConvertFrom-Json
& $py -B -u -X utf8 hub.py supersede --mid $entry.mid --expected-vuid $entry.vuid --body 'SQLite WAL，写者串行' --actor B --reason 并发复核 --request-id demo-storage-2 --json
& $py -B -u -X utf8 hub.py recall --scope 演示项目 --query 'SQLite 写者' --kind decision --tag 数据库 --token-budget 1024 --json
& $py -B -u -X utf8 hub.py timeline --mid $entry.mid --json
& $py -B -u -X utf8 hub.py timeline --scope 演示项目 --kind decision --limit 20 --json
$task = & $py -B -u -X utf8 hub.py handoff --scope 演示项目 --task 'Review WAL' --title 并发复核 --body '等待读写测试' --request-id demo-task-1 --json | ConvertFrom-Json
& $py -B -u -X utf8 hub.py handoff --scope 演示项目 --task 'review-wal' --expected-vuid $task.vuid --title 并发复核 --body '已通过' --request-id demo-task-2 --json
```

`--json` 输出紧凑 JSON，召回始终采用紧凑格式。参数解析失败时，只要命令行包含 `--json`，stderr 就会输出一条 `INVALID_ARGUMENT` JSON 错误并退出 2。业务异常也在 stderr 输出 JSON 并退出 2，环境或一致性检查未通过时退出 1。成功写入返回 `mid`、`vid`、`rev` 和 `sync_status`。其中 `pending` 表示数据已提交，视图仍需检查。不要另发新请求重建同一条记忆。

## 项目唤醒与接力

Wave 3 的入口都在「记忆浏览」。顶部「手头在忙什么」列出跨作用域的活跃交接。点击胶囊会切换项目、清除其他筛选并打开详情。展开「30 秒项目唤醒卡」，先看 **⚠️ 已排除方案与硬红线**，再看活跃交接、近期决策与避坑、成果证据摘要。选定项目后，硬红线也包含 `global` 的置顶项。用详情页「置顶硬红线」或 CLI 的 `--pinned` 设置 `pinned=1`，符合筛选条件的置顶项在召回和上下文包中优先展示。

### Context Pack 与个人说明书

在作用域下拉框选好项目，打开「Context Pack / 5 秒接力」。打包只沿用作用域，不沿用关键词、来源和状态筛选。未指定作用域时会汇集多个项目，复制或写文件前请核对预览。

| 场景 | 预设及初始行为 |
| --- | --- |
| 写代码 | `coding` 默认带上 `global` 和个人说明书 |
| 独立冷审 | `cold_review` 默认不加全局偏好和说明书，略过未置顶的交接 |
| 快速交接 & 接力棒 | `quick_handoff` 默认不加全局偏好和说明书，优先展示活跃交接 |

可独立勾选 `global`、个人说明书、履历素材包，并从工作流下拉框附加 `domain:playbook` 或其他领域。说明书由本人或 AI 在 `global` 的固定槽位 `slot="user_card"` 维护，出站正文脱敏后最多 300 字。只有 `shareable` 可复制，缺失或为 `private` 时按钮会注明原因。更新已有说明书请按原 `mid` 续写。

Context Pack、个人说明书、履历素材包、待提纯包和空投简报都只取活跃的 `shareable` 版本，排除 `private`，正则扫描凭证、邮箱、手机号和本机路径，附带 `mid`、`vuid`、时间与 `actor`。请检查排除数、脱敏统计和截断提示，分享前再复核原文语义。**本机唤醒卡、浏览、搜索和 MCP 能读取私有记忆，本机接入的云端模型也可能看到。**

### 无 MCP 仓库与极简 CLI

以下示例中的 `E:\项目\演示项目` 请换成实际存在的工作区绝对目录。

```powershell
& $py -B -u -X utf8 hub.py note '复核原则' '核实原始日志后再引用指标' --scope 演示项目 --kind decision --slot evidence --pinned
& $py -B -u -X utf8 hub.py note '沟通偏好' --body '请用简体中文，先给结论。' --scope global --kind preference --slot user_card --visibility shareable
& $py -B -u -X utf8 hub.py search '日志' --scope 演示项目 --kind decision --actor user --status active --limit 10 --json
& $py -B -u -X utf8 hub.py brief --scope 演示项目 --preset coding --no-global --user-card --playbook domain:playbook --portfolio
& $py -B -u -X utf8 hub.py brief --scope 演示项目
& $py -B -u -X utf8 hub.py brief --scope 演示项目 --write 'E:\项目\演示项目'
```

- `note <标题> [正文]` 也接受 `--body`，默认新建 `fact`，未指定作用域和工作区时写入 `global`。可加 `--tag`、`--visibility private` 和 `--actor`。近似重复先比对，确认独立新增才加 `--force`。
- `search <查询词>` 只读查询本机当前版本，默认返回 10 条，可重复传 `--kind`。状态支持 `active`、`with_expired`、`archived`、`recent_7d`。
- `brief` 默认使用 `quick_handoff`，不传 `--write` 时只在终端预览。可用 `--global` / `--no-global` 和 `--user-card` / `--no-user-card` 覆盖预设，重复 `--playbook` 附加多个领域。三个命令均支持 `--workspace-path` 对齐作用域和 `--json` 输出结构化结果。

在弹窗输入目标目录并点「空投简报」，或给相同的 `brief` 命令加 `--write`。空投会重新读取当前内容，原子更新目标下的 `.memhub/ACTIVE_BRIEF.md`。接手者先读这个文件即可。目标在 Git 仓库内时，工具按相对路径更新本机 `.git/info/exclude`，不改 `.gitignore`。已跟踪的简报、链接或重解析点会被拒绝。简报是生成时的副本，之后修改可见性不会自动更新已写出的文件。

### 成果证据账本与经验升格

在各项目中以 `portfolio.overview` 记录项目概况，`portfolio.metrics` 记录已验证的指标、条件和出处，`portfolio.highlights` 记录个人贡献和亮点。**严禁 AI 编造任何未核实的量化数字或指标。** 在唤醒卡中打开「成果证据账本」可按作用域查看并复制履历素材包。

详情页点「升格经验」，选择 `global`、`domain:playbook` 或自定义 `domain:*`。管理台保留原记忆，使用当前 `vuid` 校验后新建经验。升格始终继承源记忆在写入事务中的 `visibility`，单独切换隐私不产生新正文版本。

### 网页 AI 反哺

1. 选择项目并打开「网页 AI 反哺」，点击「导出待提纯包并复制」。默认附上最近 30 条可分享记忆和回复模板。检查后自行粘贴给网页 AI。
2. 将回复粘贴到管理台，点击「预览校验」。支持 JSON 列表、含 `items` 的对象或一个标记为 `json` 的 Markdown 围栏块，每批 1～50 条。预览只读，核对新增 `record`、续写 `supersede`、交接 `handoff`、升格 `promote` 的目标、当前版本、警告和生效可见性。
3. 逐条勾选通过校验的建议，点击「确认入库」。续写、升格及已占槽的交接须带 `expected_vuid`，管理台会从预览中的当前版本补齐。提交时逐条重新校验，遇到 `VERSION_CONFLICT` 先重读再合并，遇到 `SLOT_CONFLICT` 先核对占槽条目。已成功的条目不会回滚，只重试失败项。

本机 HTTP 接口的 `POST /api/import/preview` 可接收 `{"text":"网页回复"}`，`POST /api/import/apply` 提交勾选的 `{"items":[...]}`。两者均校验同源、会话和 CSRF，请求体上限为 256 KiB，其余写接口保持 64 KiB。逐项入库有失败时 HTTP 状态和 `error` 对应首个失败项，`data.results` 仍列出每项结果，`data.applied` 给出已成功条数。

## 本地资料总目录与桌面收件口

Wave 4 的入口在「记忆浏览」顶栏。默认打开「核心记忆」，切到「本地资料目录」后可独立查资料。核心库 `data/hub.sqlite3` 与本机目录库 `data/catalog.sqlite3` 物理分开。白名单仅保存在 `data/local_state.json` 的 `catalog_sources` 中。索引、来源配置和桌面移动日志均不进入云盘快照，换机需重新授权来源并扫描。`memory_recall` 不返回目录条目或相关提示，不额外注册目录类 MCP 工具。

### 管理白名单与检索

1. 点「管理来源」，选择类型，填写已有目录或快照文件的绝对路径，也可填写本机 Zotero API URL。标签可选。只添加希望被检索的来源，扫描会跳过链接与重解析点。
2. 点「增量扫描」。本地文件按修改时间和大小判断是否变化，未变的跳过，已删除文件的索引会清理。本机 API 每次重新请求。展开扫描提示可查看读取失败的路径和原因。
3. 按标题、摘录或路径搜索，配合来源类型缩小范围。左侧最多显示 100 条，右侧可复制完整路径并查看摘录、修改时间、文件大小与扩展元数据。API 条目显示接口地址，没有本地文件大小或修改时间。
4. 「重建目录」先清空对应索引再扫描，离线来源可能暂时没有结果。删除来源会移除白名单项和对应索引，保留原文件。**重建请用扫描命令或管理台按钮，直接删除目录库会丢失撤销日志。**

| 来源类型 | 指定位置与读取范围 |
| --- | --- |
| Jupyter · `jupyter` | 笔记本目录。提取 `.ipynb` 的 Markdown 标题、摘要以及函数和类名，跳过输出、附件、内联 Base64 和 `.ipynb_checkpoints`。 |
| Zotero · `zotero` | 本机只读 HTTP API、导出的 JSON / CSL-JSON 快照、已有 `zotero.sqlite.bak`，也可指定包含快照的目录。仅索引文献元数据和摘要。 |
| 项目文档 · `project_docs` | 选择项目根目录。读取根下的 `README*` 及 `docs/` 下的 `.md`、`.txt`、`.rst`，提取标题和有长度限制的摘录。 |
| 办公资料 · `office_folder` | 授权的办公资料夹。索引 PDF、Word、Excel、PPT、CSV、TXT 和 Markdown 等文件的路径和属性。对 DOCX、XLSX、PPTX 额外读取受限的 `docProps/core.xml` 元信息，不做正文全文检索。 |

**Zotero 安全边界**　API 地址限 `http://127.0.0.1:端口/…` 或 `http://localhost:端口/…`，请填写不含凭证的文献列表接口。扫描只读取该 URL 返回的内容。无法使用 API 时可单独添加 JSON 快照或现有备份库。备份库以 `mode=ro&immutable=1` 打开。禁止指定活跃 `zotero.sqlite`，目录扫描也会跳过它，不打开、不复制。

命令行用 `hub.py catalog`。下例路径和端口请按实际来源替换，`--path` 与 `--api-url` 二选一。

```powershell
& $py -B -u -X utf8 hub.py catalog add-source jupyter --path 'D:\资料\笔记' --label '课程笔记'
& $py -B -u -X utf8 hub.py catalog add-source zotero --api-url 'http://127.0.0.1:23119/api/users/0/items'
& $py -B -u -X utf8 hub.py catalog add-source project_docs --path 'D:\项目\示例'
& $py -B -u -X utf8 hub.py catalog add-source office_folder --path 'D:\资料\办公'
& $py -B -u -X utf8 hub.py catalog sources --json
& $py -B -u -X utf8 hub.py catalog scan
& $py -B -u -X utf8 hub.py catalog search '训练' --type jupyter --limit 20
```

从 `sources` 返回的 `id` 选择来源。`catalog scan --source-id <id> --rebuild` 只重建这一项，省略 `--source-id` 时扫描所有来源。`catalog search` 支持 `--source-id <id>`，省略关键词可直接浏览，`--limit` 默认 50。`catalog remove-source <id>` 移除指定来源。

### 桌面收件口整理助手

1. 在目录页点「桌面收件口整理」，核对锁定的 Windows 桌面路径。打开时和点击「扫描建议」时都只读扫描，所有文件默认未勾选。扫描只看桌面顶层的普通文件，跳过快捷方式、子目录、链接、隐藏和系统文件、`desktop.ini`、`~$` 临时文件与活跃 `zotero.sqlite`。
2. 核对分类、占用提示和目标目录。默认建议第一个办公资料夹，未配置时建议桌面下的分类目录。**请填写已有的本机目录**，助手不会创建目录。目标不能是原桌面、G 盘、Git 内部目录，或与本项目 `data/`、`views/`、`.git/` 及配置的云盘目录重叠。占用文件请关闭相关程序后重新扫描。
3. 逐项勾选，重名时可选「重命名保留」或「跳过」。点击「仅移动勾选文件」后再次核对源路径、大小、修改时间和 SHA256。重名不会覆盖原文件，跨盘复制校验通过才会删除源文件。逐项查看成功、跳过或失败的结果，单次请求超过 64 KiB 时请分批勾选。
4. 在「最近移动记录 & 一键撤销」展开批次查看文件明细。点击「一键撤销」按逆序恢复仍处于已移动状态的文件。若文件内容已变或原位置被占用，会保留文件并报告失败。原位重名时可勾选「原位重名时改名恢复」再撤销。操作日志保存在 `data/catalog.sqlite3` 的 `inbox_move_log` 表中。

命令行 `hub.py inbox` 提供只读扫描、历史查询和撤销。`history` 默认取最近 20 个批次，按文件列出 `batch_id`、源路径、目标路径和状态。历史批次数与目录检索的 `--limit` 均为 1～500。确认移动请使用管理台。撤销前将示例批次号替换为日志中的 `batch_id`，默认原位重名报错，需要改名恢复时追加 `--on-conflict rename`。

```powershell
& $py -B -u -X utf8 hub.py inbox scan --json
& $py -B -u -X utf8 hub.py inbox history --limit 5 --json
& $py -B -u -X utf8 hub.py inbox undo '<batch_id>'
```

### 本机 HTTP 接口

四个只读接口在目录库尚未建立时不会创建数据库、锁或本机状态文件，也不打开核心库。写入沿用管理台的 Host、Origin、会话 Cookie 和 `X-MemHub-CSRF` 校验。请求体为 JSON，最多 64 KiB。

| 请求 | 参数和结果 |
| --- | --- |
| `GET /api/catalog/sources` | `sources` 为本机来源白名单。 |
| `POST /api/catalog/sources` | 提交 `source_type` 和 `path` 或 `api_url`，可选 `label`。返回新来源及其 `id`。 |
| `DELETE /api/catalog/sources/<id>` | 删除来源和对应索引，正文可传 `{}`。 |
| `POST /api/catalog/scan` | `{}` 增量扫描全部来源，可选 `source_id` 和布尔值 `rebuild`。返回 `indexed`、`skipped`、`removed` 和 `warnings`。 |
| `GET /api/catalog/search` | 可选 `q`、`source_type`、`source_id` 和 `limit`，返回 `items`。 |
| `GET /api/inbox/scan` | 返回锁定的 `desktop_dir` 和建议 `items`。浏览器应保留 `mtime_ns_text` 的十进制原文，避免纳秒时间损失精度。 |
| `POST /api/inbox/apply` | `moves` 数组仅执行 `confirmed: true` 的项。每项提交 `src_path`、`dst_dir`、`expected_size`、`expected_mtime_ns`、`expected_sha256` 和 `on_conflict`（`rename` 或 `skip`）。时间可原样回传 `mtime_ns_text`。 |
| `GET /api/inbox/history` | 可选 `limit`，返回逐文件日志 `items`，按 `batch_id` 分组查看。 |
| `POST /api/inbox/undo` | 提交 `batch_id`，可选 `on_conflict`（默认 `error`，可选 `rename`）。 |

移动和撤销始终使用服务端锁定的桌面。批次请求成功时仍需检查 `data.failed` 与 `data.items` 中每一项的 `status` 和 `error`。已成功的文件不会因后续项目失败而回滚。

## MCP 工具

默认可写连接含 8 个记忆和 2 个圆桌工具。获准接力的主聊可额外使用 `memory_relay`。只读连接只保留 recall、meta、timeline 和 roundtable_read。专用 Work 连接只有 `work_read` 与 `work_post`。

每次调用都返回一个 `TextContent`，其 `text` 可直接解析为 JSON。参数错误、未知工具及业务失败统一标记 `is_error=true`，例如 `{"error":{"code":"VERSION_CONFLICT","message":"当前 vid 为 2，请先重读"}}`。连接使用官方 SDK 的 stdio 协商。启动时限量处理 16 条待同步记忆，后续写入自动同步对应记忆。人工编辑完成后显式调用同步。

工具参数必须是符合公告 schema 的 JSON 对象。可选项不用时请省略，不能传 `null`。字符串 `"null"`、`"true"`、`"[]"` 保持原文，布尔值不能代替整数或浮点数。未知参数、缺参和类型错误返回 `INVALID_ARGUMENT`，未知工具返回 `UNKNOWN_TOOL`。例如预览同步请传 `{"check":true}`，误传 `check_only` 会被拒绝。

| 工具 | 必需参数 | 可选参数与结果 |
| --- | --- | --- |
| `memory_meta` | 无 | 只读列出作用域和类型。传 `scope` 或 `workspace_path` 查看对齐结果、槽位和活跃交接 |
| `memory_record` | 作用域及 `kind, title, body` | `slot` 依类型要求，支持 `force, visibility, pinned` 和公共写入参数。仅新建 |
| `memory_supersede` | `mid` 及 `expected_vuid` 或 `expected_vid` | `title, body` 和公共写入参数。追加版本，未给出的内容字段沿用旧值 |
| `memory_handoff` | 作用域及 `task, title, body` | 支持 `visibility, pinned` 和公共写入参数。省略两个版本标识时新建，提供任一则按同槽续写 |
| `memory_recall` | 作用域 | `query, include_global, kinds, tags, include_superseded, limit, token_budget, budget_mode`。返回 `items` 和预算统计 |
| `memory_timeline` | `mid` 与作用域二选一 | `kind` 仅配合作用域，`limit` 默认 50，范围 1..1000。按 vid 降序返回 `items`，保留过期和被替代版本 |
| `memory_sync_md` | 无 | `check=false` 默认应用，同步单条传 `mid`，仅处理待发布队列传 `limit`，未指定时全量检查视图 |

| `memory_archive` | `mid, archived` 及当前版本 | 软归档或恢复，可带理由和请求号 |
| `roundtable_read` | `action` | 主聊列出或查看会议。参会只取当前修订 |
| `roundtable_act` | `action, request_id` | 建会、发言、准备收尾、保存计划和定案。发言要带任务、代次、尝试和提示修订。非空计划的后续操作需当前认领令牌 |

### 作用域对齐

表中的作用域可由显式 `scope` 或能解析出项目的 `workspace_path` 提供。先用 `memory_meta` 核对，再用 `memory_recall` 检索。传实际工作区的绝对目录，服务不会猜测 MCP 进程的工作目录。无效路径和链接路径忽略。按 `mid` 查时间线时省略 `scope`、`workspace_path` 和 `kind`。

项目根的 `.memhub.json` 可写为 `{"scope":"演示项目"}`。从工作区本层向上最多查 5 层，检查含 `.git` 的目录后停止。优先用配置，其次查本机 `path_to_scope`。显式作用域优先，冲突时返回 `scope_alignment` 提示，保留原绑定。仅在未显式指定且有配置依据，或确认一致后，成功写入才会更新本机映射与 `dir_hints`。跨机共享显示名与别名。全局约定用 `global`，跨项目领域知识用 `domain:*`，这两类保留名称永不重映射。

### 写入约定

- `scope` 为非空单行项目名，`global` 是保留的全局作用域。记忆标识 `mid` 为 32 位小写十六进制。版本 `vid` 是全库整数，`rev` 在单条记忆内从 1 递增。
- `decision`、`preference`、`handoff` 要求非空 `slot`。`fact`、`pitfall` 可省略槽位，多条无槽记录互不排斥。同一作用域和类型中，每个非空槽只能有一条活跃记忆，归档会释放槽位。交接任务按 NFKC、大小写折叠、分隔符合并规范化，示例任务归入 `task:review-wal`。
- 标题单行 1..512 字，正文可含多行 Markdown，不得含保留的正文标记。公共写入参数包括 `tags`、`importance`、`actor`、`reason`、`expires_at` 和 `request_id`。新建默认权重 0.5，范围 0..1。CLI 写入默认操作者为 `user`，MCP 使用进程的 `--agent`，默认理由为空。过期时间须含时区，如 `2027-03-01T09:00:00+08:00`，续写时传空串可取消过期。
- 标签传字符串数组，最多 32 项，每项至多 64 字。去首尾空白并按首次出现去重，禁空项、换行和内嵌英文逗号。CLI 用可重复的 `--tag`，续写可用 `--clear-tags`。
- 召回与时间线同时返回本库 `vid` 和跨机 `vuid`。续写优先传当前 `expected_vuid`，兼容 `expected_vid`，同时提供时两者都须匹配。遇到 `VERSION_CONFLICT` 先重读并合并变更。
- 新建 `fact`、`pitfall` 时在同作用域内近似查重。收到 `status="near_duplicate"` 和 `candidates` 时，调用未报错，也未写入记忆或 `request_log`。先比对候选，更新已有内容用 `memory_supersede`，确认独立新建才复用原 `request_id` 加 `force=true` 重试。
- 已提交的逻辑请求重试时复用原 `request_id` 和所有参数，响应返回首次结果及当时的同步状态。更换内容需用新请求号。`SLOT_CONFLICT` 先查已有记录，`IDEMPOTENCY_CONFLICT` 应核对请求号。`LOCK_TIMEOUT` 和 `DB_BUSY` 可重试。

### 召回约定

`query` 默认空串，最多 512 字。空查询列出活跃记忆。`include_global`、`include_superseded` 默认均为 false。类型列表取其一，标签须全部包含。CLI 可重复 `--kind` 与 `--tag`，另有 `--include-global` 与 `--include-superseded`。仅需查旧决定时优先用时间线。历史召回走独立子串匹配，返回 `is_superseded` 与后继 `superseded_by_vid`。

`limit` 默认 10，范围 1..100。`budget_mode` 默认为 `utf8_bytes`，也可用 `estimated_tokens`。`token_budget` 默认 4096，范围 256..65536。响应中的 `used_budget` 等于所选单位的 `utf8_bytes` 或 `estimated_tokens`，二者均含统计字段本身，计费对象是紧凑 JSON 文本，不计传输帧。`omitted_count` 仅计算 limit 内因预算省略的整条记录。若最后一条正文被截断或有记录被省略，`truncated` 为 true。小预算下可返回空数组。

## 管理台、同步和恢复

```powershell
& $py -B -u -X utf8 hub.py launcher
& $py -B -u -X utf8 hub.py web --app
```

第一条命令在指定根目录生成 **MemoBridge 管理台.lnk**，可用 `--name` 自定名称。双击快捷方式与第二条命令效果相同，自动初始化数据库并优先使用 Edge 或 Chrome 独立窗口，找不到时回退到默认浏览器。最后一个窗口关闭后默认等待 3 秒，刷新重连可继续使用。启动后 30 秒未连接会自动退出，正在执行的写入会先完成。

普通 `web` 需先执行 `init`，手动打开终端显示的地址。加 `--open` 可自动打开默认浏览器。两者均按 Ctrl+C 停止。服务只监听 `127.0.0.1`，启动地址可换取本机整个库的管理会话，请勿转发。作用域筛选影响浏览和打包范围，不提供访问隔离。

「记忆浏览」可组合关键词、作用域、类型、当前版本来源和状态筛选。默认「活跃」排除过期和归档项，「含过期」仍排除归档项，「已归档」单独列出归档项，「近 7 天」只看当前版本在最近 7 天内创建的活跃记忆。

详情可查看 `vuid` 和时间线差异，置顶或取消硬红线、切换公开（`shareable`）与仅自用（`private`）、归档或恢复。恢复遇到 `SLOT_CONFLICT` 时先处理同槽记忆。「打开 Markdown」只打开 `views/` 内对应的普通 Markdown 文件，拒绝链接和重解析点。改完正文后进入「同步与备份」先检查预览，再应用同步。裁决前核对数据库与文件快照，若版本已更新，页面会刷新并要求重新确认。

「合并作用域」选定迁出项目和目标后自动预检。遇到同类型活跃槽位冲突或未同步的手改，先处理并重新预检。确认后迁移记忆和视图、更新本机映射，原名保留为别名。`global` 和 `domain:*` 不能作为迁出源，合入这两类作用域会清除原项目绑定。

```powershell
& $py -B -u -X utf8 hub.py web --port 0
& $py -B -u -X utf8 hub.py sync --check --json
& $py -B -u -X utf8 hub.py sync --apply --json
& $py -B -u -X utf8 hub.py conflicts list --json
```

在 `views/INDEX.md` 按作用域和类型定位文件。索引是自动生成的 Windows 只读文件。单条文件只编辑一级标题、标签行和两条正文标记之间的内容。保留顶部注释、受控元数据、空行和独立标记行。支持 UTF-8、BOM、LF 与 CRLF。删除文件后应用同步会重新导出，数据库不会删除。

同步报告中 `imported` 和 `exported` 分别表示导入与发布数，`new_conflicts` 表示新增冲突数。检查模式给出预计值，应用模式只计已提交的导入与冲突记录。`conflicts` 是未解决数，`pending` 为待同步记录数，`intents` 为未完成发布数。`errors` 含损坏标记、非法 ID、文件占用等逐项错误。修复文件或解除占用后重跑 `sync --apply`。可用 `--mid` 限单条。`--limit` 限定恢复意图和待发布队列合计处理的记忆数，限量应用时失败的待办延后重试。

先审阅冲突的 `file_text` 快照和数据库时间线，再择一执行。示例中的 7 要换成实际冲突 ID。

```powershell
& $py -B -u -X utf8 hub.py conflicts resolve 7 --use db --json
& $py -B -u -X utf8 hub.py conflicts resolve 7 --use file --json
```

`--use db` 发布当前库版。**`--use file` 会用冻结的完整三字段快照覆盖标题、标签和正文**，包括冲突期间数据库对其余字段所做的更新。若希望保留部分库端改动，请先核对并整理文件。内容不同时会追加人工版本，原版本仍可从时间线追溯。冲突登记后文件再次改变会冻结新快照，请重新审阅。替换竞态若遇非 UTF-8，原始字节以 `base64:` 前缀保存，需先恢复为合法 UTF-8。

遇到中断先跑 `sync --apply` 恢复发布意图，再用 `verify` 检查完整性、外键、版本链和两路索引。`index_differences` 记录行号差异，`index_content_differences` 记录全量重算后内容不匹配的行数。仅当索引不一致时，执行 `hub.py rebuild-index` 后复查。重建索引不修改历史记录。

## 全局规则与 Skill 治理（Wave 5 阶段 1）

入口为 `hub.py [--root ROOT] prompts <子命令> [--json]`。只读检查不依赖主库，不写宿主目录。未配置宿主时功能关闭。只配置一个宿主时可清点、检查篇幅和冷备，至少两个宿主才比较共享内容。将下列示例替换为**实际全局配置目录**，不要选择项目仓库。

```powershell
& $py -B -u -X utf8 hub.py prompts set-root --host antigravity --path 'D:\AI\Antigravity配置'
& $py -B -u -X utf8 hub.py prompts set-root --host codex --path 'D:\AI\Codex配置'
& $py -B -u -X utf8 hub.py prompts roots --json
& $py -B -u -X utf8 hub.py prompts check --readonly
& $py -B -u -X utf8 hub.py prompts brief --asset global_rules --format markdown
```

- `check --readonly`、`roots`、`brief` 均只读。普通 `check` 会推进全员一致资产的本机基线、清理过期提醒，配置云盘后还会按需冷备。用 `check --no-export` 仅关闭本次冷备。新增共享规则须插在 `## 宿主专属` 之上。
- `override --add skills/demo` 将同名资产设为专属，`override --remove skills/demo` 取消例外。可用 `unshare --asset skills/demo --add-override` 移除基线并设为专属。省略 `--add-override` 时，多端同名资产仍可能再次进入共享。用 `remove-root --host codex` 取消本机授权。

源机和新机分别配置同一私有云盘（见下节）并授权各自的宿主根目录。新机先列包核对来源，再生成装配工单。

```powershell
& $py -B -u -X utf8 hub.py prompts export --dry-run --json
& $py -B -u -X utf8 hub.py prompts export
& $py -B -u -X utf8 hub.py prompts restore-brief --list --json
& $py -B -u -X utf8 hub.py prompts restore-brief --bundle '<bundle_id>' --format markdown
```

- `export --dry-run` 只预览。正式导出将原始文件写入独立的 `portable/`，同设备内容未变时跳过，`--force` 可强制另发一包。命中密钥或私钥的文件单独跳过，**本机路径、邮箱、手机号可能原样保留**。冷备不随记忆快照或自动推送发布。单文件上限 1 MiB，每包最多 4096 个文件，解压总量上限 64 MiB。
- `restore-brief --list` 只读。省略 `--bundle` 默认选最新有效清单。校验后仅解包到 `data/staging/restore_<bundle_id>/`，不会覆盖已改动的隔离文件。先审核原样清单、路径替换表和同名冲突，逐项授权后再由宿主执行。两类工单均支持 `--format json|markdown`，默认 Markdown，`--json` 优先。

## 云盘快照与双机同步

将项目和活跃 SQLite 留在本地磁盘，两台设备各自配置指向同一私有云盘文件夹的路径。**不要把项目、`data/` 或 `views/` 放进 Google Drive 流式盘，也不要复制另一台设备的 `local_state.json`。** 先应用 Markdown 手改，再从管理台「同步与备份」操作，或使用下面的命令。

### 从源机到新机

```powershell
# 源机，替换为实际目录
& $py -B -u -X utf8 hub.py cloud config --cloud-dir 'G:\我的云端硬盘\MemoBridge'
& $py -B -u -X utf8 hub.py cloud push
& $py -B -u -X utf8 hub.py cloud status --json

# 新机，先完成本机 init，等云盘同步后再拉取
& $py -B -u -X utf8 hub.py cloud reconfig --cloud-dir 'G:\我的云端硬盘\MemoBridge'
& $py -B -u -X utf8 hub.py cloud pull
& $py -B -u -X utf8 hub.py verify
```

- `reconfig` 保留本机独立设备标识，在项目内重新生成接入片段并列出可拉取快照。若拉取改变了平台设置，再执行 `config generate --all` 更新片段。全局客户端配置保持原样。
- 推送只追加不可变快照。**已写入本地云盘目录，待 Google Drive 同步**。卡片上的天数按本机上次成功写入计算，无法证明云端已上传。`status` 仅读头指针和伴随清单等轻量信息，不下载 ZIP。中断后再次 `push` 可续完，期间的新改动仍待下一次推送。
- `pull` 按谱系排除已合入和被覆盖的分支，多条独立分支需逐一选择，可用 `cloud pull --snapshot-id <快照ID>` 指定快照。遇到 `CLOUD_SYNCING` 请等待云盘同步完成。云盘根目录直接子项、`snapshots/` 和 `heads/` 中的 `* (1).*` 冲突副本需先处理，`portable/` 不参与该检查。拉取前本机未备份改动会先生成检查点，原库热备保存在 `data/backups/hub.sqlite3.pre_pull.bak`。
- 合并以远端为底，按 `vuid` 接入本地版本。可见性取较严限制，其他元数据按更新时间和设备标识处理，详见 `data/backups/merge_log.*.json`。同 ID 的平台配置冲突保留远端，两份内容另存于 `platforms.conflict.*.json`。拉取后重新读取本库的 `vid`，CLI 续写可再传 `--expected-vuid`。

### 裁决与自动备份

有未解决的 Markdown 或双机冲突时仍可推送备份，但不能拉取含冲突的快照。先在「同步与备份」对照左侧远端与右侧本地，或运行下列命令。将 7 换成实际冲突 ID。

```powershell
& $py -B -u -X utf8 hub.py cloud conflicts list --json
& $py -B -u -X utf8 hub.py cloud conflicts resolve 7 --resolution merged --title '最新决定' --body '合并后的内容'
& $py -B -u -X utf8 hub.py cloud push
```

| 选择 | 版本分叉 | 槽位冲突 |
| --- | --- | --- |
| 保留远端 `keep_remote` | 保留主链，本地分支留在裁决记录 | 归档本地记忆 |
| 保留本地 `keep_local` | 将本地内容追加至主链 | 归档远端，激活本地 |
| 合并内容 `merged` | 追加合并版 | 合并到主记忆，归档另一条。管理台可选主记忆和编辑标签，CLI 默认以远端为主 |
| 双方归档 `archive_both` | 归档该记忆 | 两条记忆都入库并归档 |

若主链在冲突登记后已更新，裁决会返回 `VERSION_CONFLICT`。重新执行 `cloud conflicts list`，核对 `current` 中的最新内容，再给裁决命令加上 `--expected-vuid <current_vuid>`。管理台会保留合并草稿供重新核对。

分叉合并完成后再推送一次，另一台即可拉取双亲快照。自动推送只在空闲至少 10 分钟、距上次自动推送至少 1 小时、有未备份变更且目录可写时执行。它不会自动拉取或裁决。

```powershell
& $py -B -u -X utf8 hub.py cloud auto-push
& $py -B -u -X utf8 hub.py cloud schedule install --dry-run
```

第二条仅预览 Windows 定时任务。确需启用时去掉 `--dry-run`，此后每 10 分钟用项目的 `pythonw.exe` 检查一次。用 `cloud schedule remove` 移除，也可先加 `--dry-run` 预览。

### 无共同祖先的独立旧库

先分别升级，再在源项目导出、目标项目导入。将文件放到目标项目内，示例使用相对路径。

```powershell
& $py -B -u -X utf8 hub.py export-jsonl --output memories.jsonl
& $py -B -u -X utf8 hub.py import-jsonl --input memories.jsonl
```

JSONL 仅包含每条记忆的当前版及元数据，含私有、归档和过期项。导入整批生成新 `mid` 和 `vuid`，撞槽项归档并在 `slot_conflicts` 中列出。只导入一次，重复执行会新增记录。

**隐私边界**　CLI 新建记忆可传 `--visibility private`，默认 `shareable`。`private` 仅限制对外出站，私有云盘正常备份换机，本机 MCP 仍可读取，接入的云端模型也可能看到内容。请妥善保管快照和 JSONL，严禁存入账号密码和密钥。
