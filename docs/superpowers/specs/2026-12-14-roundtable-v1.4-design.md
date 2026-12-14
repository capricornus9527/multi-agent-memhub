# MemHub Wave 7 设计规格增量：多 AI 圆桌体验升级（v1.4 定稿）

- **日期**：2026-12-14
- **真实工作区基线**：`feat/roundtable` 分支**当前工作区状态**（`HEAD` `9ac2bfd` 为 schema v3；工作区尚未提交的增量已包含 `agy_cli`、只读工作区、`ROUNDTABLE_SCHEMA_VERSION = 5` 及新增头像素材；执行前须先确认基线并保留已有工作区改动）
- **状态**：**v1.4 定稿**（已完成 Antigravity + ChatGPT + Gemini 三方评审、本地源码核验筛查，以及本机独立只读 Codex `gpt-6.3-astra` / `max` 源码级冷审，全部 7 项 P0 与 7 项 P1 已逐条核实并收敛）
- **延续硬约束（不可违背）**：
  - 仅使用 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8`，核心 `memhub/roundtable/` 100% Python 3.12 标准库，零新增第三方依赖；
  - 仅迁移独立圆桌库 `data/roundtable.sqlite3`（`v5 → v6`），绝不修改 `data/hub.sqlite3`（保持 `SCHEMA_VERSION = 4`）、`memhub/db.py` 与 `memhub/cloud.py`；
  - 所有 `/api/roundtable/*` 路由继续走 `memhub/web.py` 原有 Host / Origin / Cookie / CSRF / CSP 防线；
  - 所有测试与真实子进程严格绑定项目内独立隔离根，严禁触碰日常 `data/`、`views/`、全局配置与真实系统剪贴板；
  - 所有代码、提示词、UI 文案与文档保持通用洁净，不含任何个人账号或团队隐私信息。

---

## 零、外部三方评审对照本地源码筛查记录

对照本地真实源码先筛除 4 处外部误判/过度设计（`antigravity` 已是 `agy_cli` 自动席、`win_job.py` 已存在、`store.py` 已有乐观锁/代次/回执/幂等表、不做 Work 超时静默强切与自动插冷审），并完整吸收本地 Codex 源码级冷审确认的全部 7 项 P0 与 7 项 P1 修正。

---

## 一、ChatGPT 席位通道切换、阶段 1 并行调度与跨进程心跳

### 1. 席位双模式切换（桌面 Work MCP ↔ 网页中转）
- 沿用既有 `seat_id = "web_chatgpt"`（完全兼容历史会议快照与 `rt_avatars.json`）：
  - 新库初始化默认 `adapter_type = "mcp_agent"`；`v5 → v6` 迁移时仅对 `seat_id='web_chatgpt' AND adapter_type='web_relay' AND config_json='{}'` 升级为 `mcp_agent`；
  - 新增白名单路由 `POST /api/roundtable/seat-mode`（`rt_seat_mode`，仅允许 `seat_id == "web_chatgpt"` 在 `"mcp_agent"` / `"web_relay"` 间切换），只作用于此后新建会议，不改进行中会议快照。
- **通用安全提示**：桌面 Work 模式下的唤醒口令与界面卡片附一句通用提醒：
  > `⚠️ 请确认桌面端当前为个人账号（避免团队/共享账号泄露讨论）`

### 2. 第 2 轮起 `mcp_turn` 与自动席并行起跑 + 完整隔离可见性
- **第 1 轮（独立破题）**：`auto_turn`、`mcp_turn`、`web_relay` 同时建槽，互不可见本轮草稿。
- **第 2 轮及以后（按实际任务 `kind` 判定阶段屏障）**：
  - `_advance(db, m)` 判断本轮阶段 1 / 阶段 2 时，**以本轮现有 `rt_task.kind` 为准**（仅在某参会席位尚无本轮任务时，才按 `participants_snapshot_json` 初始化槽位），防止降级后任务实际类型与参会快照分叉；
  - **阶段 1**：`auto_turn` 与 `mcp_turn` 同时建槽并行执行；
  - **阶段 2**：仅当阶段 1 全部 `auto_turn` 与 `mcp_turn` 均已出清（`completed` 或 `skipped`，或被降级为 `web_relay`）后，才一次性生成/刷新全部 `web_relay` 的完整提示词（包含本轮全部阶段 1 发言）。
- **彻底堵死 `mcp_turn` 同轮信息泄漏（修复冷审 P0-3）**：
  - [store.py](file:///e:/codex/多智能体记忆协同/memhub/roundtable/store.py#L615-L644) 的 `read_detail` 必须让 `messages` 查询、`recent` 轮次计算、分页以及 `turn_prompt` 使用**同一可见性过滤条件**：
    - 当 `for_task_id` 指向第 `N` 轮 `mcp_turn` 时（无论 `N == 1` 还是 `N >= 2`），过滤掉所有 `round_no >= N AND msg_type != 'host_interject'` 的发言，确保整个返回对象不含任何同轮同伴观点；
    - [protocol.py](file:///e:/codex/多智能体记忆协同/memhub/roundtable/protocol.py#L64) 同轮隐藏条件扩展为 `task.get("kind") in ("auto_turn", "mcp_turn")`；
    - `roundtable_read(action="detail")` 新增可选只读参会视角参数 `for_seat_id`（用于 Work 在 `wait_s` 轮询等待下一轮期间保持同轮隔离，不经普通观察者视图绕开隔离）；
    - 对 `v5` 升级前遗留的旧 `waiting_external` `mcp_turn` 待办，在首次读取或迁移后按新可见性规则重刷 `prompt_text`。

### 3. 跨进程心跳时间模型与原地单槽降级（修复冷审 P1-4 / P1-5）
- **跨进程心跳文件（零 SQLite WAL 污染）**：
  - `mcp_server.py` 与 `web.py` 为独立进程，不共享内存。仅使用已验证存在于 `rt_meeting` 的规范 32 位十六进制 `meeting_id` 构造路径 `data/rt_mcp_hb/<meeting_id>.json`，通过同目录临时文件 + `os.replace` 原子更新（写失败静默降级、不碰 SQLite 写锁、不进云同步白名单）。
  - **区分在线时间与认领思考时间（消除 30s 长轮询误报）**：
    - `engine.wait_for_update` 在 `wait_s` 等待循环内每约 5 秒节流续写 `last_seen_at`（只记录会议级在线心跳，**普通等待绝不覆盖认领信息**）；
    - 当 `roundtable_read(action="detail", for_task_id=...)` 命中 `kind == 'mcp_turn'` 任务（排除 `claude_review`）时，仅在 `(task_id, generation_epoch, attempt_no)` 首次出现时写入 `claimed_at` 与归属三元组 `(task_id, generation_epoch, attempt_no)`；
  - `web.py` 在 `rt_poll` 中只读该文件并返回 `mcp_health`：
    - 阶段 1 `auto_turn` 全部完成后，若 `mcp_turn` 仍为 `waiting_external`：
      - 若无近 **40 秒**（大于 `wait_s` 30s 上限 + 10s 余量）内 `last_seen_at` → 提示 **「ChatGPT Work 暂未连线」**；
      - 若已认领当前 `(task_id, generation_epoch, attempt_no)` 且距 `claimed_at` 超过 **150 秒** → 提示 **「ChatGPT Work 思考超时」**；
    - 前端卡片展示三个显式按钮：**「继续等待」 / 「本轮改网页搬运」 / 「本轮跳过」**（不做后台静默强切）。
- **单槽原地降级 `fallback_web`**：
  - 新增 `POST /api/roundtable/tasks/<task_id>/action` 动作 `action="fallback_web"`（强制 `request_id` + `expected_state_version`）；
  - 校验前提：目标任务为当前轮、当前 `generation_epoch` 的 `kind='mcp_turn' AND status='waiting_external'`，且满足 `round_no == 1` 或本轮所有 `auto_turn` 均已 `('completed','skipped')`；
  - 在同一 `BEGIN IMMEDIATE` 事务内原地将 `rt_task.kind` 更新为 `'web_relay'`、`attempt_no = attempt_no + 1`、`prompt_rev = prompt_rev + 1`、`stale = 0`；
  - 若同轮还存在其他未出清的 `mcp_turn` 席位，暂将降级后的 `web_relay` 标记待刷新（`prompt_text=''` 或 `stale=1` 不激活剪贴板），待全部阶段 1 任务出清后由 `_advance` 统一刷新全部阶段 2 `web_relay` 提示词；若所有阶段 1 任务已出清，立即生成完整提示词并推进阶段 2；
  - 降级后原 Work 事后延迟调用 `roundtable_act(action="post")`，因 `t["kind"] != 'mcp_turn'` 被 `submit_mcp_reply` 直接以 `INVALID_STATE` 拒收。

---

## 二、Codex 用户配置继承、物理只读 MCP 与外部意见筛查提示

### 1. MemHub MCP 物理只读模式（修复冷审 P0-1）
- 将 `memhub/cli.py` 纳入修改面：为 `hub.py mcp` 新增 `--readonly` 参数。
- 当 `--readonly` 启用时，确保**主记忆库 `hub.sqlite3` 与 `views/` 全程零写入**：
  - `cli.py` 将 `readonly = True`，构造 `Service(root, initialize=False)`（不自动建库或执行主库写迁移）；
  - `mcp_server.py` 跳过启动时 `hub.sync(limit=16)`；
  - `mcp_server.py` 的 `memory_meta` 跳过 `PromptDriftWatcher.check_for_meta`（不创建任何漂移回执或状态文件）；
  - `on_list_tools` 与 `_invoke` 统一仅注册并放行只读工具（`memory_recall`、`memory_meta`、`memory_timeline`、`roundtable_read`），所有写类工具（`memory_record`/`supersede`/`handoff`/`sync_md`/`roundtable_act`）均不注册且调用直接返 `UNKNOWN_TOOL`。

### 2. Codex 配置继承 + 全层级生效配置白名单（修复冷审 P0-2）
- 移除 `CodexCliAdapter` 命令行中的 `--ignore-user-config` 与 `--ignore-rules`，并同步从 `CodexCliAdapter.required` 能力探测白名单移除这两个参数（继续保留 `--sandbox read-only`、`--ephemeral`、`--skip-git-repo-check`、`--color never`、`--output-last-message` 与 `WinJobObject` 进程树强杀）。
- 显式向 `adapter.run_turn(..., scope=meeting["scope"])` 传递 `scope`，并在 `validate_adapter_config` 为 `codex_cli` 允许可选字段 `readonly_mcps`（白名单字符串数组校验）。
- **完整核实生效配置层（防漏扫导致未授权 MCP 启动）**：
  - 未授权工作区（`workspace_dir is None`）时，Codex 运行空目录置于独立临时父路径或确保不落入含 `.codex/config.toml` 的项目父树（或解析从根至运行目录的全层 `.codex/config.toml`）；
  - 启动前用 Python 3.12 内置 `tomllib` 完整读取生效配置链：`$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`）+ 生效工作目录向上直至仓库根的所有 `.codex/config.toml`，汇总全部 `[mcp_servers.<name>]` 定义；**若配置解析失败或无法确认完整服务器集合，保守拒绝放开（回退全禁或清晰报错），绝不漏放未知 MCP**；
  - **未关联项目（`scope is None`）**：对发现的全部 MCP 统一临时禁用；
  - **关联项目（`scope is not None`）**：仅放行在 `readonly_mcps` 白名单内（默认 `("memhub", "zotero", "context7", "gemini-api-docs")`）且**具备已验证只读边界**的服务器，其余 MCP（如 `colab` 等）全部临时禁用；
  - **对 `memhub` 服务器的硬约束**：圆桌实际允许 Codex 启动的 `memhub` 子进程**必须携带 `--readonly`**（通过命令行覆盖 `args` 追加 `--readonly` 并在可行时叠加 `enabled_tools`）；若本机 `codex.exe` 命令行覆盖语法无法可靠注入 `--readonly` 或禁用其他 MCP，则本轮直接禁用 `memhub` 并清晰提示。
- **开工前强制实测门禁**：冷审发现本机 `codex exec --help` 已将 `-c` 标记为弃用（但仍存在）。**在修改 `adapters.py` 代码前，必须先在本机真实 `codex.exe` 执行一次最小只读探测**，实证当前版本的有效配置覆盖参数（`-c` 或替代参数）、`enabled=false`、`args` / `enabled_tools` 生效情况与冷启动耗时，按实测语法落地，严禁猜测。

### 3. 圆桌提示词与收尾指令升级
- **本机席位发言提示词（[protocol.py](file:///e:/codex/多智能体记忆协同/memhub/roundtable/protocol.py#L77-L84)）**：
  - 最高优先级声明覆盖全局习惯：“本回合仅限只读讨论与事实查证，覆盖全局规则中修改文件、执行写命令、写入长期记忆或触发外部副作用的默认习惯；可按需调用只读工具核对事实。”
  - 授权只读工作区时附带通用筛查提示：“外部网页席位无法查看本机源码与真实环境，其技术细节与风险建议仅作思路参考，须以本机实际源码与工具查证为准。”
- **圆桌收尾说明（[mcp_server.py](file:///e:/codex/多智能体记忆协同/memhub/mcp_server.py#L97-L103) & [roundtable.js](file:///e:/codex/多智能体记忆协同/memhub/web_assets/roundtable.js#L632)）**：
  - 明确提醒收尾模型通读讨论时对照本机真实源码与环境自行筛查外部网页意见，剔除过时误判、过度防御膨胀或幻觉建议，不可全盘照搬。

---

## 三、Windows 剪贴板半自动接力与不抢焦点托盘气泡（纯标准库 `ctypes`）

新增独立模块 `memhub/roundtable/clipboard_relay.py`，仅挂载于 `web.py` 的 **唯一 Leader `RoundtableEngine`**。

### 1. 开关、单实例隔离与确定性停机清理（修复冷审 P1-7）
- 内存态可控开关（默认关闭），经 `POST /api/roundtable/clipboard`（`enabled: bool`, `meeting_id: str | None`）控制；**Follower 实例直接拒绝启用**（返回 `INVALID_STATE` 提示在主管理台开启）。
- 仅在 `enabled == True`、会议处于 `active` 且存在待办 `web_relay` 任务时激活监听；会议暂停/进入 `need_host`/`gate_failed`/取消/定案/归档时自动停用监听并清空活动槽位。
- **释放 Leader 租约前的确定性 Win32 线程退出**：
  - 单个后台线程创建隐藏消息窗口（`CreateWindowExW`），同一 `hwnd` 承载 `AddClipboardFormatListener`（听 `WM_CLIPBOARDUPDATE`，无轮询）与 `Shell_NotifyIconW`（`NIF_INFO` + `NIIF_RESPECT_QUIET_TIME | NIIF_NOSOUND`，`szInfo` ≤ 255 / `szInfoTitle` ≤ 63 UTF-16 code units，防代理对截断）；
  - `engine.stop()` 必须在 `self.lease.release()` **之前**主动向该 `hwnd` 投递 `WM_CLOSE`（在窗口所属线程内依次执行 `RemoveClipboardFormatListener`、`Shell_NotifyIconW(NIM_DELETE)`、`DestroyWindow`、`PostQuitMessage(0)`）并 `join()` 确认线程退出，杜绝旧监听残留或托盘残影。

### 2. 多网页席单槽串行 + 锁内序列号校验与条件确认复制（修复冷审 P1-6）
- **严格单槽串行**：按 `rt_task.rowid` 升序选出当前会议首个 `kind='web_relay' AND status='waiting_external'` 作为唯一 `active_task_id`；队首入群或跳过后再自动推进队二并写入其提示词。
- **剪贴板写锁内原子决策（绝不与 SQLite 写锁嵌套）**：
  - `OpenClipboard(hwnd)` 5 次退避重试（30–50ms），`CloseClipboard()` 死守 `finally`；
  - 群主插话刷新时，**必须在成功获取 `OpenClipboard(hwnd)` 独占权之后**，重新核对 `GetClipboardSequenceNumber() == self_written_seq` 与 `GetClipboardOwner() == hwnd`（确认用户未在重试间隙复制新内容），满足才覆写；否则释放剪贴板并弹气泡提醒点状态条「重填剪贴板」；
  - 写入 `CF_UNICODETEXT` 时同步写入 `CanIncludeInClipboardHistory = DWORD(0)` 与 `CanUploadToCloudClipboard = DWORD(0)` 防止提示词进入 `Win+V` 与微软云剪贴板；
  - 所有格式写入成功且仍在关闭前（或紧随归属确认后）记录 `self_written_seq` 与 `self_written_sha256`；
  - **条件确认复制（修复 `stale` 竞态）**：剪贴板写入完成并关闭后，调用新增条件接口 `mark_copied(..., expected_epoch, expected_attempt, expected_rev)`——仅当任务三元组仍一致时才清除 `stale = 0`，若写入间隙群主又发了新插话导致 `prompt_rev` 已递增，则**拒绝清除 `stale`** 并重新触发刷新判断，确保剪贴板重试与 SQLite 写事务永不重叠。

### 3. 防自吞回环、密码管理器保护与入群状态复核
- 收到 `WM_CLIPBOARDUPDATE` 后：① 若无待办或序列号 == `self_written_seq` 跳过；② 先检格式，若含 `ExcludeClipboardContentFromMonitorProcessing`（密码管理器排除标记）或不含 `CF_UNICODETEXT` 直接跳过不读；③ 校验字节数 ≤ 512 KiB；④ 若 SHA-256 == `self_written_sha256` 或含 `<<<RT_PROMPT>>>` 静默跳过；
- 仅当前 200 字符内独立成行出现 `<<<RT_REPLY>>>` 且 `parse_reply` 的 4 段 `TASK` 回执码精确命中当前待办 `web_relay` 任务（且 `stale == 0`）时，调用 `engine.ingest_web_reply(..., require_active=True)`（幂等 `request_id = f"clip-{task_id}-{epoch}-{attempt}-{rev}-{sha256[:12]}"`）自动入群；**SQLite 写事务内强制复核 `m.status == 'active'`**，拦截暂停/收尾瞬间的迟到排队事件；
- 缺回执码或命中旧版回执绝不自动入群，仅在状态条与气泡提醒人工确认；普通未命中剪贴板文本**立即丢弃，严禁写入数据库、任意级别日志（含 DEBUG）或异常堆栈**。
- 页内固定状态条为主状态源（含「重填剪贴板」按钮），托盘气泡仅作轻量叫号。

---

## 四、`round_gate` 轮末统筹提问与完整状态机闭环（Schema v5 → v6）

### 1. 独立圆桌库 Schema v5 → v6 事务外外键受控迁移（修复冷审 P0-4）
仅作用于 `data/roundtable.sqlite3`，严格保持在 `data/roundtable.lock` 锁内、**业务事务之前**：
1. 在锁内先只读 `PRAGMA user_version`（不开启 `BEGIN IMMEDIATE`）；
2. 若需重建表迁移（`version < 6`）：先保留 `v1 → v2 → v3 → v4 → v5` 既有逐级迁移（严禁在新增 v6 列前调用新版 `_save`），再于**事务外**执行 `PRAGMA foreign_keys = OFF` 并查询断言返回 `0`；
3. 开启独立 `BEGIN IMMEDIATE` 迁移事务：按显式列名重建并复制 `rt_meeting`、`rt_task`、`rt_message`，完整保留 `STRICT`、既有 `msg_id`、任务 `rowid` 顺序、全部 `UNIQUE` 约束及 `rt_pending`/`rt_history` 索引，并升级默认值（`web_chatgpt` 默认迁为 `mcp_agent`）；提交前执行 `PRAGMA foreign_key_check` 断言返回空集，随后更新 `PRAGMA user_version = 6` 并 `COMMIT`；
4. 在**事务外**执行 `PRAGMA foreign_keys = ON` 并查询断言返回 `1`，之后才开启本次正常业务 `BEGIN IMMEDIATE` 事务（WAL 阈值 `PASSIVE` 检查点与连接关闭仍在锁内）；同时保留首次写入前的只读向下兼容。

新增/扩展结构：
- **`rt_meeting`**：
  - `pause_reason` 扩展为：`('manual','consensus','max_rounds','ready_to_finalize','need_host','gate_failed','empty_round')`；
  - 新增 `enable_round_gate INTEGER NOT NULL DEFAULT 1 CHECK(enable_round_gate IN (0,1))`；
  - 新增 `gate_questions_json TEXT` 与 `dismissed_questions_json TEXT NOT NULL DEFAULT '[]'`；
  - 同步更新 `_save(db, m)` 与 `_state(m)` 持久化并投影这两个字段。
- **`rt_task`**：`kind` 扩展增加 `'round_gate'`。
- **`rt_message`**：`msg_type` 扩展增加 `'gate_question'`（不计入 `speech` 发言票数）。

### 2. `_advance(db, m)` 推进规则与空轮修复（修复冷审 P0-5）
本轮所有参会任务（`kind IN ('auto_turn','mcp_turn','web_relay')`）均已进入 `('completed','skipped')` 后，按以下固定顺序判定：
1. **空轮短路（按参会任务状态判断，绝不用插话后 `votes[0]`）**：若本轮所有参会任务均为 `skipped`（零个 `completed` 参会任务）→ 不调 `round_gate`，直接 `_pause(m, "empty_round")`；用户后续点 `resume` 或 `add_rounds` 时，若 `pause_reason == 'empty_round'` 且 `current_round < max_rounds`，原子推进 `current_round += 1` 恢复讨论；
2. **全员一致**：`current_round >= 2 and votes[0] >= 2 and votes[0] == votes[1]`（`votes` 仍仅统计最后一次群主插话后的 `msg_type='speech'`）→ `_pause(m, "consensus")`；
3. **达轮次上限**：`current_round >= max_rounds` → `_pause(m, "max_rounds")`；
4. **轮末统筹检查**：若 `enable_round_gate == 1` 且本轮尚无 `kind='round_gate'` 任务 → 创建 `rt_task(seat_id='antigravity', kind='round_gate', status='pending', generation_epoch=m['generation_epoch'])` 并暂停推进；若已有已完成的 `NO` gate 或已跳过的 gate，则直接推进 `current_round += 1` 并递归建下一轮槽位；
5. **未启用统筹**：`enable_round_gate == 0` → 直接 `current_round += 1` 并递归建下一轮槽位。

### 3. `round_gate` 专用执行闭环（修复冷审 P0-6）
- **入队与领取**：`_initial_status` 对 `kind == 'round_gate'` 固定返回 `'pending'`；`_PENDING` SQL 纳入 `(t.kind='round_gate' AND m.status='active')`；`claim_next_pending_auto_task` 对 `round_gate` 直接从 `rt_seat WHERE seat_id='antigravity'` 读取适配器配置（不依赖 `participants_snapshot_json`，即使本场未邀 Antigravity 也能正常运行）。
- **提示词、调用与解析**：`engine._run` 对 `round_gate` 固定使用 `effort="fast"`（`gemini-4-neon-low`）、**严禁传入 `workspace_path`**，走专用 `build_gate_prompt`（仅含议题、本轮摘要与分歧、最近群主插话、`dismissed_questions_json`）与 `parse_gate_reply`（极简协议 `<<<RT_GATE>>>` + `NEED_HOST: YES/NO` + 最多 3 条 `Q:` 问题，容忍代码围栏）。
- **专用落库与重试**：
  - `NEED_HOST: YES`（且会议仍 `active` 且 `epoch`/`attempt` 匹配）：写入 1 条 `msg_type='gate_question'` 聚合提问消息、更新 `gate_questions_json`、置 `_pause(m, 'need_host')`；
  - `NEED_HOST: NO`：任务标 `completed`，若会议仍 `active` 则调用 `_advance` 直接进下一轮；**若回调期间会议已被手动暂停（`pause_reason == 'manual'`），只落库 `completed` 绝不自动解除手动暂停**（待用户点 `resume` 时再由 `_advance` 推进下一轮）；
  - 执行失败或引擎重启中断（`failed`/`interrupted`）：任务标相应状态且会议置 `_pause(m, 'gate_failed')`；对 `round_gate` 调用 `retry_task` 时，先执行 `_check_review(db, m)`，原子重置任务为 `pending`、递增 `attempt_no`、同步 `generation_epoch` 并恢复 `status='active', pause_reason=None`。

### 4. 全量状态转移矩阵与 Claude 冷审对称互斥（修复冷审 P0-7 / P1-3）

| 场景 / 触发动作 | 必须保证的原子状态结果 |
|---|---|
| `need_host` 下点击 `cancel` | 无在途运行任务可取消；**保持 `need_host` 与待答问题完好**（不覆盖为 `manual`，确保仍可 `answer_gate` / `skip_gate`） |
| `round_gate` 在途（`pending`/`running`）时点击 `cancel` 或进程崩溃 `interrupted` | `generation_epoch += 1`，任务标 `cancelled`/`interrupted`，会议进入 **`paused(pause_reason='gate_failed')`**，提供显式「重试统筹」「跳过进下一轮」出口 |
| `round_gate` 在途时群主主动插话 (`append_host_interject`) | 仅在 `m.status == 'active'` 时：递增 `generation_epoch`、作废在途 `round_gate` 并取消子进程，若 `current_round < max_rounds` 则直接带着群主新插话推进下一轮；若此时会议为 `manual` 暂停态，则仅记备注与作废旧 gate，**不自动解除手动暂停** |
| `need_host` 下发送普通 `host_interject` | 仅记录群主备注，**绝不自动解除 `need_host` 或开下一轮**（防分段打字误触发） |
| `need_host` 下提交 `answer_gate`（需 `request_id`、`expected_state_version`、`text`） | 先 `_check_review(db, m)`；单事务写回答消息（更新 `last_interject_msg_id`）、清 `gate_questions_json`、核验 `current_round < max_rounds` 后原子置 `active` + `current_round += 1` + `_advance` |
| `need_host` / `gate_failed` / 在途 `round_gate` 下执行 `skip_gate`（需 `request_id`、`expected_state_version`） | 先 `_check_review(db, m)`；将待答 `gate_questions_json` 去重追加进 `dismissed_questions_json`（最多保留 20 条）并清空 `gate_questions_json`、作废未完成 gate、核验 `current_round < max_rounds` 后原子置 `active` + `current_round += 1` + `_advance` |
| 通用 `skip_task` 作用于 `kind='round_gate'` | **硬拒绝**（`INVALID_STATE`，强制走 `skip_gate` 保证问题记录与状态一致） |
| `ready_finalize` 或 `archive` | 作废在途 `round_gate`、清空 `gate_questions_json`，迟到回调因 `generation_epoch` 校验被丢弃 |
| `claude_review` 申请或重试 vs `round_gate` | **双向对称互斥**：存在在途 `round_gate`（`pending`/`running`）时，拒绝 `request_claude_review` 与 `retry_task(claude_review)`；存在未终结 `claude_review` 时，拒绝 `answer_gate`、`skip_gate` 与 `retry_task(round_gate)`；冷审完成/跳过永不自动解开 `need_host` 或推进轮次 |

同时在 `store._tasks` 中同步过滤掉已跨轮（`round_no < current_round`）的 `cancelled` `round_gate` 任务，避免历史残留待办卡片。

---

## 五、前端轮询与受控修改面（修复冷审 P1-1 / P1-2）

### 1. 前端增量轮询与动作重放契约（`memhub/web_assets/roundtable.js`）
- `poll()` 每次收到响应后，**先独立刷新 `mcp_health`（Work 超时降级提示）与 `clipboard_relay`（剪贴板固定状态条）**，再执行 `if (!changed && !data.messages.length && !connectionChanged) return;` 早退判断，确保动态状态实时更新；
- 将 `fallback_web`、`answer_gate`、`skip_gate` 加入 `versionedActions`（强制带 `expected_state_version`）；
- `answer_gate` 的 `pendingWrites` 重放身份同时绑定 `(current_round, gate_questions_json, text)`，输入框文本变动即失效旧 `request_id`；
- 处于 `need_host` 时，底部输入框主按钮切为 **「提交拍板并进下一轮」**（`answer_gate`），旁置 **「跳过提问，直接下一轮」**（`skip_gate`）。

### 2. 受控修改面
- **新增独立模块**：`memhub/roundtable/clipboard_relay.py`（Win32 事件监听 + 托盘气泡，附可注入后端接口供测试完全隔离）。
- **圆桌核心**：`memhub/roundtable/store.py`、`protocol.py`、`adapters.py`、`engine.py`、`web_api.py`。
- **公共最薄挂点**：`memhub/cli.py`（`mcp --readonly`）、`memhub/mcp_server.py`（只读零写入模式、收尾筛查描述、`for_seat_id` 参数）、`memhub/web.py`（注册 `rt_seat_mode`、`rt_clipboard` 白名单路由）、`memhub/web_assets/roundtable.js` & `roundtable.css`。

### 3. 15 项自动化验收门禁与既有测试基线对齐
所有测试均在隔离临时根运行，子进程及 `hub.py --root <隔离根> verify` 严格绑定隔离环境；对因新契约变化的既有测试（schema 版本号、去掉两 ignore 参数、阶段屏障、`web_chatgpt` 默认通道、未注入假适配器时的 gate 开关）同步明确更新断言或显式指定模式，避免误派真实 `agy`：

1. **T1（Schema v1–v5→v6 迁移与外键完整性）**：覆盖真实 v5 库（含循环外键数据）及旧版逐级迁移至 v6，事务外切换外键、`PRAGMA foreign_key_check` 为空、保留 `STRICT`/`msg_id`/索引、`hub.sqlite3` 零触碰。
2. **T2（阶段 1 并行与完整隔离可见性）**：第 2 轮 `auto_turn` 与 `mcp_turn` 同时建槽；`auto_turn` 先落库后，`read_detail(for_task_id=...)` 与 `read_detail(for_seat_id=...)` 的整个返回对象（`messages` 与 `turn_prompt`）均不含同轮观点；阶段 1 全出清后阶段 2 `web_relay` 才含全量本轮发言。
3. **T3（跨进程心跳与多 MCP 降级 `fallback_web`）**：`wait_s` 轮询持续续写 `last_seen_at` 不触发误报、不覆盖 `claimed_at`、不碰 SQLite 写锁；超时展示降级选项；多 MCP 场景下 `fallback_web` 原地切 `kind='web_relay'` 递增 `attempt_no`，且延迟到全部阶段 1 任务出清后再开放最终网页提示词。
4. **T4（Work 迟到回包拒收）**：`fallback_web` 后原 Work 延迟提交 `roundtable_act(post)` 被 `INVALID_STATE` 硬拒收。
5. **T5（Codex 全层配置扫描与未绑项目全禁 MCP）**：mock `$CODEX_HOME/config.toml` 与工作区层 `.codex/config.toml`，验证去掉两 ignore 参数、保留 `--sandbox read-only`、未绑项目禁用全部发现的 MCP；解析失败时保守拒绝放开。
6. **T6（Codex 绑项目只读白名单与 `hub.py mcp --readonly` 零写入）**：绑项目仅放行白名单只读 MCP；真实子进程运行 `hub.py --root <隔离根> mcp --readonly` 验证不创建/不写入 `hub.sqlite3` 与 `views/`、不写漂移回执、不暴露且拒调任何写类工具。
7. **T7（剪贴板自吞回环拦截）**：写入含 `<<<RT_PROMPT>>>` 与模板 `<<<RT_REPLY>>>` 的提示词后，同序列号/同哈希/含哨兵事件 100% 静默跳过。
8. **T8（多网页席单槽串行 + 精准幂等入群）**：同轮 2 个 `web_relay` 仅写入队首；精确 4 段回执自动幂等入群后自动推进队二；暂停态下迟到剪贴板事件在 SQLite 事务内被拒绝入群。
9. **T9（锁内序列号刷新、条件 `mark_copied` 与旧回执拦截）**：获取 `OpenClipboard` 后核验序列号与所有者，用户未动才静默覆写、动过只提示重填；`mark_copied` 校验 `(epoch, attempt, rev)` 防清除新版 `stale`；旧版回执绝不自动入群。
10. **T10（密码管理器保护与防 `Win+V` 留痕）**：含 `ExcludeClipboardContentFromMonitorProcessing` 或超 512 KiB 直接跳过不读；普通文本零落盘零日志；写入同步附 `CanIncludeInClipboardHistory=0` 与 `CanUploadToCloudClipboard=0`。
11. **T11（Leader 确定性停机与 Follower 拒绝）**：`engine.stop()` 在 `lease.release()` 前投递关闭消息并确认剪贴板线程退出与 `NIM_DELETE` 完成；Follower 拒绝启用剪贴板接力。
12. **T12（`round_gate` 全分支、空轮恢复与上限短路）**：`NO` 静默开下一轮、`YES` 冒泡 `gate_question` 并置 `need_host`（未邀 Antigravity 也能拉起）；全跳过空轮置 `empty_round` 且 `resume`/`add_rounds` 正常进下一轮；带发言后插话不误判空轮；一致与 `max_rounds` 均短路不触发 gate。
13. **T13（`round_gate` 在途插话/取消/手动暂停/中断全转移）**：在途插话作废旧 gate 并推进（`manual` 暂停时不解除暂停）；在途取消/中断进入 `gate_failed` 可重试或 `skip_gate`；`need_host` 下 `cancel` 不破坏待答状态；`ready_finalize`/`archive` 清空待答并拒收迟到结果。
14. **T14（`answer_gate` / `skip_gate` 幂等、防复读与禁止 `skip_task`）**：`need_host` 下普通 `host_interject` 不自动开轮；`answer_gate` 重复提交只开一轮；`skip_gate` 记入 `dismissed_questions_json` 并传入下轮 gate；通用 `skip_task` 拒绝作用于 `round_gate`。
15. **T15（Claude 冷审双向互斥、前端 poll 刷新与全量回归）**：`round_gate` 与 `claude_review`（含重试）双向互斥，冷审不解开 `need_host`；前端 `poll` 在会议版本未变时仍刷新 `mcp_health` 与 `clipboard_relay`；既有 Wave 1–7 全量测试与隔离 `hub.py verify` 全部通过。
