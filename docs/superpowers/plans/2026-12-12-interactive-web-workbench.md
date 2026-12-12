# MemHub 可视化交互管理台与多平台预留接入实施计划

**Goal:** 将现有临时只读 Web 页面替换为桌面应用式、零依赖的本地可视化交互管理台（双击快捷方式即开、点 `×` 即优雅退出），并构建可扩展的多平台接入配置体系（内置 Antigravity/Codex，预留 DSH/WorkBuddy，支持自定义与 JSON/TOML/CLI 三模板）。

**Architecture:** 后端在 Python 3.12 标准库内按职责拆分为 `platforms.py`（声明式平台注册表与模板渲染）、`launcher.py`（Edge/Chrome `--app` 独立窗口与 `.lnk` 快捷方式生成）、`web.py`（本地 `ThreadingHTTPServer`、端口隔离 Cookie/CSRF 防护、读写分离 JSON API 与 SSE 关窗退出生命周期），并在 `search.py` / `sync.py` / `service.py` 做最小增量扩展；前端采用 `memhub/web_assets/` 离线原生 HTML/CSS/JS，全 DOM 安全渲染。

**Tech Stack:** Python 3.12.3 标准库（`http.server`, `sqlite3`, `select`, `threading`, `subprocess`, `ctypes`, `secrets`, `difflib`, `struct`, `zlib`）、原生 HTML5 / CSS3 / ES2020（零外部依赖、零构建链）。

**Spec:** `docs/superpowers/specs/2026-12-12-interactive-web-workbench-design.md`

## Global Constraints

