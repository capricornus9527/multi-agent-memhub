# MemHub 可视化交互管理台与多平台预留接入设计规范

- **日期**：2026-12-12
- **状态**：已通过 Codex 独立复核并定稿（Codex `gpt-6.3-astra / high`）
- **适用仓库**：`e:\codex\多智能体记忆协同`

## 1. 背景与目标

当前 [web.py](../../../memhub/web.py) 仅是临时复查用的纯只读单页 HTML，需手动输入长命令并复制带随机 token 的链接打开，不支持同步操作、冲突裁决和平台配置管理。

本次整体替换旧版只读页面，建设一套**零门槛、清爽好看、像桌面应用一样打开即用**的本地交互管理台，同时为后续接入 **DSH、WorkBuddy** 及更多 AI 平台预留声明式配置扩展体系。

### 核心目标
1. **桌面应用式低门槛体验**：双击项目根目录快捷方式 `MemHub 管理台.lnk` 即可无黑框启动独立窗口（Edge / Chrome `--app` 模式），直接点右上角 `×` 关窗即可自动优雅退出本地服务，无需记命令、无需复制长 token、无需 `Ctrl+C` 中断。
2. **轻量交互管理台**：清爽浏览与检索记忆、查看对应 Markdown 路径与版本时间线红绿 Diff、一键预览/执行 Markdown 同步、双栏对比并带并发版本校验地一键裁决冲突、集中预览/复制/导出各平台接入配置。
3. **声明式多平台预留体系**：内置 `Antigravity` / `Codex`，预置 `DSH` / `WorkBuddy` 扩展槽位，支持在 `MCP JSON` / `MCP TOML` / `通用 CLI` 三种模板间切换，并支持页面新增或由 AI 直接维护项目内声明式配置。

### 硬性约束与非目标
- **环境与依赖**：CLI、测试与 MCP 仅使用 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8`；桌面快捷方式启动入口允许使用同一虚拟环境的无窗口解释器 `.venv\Scripts\pythonw.exe -B -u -X utf8`。核心与 Web 仅使用 Python 3.12 标准库，不安装任何第三方依赖，无前端构建链，前端 100% 离线零外链。
- **不开放网页改写记忆正文**：记忆新增、修改与归档继续由各 AI 平台工具或人工直接编辑 `views/` 下 Markdown 文件完成；Web 端不暴露 `record` / `supersede` / `handoff` / `delete` 接口。
- **不触碰外部系统配置**：所有接入配置片段和快捷方式仅在项目目录内生成（严格经由 `project_path()` 校验），绝不写入任何客户端全局配置或外部系统目录。
- **锁与只读隔离**：所有 `GET` 查询接口全程仅通过 `hub.db.read()`（`mode=ro` URI）读取数据库，且 `GET` 接口不产生任何文件系统写入；同步与冲突裁决写操作全部复用 `Service.sync()` / `Service.resolve()`，绝不在数据库写锁内等待同步锁，平台注册表锁与数据库/同步锁严禁嵌套持有。

---

## 2. 总体架构与模块划分

```text
e:\codex\多智能体记忆协同\
├── MemHub 管理台.lnk          # 本机快捷方式（由 hub.py launcher 生成，*.lnk 列入 .gitignore）
├── integrations/
│   ├── antigravity.json       # 默认内置导出（保持向后兼容）
│   ├── codex.toml             # 默认内置导出（保持向后兼容）
│   └── platforms.json         # 可选：仅存储自定义平台与对内置/预留槽位的差异覆盖
├── memhub/
│   ├── search.py              # 扩展：抽取不经 pack() 截断的只读全库/单作用域浏览检索 browse()
│   ├── sync.py                # 补强：resolve() 显式拒绝空 base_vid，支持可选 expected_vid 并发校验
│   ├── service.py             # 扩展：resolve(..., expected_vid=None)；新增只读 browse() 入口
│   ├── platforms.py           # 新增：多平台注册表、模板渲染（JSON/TOML/CLI）、差异持久化与单平台导出
│   ├── launcher.py            # 新增：Edge/Chrome --app 独立窗口拉起、.lnk 快捷方式生成、无控制台提示框
│   ├── config.py              # 更新：延迟导入 platforms，保持 generate(root) 默认契约不变并支持按平台生成
│   ├── web.py                 # 重写：标准库本地 HTTP 服务、会话/CSRF 防护、只读与操作 API、SSE 生命周期
│   ├── web_assets/            # 新增：离线原生静态资源（固定白名单提供）
│   │   ├── index.html
│   │   ├── app.css
│   │   ├── app.js
│   │   └── icon.ico           # 离线提交的极简应用图标（纯标准库生成 PNG-in-ICO）
│   └── cli.py                 # 更新：web 支持 --app / --open；config generate 支持 --platform / --all；新增 launcher
├── docs/
│   ├── USAGE.md               # 更新：补充桌面管理台与多平台扩展说明
│   └── ...
└── tests/
    ├── test_interfaces.py     # 更新：替换旧版只读 HTML 测试，保留并加固 CLI 与 config generate 契约
    └── test_web_and_platforms.py  # 新增：Web 安全边界、只读隔离、全库检索、冲突裁决、平台注册表、自动退出与快捷方式测试
