# MemHub Wave 7 多 AI 圆桌会议（阶段 1 核心闭环）实现计划

> **For agentic workers:** 按任务顺序串行推进，严格遵守 TDD 与验证门禁；后端核心委派本机 Codex（`gpt-6.3-astra` / `ultra`）实现与单测，独立新线程二审（`max`），前端视觉与人话文案由 Antigravity 严格把关验收。

**Goal:** 在独立分支 `feat/roundtable` 上交付 MemHub「多 AI 圆桌会议」阶段 1 核心闭环：类微信群聊高颜值实时前端、物理隔离 SQLite 持久化与原子状态机、单实例调度引擎、本机官方 Codex CLI 适配器、网页 AI 一键转发与统一贴回自动归属、以及 Antigravity/Claude 省额度 MCP 双工具闭环（同时保持席位完全数据驱动，为阶段 2 `openai_compat`/WorkBuddy 扩展与阶段 3 头像比稿留零耦合扩展点）。

**Architecture:** 全部圆桌后端业务逻辑收口在全新子包 `memhub/roundtable/`，数据独立存储于 `data/roundtable.sqlite3`（仅复用 `memhub.db.file_lock` 与 `_setup`，不改 `db.py` 与 `hub.sqlite3` Schema）。`web.py` 启动时抢占 `data/roundtable_engine.lock` 选出唯一 Leader 引擎做 1 秒轻量 `mode=ro` 巡检与异步执行；`mcp_server.py` 仅读写库而不起后台线程。前端独立置于 `roundtable.js` / `roundtable.css` / 静态头像文件，通过极薄挂载点接入「小工具库」第 4 格，最小化与室友桌宠分支的合并冲突。

**Tech Stack:** Python 3.12 标准库（`sqlite3`、`ctypes` Win32 Job Object、`subprocess`、`threading`）、`mcp==2.3.0`（仅 `mcp_server.py`）、原生 HTML/CSS/ES6 JS（复用 Cockpit `app.css` 主题变量）。

**Spec:** [docs/superpowers/specs/2026-12-13-roundtable-design.md](../../specs/2026-12-13-roundtable-design.md)（v1.2 定稿）

## Global Constraints

- 解释器唯一：`e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8`，禁止安装或升级任何依赖。
- 核心零外部依赖：`memhub/roundtable/` 仅允许 Python 3.12 标准库。
- 数据库与锁红线：严禁修改 `memhub/db.py` 与 `data/hub.sqlite3` Schema（`SCHEMA_VERSION = 4`）；严禁修改 `memhub/cloud.py`；写锁全程采用 `file_lock` + 锁内显式事务 + `WAL_LIMIT` 阈值 `PASSIVE` 检查点；只读连接用转义 `mode=ro` URI；严禁在持锁/事务期间执行外部子进程或网络 I/O；严禁嵌套持有 `hub` 锁与 `roundtable` 锁。
- 隔离测试红线：所有测试使用独立临时目录，严禁触碰项目日常 `data/`、`views/`、全局 `~/.codex` / `~/.gemini` 或发起真实外网请求。
- Web 与 MCP 契约：`/api/roundtable/*` 100% 沿用 `web.py` 原有 Host/Origin/Cookie/CSRF/CSP 防线（零安全例外）；`mcp_server.py` 严禁向 stdout 打印非协议帧，异常全部转为 `HubError` 返回 `CallToolResult(is_error=True)`。
- 前端与防冲突红线：所有用户输入和 AI 输出严格使用 `textContent` 渲染；公共文件（`web.py`、`mcp_server.py`、`index.html`、`app.js`）只加注册与委托钩子，不渗入业务逻辑；文案坚持全中文大白话、零技术黑话。

---

### Task 1: 隔离存储层、数据驱动席位与引擎单实例租约锁

**Files:**
- Create: `memhub/roundtable/__init__.py`
- Create: `memhub/roundtable/store.py`
- Test: `tests/test_roundtable_store.py`

