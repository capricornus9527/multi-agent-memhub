# MemHub Wave 5 阶段 1 实施计划：多宿主提示词与 Skill 只读治理（CLI 先行）

> **For agentic workers:** 按批次串行委派本机 Codex（当前 `pro` 套餐使用 `gpt-6.3-astra` + `xhigh` 编码实现、`max` 新线程只读双轴二审，`priority` 加速，统一使用 `codex_start_task` + `codex_task_status` 异步轮询）执行实现与补测，主智能体逐批验收并核实二审线索后完成全量单测回归。

**Goal:** 完成 MemHub Wave 5 阶段 1（CLI 先行 + 核心只读治理引擎 + `memory_meta` 防刷屏轻提醒 + 独立 `portable/` 冷备与新机装配工单），永久零写入宿主全局目录，不改 `hub.sqlite3` Schema、不增第 8 个 MCP 工具、不改 Web 界面导航。

**Architecture:**
- **本机配置与校验层（`memhub/local_state.py`）**：新增纯本机字段 `host_roots: dict[str, str]`（默认 `{}` 即完全关闭）与 `host_only_overrides: list[str]`（默认 `[]`），`_load()` 仅做结构与注册键名校验不访问宿主文件系统，增删走锁内原子替换。
- **核心只读治理引擎（`memhub/prompts.py`）**：内置可扩展 `HostLayout` 注册表（首版 `antigravity`、`codex`），实现单趟围栏感知 `## 宿主专属` 切分器、归一化与 Skill 目录指纹、纯本机原子基线 `data/governance/baseline.json` + `ancestors/`、严格 4 态（含新宿主接入反向保护与单边删除中立询问）3-way 判定与对齐工单生成。
- **MCP 轻提醒适配层（`memhub/prompt_drift.py` + `memhub/mcp_server.py`）**：保持 `Service.meta()` 无条件严格零写；仅在 MCP 适配层 `memory_meta` 成功返回后、且 `host_roots` 已配置（≥2 宿主）且规范化 `--agent` 属于已配置宿主时，按进程内存缓存快检漂移并以 `os.open(..., O_CREAT | O_EXCL | O_WRONLY)` 每宿主各提醒一次，任何异常静默降级。
- **独立冷备与新机工单（`memhub/portable.py` + `memhub/cloud.py`）**：收窄 `cloud.py:_catalog()` 冲突副本检查不进入 `portable/`；复跑 `context_pack.redact_outbound_text()` 仅按 `密钥`/`私钥` 跳过单个敏感文件（不误杀含本机路径的正常规则），本地临时区打包后 `xb` 独占发布至 `<cloud_dir>/portable/<device_id>_<ts>.zip` + `.manifest.json`；新机解包至 `data/staging/restore_<bundle_id>/`，嗅探 Windows 绝对路径并输出含四条死护栏的装配工单。
- **独立 CLI 入口（`memhub/cli.py`）**：新增 `hub.py [--root ROOT] prompts ...` 子命令组并在 `dispatch()` 早返回分派，全程不打开 `hub.sqlite3`。

**Tech Stack:** Python 3.12 标准库（`pathlib`, `os`, `stat`, `re`, `json`, `hashlib`, `difflib`, `zipfile`, `tempfile`, `dataclasses`, `types`, `datetime`, `uuid`），既有 `mcp==2.3.0` 仅用于既有 `mcp_server.py` 适配与测试。

**Spec:** `docs/superpowers/specs/2026-12-13-wave5-prompt-governance-design.md`

## Global Constraints