```

---

## 3. 桌面应用化启动与自动退出机制（`memhub/launcher.py` & `cli.py`）

### 3.1 快捷方式生成（`hub.py launcher`）
- 子命令：`hub.py [--root PATH] launcher [--name "MemHub 管理台"]`（在 `cli.dispatch()` 创建 `Service` 之前直接分流，不强求数据库已初始化）。
- 名称校验：仅允许安全单文件名，禁止路径分隔符、控制符、Windows 非法字符（`<>:"/\|?*`）、尾随点/空格以及 Windows 保留设备名（`con`/`prn`/`aux`/`nul`/`com1..9`/`lpt1..9`），目标路径严格经 `project_path()` 校验位于 `root` 内。
- 生成方式：通过 PowerShell `-NoProfile -NonInteractive -EncodedCommand`（UTF-16LE Base64 固定脚本）调用 `WScript.Shell.CreateShortcut()`，所有动态路径（快捷方式路径、`TargetPath`、`Arguments`、`WorkingDirectory`、`IconLocation`）全部通过子进程环境变量传入，杜绝中文/空格/单引号/`%`/`#` 转义隐患：
  - `TargetPath`：`<ROOT>\.venv\Scripts\pythonw.exe`（不额外包裹双引号；若特殊环境缺失则回退 `sys.executable`）
  - `Arguments`：使用 `subprocess.list2cmdline(["-B", "-u", "-X", "utf8", str(ENTRY), "--root", str(root), "web", "--app"])`
  - `WorkingDirectory`：`<root>`
  - `IconLocation`：`<ROOT>\memhub\web_assets\icon.ico`
- 返回 `{"shortcut": "<绝对路径>", "target": "<解释器路径>", "arguments": "<参数串>"}`。
- `.gitignore` 追加 `*.lnk`。

### 3.2 应用模式启动（`hub.py web --app` / `--open`）
- `hub.py web` 参数：`--port`（默认 `0`）、`--open`（默认 `False`）、`--app`（默认 `False`）。
- 初始化边界：
  - 普通 `hub.py web` 与 `hub.py web --open`：保持 `Service(root, initialize=False)`；启动前在只读连接检查数据库文件存在且 `PRAGMA user_version` 有效，缺失或未初始化则抛出 `NOT_FOUND`（提示执行 `init`）。
  - `hub.py web --app`：在监听之前调用 `Service(root, initialize=True)`（经由现有 `Database.initialize()` 保证库表与 `user_version` 就绪）。
- 窗口拉起：`launcher.open_window(url, app_mode=True)` 依次探测本机 `msedge.exe` 与 `chrome.exe`，以 `--app=<url> --window-size=1220,820` 启动独立桌面窗口；均不可用时回退 `webbrowser.open(url)`。
- 无控制台反馈：当 `sys.stderr is None`（`pythonw.exe` 场景）启动失败时，通过 `ctypes.windll.user32.MessageBoxW` 弹出简洁中文错误框；有 `stderr` 时正常写错误 JSON。