**Interfaces:**
- Consumes: `memhub.db.file_lock`, `memhub.db._setup`, `memhub.config.WAL_LIMIT`, `memhub.models.HubError`, `memhub.models.invalid`, `memhub.models.compact`
- Produces:
  - `ROUNDTABLE_SCHEMA_VERSION = 1`
  - `EngineLease(lock_path: Path)`: `.try_acquire() -> bool`, `.release() -> None`, `.is_leader -> bool`
  - `RoundtableStore(root: Path)`:
    - `.ensure_ready() -> None`（按需初始化 `data/roundtable.sqlite3` 与预置席位：`antigravity`, `codex`, `claude`, `web_chatgpt`, `web_gemini`）
    - `.list_seats() -> list[dict]`, `.upsert_seat(seat: dict) -> dict`
    - `.create_meeting(*, title, topic, scope, effort, max_rounds, seat_ids, context_snapshot, source_change_seq, request_id) -> dict`
    - `.list_meetings(limit=50) -> list[dict]`
    - `.get_meeting(meeting_id: str) -> dict`
    - `.poll_meeting(meeting_id: str, *, after_id: int = 0, state_version: int = -1) -> dict`
    - `.read_detail(meeting_id: str, *, after_msg_id: int = 0, limit: int = 100, include_full: bool = False, max_chars: int = 24000) -> dict`
    - `.claim_next_pending_auto_task() -> dict | None`（事务内原子将 1 个 `active` 会议的 `pending` `auto_turn` 置为 `running` 并返任务+会议上下文）
    - `.mark_orphaned_running_interrupted() -> int`（仅 Leader 启动时调用）
    - `.complete_task_with_message(...) -> dict`, `.fail_task(...) -> dict`, `.skip_task(...) -> dict`, `.retry_task(...) -> dict`
    - `.pause_meeting(...) -> dict`, `.resume_meeting(...) -> dict`, `.cancel_meeting(...) -> dict`, `.add_rounds(...) -> dict`
    - `.append_host_interject(...) -> dict`, `.request_claude_review(...) -> dict`, `.mark_ready_to_finalize(...) -> dict`
    - `.save_finalize_plan(...) -> dict`, `.finalize_meeting(...) -> dict`, `.archive_meeting(...) -> dict`

- [ ] **Step 1: 编写 `tests/test_roundtable_store.py` 失败测试**
  覆盖：隔离初始化不创建/不触碰 `data/hub.sqlite3`；预置 5 席位及自定义新增席位（如 `workbuddy`）持久化；`EngineLease` 双实例互斥（仅第一个为 Leader，释放后第二个可接管）；`create_meeting` 固化 `participants_snapshot_json` 与 `request_id` 幂等（同参重放返同结果、异参报 `IDEMPOTENCY_CONFLICT`）；`mode=ro` 只读查询与 `WAL_LIMIT` 阈值 `PASSIVE` 检查点；`mark_orphaned_running_interrupted` 仅将 `running` 置 `interrupted`；原地重试同步更新 `generation_epoch` 与 `attempt_no + 1`；`save_finalize_plan` + `finalize_meeting` 两步原参落盘幂等。
- [ ] **Step 2: 运行测试验证报红**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_store.py -v`
  Expected: FAIL (`ModuleNotFoundError: No module named 'memhub.roundtable'`)
- [ ] **Step 3: 实现 `memhub/roundtable/__init__.py` 与 `memhub/roundtable/store.py`**
  严格使用 `STRICT` 表（`rt_meeting`, `rt_seat`, `rt_task`, `rt_message`, `rt_idempotency`），所有写事务在 `data/roundtable.lock` 内完成，每次变更原子递增 `rt_meeting.state_version`，写前检查 `WHERE meeting_id=? AND state_version=?`。
- [ ] **Step 4: 运行测试验证全绿**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_store.py -v`
  Expected: PASS
- [ ] **Step 5: 提交 Task 1**
  `git add memhub/roundtable/__init__.py memhub/roundtable/store.py tests/test_roundtable_store.py`

---

### Task 2: 提示词协议拼装、隐私背景提取与抗漂移解析器

**Files:**
- Create: `memhub/roundtable/protocol.py`
- Test: `tests/test_roundtable_protocol.py`

