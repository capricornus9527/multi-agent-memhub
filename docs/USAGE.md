# 使用手册

## 接入前

在项目根目录用 PowerShell 设置本页示例所用的解释器。

```powershell
$py = 'e:\codex\多智能体记忆协同\.venv\Scripts\python.exe'
& $py -B -u -X utf8 hub.py init
& $py -B -u -X utf8 hub.py doctor --json
& $py -B -u -X utf8 hub.py config generate
```

`init` 可重复执行。命令默认以 `hub.py` 所在目录为根，可在子命令前加 `--root <项目内目录>`。无选项的 `config generate` 固定按原始定义生成 [antigravity.json](../integrations/antigravity.json) 和 [codex.toml](../integrations/codex.toml)，忽略平台偏好。此时 `--root` 仅改变导出位置，生成的命令仍指向默认库。**隔离实例请使用管理台或指定平台导出**，片段会显式带上数据根目录。

### 平台接入

在「平台接入」中选择 Antigravity、Codex 或预留的 DSH、WorkBuddy，也可以新增平台。切换 MCP JSON、MCP TOML 或通用 CLI 预览，复制到对应客户端或导出到项目内 `integrations/`。CLI 示例只启用检索，写命令默认注释。导出会替换同名片段，不修改客户端全局配置。

```powershell
& $py -B -u -X utf8 hub.py config generate --platform codex --platform dsh
& $py -B -u -X utf8 hub.py config generate --all
```

`--platform` 可重复，与 `--all` 互斥。两者都使用当前平台设置。展开「调整平台设置」可保存偏好、恢复预置平台或删除自定义平台。仅差异和自定义项写入 `integrations/platforms.json`，重置或删除不会清理已导出文件。

`hub.py mcp --agent <name>` 设置该服务进程的默认操作者，缺省为 `user`。生成的两个片段分别附带 `--agent antigravity` 和 `--agent codex`。写工具显式提供的 `actor` 优先，Markdown 人工导入仍记为 `human`。这个名字只标记来源，不提供身份认证。跨进程重试若默认身份不同，须显式沿用首次写入的 `actor`。

## 一次完整交接

下面的例子会写入 `演示项目` 作用域。先将决定保存到唯一槽位，再把返回的版本号作为下一次修改的前提。

```powershell
$entry = & $py -B -u -X utf8 hub.py record --scope 演示项目 --kind decision --slot storage --title 存储选型 --body 'SQLite WAL' --tag 数据库 --actor A --request-id demo-storage-1 --json | ConvertFrom-Json
& $py -B -u -X utf8 hub.py supersede --mid $entry.mid --expected-vid $entry.vid --body 'SQLite WAL，写者串行' --actor B --reason 并发复核 --request-id demo-storage-2 --json
& $py -B -u -X utf8 hub.py recall --scope 演示项目 --query 'SQLite 写者' --kind decision --tag 数据库 --token-budget 1024 --json
& $py -B -u -X utf8 hub.py timeline --mid $entry.mid --json
& $py -B -u -X utf8 hub.py timeline --scope 演示项目 --kind decision --limit 20 --json
$task = & $py -B -u -X utf8 hub.py handoff --scope 演示项目 --task 'Review WAL' --title 并发复核 --body '等待读写测试' --request-id demo-task-1 --json | ConvertFrom-Json
& $py -B -u -X utf8 hub.py handoff --scope 演示项目 --task 'review-wal' --expected-vid $task.vid --title 并发复核 --body '已通过' --request-id demo-task-2 --json
```

`--json` 输出紧凑 JSON，召回始终采用紧凑格式。参数解析失败时，只要命令行包含 `--json`，stderr 就会输出一条 `INVALID_ARGUMENT` JSON 错误并退出 2。业务异常也在 stderr 输出 JSON 并退出 2，环境或一致性检查未通过时退出 1。成功写入返回 `mid`、`vid`、`rev` 和 `sync_status`。其中 `pending` 表示数据已提交，视图仍需检查。不要另发新请求重建同一条记忆。

## MCP 六工具

每次调用都返回一个 `TextContent`，其 `text` 可直接解析为 JSON。参数错误、未知工具及业务失败统一标记 `is_error=true`，例如 `{"error":{"code":"VERSION_CONFLICT","message":"当前 vid 为 2，请先重读"}}`。连接使用官方 SDK 的 stdio 协商。启动时限量处理 16 条待同步记忆，后续写入自动同步对应记忆。人工编辑完成后显式调用同步。

工具参数必须是符合公告 schema 的 JSON 对象。可选项不用时请省略，不能传 `null`。字符串 `"null"`、`"true"`、`"[]"` 保持原文，布尔值不能代替整数或浮点数。未知参数、缺参和类型错误返回 `INVALID_ARGUMENT`，未知工具返回 `UNKNOWN_TOOL`。例如预览同步请传 `{"check":true}`，误传 `check_only` 会被拒绝。