### 3.3 关窗自动退出生命周期（仅 `--app` 模式启用）
采用**单监控线程 + `Condition` + SSE `select()` EOF 检测 + `active_writes` 写保护**，不设 `sendBeacon` 特例接口：
- `make_server(hub, port=0, *, auto_exit=False, idle_grace=3.0, startup_timeout=30.0)`
- 入口 HTML 携带 `<html lang="zh-CN" data-app-mode="true|false">`，`app.js` 在首屏加载时若 `data-app-mode="true"` **立即**建立 `EventSource('/api/lifecycle')`，不等 `/api/overview` 完成。
- **实时断开检测**：`GET /api/lifecycle` 在 `auto_exit=False` 时固定返回 `204 No Content`；在 `auto_exit=True` 时输出 `text/event-stream`，循环以 `select.select([conn], [], [], 0.25)` 监听对端可读事件（一旦可读则 `conn.recv(1, socket.MSG_PEEK)`，返回空字节或连接错误即判定窗口关闭），每 15 秒发送 `: ping\n\n` 保活；`finally` 中严格递减 `active_clients`。
- **单监控线程与写操作保护**：同一把生命周期锁保护 `active_clients`、`active_writes`、`ever_connected`、`idle_deadline`、`stopping` 和 `Condition`：
  - 任何 `POST`/`DELETE` 写路由进入时校验 `not stopping`（若已进入退出流程则返回 `503`），并在 `try/finally` 内增减 `active_writes` 并通知 `Condition`；
  - 启动超时：若在 `startup_timeout`（默认 30 秒）内 `ever_connected` 仍为 `False` 且 `active_writes == 0`，置 `stopping = True` 并触发关闭；
  - 关窗宽限退出：当 `active_clients` 归零后记录 `idle_deadline = monotonic() + idle_grace`（默认 3.0 秒，兼容按 `F5` 刷新重连）；当到达 `idle_deadline` 且满足 `active_clients == 0 and active_writes == 0` 时，置 `stopping = True`、设置 `stop_event` 并由该监控线程调用 `httpd.shutdown()`；
  - 主线程 `serve_forever()` 返回后立即执行 `server_close()`；所有请求连接设置有限 socket 超时，保证无僵尸进程残留。

---

## 4. 多平台预留与配置扩展体系（`memhub/platforms.py` & `config.py`）

### 4.1 平台数据模型与保留名保护
每个平台字段定义：

| 字段 | 类型与约束 | 说明 |
| --- | --- | --- |
| `id` | `str`，正则 `^[a-z0-9][a-z0-9_-]{0,47}$`，禁止 `platforms` 及 Windows 保留设备名（`con/prn/aux/nul/com1..9/lpt1..9`） | 唯一标识与导出文件基名 |
| `name` | `str`，1..64 字单行 | 界面显示名 |
| `category` | `"builtin" \| "reserved" \| "custom"` | 常用内置 / 预留槽位 / 自定义 |
| `format` | `"mcp_json" \| "mcp_toml" \| "cli"` | 默认接入模板 |
| `server_name` | `str`，正则 `^[a-zA-Z0-9_-]{1,48}$`，默认 `"memhub"` | MCP 服务键名 |
| `agent` | `str`，1..64 字单行，禁止空白、控制符及以 `-` 开头，默认等于 `id` | `--agent` / `--actor` 来源标识 |
| `notes` | `str`，0..500 字 | 简短接入说明 |
| `builtin` | `bool`（运行时由预置 ID 推导，不重复落盘） | 是否代码内置项 |

### 4.2 开箱预置清单
- **`builtin`（常用内置）**：
  - `antigravity`：`Antigravity`，默认 `mcp_json`（`antigravity.json`）
  - `codex`：`Codex`，默认 `mcp_toml`（`codex.toml`）
- **`reserved`（预留槽位）**：
  - `dsh`：`DSH`，默认 `mcp_json`，标注预留接入槽位，可在页面切换模板或直接让 AI 适配
  - `workbuddy`：`WorkBuddy`，默认 `mcp_json`，标注预留接入槽位，可在页面切换模板或直接让 AI 适配

### 4.3 三种模板渲染规则
沿用 `config.py` Windows 小写盘符路径规范，且显式区分项目代码根 `ROOT` 与当前数据根 `root`（当 `root != ROOT` 时，MCP `args` 与 CLI 命令自动带上 `--root <root>`，防止隔离测试实例误连日常库）：
- **`mcp_json`**（`.json`，UTF-8）：标准 `{"mcpServers": {"<server_name>": {"command": "...", "args": [...]}}}`。
- **`mcp_toml`**（`.toml`，UTF-8）：标准 `[mcp_servers.<server_name>]` TOML 配置。
- **`cli`**（`.ps1`，`utf-8-sig` 写出兼容 Windows PowerShell 5.1 中文识别）：生成安全单引号转义的 PowerShell 模板，使用 `& $py ... $hub` 调用，只读 `recall` 作为可直接参考示例，写命令（`record` / `handoff` / `sync`）默认注释防误触。