- CLI、测试与 MCP 仅使用 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8`；桌面快捷方式允许指向同一虚拟环境的 `.venv\Scripts\pythonw.exe -B -u -X utf8`。
- 核心与 Web 仅使用 Python 3.12 标准库，禁止安装或升级任何第三方依赖，禁止引入外部 CDN/字体/脚本。
- 所有 `GET` 查询接口仅使用 `hub.db.read()`（`mode=ro` URI），且 `GET` 接口零文件系统写入。
- 所有同步/冲突写操作复用 `Service.sync()` / `Service.resolve()`，绝不在数据库写锁内等待同步锁，平台锁与数据库/同步锁严禁嵌套持有。
- 所有接入片段和快捷方式仅通过 `project_path()` 生成在目标项目根目录内，绝不触碰外部系统或客户端全局配置。
- 所有测试与验证仅在项目内 `.test-*` 独立隔离临时根运行，禁止接触日常 `data/`、`views/` 或 `integrations/`。

---

### Task 1: 核心只读全库浏览检索与冲突裁决加固

**Files:**
- Modify: `memhub/search.py`
- Modify: `memhub/sync.py`
- Modify: `memhub/service.py`
- Test: `tests/test_web_and_platforms.py`（增量创建并覆盖 Task 1 用例）

**Interfaces:**
- Produces in `memhub/search.py`:
  - `browse(conn, *, scope=None, query="", kinds=None, limit=50, include_expired=False, reference_time=None) -> dict`
    - Returns `{"items": [...], "total_matched": int}` where each item contains `mid, vid, rev, scope, kind, slot, title, body, tags, importance, actor, reason, created_at, expires_at` (no `pack()` truncation).
    - `scope=None` searches/lists across all scopes; explicit `scope` (including literal `"__all__"`) matches exact `m.scope = ?`.
    - Empty `query` orders by `v.created_at DESC, v.vid DESC`; non-empty `query` runs unified FTS ranking across the filtered candidate set (reusing `search.py` tokenization/FTS/RRF helpers without per-scope fragmentation).
- Produces in `memhub/sync.py`:
  - `parse_conflict_snapshot(row, conflict) -> tuple[dict | None, str | None]`
    - Explicit rejection when `conflict["base_vid"] is None`, `conflict["file_text"] is None`, `conflict["file_text"] == ""`, or `conflict["file_text"].startswith("base64:")`.
    - Calls `markdown.parse(conflict["file_text"].encode("utf-8"), row, conflict["base_vid"])`; returns `(fields, None)` on success or `(None, error_message)` on `HubError` / decode error.
  - `Sync.resolve(self, conflict_id, use, *, expected_vid=None) -> dict`
    - Validates `expected_vid` (when not `None`, must be positive `int`, checked against current DB `vid` inside sync lock; mismatch raises `HubError("VERSION_CONFLICT", ...)`).
    - When `use == "file"`, uses `parse_conflict_snapshot` (explicitly rejecting `base_vid is None` instead of letting `parse(..., None)` accept forged `base=None`).
- Produces in `memhub/service.py`:
  - `Service.browse(self, *, scope=None, query="", kinds=None, limit=50, include_expired=False) -> dict` (runs strictly inside `with self.db.read() as conn:`)
  - `Service.resolve(self, conflict_id, use, *, expected_vid=None) -> dict`

**Steps:**
- [ ] 在 `memhub/search.py` 实现 `browse()`，保留 `recall()` 既有行为与契约零改动。
- [ ] 在 `memhub/sync.py` 实现 `parse_conflict_snapshot()` 并补强 `Sync.resolve(..., expected_vid=None)`；在 `memhub/service.py` 暴露 `Service.browse()` 并透传 `expected_vid` 到 `Sync.resolve()`。
- [ ] 编写并运行针对 `browse()`（全库、单作用域、字面 `"__all__"`、过期开关、>70KB 正文不截断）与 `resolve()`（`base_vid=None` 拒绝、损坏快照、`expected_vid` 并发校验）的单元测试。

---

### Task 2: 声明式多平台预留注册表与 CLI 扩展

**Files:**
- Create: `memhub/platforms.py`
- Modify: `memhub/config.py`
- Modify: `memhub/cli.py`
- Test: `tests/test_web_and_platforms.py`, `tests/test_interfaces.py`

**Interfaces:**
- Produces in `memhub/platforms.py`:
  - Constants: `FORMATS = ("mcp_json", "mcp_toml", "cli")`, `BUILTIN_PLATFORMS` (`antigravity`, `codex`, `dsh`, `workbuddy`), `RESERVED_NAMES` (`platforms` + Windows device names `con/prn/aux/nul/com1..9/lpt1..9`).
  - `validate_platform_id(value: str) -> str`
  - `validate_agent(value: str) -> str`（禁止空白、控制符、以 `-` 开头）
  - `list_platforms(root=ROOT) -> list[dict]`（无锁只读 `integrations/platforms.json`；返回合并后的平台字典，每项附 `builtin`, `customized`, `previews: {mcp_json, mcp_toml, cli}`, `exported: {path, exists, format}`）
  - `render_snippet(platform: dict, *, fmt: str | None = None, root=ROOT) -> tuple[str, str, str]`（返回 `(filename, content, encoding)`；当 `root != ROOT` 时在命令参数中显式带 `--root`；`cli` 格式用 `utf-8-sig` 且安全转义单引号与弯引号、写命令默认注释）
  - `save_platform(payload: dict, *, root=ROOT) -> dict`（持 `.platforms.lock`，原子写 `integrations/platforms.json` 差异项）
  - `delete_platform(platform_id: str, *, root=ROOT) -> dict`（仅删 `custom`）
  - `reset_platform(platform_id: str, *, root=ROOT) -> dict`（仅恢复被覆盖的内置/预留项）
  - `export_platform(platform_id: str, *, fmt: str | None = None, root=ROOT, use_builtin_default: bool = False) -> dict`（持 `.platforms.lock`，校验最终文件名不覆盖 `platforms.json`/`.platforms.lock`，原子写出）
  - `generate_configs(root=ROOT, *, platform_ids=None, all_platforms=False) -> dict`（无参数时严格使用原始内置 `antigravity` + `codex` 定义产出原 2 文件）
- Modifies in `memhub/config.py`:
  - `generate(root=ROOT, *, platform_ids=None, all_platforms=False) -> dict` 延迟导入 `platforms.generate_configs` 避免循环导入。
- Modifies in `memhub/cli.py`:
  - `config generate` 增加互斥可选参数组 `--platform`（`action="append"`）与 `--all`。

**Steps:**
- [ ] 实现 `memhub/platforms.py` 与 `memhub/config.py` 对接，并在 `memhub/cli.py` 增加 `config generate` 扩展参数。
- [ ] 编写并运行测试：验证默认 4 平台、三种模板内容、`utf-8-sig` PowerShell 转义、保留名/前导 `-` 拦截、覆盖 Codex 后默认 `config generate` 仍严格保持原 2 文件契约、`--platform`/`--all` 行为与并发导出。

---

### Task 3: 桌面应用启动器、离线图标与快捷方式生成

**Files:**
- Create: `memhub/web_assets/icon.ico`
- Create: `memhub/launcher.py`
- Modify: `memhub/cli.py`
- Modify: `.gitignore`
- Test: `tests/test_web_and_platforms.py`

**Interfaces:**
- Produces in `memhub/launcher.py`:
  - `validate_shortcut_name(name: str) -> str`（禁止路径分隔符、非法字符、尾随点/空格、Windows 保留设备名）
  - `find_app_browser() -> Path | None`（依次探测 `msedge.exe` / `chrome.exe`）
  - `open_window(url: str, *, app_mode: bool = True, browser_finder=None, popen=None, webbrowser_open=None) -> dict`（优先 `--app=<url> --window-size=1220,820`，不可用时回退 `webbrowser.open(url)`）
  - `create_shortcut(root=ROOT, *, name: str = "MemHub 管理台") -> dict`（使用环境变量 + UTF-16LE Base64 `-EncodedCommand` 调用 `WScript.Shell`，`TargetPath` 指向 `.venv\Scripts\pythonw.exe`，`Arguments` 用 `subprocess.list2cmdline`，严格校验位于 `root` 内）
  - `notify_error(title: str, message: str) -> None`（无 stderr 时调用 `MessageBoxW`，有 stderr 时不弹窗）
- Modifies in `memhub/cli.py`:
  - 新增 `launcher` 子命令（`--name` 默认 `"MemHub 管理台"`），在创建 `Service` 之前分流；
  - `web` 子命令新增 `--open` 与 `--app`（`--app` 下 `initialize=True`）；无 stderr 启动异常时调用 `notify_error()`。
- Modifies `.gitignore`: 追加 `*.lnk`。

**Steps:**
- [ ] 使用纯标准库生成极简青绿主题 PNG-in-ICO 图标保存至 `memhub/web_assets/icon.ico`。
- [ ] 实现 `memhub/launcher.py`、`memhub/cli.py` 入口及 `.gitignore` 更新。
- [ ] 编写并运行测试：在含中文和空格的隔离临时根调用 `hub.py launcher`，回读验证 `.lnk` 的 `TargetPath`/`Arguments`/`WorkingDirectory`/`IconLocation`，校验非法名称拦截与浏览器探测/回退逻辑。

---

### Task 4: 新版交互管理台服务端与离线前端

**Files:**
- Rewrite: `memhub/web.py`
- Create: `memhub/web_assets/index.html`
- Create: `memhub/web_assets/app.css`
- Create: `memhub/web_assets/app.js`
- Test: `tests/test_interfaces.py`, `tests/test_web_and_platforms.py`

**Interfaces:**
- Produces in `memhub/web.py`:
  - `make_server(hub, port=0, *, auto_exit=False, idle_grace=3.0, startup_timeout=30.0) -> ThreadingHTTPServer`
    - Exposes `httpd.token` (`launch_token`), `httpd.session_token`, `httpd.csrf_token`, `httpd.cookie_name` (`f"memhub_session_{httpd.server_port}"`), `httpd.url` (`http://127.0.0.1:<port>/?token=<launch_token>`).
    - Starts single lifecycle monitor daemon thread when `auto_exit=True` (`Condition` + `monotonic()` + `active_clients` + `active_writes` + `stopping` + `stop_event`).
  - `serve(hub, port=0, *, open_browser=False, app_mode=False, idle_grace=3.0, startup_timeout=30.0, opener=None) -> None`
  - Complete HTTP routes & security controls per Spec §6 (`GET /`, `GET /assets/<whitelist>`, `GET /api/overview`, `GET /api/memories`, `GET /api/memories/<mid>/timeline`, `GET /api/conflicts`, `GET /api/platforms`, `GET /api/lifecycle`, `POST /api/sync`, `POST /api/conflicts/<id>/resolve`, `POST /api/platforms`, `DELETE /api/platforms/<id>`, `POST /api/platforms/<id>/reset`, `POST /api/platforms/<id>/export`).