| 工具 | 必需参数 | 可选参数与结果 |
| --- | --- | --- |
| `memory_record` | `scope, kind, title, body` | `slot` 依类型要求，另有公共写入参数。仅新建 |
| `memory_supersede` | `mid, expected_vid` | `title, body` 和公共写入参数。仅追加版本，未给出的内容字段沿用旧值 |
| `memory_handoff` | `scope, task, title, body` | 公共写入参数。省略 `expected_vid` 时新建，提供后按同槽当前版本续写 |
| `memory_recall` | `scope` | `query, include_global, kinds, tags, include_superseded, limit, token_budget, budget_mode`。返回 `items` 和预算统计 |
| `memory_timeline` | `mid` 与 `scope` 二选一 | `kind` 仅配合 `scope`，`limit` 默认 50，范围 1..1000。按 vid 降序返回 `items`，保留过期和被替代版本 |
| `memory_sync_md` | 无 | `check=false` 默认应用，同步单条传 `mid`，仅处理待发布队列传 `limit`，未指定时全量检查视图 |

### 写入约定

- `scope` 为非空单行项目名，`global` 是保留的全局作用域。记忆标识 `mid` 为 32 位小写十六进制。版本 `vid` 是全库整数，`rev` 在单条记忆内从 1 递增。
- `decision`、`preference`、`handoff` 要求非空 `slot`。`fact`、`pitfall` 可省略槽位，多条无槽记录互不排斥。非空槽在作用域和类型内唯一。交接任务按 NFKC、大小写折叠、分隔符合并规范化，示例任务归入 `task:review-wal`。
- 标题单行 1..512 字，正文可含多行 Markdown，不得含保留的正文标记。公共写入参数包括 `tags`、`importance`、`actor`、`reason`、`expires_at` 和 `request_id`。新建默认权重 0.5，范围 0..1。CLI 写入默认操作者为 `user`，MCP 使用进程的 `--agent`，默认理由为空。过期时间须含时区，如 `2027-03-01T09:00:00+08:00`，续写时传空串可取消过期。
- 标签传字符串数组，最多 32 项，每项至多 64 字。去首尾空白并按首次出现去重，禁空项、换行和内嵌英文逗号。CLI 用可重复的 `--tag`，续写可用 `--clear-tags`。
- 同一次逻辑请求重试时复用原 `request_id` 和所有参数。响应返回首次结果，包括当时的同步状态。更换参数需使用新请求号。`SLOT_CONFLICT` 先查已有记录，`VERSION_CONFLICT` 先重读并合并变更，`IDEMPOTENCY_CONFLICT` 应核对请求号。`LOCK_TIMEOUT` 和 `DB_BUSY` 可重试。

### 召回约定

`query` 默认空串，最多 512 字。空查询列出活跃记忆。`include_global`、`include_superseded` 默认均为 false。类型列表取其一，标签须全部包含。CLI 可重复 `--kind` 与 `--tag`，另有 `--include-global` 与 `--include-superseded`。仅需查旧决定时优先用时间线。历史召回走独立子串匹配，返回 `is_superseded` 与后继 `superseded_by_vid`。

`limit` 默认 10，范围 1..100。`budget_mode` 默认为 `utf8_bytes`，也可用 `estimated_tokens`。`token_budget` 默认 4096，范围 256..65536。响应中的 `used_budget` 等于所选单位的 `utf8_bytes` 或 `estimated_tokens`，二者均含统计字段本身，计费对象是紧凑 JSON 文本，不计传输帧。`omitted_count` 仅计算 limit 内因预算省略的整条记录。若最后一条正文被截断或有记录被省略，`truncated` 为 true。小预算下可返回空数组。

## 管理台、同步和恢复

```powershell
& $py -B -u -X utf8 hub.py launcher
& $py -B -u -X utf8 hub.py web --app
```

第一条命令在指定根目录生成 **MemHub 管理台.lnk**，可用 `--name` 自定名称。双击快捷方式与第二条命令效果相同，自动初始化数据库并优先使用 Edge 或 Chrome 独立窗口，找不到时回退到默认浏览器。最后一个窗口关闭后默认等待 3 秒，刷新重连可继续使用。启动后 30 秒未连接会自动退出，正在执行的写入会先完成。

普通 `web` 需先执行 `init`，手动打开终端显示的地址。加 `--open` 可自动打开默认浏览器。两者均按 Ctrl+C 停止。服务只监听 `127.0.0.1`，启动地址可换取本机整个库的管理会话，请勿转发。作用域筛选仅用于查找。

在「记忆浏览」按作用域、类型、关键词和有效期筛选，选择记忆查看完整正文、复制 Markdown 路径或展开时间线比较版本。新增和修改记忆沿用智能体工具、命令行或 Markdown 编辑。进入「同步与冲突」先检查预览，再应用同步。裁决前核对数据库与文件快照，若版本已更新，页面会刷新并要求重新确认。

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