### 4.4 差异持久化、无锁读与 CLI 契约分流
- **差异持久化**：`<root>/integrations/platforms.json` 仅保存 `{"overrides": {<builtin_id>: {...}}, "custom": [...]}`。
- **并发锁边界**：
  - `GET /api/platforms` 直接无锁读取 `platforms.json`（不打开锁文件，确保 `GET` 零文件系统写入；若文件不存在则直接返回默认 4 项）。
  - 写入 `platforms.json` 或导出单平台文件时持有独立锁 `<root>/integrations/.platforms.lock`（复用 `db.file_lock`），先写同目录临时文件再 `os.replace` 原子替换；最终目标路径额外校验不与 `platforms.json` 或 `.platforms.lock` 冲突。
  - `config.py` 在 `generate()` 内延迟导入 `platforms`，避免 `config -> platforms -> db -> config` 循环导入。
- **CLI 契约分流**：
  - `hub.py config generate`（无额外参数）：固定使用原始不可变内置定义生成 `antigravity.json` 与 `codex.toml`，即使 `platforms.json` 覆盖了内置偏好，也严格保证既有 `test_config_generate` 契约零破坏。
  - `hub.py config generate --platform <id>`（可重复）与 `--all`（互斥组）：使用当前合并后的有效注册表导出指定或全部平台片段。

---

## 5. 核心检索与冲突裁决增强（`search.py`、`sync.py`、`service.py`）

1. **全库/单作用域只读浏览检索（`search.browse` / `Service.browse`）**：
   - 在 [search.py](../../../memhub/search.py) 新增不经过 `pack()` 截断的只读函数 `browse(conn, *, scope=None, query="", kinds=None, limit=50, include_expired=False)`：
     - `scope=None` 表示全部作用域（避免占用真实作用域名如 `"__all__"`）；
     - 统一过滤过期版本（与 `recall()` 一致，默认不显示已过期记忆，并允许通过布尔参数 `include_expired` 查看）；
     - 空查询按 `v.created_at DESC, v.vid DESC` 排序；有关键词时在同一只读快照内执行全范围 FTS 检索与统一 RRF 排名，不做 `token_budget` 截断，完整返回 `mid, vid, rev, scope, kind, slot, title, body, tags, importance, actor, reason, created_at, expires_at`；
     - 既有 `recall()` 及 CLI/MCP 预算契约完全不变。
2. **冲突快照安全解析与并发版本校验**：
   - 在 `sync.py` 中抽取可复用的快照解析辅助函数：显式拒绝 `base_vid is None`、`file_text is None`、空字符串或 `base64:` 原始字节快照；仅在三者均合法时调用 `markdown.parse(file_text.encode("utf-8"), row, base_vid)`，并捕获 `HubError` 返回结构化错误原因。
   - `Sync.resolve(conflict_id, use, *, expected_vid=None)` 与 `Service.resolve(conflict_id, use, *, expected_vid=None)`：
     - 同步锁内读取当前版本后，若传入 `expected_vid` 且与 `current["vid"]` 不一致，立即抛出 `VERSION_CONFLICT`（防止用户在看到旧预览后无意覆盖其他智能体刚提交的新版）；
     - 当 `use == "file"` 时同样经由上述严格校验，显式拒绝 `base_vid is None`（堵住 `parse(..., None)` 接受 `base=None` 的隐患）。

---

## 6. HTTP API 与本地安全模型（`memhub/web.py`）

### 6.1 安全机制
1. **监听与 Host 校验**：固定绑定 `127.0.0.1:<port>`，所有请求强制校验唯一 `Host == 127.0.0.1:<port>`，否则 `403`。
2. **三密钥与按端口隔离的会话 Cookie**：
   - 服务启动生成三个独立随机密钥：`launch_token`、`session_token`、`csrf_token`（均由 `secrets.token_urlsafe(32)` 生成）。
   - 会话 Cookie 名按端口隔离为 `memhub_session_<port>`，属性 `Path=/; HttpOnly; SameSite=Strict`，防止同一浏览器打开多个本机实例时互相覆盖会话。
   - `GET /?token=<launch_token>` 校验通过后响应 `303 See Other` 到 `/`，下发会话 Cookie 并清理地址栏中的 token；所有 `/api/*` 路由统一仅认有效 `memhub_session_<port>` Cookie（无额外长期明文令牌头分支）。
3. **Origin 与 CSRF 校验**：
   - `GET` 请求允许无 `Origin`，若存在则必须唯一且严格等于 `http://127.0.0.1:<port>`；
   - `POST` / `DELETE` 请求必须同时满足：唯一且严格匹配的 `Host`、唯一且严格匹配的同源 `Origin`、有效 `memhub_session_<port>` Cookie、唯一且匹配的 `X-MemHub-CSRF` 请求头（`secrets.compare_digest` 校验）。