- 仅使用 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8` 与 Python 3.12 标准库；禁止安装或升级依赖。
- 永久零写入任何宿主全局目录；所有测试与子进程必须在项目内 `.test-*` 隔离根内通过 `host_roots` 注入模拟宿主目录，严禁触碰真实 `~/.gemini`、`~/.codex`、日常 `data/`、`views/` 或 `integrations/`。
- 严禁修改 `memhub/schema.sql`（保持 `SCHEMA_VERSION = 4`）、严禁新增第 8 个 MCP 工具、严禁修改 `memhub/web.py` 与 `memhub/web_assets/*`（阶段 2 再挂 UI）。
- `Service.meta()`（CLI `meta`、Web GET、直接调用）保持无条件严格零写；`host_roots` 为空时，CLI `prompts` 只读命令与 MCP `memory_meta` 均保持 100% 零新增宿主扫描、零 `drift_seen/` 创建。
- 兼容 `9aef923` 全部 317 项既有单测（同步更新 `tests/test_v4_migration.py:285-287` 的精确字段集合断言为 13 项）。

---

## File Structure

- **Modify** `memhub/local_state.py`: `_defaults()` 新增 `host_roots={}`、`host_only_overrides=[]`；`_load()` 与 `_update()` 校验格式；新增锁内原子编辑方法 `edit_host_roots(edit)`、`edit_host_only_overrides(edit)`。
- **Create** `memhub/prompts.py`: `HostLayout` 注册表、规范资产 ID 校验、单趟围栏感知切分器、归一化与目录指纹、白名单扫描（含硬排除与 Skill 级 `linked` 识别）、原子本机基线 `GovernanceBaseline`、4 态 3-way 判定与推进、对齐工单生成及配置管理 API。
- **Create** `memhub/prompt_drift.py`: `PromptDriftWatcher`（MCP 进程内存只读缓存、`O_CREAT | O_EXCL` 原子回执锁、静默降级）与 `cleanup_stale_seen()`。
- **Modify** `memhub/mcp_server.py`: 内部传递 `--agent` 至 `_serve()` / `_invoke()`，在 `memory_meta` 成功返回后按需附带可选字段 `prompt_drift`；保持 7 工具不变。
- **Modify** `memhub/cloud.py`: 收窄 `_catalog()` 的 `* (1).*` 冲突副本检查仅覆盖根目录直接子项、`snapshots/` 与 `heads/`，禁止递归进入 `portable/`。
- **Create** `memhub/portable.py`: 选择性敏感扫描（复用 `context_pack.redact_outbound_text()` 仅拦截 `密钥`/`私钥`）、单次读取防 TOCTOU、本地临时打包与云盘独占发布（无 `.tmp`、按 `content_sha256` 去重）、新机清单列举、安全隔离解包至 `data/staging/restore_<bundle_id>/`、Windows 绝对路径嗅探、目标冲突预检与四条死护栏装配工单。
- **Modify** `memhub/cli.py`: 注册 `prompts` 子命令组（`roots` / `set-root` / `remove-root` / `override` / `unshare` / `check` / `brief` / `export` / `restore-brief`），在 `dispatch()` 早返回分派不打开 `hub.sqlite3`。
- **Modify** `tests/test_v4_migration.py`: 更新 `test_device_state_atomic_and_parallel` 精确字段集合断言（11 → 13 项）。
- **Create** `tests/test_wave5_prompts.py`: 覆盖规格第七节全部必测场景与 `cloud.py`/MCP/CLI 隔离回归测试。
- **Modify** `docs/USAGE.md`: 补充 Wave 5 阶段 1 `hub.py prompts ...` CLI 使用说明。

---

### Task 1 (Batch 1): 本机状态扩展、核心只读治理引擎与 `memory_meta` 轻提醒

**Files:**
- Modify: `memhub/local_state.py:47-163`
- Create: `memhub/prompts.py`
- Create: `memhub/prompt_drift.py`
- Modify: `memhub/mcp_server.py:113-163`
- Modify: `tests/test_v4_migration.py:285-287`
- Test: `tests/test_wave5_prompts.py` (Part 1)

**Codex Delegation:**
- Tool: `codex_start_task`（`sandbox="workspace-write"`，异步轮询 `codex_task_status`）
- Model / Effort: `gpt-6.3-astra` / `xhigh`（Pro 套餐，`priority` 加速）
- Allowed Scope: `memhub/local_state.py`, `memhub/prompts.py`, `memhub/prompt_drift.py`, `memhub/mcp_server.py`, `tests/test_v4_migration.py`, `tests/test_wave5_prompts.py`
- Forbidden: 严禁修改 `memhub/schema.sql`、`memhub/db.py`、`memhub/service.py`、`memhub/search.py`、`memhub/web.py`、`memhub/web_assets/*`、`memhub/cloud.py`、`memhub/cli.py`；严禁读写真实 `~/.gemini`、`~/.codex` 或日常 `data/`。

**Interfaces:**
- Consumes:
  - `memhub.db.file_lock(path)`
  - `memhub.config.project_path(path)`
  - `memhub.catalog.plain_directory(raw)`, `plain_file(path)`, `open_file(path, *, delete=False, create=False)`, `verified_info(stream, expected)`（直接复用 Windows 安全路径与重解析点检测，避免重复造轮子）
  - `memhub.models.HubError`, `invalid`, `line`, `compact`, `now`
- Produces:
  - `memhub.prompts`:
    - `HostLayout(host_id, rules_file, extra_host_rules_glob, skills_dir)`
    - `HOST_LAYOUTS: MappingProxyType[str, HostLayout]`（首版 `antigravity`, `codex`）
    - `NORMALIZATION_VERSION = 1`, `BASELINE_SCHEMA_VERSION = 1`, `MAX_FILE_BYTES = 1_048_576`, `GLOBAL_RULES_CHAR_WARN_THRESHOLD = 12_000`
    - `SHARED_RULE_PLACEMENT_NOTE = "新增共享规则须插在 `## 宿主专属` 之上"`
    - `validate_host_id(host_id, *, layouts=HOST_LAYOUTS) -> str`
    - `normalize_override_asset_id(asset_id) -> str`
    - `validate_host_roots_shape(value, *, layouts=HOST_LAYOUTS) -> dict[str, str]`
    - `validate_overrides_shape(value) -> list[str]`
    - `resolve_host_root_dir(raw_path, *, hub_root) -> Path`
    - `is_reparse_or_link(path: Path) -> bool`
    - `split_markdown_sections(text: str) -> dict`
    - `normalize_shared_text(text: str) -> str`
    - `GovernanceBaseline(root)`：`read_readonly()`, `read_ancestor(asset_id)`, `advance(updates)`, `remove_asset(asset_id)`
    - `evaluate_prompts(root, *, layouts=HOST_LAYOUTS, cache=None, char_warn_threshold=GLOBAL_RULES_CHAR_WARN_THRESHOLD) -> dict`
    - `check_prompts(root, *, readonly=False, export=True, layouts=HOST_LAYOUTS, char_warn_threshold=GLOBAL_RULES_CHAR_WARN_THRESHOLD) -> dict`（若 `memhub/portable.py` 尚未在 Batch 1 创建，延迟导入仅在 `export=True` 且 `cloud_dir` 配置时触发，Batch 2 完整接入并验证）
    - `build_alignment_brief(root, *, asset_id=None, layouts=HOST_LAYOUTS) -> dict`
    - `get_prompt_roots(root, *, layouts=HOST_LAYOUTS) -> dict`
    - `set_host_root(root, host_id, path, *, layouts=HOST_LAYOUTS) -> dict`
    - `remove_host_root(root, host_id, *, layouts=HOST_LAYOUTS) -> dict`
    - `update_host_only_override(root, asset_id, *, action) -> dict`
    - `unshare_asset(root, asset_id, *, add_override=False) -> dict`
  - `memhub.prompt_drift`:
    - `PromptDriftWatcher()`：`check_for_meta(root, *, agent, layouts=HOST_LAYOUTS) -> dict | None`
    - `cleanup_stale_seen(root, *, active_fp) -> int`
  - `memhub.local_state.LocalState`:
    - 新增 `edit_host_roots(self, edit) -> dict[str, str]`、`edit_host_only_overrides(self, edit) -> list[str]`

- [ ] **Step 1: 扩展 `memhub/local_state.py` 并更新 `tests/test_v4_migration.py`**
  - 在 `_defaults()` 加入 `host_roots={}` 与 `host_only_overrides=[]`。
  - `_load()` 与 `_update()` 使用延迟导入或轻量校验函数验证 `host_roots`（`dict[str, str]`、键在已注册 `HOST_LAYOUTS` 中、值为非空单行字符串，**不访问文件系统**）与 `host_only_overrides`（`list[str]`、元素合法且按 `casefold()` 去重）。非法数据在 `_load()` 抛 `INVALID_STATE` 且保留原文件，在 `_update()` 抛 `INVALID_ARGUMENT`。
  - 新增 `edit_host_roots(edit)` 和 `edit_host_only_overrides(edit)` 在 `file_lock(self.lock)` 内完成读写与原子 `os.replace`。
  - 同步更新 `tests/test_v4_migration.py:285-287` 精确集合断言为 13 个键。

- [ ] **Step 2: 实现 `memhub/prompts.py` 核心引擎**
  - **围栏感知切分器 `split_markdown_sections(text)`**：
    - 跟踪行首 0~3 空格 + ≥3 个 `` ` `` 或 `~` 开启围栏，同字符且长度 ≥ 开启长度且尾部仅空白才闭合；文件结束未闭合返回 `status="unclassified"`, `warnings=["unclosed_code_fence"]`。
    - 围栏外严格匹配 `^##[ \t]+宿主专属[ \t]*$`：0 次 → 全文 `shared` + `warnings=["missing_host_section"]`；1 次 → 进入 `host_only`，遇到围栏外下一个 `#`/`##` 标题（`^#{1,2}(?:[ \t]+.*|[ \t]*)$` 且非 `###`）时切回 `shared` 并追加 `content_after_host_section`；≥2 次 → `status="unclassified"`, `warnings=["duplicate_host_section"]`。
    - `SKILL.md` 顶部 YAML Frontmatter 位于 `## 宿主专属` 之前，自然归属 `shared`。
  - **白名单扫描与硬排除**：
    - 严格按 `layouts` 字典遍历已配置宿主，绝不硬编码二元分支，支持测试注入第 3 个宿主（如 `workbuddy`）。
    - 排除一切 `.` 开头文件/目录（`.system`、`.git`、`.env` 等）、`__pycache__`、`*.key`、`*.pyc`、`> 1_048_576` 字节；Skill 一级子目录若为符号链接 / NTFS Junction / 重解析点，标 `linked` 不静默跳过；目录内部任何嵌套链接/重解析点一律拒绝读取并记录于 `excluded`。
    - `SKILL.md` 取 `shared` 切片哈希，其余严格 UTF-8 文本做换行/行尾空白归一化哈希，二进制按原字节哈希，按 `rel_posix.casefold()` 排序计算目录整体 `sha256`。
    - `global_rules` 共享区超 `char_warn_threshold`（默认 `12000`）附告警 `global_rules_char_limit_exceeded`。
  - **纯本机基线与 4 态判定**：
    - `GovernanceBaseline(root)` 落盘于 `data/governance/baseline.json`（锁 `baseline.lock`，原子替换）与 `data/governance/ancestors/<safe_asset_key>.txt`；`read_readonly()` 缺失时不创建任何目录或文件。
    - 归类：在基线中且不在 `host_only_overrides` 恒为 `shared`；否则 ≥2 宿主出现且不在例外为 `shared`，单宿主为 `host_only`。
    - 判定优先级：`linked` → `host_unavailable` → `unclassified` → `aligned` → `unilateral`（严格区分 `new_host_onboarding`：老 `aligned_hosts` 全等于 `B` 且仅新加入宿主偏离/缺失，推荐老基线同步给新宿主；`single_host_edit`：单宿主非空修改其余等于 `B`，推荐变动端为源；`single_host_delete`：单宿主缺失其余等于 `B`，中立询问不默认推删）→ `conflict`（`B` 为空标 `uninitialized_conflict`，`B` 非空标 `multi_host_conflict`，严禁猜方向、绝不用 `mtime`）。
    - 基线推进铁律：仅当 `len(S) >= 2` 且 `S` 全员存在、非 `linked`、非 `unclassified` 且哈希全等时，更新 `B`、`aligned_hosts = sorted(S)`、`aligned_at` 与 `ancestors/`；其他任何状态绝不推进。
    - 漂移指纹 `drift_fp`：仅对非 `aligned`/`linked` 或含结构告警（`unclassified` / `missing_host_section` / `content_after_host_section` / `global_rules_char_limit_exceeded`）的共享资产按 `asset_id` 排序拼接 `(asset_id, status, tuple(sorted(warnings)))` 求 `sha256()[:16]`（不含任何内容哈希）。
  - **对齐工单 `build_alignment_brief()`**：
    - 纯只读，包含固定提示 `SHARED_RULE_PLACEMENT_NOTE`、每个非对齐资产的状态、方向建议/中立询问说明、共同祖先文本（如有）、各端 `difflib.unified_diff` 与结构告警。

- [ ] **Step 3: 实现 `memhub/prompt_drift.py` 并接入 `memhub/mcp_server.py`**
  - `PromptDriftWatcher.check_for_meta(root, *, agent, layouts=HOST_LAYOUTS)`：
    - `host_roots` 为空 / 宿主数 `< 2` / `agent.strip().lower()` 不在已配置 `host_roots` 内 → 直接返回 `None` 零写零扫。
    - 用进程内存读缓存调用 `evaluate_prompts`；无 `drift_fp` 返回 `None`。
    - 校验 `hub.root / "data"` 与 `drift_seen` 非重解析点且不与任何 `host_root` 重叠，独占执行 `os.open(f"{drift_fp}.{host}.seen", O_CREAT | O_EXCL | O_WRONLY)` 并关闭句柄；仅首次创建成功返回 `prompt_drift` 摘要，`FileExistsError` 及一切异常静默返回 `None`。
  - `cleanup_stale_seen(root, *, active_fp)`：仅在 `drift_seen/` 已存在且非重解析点时清理过期 `.seen` 文件。
  - 修改 `memhub/mcp_server.py`：`run(hub, agent="user")` 将规范化 `agent` 与进程级 `PromptDriftWatcher()` 传给 `_serve()` 和 `_invoke()`；仅在 `op == "meta"` 且 `Service.meta()` 成功返回后追加可选 `prompt_drift`（为 `None` 时不添加该键）；工具列表严格保持 7 个不变。

- [ ] **Step 4: 编写并运行 Batch 1 垂直切片单测（`tests/test_wave5_prompts.py` Part 1）**
  - 全部测试通过 `.test-*` 隔离根构造模拟宿主目录，覆盖：
    1. 空配置（无状态/旧状态/`{}`）下 `evaluate_prompts`、`check_prompts`、`Service.meta()`、MCP `memory_meta` 零宿主访问与文件快照零变化；
    2. 围栏未闭合 / 重复 `## 宿主专属` → `unclassified`；`## 宿主专属` 后接 `#`/`##` 标题 → 回归 `shared` + `content_after_host_section`；`###` 子标题留在 `host_only`；无分区标题 → `missing_host_section`；超字符阈值预警；
    3. 硬排除（`.system`、`.env`、`*.key`、`__pycache__`、`*.pyc`、`>1MB`、内部嵌套链接）；Skill 级真实 NTFS Junction（`mklink /J`）标 `linked`；
    4. 基线推进不变量（仅全员合法相等时推进 + 写 `ancestors/`）、无基线分歧显示「未初始化分歧」、单边编辑、单边删除（中立询问且已入基线 Skill 不静默降级）、`host_only_overrides` 与 `unshare_asset`、扩展第 3 宿主 `workbuddy` 接入反向保护；
    5. MCP 真实多进程 `PipePeer` 并发 `memory_meta` 测试：`antigravity` 与 `codex` 各触发 1 次、`drift_fp` 编辑正文不刷屏、未知/`user` agent 跳过、只读目录异常静默降级、直接 `Service.meta()` 在配置宿主且存在漂移时依然 100% 零写、`check_prompts` 清理过期 `.seen`。
  - Run:
    `& 'e:\codex\多智能体记忆协同\.venv\Scripts\python.exe' -B -u -X utf8 -m unittest tests.test_wave5_prompts tests.test_v4_migration tests.test_mcp tests.test_wave2_core -v`
  - Expected: 全部 PASS。

---

### Task 2 (Batch 2): 云盘隔离补丁、独立 `portable/` 冷备、新机装配工单、CLI 子命令与文档

**Files:**
- Modify: `memhub/cloud.py:196-215`
- Create: `memhub/portable.py`
- Modify: `memhub/prompts.py` (接入 `check_prompts` 按需导出调用)
- Modify: `memhub/cli.py:141-285`
- Modify: `tests/test_wave5_prompts.py` (Part 2)
- Modify: `docs/USAGE.md`

**Codex Delegation:**
- Tool: `codex_start_task`（`sandbox="workspace-write"`，异步轮询 `codex_task_status`）
- Model / Effort: `gpt-6.3-astra` / `xhigh`（Pro 套餐，`priority` 加速）
- Allowed Scope: `memhub/cloud.py`, `memhub/portable.py`, `memhub/prompts.py`, `memhub/cli.py`, `tests/test_wave5_prompts.py`, `docs/USAGE.md`
- Forbidden: 严禁修改 `memhub/schema.sql`、`memhub/db.py`、`memhub/service.py`、`memhub/search.py`、`memhub/web.py`、`memhub/web_assets/*`、`memhub/context_pack.py`（只复用不改原有行为）；严禁读写真实宿主目录或日常目录。

**Interfaces:**
- Consumes:
  - `memhub.context_pack.redact_outbound_text(text, *, slot=False) -> tuple[str, dict[str, int]]`
  - `memhub.local_state.LocalState`
  - `memhub.prompts.HOST_LAYOUTS`, `resolve_host_root_dir`, `is_reparse_or_link`, `MAX_FILE_BYTES`, `check_prompts`, `build_alignment_brief`, `get_prompt_roots`, `set_host_root`, `remove_host_root`, `update_host_only_override`, `unshare_asset`
  - `memhub.cloud._hash_file`, `_copy_new`, `_publish_json`, `_temp`（或遵循同样无 `.tmp` 规则的独立工具）
- Produces:
  - `memhub.portable`:
    - `PORTABLE_SCHEMA_VERSION = 1`
    - `RESTORE_GUARDRAILS: tuple[dict[str, str], ...]`（4 条强制护栏）
    - `scan_secret_hits(raw_bytes: bytes) -> tuple[bool, dict[str, int], str]`
    - `collect_portable_plan(root, *, layouts=HOST_LAYOUTS) -> dict`
    - `export_portable(root, *, force=False, dry_run=False, layouts=HOST_LAYOUTS) -> dict`
    - `list_portable_bundles(root, *, layouts=HOST_LAYOUTS) -> dict`
    - `build_restore_brief(root, *, bundle_id=None, layouts=HOST_LAYOUTS) -> dict`
  - CLI (`hub.py [--root ROOT] prompts <op> [--json]`):
    - `roots`
    - `set-root --host <id> --path <dir>`
    - `remove-root --host <id>`
    - `override (--add <asset_id> | --remove <asset_id>)`
    - `unshare --asset <asset_id> [--add-override]`
    - `check [--readonly] [--no-export]`
    - `brief [--asset <asset_id>] [--format json|markdown]`
    - `export [--force] [--dry-run]`
    - `restore-brief [--list] [--bundle <bundle_id>] [--format json|markdown]`

- [ ] **Step 1: 收窄 `memhub/cloud.py:_catalog()` 冲突副本扫描范围**
  - 将 `memhub/cloud.py:199` 的全根 `directory.rglob("* (1).*")` 改为仅扫描 `directory.glob("* (1).*")`、`(directory / "snapshots").rglob("* (1).*")`（若存在）与 `(directory / "heads").rglob("* (1).*")`（若存在），排序去重。
  - 确保 `<cloud_dir>/portable/` 下即使出现 `* (1).*` 云盘冲突副本，也绝不进入 `warnings` 或阻断 `cloud.pull()` / `status()` / `auto_push()`；同时 `snapshots/`、`heads/` 与根目录冲突副本仍按原规则阻断。

- [ ] **Step 2: 实现 `memhub/portable.py` 独立冷备与新机装配工单**
  - **选择性敏感扫描**：单次打开验证后的普通文件读取字节；UTF-8 文本调用 `redact_outbound_text(text, slot=False)`，**仅当 `hits.get("密钥") or hits.get("私钥")` 为真时跳过该单文件**（保留含本机路径/邮箱/手机号的正常规则）；非 UTF-8 二进制检查不含 `b"PRIVATE KEY-----"`。未命中文件写入**同一次读取的原始字节**。
  - **独立冷备发布 `export_portable()`**：
    - 只读 `LocalState(root).read_readonly()` 获取 `host_roots`、`cloud_dir`、`device_id`（校验有效 UUID4，绝不初始化 `Service`）。
    - 仅打包白名单内的主规则、专属规则子目录与 `skills/`（归档路径 `<host_id>/<rel_posix>`，绝不含 `baseline/` 与 `local_state.json`，Skill 级 junction 记为 `linked_skill_dir` 跳过）。
    - 先计算 `content_sha256` 并对比本设备最新有效 `portable` 清单，内容未变且非 `force` 时跳过写出返回 `exported=False, reason="unchanged"`。
    - 正式打包先在本地临时区（`.test-*` 隔离根下用隔离临时目录，正常环境用 `tempfile.gettempdir()`，拒绝临时区位于云盘内）写 ZIP 并计算 `zip_sha256`/`zip_size`，再以 `xb` 独占流式拷贝 + `fsync` 发布 `<cloud_dir>/portable/<device_id>_<utc_ts_us>.zip`，最后 `xb` 独占发布同名 `.manifest.json`；严禁在云盘建 `.tmp`；严禁改动 `heads/`、同步水位或 `auto_push`。
  - **新机解包与装配工单 `list_portable_bundles()` / `build_restore_brief()`**：
    - 强制校验 `host_roots` 非空与 `cloud_dir` 已配置。
    - 列出或选定带有效清单的冷备包（忽略无清单孤包），复核 `zip_sha256` 与 `zip_size`，拒绝绝对路径、`..`、符号链接条目、`baseline/`、`local_state.json` 及超体积膨胀后，解包至隔离目录 `hub.root / "data" / "staging" / f"restore_{bundle_id}"`。
    - 仅在此环节对解包出的 UTF-8 文本嗅探 Windows 绝对路径（`[A-Za-z]:\\...` / `[A-Za-z]:/...`）生成路径核对表；只读检查当前 `host_roots` 标记已有目标同名冲突。
    - 输出结构化 JSON 与 `brief_markdown`，强制完整包含四条死护栏（先审后写、默认保真、禁静默覆盖、确认门禁与验真）与原样文件 SHA-256 清单。

- [ ] **Step 3: 接入 `memhub/cli.py` 与 `docs/USAGE.md`**
  - 在 `memhub/cli.py` 注册 `prompts` 子命令组并在 `dispatch()` 中早返回分派（在创建 `Service` 之前），确保整个 `prompts` 命令组零打开 `hub.sqlite3`。
  - 支持 `brief` 与 `restore-brief` 的 `--format json|markdown`（配合全局 `--json` 保持与现有 CLI 输出约定一致）。
  - 在 `docs/USAGE.md` 补充简洁的 Wave 5 阶段 1 CLI 用法与零写边界说明。

- [ ] **Step 4: 补全 Part 2 测试（`tests/test_wave5_prompts.py`）并验收**
  - 覆盖：
    1. `portable/` 冷备不污染 `snapshots/`、不改同步水位、无云盘 `.tmp`、同内容二次导出跳过去重、`--force` 强制导出；
    2. 含 `C:\Users\...\path` 本机路径的正常规则顺利打包，含 `sk-...` / `-----BEGIN PRIVATE KEY-----` 的单个文件被跳过并记入报告、整包继续成功生成，且包内绝不含 `baseline/` 或 `local_state.json`；
    3. `cloud.py` 隔离回归：`<cloud_dir>/portable/foo (1).zip` 绝不触发 `cloud.status()["warnings"]` 或阻断 `cloud.pull()`，而 `snapshots/foo (1).zip` 依然正常阻断；
    4. `restore-brief` 未配置 `host_roots` 拒绝执行、配置后隔离解包至 `data/staging/restore_<id>/`、Windows 绝对路径嗅探命中、目标已有同名文件冲突提示、篡改 ZIP 哈希或夹带 `../` / `baseline/` / `local_state.json` 时被拒绝、四条护栏完整呈现且绝不触碰目标宿主目录；
    5. 真实 CLI 子进程（`hub.py --root <isolated> prompts ...`）全链路测试，验证全程未创建 `data/hub.sqlite3`。
  - Run:
    `& 'e:\codex\多智能体记忆协同\.venv\Scripts\python.exe' -B -u -X utf8 -m unittest tests.test_wave5_prompts tests.test_cloud tests.test_interfaces -v`
  - Expected: 全部 PASS。

---

### Task 3 (Batch 3): 独立新线程双轴深度二审、定点修复与全量终验

**Codex Delegation (Read-only Audit):**
- Tool: `codex_start_task`（`sandbox="read-only"`，全新独立 `thread_id`，异步轮询）
- Model / Effort: `gpt-6.3-astra` / `max`（Pro 套餐，`priority` 加速）
- Review Axes:
  1. **轴一（目标与规格合规）**：逐条核对 `docs/superpowers/specs/2026-12-13-wave5-prompt-governance-design.md` 一至七节，确认无漏项、无越界（未改 Schema/7 工具/Web UI）、无硬编码 `Path.home()`、新宿主接入与单边删除语义准确、四条装配护栏齐全。
  2. **轴二（工程健康）**：核查文件锁生命周期与原子落盘、Windows junction/reparse/硬链接/TOCTOU 边界、空配置与 `Service.meta()` 零写不变量、ZIP 解包路径/体积边界、测试有效性（无同义反复断言与过度 Mock）。
- Gate: 主智能体逐条核实二审线索，确认非误报后复用实现线程定点修复（最多 2 轮），随后主智能体本机独立运行全量回归验收。

**Final Verification Command (Antigravity Local):**
```powershell
& 'e:\codex\多智能体记忆协同\.venv\Scripts\python.exe' -B -u -X utf8 -m unittest discover -s tests -t . -v
git status -sb
git diff --stat
```
确认无残留 `.test-*` 目录且全部单测通过。