- Produces in `memhub/web_assets/`:
  - `index.html`: 语义化容器，由 `web.py` 注入 `data-app-mode="true|false"`，无内联脚本与内联事件。
  - `app.css`: 浅灰白画布 + 纯白卡片 + 深青绿 `#0f766e` 主题，响应式导航，双栏浏览与冲突对比，红绿着色 Diff，清晰 Toast 与确认弹窗。
  - `app.js`: 零 `innerHTML`（全部 DOM API + `textContent`），启动即按 `data-app-mode` 连 `EventSource('/api/lifecycle')`，支持三模块切换、防抖检索、Markdown 路径一键复制、红绿 Diff、同步预览/应用、带 `expected_vid` 与 `db_advanced` 警示的冲突裁决、平台模板切换/新增弹窗/重置/一键复制/导出。

**Steps:**
- [ ] 重写 `memhub/web.py`，实现鉴权、安全头、严格错误码映射、只读 `mode=ro` API、操作 API 与 `--app` 生命周期退出机制。
- [ ] 创建 `memhub/web_assets/index.html`、`app.css`、`app.js`，完整实现三个清晰页面与交互闭环。
- [ ] 更新 `tests/test_interfaces.py` 并补齐 `tests/test_web_and_platforms.py` 全部测试（含安全边界、双实例 Cookie、`mode=ro` 隔离、冲突闭环、SSE 断开退出/刷新重连/`active_writes` 保护/超时退出）。

---

### Task 5: 文档同步、独立二审、全量回归与真机视觉验收

**Files:**
- Modify: `README.md`
- Modify: `docs/USAGE.md`
- Modify: `AGENTS.md`（若需极简注明桌面快捷方式允许使用同 `.venv` 的 `pythonw.exe`）

**Steps:**
- [ ] 更新 `README.md` 与 `docs/USAGE.md`，说明双击 `MemHub 管理台.lnk` 启动、关窗即退以及多平台预留扩展方式。
- [ ] 运行全量单元测试：`e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest discover -s tests -t . -v`，确认 0 失败。
- [ ] 以全新独立 Codex 线程对所有新增与修改代码做只读工程二审，如有问题定点修复并重跑全量测试。
- [ ] 在独立临时根启动实测服务并用浏览器视觉核验 3 个页面交互与排版，核验后清理临时根；最终在项目根目录运行 `hub.py launcher` 生成 `MemHub 管理台.lnk`。