**Interfaces:**
- Consumes: `memhub.context_pack`（只读构建共享项目背景，自动剔除 `private`）
- Produces:
  - `PROMPT_SENTINEL = "<<<RT_PROMPT>>>"`
  - `REPLY_START = "<<<RT_REPLY>>>"`, `BODY_START = "<<<RT_BODY>>>"`
  - `build_context_snapshot(hub, scope: str | None) -> tuple[str, int]`（先只读 `hub` 后立即返回文本与 `source_change_seq`，绝不持 `roundtable` 锁）
  - `build_turn_prompt(*, meeting: dict, task: dict, seat: dict, prior_messages: list[dict], host_notes: list[dict]) -> str`（第 1 轮隐藏同轮草稿、第 2+ 轮注入历史极简摘要 + 最近 1 轮全文；其他发言全部包裹在显式不可信文本围栏内并声明禁止执行文件读取/命令指令；头部注入 `<<<RT_PROMPT>>>` 与 `TASK: <task_id>` 回复头模板）
  - `parse_reply(raw_text: str, *, expected_task_id: str | None = None, known_seats: dict[str, dict] | None = None) -> dict`（检测 `<<<RT_PROMPT>>>` 抛出 `HubError("INVALID_ARGUMENT", ...)`；剥离外层代码围栏与前缀修饰，仅在前 1200 字或协议区间匹配；`CONSENSUS` 仅严匹配 `YES`/`是`；`SUMMARY` 缺失时安全截取正文首句 ≤ 60 字）
  - `resolve_web_attribution(raw_text: str, *, pending_web_tasks: list[dict], known_seats: dict[str, dict], forced_seat_id: str | None = None) -> dict`（按 `forced_seat_id` → `TASK` 回执码 → 唯一待回复网页任务归属；仍无法确定则无状态返回 `{"status": "needs_attribution", "candidates": [...]}`）

- [ ] **Step 1: 编写 `tests/test_roundtable_protocol.py` 失败测试**
  覆盖：发件哨兵拦截误贴发件包；标准 `<<<RT_REPLY>>>` 解析；带 Markdown 代码围栏/`*`/`>` 漂移解析；正文引用他人协议头不被误解析；模糊中文共识（“基本一致但建议改一下”）保守判 `False`、仅精确 `YES`/`是` 判 `True`；缺摘要安全截首句；网页单待办自动归属、多待办按 `TASK` 号归属、多待办漏头返回无状态 `needs_attribution` 候选列表、`forced_seat_id` 强制归属；绑定项目时验证 `private` 记忆 100% 不出现在 `context_snapshot`；发给 Codex 的提示词包含显式不可信历史数据围栏。
- [ ] **Step 2: 运行测试验证报红**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_protocol.py -v`
- [ ] **Step 3: 实现 `memhub/roundtable/protocol.py`**
- [ ] **Step 4: 运行测试验证全绿**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_protocol.py -v`
- [ ] **Step 5: 提交 Task 2**

---

### Task 3: Win32 Job Object 与本机官方 Codex CLI 适配器

**Files:**
- Create: `memhub/roundtable/win_job.py`
- Create: `memhub/roundtable/adapters.py`
- Test: `tests/test_roundtable_adapters.py`

**Interfaces:**
- Consumes: `memhub.db.file_lock`, `memhub.roundtable.protocol`
- Produces:
  - `WinJobObject`: 上下文管理/显式 `.assign(pid: int) -> bool`, `.terminate(exit_code: int = 1) -> None`, `.close() -> None`（Windows 上通过 `ctypes.windll.kernel32` 设 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，非 Windows 安全 no-op）
  - `AdapterResult(raw_text: str, stderr_tail: str = "")`
  - `CodexCliAdapter(root: Path, *, explicit_bin: str | None = None, timeout_s: float = 120.0)`:
    - `.discover_binary() -> str | None`（`explicit_bin → CODEX_BIN → shutil.which("codex") → Get-AppxPackage OpenAI.Codex\app\resources\codex.exe`）
    - `.probe_capabilities(binary: str) -> dict`（缓存 `codex exec --help` 探测必需参数：`--sandbox`, `--ephemeral`, `--ignore-user-config`, `--ignore-rules`, `--skip-git-repo-check`, `--output-last-message`）
    - `.run_turn(*, prompt: str, effort: str, cancel_event: threading.Event) -> AdapterResult`（持有 `data/roundtable_codex.lock` 串行执行；专属空目录 `-C <tmp_empty>`；UTF-8 `stdin` 管道传参；`shell=False` + `CREATE_NO_WINDOW`；绑定 `WinJobObject`；监听 `cancel_event` 或超时时 `TerminateJobObject` 清零进程树；`utf-8-sig` 读 `-o` 文件并在 `finally` 清理临时文件）
  - `get_adapter(adapter_type: str, root: Path, config: dict)`: 统一适配器工厂（阶段 1 支持 `codex_cli`，预留 `openai_compat` 清晰未启用提示以便阶段 2 无缝挂入）