4. **安全响应头与防大包**：
   - `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`
   - `X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`
   - 禁用默认访问日志（防止 URL token 落日志）；前端禁止 `innerHTML`，全部使用 DOM API + `textContent`。
   - JSON 写请求必须携带有效且唯一的 `Content-Length`（缺失返回 `411`，非法/重复或带 `Transfer-Encoding` 返回 `400`，超 `64 KiB` 返回 `413`）及 `application/json` `Content-Type`（否则 `415`）。

### 6.2 路由与状态码契约

| 方法与路径 | 数据访问模式 | 说明 |
| --- | --- | --- |
| `GET /` | 无写连接 | 校验 `token`（303 下发 Cookie 跳转 `/`）或有效 Cookie，返回 `index.html`（注入 `data-app-mode`） |
| `GET /assets/<name>` | 无数据库连接 | 白名单返回 `app.css` / `app.js` / `icon.ico`；其余 `404` |
| `GET /api/overview` | `hub.db.read()` | 返回记忆总数、版本总数、作用域列表与计数、类型计数、未解决冲突数、待同步数、视图目录、`app_mode`、`csrf_token` |
| `GET /api/memories` | `hub.db.read()` | 参数：`scope`（缺省表示全部作用域）、`kind`、`query`（≤512 字）、`limit`（1..100，默认 50）、`include_expired`（`0\|1`，默认 `0`）；调用 `hub.browse()`，每条附带 `md_rel_path` 与 `md_abs_path` |
| `GET /api/memories/<mid>/timeline` | `hub.db.read()` | 调用 `hub.timeline(mid=mid, limit=1000)`，附加相邻版本统一 Diff 文本及 `md_rel_path` / `md_abs_path` |
| `GET /api/conflicts` | `hub.db.read()` | 返回未解决冲突（含 `memory` 元信息、`current` 当前数据库版本、`conflict.db_vid`、`base_vid`、`db_advanced`、`can_use_file`、`file_fields`、`file_parse_error`、`file_text`、双栏差异文本）及 `md_outbox` 待同步列表；绝不读取磁盘视图文件 |
| `GET /api/platforms` | 无锁只读文件 | 返回全部平台卡片数据、三种模板实时预览文本及 `integrations/` 导出状态 |
| `GET /api/lifecycle` | 无数据库连接 | `app_mode=true` 返回 `text/event-stream` 心跳并实时检测断开；`app_mode=false` 返回 `204 No Content` |
| `POST /api/sync` | `Service.sync()` | 请求体 `{"check": bool}`（严格要求布尔值），返回同步报告（含 `errors`） |
| `POST /api/conflicts/<id>/resolve` | `Service.resolve()` | 请求体 `{"use": "db"\|"file", "expected_vid": int}`，返回裁决结果 |
| `POST /api/platforms` | `platforms` 锁 | 新增自定义平台或更新内置/预留平台偏好 |
| `DELETE /api/platforms/<id>` | `platforms` 锁 | 删除 `custom` 平台（内置/预留平台返回 `400`） |
| `POST /api/platforms/<id>/reset` | `platforms` 锁 | 将覆盖过的内置/预留平台恢复默认 |
| `POST /api/platforms/<id>/export` | `platforms` 锁 | 请求体可选 `{"format": "..."}`，导出单个配置片段到 `integrations/` |

**统一错误响应与状态码映射**：
- 成功：`{"ok": true, "data": ...}`；失败：`{"ok": false, "error": {"code": "...", "message": "...", "retryable": bool}}`
- 映射：`INVALID_ARGUMENT` / 非法 JSON / 重复或非法请求头 → `400`；鉴权 / Host / Origin / CSRF → `403`；`NOT_FOUND` → `404`；已知路由不支持的方法 → `405`（附 `Allow`）；缺 `Content-Length` → `411`；请求体超 64 KiB → `413`；非 JSON `Content-Type` → `415`；`INVALID_MD` → `422`；`MD_CONFLICT` / `VERSION_CONFLICT` / `SLOT_CONFLICT` / `IDEMPOTENCY_CONFLICT` / `SYNC_PENDING` → `409`；`LOCK_TIMEOUT` / `DB_BUSY` / 服务关闭中 → `503`；未预期异常 → `500`（不泄露堆栈）。

---

## 7. 前端界面与交互规范（`memhub/web_assets/`）