- [ ] **Step 1: 编写 `tests/test_roundtable_adapters.py` 失败测试**
  覆盖：Win32 `WinJobObject` 真实拉起 Python 父子睡眠进程树并在 `terminate()` 后验证子孙进程均已退出；`discover_binary` 优先级纯函数单测；`probe_capabilities` 对完整 help 与缺失参数的判定；用本地伪造 Python CLI 脚本充当 `codex_exe` 验证完整参数组装（确认含 `-C <empty_dir>`、`--sandbox read-only`、`--ephemeral`、`--ignore-user-config`、`--ignore-rules`、`--skip-git-repo-check`、`stdin` 传参、`-o` 输出与清理）、取消信号强杀与 `roundtable_codex.lock` 跨线程串行互斥。
- [ ] **Step 2: 运行测试验证报红**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_adapters.py -v`
- [ ] **Step 3: 实现 `memhub/roundtable/win_job.py` 与 `memhub/roundtable/adapters.py`**
- [ ] **Step 4: 运行测试验证全绿**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_adapters.py -v`
- [ ] **Step 5: 提交 Task 3**

---

### Task 4: 单实例异步调度引擎与完整状态机

**Files:**
- Create: `memhub/roundtable/engine.py`
- Test: `tests/test_roundtable_engine.py`

**Interfaces:**
- Consumes: `RoundtableStore`, `EngineLease`, `protocol`, `adapters`
- Produces:
  - `RoundtableEngine(hub, store: RoundtableStore, *, adapter_factory=None, poll_interval_s: float = 1.0, shutdown_grace_s: float = 2.0)`:
    - `.start() -> bool`（尝试获取 `EngineLease`；成功为 Leader 则先执行 `mark_orphaned_running_interrupted()` 并启动 1 秒巡检后台线程；失败为 Follower 仅记录状态不启动巡检）
    - `.stop() -> None`（停领新任务 → 最多 `shutdown_grace_s` 等待运行中线程 → 触发所有运行中 `cancel_event` 强杀子进程 → 未落库任务标 `interrupted` → 释放 `EngineLease`）
    - `.is_leader -> bool`
    - 统一业务入口（供 Web 与 MCP 复用）：
      - `.create_meeting(...)`, `.ingest_web_reply(...)`, `.submit_mcp_reply(...)`, `.host_interject(...)`
      - `.pause(...)`, `.resume(...)`, `.cancel(...)`, `.skip_task(...)`, `.retry_task(...)`, `.add_rounds(...)`
      - `.request_claude_review(...)`, `.mark_ready_to_finalize(...)`, `.save_finalize_plan(...)`, `.finalize(...)`, `.archive(...)`
      - `.wait_for_update(meeting_id: str, *, after_state_version: int, wait_s: float) -> dict`（供 MCP `roundtable_read(wait_s)` 短长轮询）

- [ ] **Step 1: 编写 `tests/test_roundtable_engine.py` 确定性并发与状态机失败测试**
  全部使用本地 Mock 适配器 + `threading.Event`（禁止靠脆弱 `sleep` 赌时序），覆盖：
  1. 纯自动 2 席位第 1 轮独立破题 → 第 2 轮互相看到观点并全员自报 `YES` → 自动停入 `paused (pause_reason="consensus")`；
  2. 持续分歧触发 `max_rounds` 自动刹车 → `add_rounds(2)` 恢复推进；
  3. 两阶段轮次屏障：自动席位并发跑完后一次性生成 `web_relay` / `mcp_turn` 转发包；
  4. 暂停与运行中自动任务回包竞态（允许已完成任务落库，但会议保持 `paused` 不推进下轮）；
  5. 取消（递增 `generation_epoch`）后迟到回包被丢弃、会议落 `paused (manual)`；随后单席位原地重试同步新 `epoch` 可正常落库；
  6. 跳过任务与迟到回包竞态不被覆盖；失败席位存在时禁止触发共识收口；
  7. 群主插话更新 `last_interject_msg_id` 作废本轮旧一致，且把未完 `web_relay` 任务打 `stale=1`；
  8. `request_claude_review` 提交后落库 `msg_type="review"` 且**不推进轮次、不唤醒自动席位**；
  9. 双实例引擎同时启动：仅 Leader 派发任务与扫 `interrupted`，Follower 不干涉；Leader `stop()` 在宽限后强杀卡住任务并标 `interrupted`。
- [ ] **Step 2: 运行测试验证报红**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_engine.py -v`
- [ ] **Step 3: 实现 `memhub/roundtable/engine.py`**
- [ ] **Step 4: 运行测试验证全绿**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_engine.py -v`
- [ ] **Step 5: 提交 Task 4**

---

### Task 5: Web API 精确挂接与 MCP 极简双工具

**Files:**
- Create: `memhub/roundtable/web_api.py`
- Modify: `memhub/web.py`（仅路由/白名单/委托/256 KiB `rt_ingest`/静态 `_TYPES`/引擎启停）
- Modify: `memhub/mcp_server.py`（仅新增 `rt_tool`、注册 `roundtable_read` 与 `roundtable_act`、`_invoke` 分支与异常转 `HubError`）
- Test: `tests/test_roundtable_web_mcp.py`

**Interfaces:**
- Web 路由（全走原有 Host/Origin/Cookie/CSRF/CSP）：
  - `GET /api/roundtable/seats` (`rt_seats`)
  - `GET /api/roundtable/meetings` (`rt_meetings`)
  - `POST /api/roundtable/meetings` (`rt_create`)
  - `GET /api/roundtable/poll` (`rt_poll`，支持查询参数 `meeting_id`, `after_id`, `state_version`)
  - `GET /api/roundtable/detail` (`rt_detail`，支持查询参数 `meeting_id`, `after_msg_id`, `limit`, `include_full`)
  - `POST /api/roundtable/meetings/<id>/ingest` (`rt_ingest`，放宽请求体至 256 KiB)
  - `POST /api/roundtable/meetings/<id>/interject` (`rt_interject`)
  - `POST /api/roundtable/meetings/<id>/action` (`rt_action`：`pause|resume|cancel|add_rounds|claude_review|ready_finalize|archive`)
  - `POST /api/roundtable/tasks/<id>/action` (`rt_task_action`：`copied|retry|skip`)
- MCP 双工具（全部平坦参数类型，严格校验）：
  - `roundtable_read(action="list"|"detail", meeting_id?, after_msg_id?, limit?, include_full?, max_chars?, wait_s?)`
  - `roundtable_act(action="create"|"post"|"save_finalize_plan"|"finalize", request_id, ...)`

- [ ] **Step 1: 编写 `tests/test_roundtable_web_mcp.py` 失败测试**
  覆盖：`/api/roundtable/*` 继承原有 `Host`/`Origin`/Cookie/`X-MemHub-CSRF` 防线（非同源/缺 CSRF 返回 403）；`rt_ingest` 支持 >64 KiB ≤256 KiB 长文回贴，其他写路由仍守 64 KiB；`poll` 增量返回新消息与 `state_version` 快照；静态资源 `/assets/roundtable.js`、`/assets/roundtable.css`、`/assets/rt_avatars.json`、预置 `.svg` 可正常读取；真实 `mcp_server` stdio 子进程跑通 `roundtable_act(create)` → `roundtable_read(detail, wait_s=5)` → `roundtable_act(post)`（含 `request_id` 重放幂等与过期 `epoch` 报错 `is_error=True`）→ `claude_review` → `save_finalize_plan` → `finalize` 全闭环，验证 stdout 严禁混入非协议帧。