- **视觉风格**：浅灰白画布 `#f5f7f6`、纯白圆角卡片 `#ffffff`、柔和边框 `#e2e8e5`、深青绿主色 `#0f766e` 与浅青绿选中态 `#eef7f5`；语义色标区分五类记忆与冲突状态；原生无衬线 + 等宽字体，零外链。
- **三页清爽布局**（极简侧栏/窄屏顶栏 + 顶栏状态徽章）：
  1. **记忆浏览**：作用域下拉（含“全部作用域”）、类型胶囊、防抖实时检索（支持勾选“包含过期”）；左侧卡片列表 + 右侧详情、一键复制 Markdown 路径与**版本时间线 + 红绿着色 Diff**。
  2. **同步与冲突**：待同步/冲突概览 + 「先检查（不改动）」与「立即同步」（展示完整导入/导出/冲突/错误报告）+ 双栏并排冲突对比卡片（标注 `db_advanced` 风险提示与不可解析快照禁用「采用文件版本」提示）+ 带确认弹窗的裁决提交（附 `expected_vid`，若遇 `VERSION_CONFLICT` 自动提示刷新重新核对）。
  3. **平台接入中心**：分组展示「常用内置（Antigravity / Codex）」与「预留 / 自定义（DSH / WorkBuddy + 轻量新增弹窗）」，右侧实时切换 `MCP JSON` / `MCP TOML` / `通用 CLI` 预览，提供醒目的「一键复制配置」与「导出到 integrations/」按钮，并简洁提示后续新平台也可直接口头告知 AI 扩展。

---

## 8. 测试与验收计划

1. **自动化测试（全部使用项目内 `.test-*` 隔离临时根，禁止接触日常库与配置）**：
   - 更新 [tests/test_interfaces.py](../../../tests/test_interfaces.py)：完整保留并验证全部 CLI 与 `config generate` 契约，将旧只读 HTML 断言升级为新版管理台入口与安全断言。
   - 新增 `tests/test_web_and_platforms.py`，系统覆盖：
     - **检索边界**：全库关键词、单作用域、过期过滤开关、>70KB 超长正文不截断、真实作用域名为 `"__all__"` 时无冲突。
     - **冲突解析与裁决**：`sync(check=True)` 不落库 → `sync(check=False)` 建冲突 → `GET /api/conflicts` 验证双栏字段；覆盖 `base_vid=None`、损坏文件头、`base64:` 非 UTF-8 快照、`db_advanced` 提示、`expected_vid` 过时返回 `409 VERSION_CONFLICT`、以及 `db` / `file` 两种裁决闭环。
     - **鉴权与安全边界**：303 跳转下发 `memhub_session_<port>` Cookie、同浏览器双实例 Cookie 不互盖、缺/错 Cookie、错 Host、跨源或 `null` Origin、缺/错 CSRF、重复请求头、非 JSON `415`、缺长度 `411`、超长体 `413`、非布尔 `check` `400`、不支持方法 `405` + `Allow`、白名单外静态路径 `404`、无记忆正文写入路由、全量 `GET` 真实 `mode=ro` 隔离与零文件系统写入。
     - **平台注册表与 CLI 兼容**：默认 4 平台（Antigravity / Codex / DSH / WorkBuddy）、三种模板渲染（含小写盘符、`--root` 隔离、`.ps1` `utf-8-sig` 与转义）、自定义增改删与重置、拒绝 `platforms`/保留设备名/前导 `-`、覆盖 Codex 后 `hub.py config generate` 仍精确产出原 2 份文件、`--platform` 与 `--all` 互斥及并发导出安全。
     - **桌面应用模式与快捷方式**：`--app` 下 SSE 断开宽限期自动退出、刷新宽限期内重连不误退、`active_writes` 进行中不中途退出、双窗口仅最后一个关闭后退出、`startup_timeout` 无连接超时退出；`hub.py launcher` 在含中文/空格的隔离根生成 `.lnk` 并回读核验属性、拒绝非法名称与越界路径。
2. **全量回归与真机验收**：
   - 运行 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest discover -s tests -t . -v` 全部通过。
   - 在隔离临时根启动实测服务，使用浏览器实测三个页面排版、视觉清爽度、无控制台报错、检索/Diff/同步/冲突裁决/平台切换与导出全流程，随后清理临时目录。
   - 运行 `hub.py launcher` 在项目根目录生成最终 `MemHub 管理台.lnk` 供双击使用，并同步更新 [README.md](../../../README.md) 与 [docs/USAGE.md](../../../docs/USAGE.md)。