- [ ] **Step 2: 运行测试验证报红**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_web_mcp.py -v`
- [ ] **Step 3: 实现 `memhub/roundtable/web_api.py` 及 `memhub/web.py`、`memhub/mcp_server.py` 极薄挂接**
- [ ] **Step 4: 运行测试及既有全部 Web/MCP 回归验证全绿**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest tests/test_roundtable_web_mcp.py tests/test_wave6_cockpit.py tests/test_wave4_web.py tests/test_wave3_web.py tests/test_wave2_web.py tests/test_cloud_web.py -v`
- [ ] **Step 5: 提交 Task 5**

---

### Task 6: 高颜值类微信群聊前端与 Cockpit 统一视觉（全人话文案）

**Files:**
- Create: `memhub/web_assets/roundtable.css`
- Create: `memhub/web_assets/roundtable.js`
- Create: `memhub/web_assets/rt_avatars.json`
- Create: `memhub/web_assets/rt_avatar_antigravity.svg`、`rt_avatar_codex.svg`、`rt_avatar_claude.svg`、`rt_avatar_chatgpt.svg`、`rt_avatar_gemini.svg`、`rt_avatar_host.svg`
- Modify: `memhub/web_assets/index.html`（引入 `roundtable.css`/`roundtable.js`、替换第 4 格占位卡与挂载 `<article id="tool-roundtable">`）
- Modify: `memhub/web_assets/app.js`（`switchTool` 增加 `'roundtable'` 激活/失活钩子，切走主导航或切出圆桌立刻停轮询）
- Modify: `tests/test_roundtable_web_mcp.py`（补前端挂载、静态头像白名单与无回归检查）

**Design & Copy Requirements (Antigravity 把关):**
- 100% 复用 `app.css` CSS 变量（`--bg`, `--card`, `--surface`, `--border`, `--ink`, `--muted`, `--primary`, `--ok`, `--warn`, `--danger`, `--shadow`, `--radius`），无缝适配 `auto|light|dark`；
- 群聊画布区采用细腻点阵/纸感微底纹（浅色温润高对比、深色沉稳石墨感）；每类席位有克制柔和语义色环与 `@提及` 胶囊；
- 底部冒泡动画，历史翻阅不抢滚动条（底部浮现「↓ 有新消息」胶囊）；默认仅展示 1–2 句极简摘要，点击「展开全文」才展示详细论证；
- 待转发网页任务直接在触发消息下方/右侧挂「📋 一键复制转发给 XX」（插话过时高亮「群主已插话，点此复制最新版」）；MCP 席位显示「🔗 复制唤醒口令」；
- 底部统一输入框（群主直接打字插话 / 粘贴网页回复自动归属；漏头返回 `needs_attribution` 时原地弹出一步头像认领条）；
- 顶栏实时状态灯（🟢 实时同步中 / 🟡 已暂停 / 🔴 服务已断开）+ 正在发言席位呼吸脉冲灯；底部浮现「✅ 一键结束会议」与「🔍 请 Claude 独立冷审」；
- 全程严格 `textContent` 渲染，绝不将 AI 回复拼进 `innerHTML`；所有按钮和提示全中文大白话、零技术术语。

- [ ] **Step 1: 创建默认静态占位矢量头像与 `rt_avatars.json` 配置**
- [ ] **Step 2: 编写 `roundtable.css`（高颜值深浅色一致性 + 微信气泡流微质感）与 `roundtable.js`（受控可见性增量轮询 + 全交互闭环）**
- [ ] **Step 3: 极薄挂接 `index.html` 与 `app.js` 并在 `web.py` `_TYPES` 登记全部静态资源**
- [ ] **Step 4: 运行完整后端+前端回归测试及 `hub.py verify`**
  Run: `.venv\Scripts\python.exe -B -u -X utf8 -m pytest -v` 及 `.venv\Scripts\python.exe -B -u -X utf8 hub.py verify`
- [ ] **Step 5: 独立只读二审核心状态机与界面文案，修复核实问题并提交**

---

### 后续里程碑预告（待阶段 1 验收体验后继续）
- **阶段 2**：在 `adapters.py` 补全 `openai_compat`（DeepSeek / Gemini 兼容端点 / Ollama）+ `secrets.py`（Win32 DPAPI 本机密钥管理）+ 按需接入 **WorkBuddy** 免费席位；
- **阶段 3**：按你的参考灵感，由 **Antigravity 与 Codex 各制作一套正式头像与昵称素材**挂入 `rt_avatars.json` 供你直接切换比稿。
