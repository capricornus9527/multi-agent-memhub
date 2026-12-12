# MemHub Phase 2 Wave 2 实施计划：记忆治理、Scope 对齐与 MCP 7 工具闭环

> **For agentic workers:** 按批次串行委派本机 Codex（当前 `plus` 套餐使用 `gpt-6.3-astra` + `high` 标准速度，禁用 `priority`）执行实现与回归测试，随后开全新独立只读 Codex 线程做双轴工程二审，最后由主智能体本机独立跑全量验收。

**Goal:** 完成第二阶段总蓝图（定稿 v2.0）的 **Wave 2（P1-A · 记忆治理、Scope 对齐与 MCP 7 工具闭环）** —— 落地写前 FTS5 近似查重（`near_duplicate` 不写 `request_log`）、防误判固化的 Scope 自动对齐、`expected_vuid` 强校验过渡、精确 7 工具 MCP 协议闭环，以及克制的管理台治理能力（`actor`/状态筛选、严格校验的打开 Markdown、归档/恢复、置顶硬红线、公开/仅自用、安全合并 Scope 与平台协作规则模板）。

**Architecture:**
- **Scope 对齐与只读本机状态（`memhub/scope.py`、`memhub/local_state.py`）**：抽离纯标准库 Scope 解析模块，严格校验 `workspace_path`（仅接受存在的绝对目录且逐级无符号链接/junction/reparse point，绝不回落 MCP `cwd`），按“显式 `global`/`domain:*` 永不重映射 → 显式 `scope` 永远优先（与 `.memhub.json` 或本机 `path_to_scope` 冲突仅返回建议提示、不覆盖映射）→ 向上 ≤5 层且含 `.git` 目录后止步查找 `.memhub.json` → 仅未显式指定或确认一致时回写本机 `path_to_scope` 与 `dir_hints`”执行；为 `LocalState` 补充严格零落盘只读接口 `read_readonly()` 保障只读路径零副作用。
- **核心检索、查重与治理服务（`memhub/search.py`、`memhub/budget.py`、`memhub/service.py`、`memhub/sync.py`、`memhub/cli.py`）**：`recall`/`timeline` 完整输出 `vid` 与 `vuid`；`budget.pack()` 支持附加元字段计费不破预算；`record` 对 `fact`/`pitfall` 启用同 `scope` FTS5 近似查重，命中返回 `status="near_duplicate"` 且绝不写 `request_log`（带 `force=true` 复用同 `request_id` 重试正常通过）；`supersede`/`handoff` 兼容 `expected_vid` 并对可选 `expected_vuid` 强校验；`merge_scope` 严守 `sync.lock -> write.lock` 锁序、预检 `SLOT_CONFLICT`、合并 `scope_meta.aliases_json` 并清理旧 Scope 受管 Markdown 残影；新增严格只读 `Service.meta()` 与扩展 `Service.browse()`（`actor` 与 `active`/`with_expired`/`archived`/`recent_7d` 状态筛选）。
- **MCP 精确 7 工具层（`memhub/mcp_server.py`）**：在既有 6 工具上新增只读 `memory_meta(scope?, workspace_path?)`，所有 7 个工具接受可选 `workspace_path`；`memory_record` 支持 `force`/`visibility`/`pinned` 且 `near_duplicate` 返回 `CallToolResult(is_error=False)`；`memory_supersede`/`memory_handoff` 过渡期同时接受 `expected_vid` 与可选 `expected_vuid`；stdio stdout 仅允许协议帧。
- **管理台治理与平台协作规则（`memhub/platforms.py`、`memhub/web.py`、`memhub/web_assets/*`）**：严格保持左侧 **3 个主导航**（`记忆浏览` / `同步与备份` / `平台接入`）；浏览器前端零 `innerHTML`；所有 `GET` 严格零写入、平台操作零数据库访问；所有 `POST` 写动作与打开 Markdown 严格执行 Host + Origin + Cookie + CSRF + `active_writes` 保护；打开 Markdown 仅按数据库 `mid` 映射路径并逐级校验 `views/` 内非符号链接普通 `.md` 文件。

**Tech Stack:** Python 3.12+ 标准库（`sqlite3`, `pathlib`, `os`, `stat`, `json`, `re`, `hashlib`, `uuid`, `http.server`）、官方 `mcp==2.3.0`（仅限协议适配器及官方客户端测试）、原生 HTML5 / CSS3 / ES2020（零外部依赖）。

**Spec:** `docs/superpowers/specs/2026-12-12-phase2-personal-ai-hub-master-spec.md`

## Global Constraints

- 仅用 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8` 执行脚本、CLI 与测试；禁止安装或升级任何依赖，禁止触碰项目外全局配置（`~/.gemini`、`~/.codex` 等）。
- 严格隔离测试：所有新增与回归测试仅在项目内 `.test-*` 独立临时根运行，真实子进程继承隔离根，交付前清理临时目录；严禁触碰日常 `data/`、`views/`、`integrations/`。
- 严守 `AGENTS.md` 并发与锁序：`write.lock` 覆盖进程内与跨进程互斥；**严禁在 `write.lock` 内等待 `sync.lock`**；`merge_scope` 涉及视图搬迁与清理时严格遵循 `sync.lock -> write.lock` 锁序。
- 界面严格守住左侧 **3 个主导航**（`记忆浏览` / `同步与备份` / `平台接入`），不做 Web 富文本编辑器，前端零 `innerHTML`。
- MCP `tools/list` 工具总数精确为 **7 个**；stdio stdout 仅输出协议帧，业务失败返回单个 JSON 文本块的 `CallToolResult(is_error=True)`，`near_duplicate` 返回 `CallToolResult(is_error=False)` 且绝不写 `request_log`。
- 兼容基线 `a315e27` 全部 142 项既有测试，不破坏既有公共接口与 `SCHEMA_VERSION = 4`（本波次不改表结构版本）。

---

## File Structure

- **Create** `memhub/scope.py`: `workspace_path` 安全与符号链接/重解析点逐级检测、`.memhub.json` 向上查找（≤5 层、含 `.git` 层止步）、Scope 别名归一化与防误判固化对齐决策器。
- **Modify** `memhub/local_state.py`: 新增零写盘只读接口 `read_readonly()`，新增 `record_scope_binding()` 与 `remap_scope()` 原子更新本机 `path_to_scope` 与 `dir_hints`。
- **Modify** `memhub/search.py`: `recall()` 输出补齐 `vuid`/`parent_vuid`/`origin_device`/`visibility`/`pinned`；`browse()` 支持 `actor` 与 `status`（`active`/`with_expired`/`archived`/`recent_7d`）并向后兼容 `include_expired`/`include_archived`；新增 `find_near_duplicates()` 同 `scope` FTS5 写前近似查重。
- **Modify** `memhub/budget.py`: `pack()` 支持可选 `extra_meta` 参与精确 UTF-8 字节与估算 token 计费。
- **Modify** `memhub/service.py`: 接入 `scope.py` 自动对齐与建议提示；`record` 接入 `near_duplicate` 与 `force=True` 幂等重试；强化 `expected_vuid` 校验；新增只读 `meta()`、`merge_scope()`（含 `dry_run` 预检 `SLOT_CONFLICT` 与安全迁移旧视图残影）。
- **Modify** `memhub/sync.py`: 暴露供 `merge_scope` 复用的旧视图残影清理与手改脏检辅助能力，不破坏既有 `Sync.run`/`resolve` 与 `cloud.py` 调用。
- **Modify** `memhub/mcp_server.py`: 升级至精确 7 工具（新增只读 `memory_meta`），全 7 工具支持可选 `workspace_path`，`memory_record` 支持 `force`/`visibility`/`pinned`，`memory_supersede`/`memory_handoff` 过渡期同时支持 `expected_vid` 与 `expected_vuid`。
- **Modify** `memhub/cli.py`: 增加 `meta`、`scope merge [--dry-run]` 及 `record`/`recall`/`handoff`/`supersede`/`timeline`/`sync` 的 `--workspace-path`/`--force`/`--expected-vuid` 支持。
- **Modify** `memhub/platforms.py`: 新增 `render_collaboration_rules()` 生成平台协作规则模板，保持纯文件只读/零数据库接触。
- **Modify** `memhub/web.py`: 扩展 `GET /api/overview` 与 `GET /api/memories`（`actor`、`status`）；新增治理写路由 `POST /api/memories/<mid>/archive`、`POST /api/memories/<mid>/pin`、`POST /api/memories/<mid>/visibility`、`POST /api/memories/<mid>/open-md`（严格校验 `views/` 内非符号链接 `.md` + 可注入 `md_opener`）、`POST /api/scopes/merge`（预检与执行）。
- **Modify** `memhub/web_assets/index.html`, `memhub/web_assets/app.css`, `memhub/web_assets/app.js`: 保持左侧 3 导航；接入筛选、详情治理按钮、合并 Scope 弹窗与平台协作规则模板一键复制（零 `innerHTML`）。
- **Modify** `README.md`, `docs/USAGE.md`: 更新 Wave 2 能力与使用说明。
- **Create** `tests/test_wave2_core.py`, `tests/test_wave2_web.py`; **Modify** `tests/test_mcp.py`: 全覆盖 Wave 2 必测清单。

---

### Task 1 (Batch 1): Scope 对齐引擎、写前近似查重、治理核心服务与 CLI

**Codex Delegation:**
- Tool: `codex_run_task`（`sandbox="workspace-write"`）
- Model / Effort: `gpt-6.3-astra` / `high`（标准速度，禁用 `priority`）
- Allowed Scope: `memhub/scope.py`, `memhub/local_state.py`, `memhub/search.py`, `memhub/budget.py`, `memhub/service.py`, `memhub/sync.py`, `memhub/cli.py`, `tests/test_wave2_core.py`
- Forbidden: 不修改 `memhub/schema.sql` / `SCHEMA_VERSION` / `memhub/cloud.py` 核心逻辑 / `memhub/mcp_server.py` / `memhub/web.py` / `memhub/web_assets/*`；不触碰日常 `data/`、`views/`、`integrations/` 及全局配置。

**Interfaces:**
- `memhub/local_state.py`:
  - `LocalState.read_readonly() -> dict`: 仅在文件存在时读取并校验 JSON，文件不存在时返回带默认空结构的字典且**不创建任何文件或锁**（用于 `mode=ro` 只读查询与 `memory_meta`）。
  - `LocalState.record_scope_binding(workspace_path: str, scope: str) -> dict`: 原子更新本机 `path_to_scope[norm_path] = scope` 并将 `norm_path` 去重加入 `dir_hints[scope]`（永不把 `global` 或 `domain:*` 写入映射）。
  - `LocalState.remap_scope(source_scope: str, target_scope: str) -> dict`: 将本机 `path_to_scope` 中值为 `source_scope` 的项迁移至 `target_scope`，合并 `dir_hints[source_scope]` 至 `dir_hints[target_scope]` 并移除 `source_scope` 键。
- `memhub/scope.py`:
  - `is_reserved_scope(scope: str) -> bool`: 判定 `scope == "global"` 或 `scope.startswith("domain:")`。
  - `normalize_workspace_path(raw_path: str | None) -> str | None`: 严格校验绝对路径、无 NUL、存在且为真实目录；逐级检查自身及祖先不含 symlink、junction（`os.path.isjunction`）或 Windows reparse point（`st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT`），且规范化路径与 `os.path.realpath` 一致；不合法或含符号链接返回 `None`（绝不报错阻断，绝不使用 `os.getcwd()`）。
  - `find_memhub_config(workspace_dir: str, *, max_up: int = 5) -> tuple[str | None, str | None]`: 从 `workspace_dir` 起向上最多 `max_up` 层（深度 `0..5`）查找 `.memhub.json`；每层先检 `.memhub.json`（文件本身亦不得为符号链接，读取 JSON 中合法单行 `scope`），命中即返回 `(scope, config_dir)`；若当前目录存在 `.git`（文件或目录），查完本层 `.memhub.json` 后**立即停止**，绝不越过 `.git` 继续向上查找；遇到含符号链接的祖先也立即停止。
  - `resolve_scope(conn, local_state_data: dict, *, explicit_scope: str | None, workspace_path: str | None) -> dict`:
    - 返回 `{"scope": str | None, "source": str, "canonical_from": str | None, "workspace_dir": str | None, "alignment": dict | None, "should_persist": bool}`。
    - 规则 1：显式 `global` 或 `domain:*` 永不重映射、不冲突报警、`should_persist=False`。
    - 规则 2：加载 `scope_meta.aliases_json` 构成规范映射表（兼容 `cloud.py` `_aliases` 传递解析且防环）。
    - 规则 3：若显式传入非保留 `scope`：始终以显式 `scope`（若命中 `scope_meta` 合并旧别名则归并到规范 `canonical` 并标注 `canonical_from`，或保留显式名不接受 `workspace_path` 覆盖）为最终 `scope`；若有效 `workspace_dir` 通过 `.memhub.json` 或 `path_to_scope` 解析出建议 `suggested_scope` 且与当前 `scope` 不一致 → 返回 `alignment={"status": "conflict", "used_scope": scope, "suggested_scope": suggested, "source": ..., "workspace_path": workspace_dir, "hint": ...}` 且 `should_persist=False`（绝不覆盖映射！）；仅当 `suggested_scope == scope`（确认一致）时 `should_persist=True`；当无 `.memhub.json` 且无 `path_to_scope` 时 `should_persist=False`（防单次显式传参误固化）。
    - 规则 4：若未显式传入 `scope`：按 `.memhub.json` → `local_state.path_to_scope`（同目录或受 `.git` 与 ≤5 层约束的最近祖先）依次解析；解析出非保留 `scope` 且来自 `.memhub.json` 时 `should_persist=True`；均无法解析时返回 `scope=None`。
- `memhub/search.py`:
  - `recall(...)` 的 `_items()` 必须包含 `v.vuid, v.parent_vuid, v.origin_device, m.archived_at, m.visibility, m.pinned`；支持透传 `extra_meta` 至 `budget.pack()`。
  - `browse(conn, *, scope=None, query="", kinds=None, actor=None, status=None, limit=50, include_expired=False, include_archived=False, reference_time=None)`:
    - 保留 `include_expired`/`include_archived` 完全向后兼容；当 `status` 传入时（枚举 `active` / `with_expired` / `archived` / `recent_7d`）：
      - `active`：`archived_at IS NULL` 且未过期
      - `with_expired`：`archived_at IS NULL`（含已过期）
      - `archived`：`archived_at IS NOT NULL`（仅已归档）
      - `recent_7d`：`archived_at IS NULL`、未过期且 `v.created_at >= clock - 7 days`
    - 当 `actor` 传入非空单行文本时过滤 `v.actor = ?`。
  - `find_near_duplicates(conn, scope: str, kind: str, title: str, body: str, *, limit: int = 5, reference_time=None) -> list[dict]`:
    - 仅在同 `scope`、同 `kind`（`fact`/`pitfall`）、`m.archived_at IS NULL`、未过期条目中先以 FTS5（`fts_terms` + `fts_tri`）召回候选，再计算标题与正文标准化 token/字符二元组相似度，仅返回高于高置信重复阈值的候选项（含 `mid`, `vid`, `vuid`, `rev`, `kind`, `title`, `snippet`, `tags`, `created_at`, `score`），避免泛词误报。
- `memhub/service.py`:
  - `record(..., force=False, workspace_path=None)`:
    - `scope` 可为 `None`（当 `workspace_path` 可解析出有效 `scope` 时）；先做 Scope 解析。
    - 在写锁内：先检查 `request_log` 幂等重放（已提交的 `request_id` 优先直接重放，绝不被自己刚写的记忆拦截为 `near_duplicate`）；未重放且 `kind in ("fact", "pitfall")` 且 `not force` 时调用 `find_near_duplicates()`：命中时立即返回 `{"status": "near_duplicate", "scope": resolved, "kind": kind, "candidates": candidates, "hint": ...}`（可选附 `scope_alignment`），**绝不写 `request_log`、绝不写 `memory`/`version`/`md_outbox`**。
    - `force=True` 复用同一 `request_id` 重试时正常入库并将最终结果写入 `request_log`；`_write` 的 payload digest 兼容既有无新增参数的调用签名。
    - 若 `should_persist=True` 且非 `near_duplicate`，在释放 `write.lock` 后回写本机 `local_state.record_scope_binding()`（严禁在 `write.lock` 内持其他锁导致锁序问题）。
  - `supersede(mid, expected_vid=None, *, ..., expected_vuid=None, workspace_path=None)`:
    - 校验至少提供 `expected_vid` 或 `expected_vuid` 之一；若提供 `expected_vuid` 必须是合法 UUID4（否则 `INVALID_ARGUMENT`）且与当前 `vuid` 精确相等（否则 `VERSION_CONFLICT`）；两者都提供时须同时匹配。若提供 `workspace_path`，按已查得记忆的 `scope` 计算对齐建议（冲突不写映射）。
  - `handoff(scope=None, task=..., title=..., body=..., *, expected_vid=None, expected_vuid=None, workspace_path=None, ...)`:
    - 支持 `workspace_path` 解析 `scope`；`expected_vuid` 强校验规则与 `supersede` 一致。
  - `recall(scope=None, query="", *, workspace_path=None, **options)`、`timeline(*, mid=None, scope=None, kind=None, limit=50, workspace_path=None)`:
    - 支持 `workspace_path` 解析与对齐建议，严格只读数据库（不写 DB）；`recall` 附带 `scope_alignment` 时通过 `budget.pack(..., extra_meta=...)` 保持预算精确。
  - `meta(*, scope=None, workspace_path=None) -> dict`:
    - 严格只读（`self.db.read()` + `self.local_state.read_readonly()`，零文件/数据库写入）；返回 `schema_version`、`kinds`、`required_slot_kinds`、`scopes`（合并 `memory` 统计、`scope_meta` 的 `display_name`/`aliases` 与本机 `dir_hints`）、以及（若传入 `scope` 或 `workspace_path`）`resolved_scope`、`scope_resolution` 与目标作用域详情（各 `kind` 计数、活跃 `handoff` 任务与槽位列表）。
  - `merge_scope(source_scope: str, target_scope: str, *, dry_run: bool = False) -> dict`:
    - 校验非空、不相等、且 `source_scope` 非 `global`/`domain:*`；`dry_run=True` 走 `self.db.read()` 返回 `{"dry_run": True, "source_scope": ..., "target_scope": ..., "move_count": int, "conflicts": [...], "can_merge": bool}`（若存在冲突，接口返回冲突详情供 UI 展示，或调用方按需处理；`dry_run=False` 执行真正合并时，遇到任何活跃槽位碰撞直接抛 `HubError("SLOT_CONFLICT", ...)`）。
    - `dry_run=False` 严格按 `sync.lock -> write.lock` 持锁：在 `sync.lock` 内检查 `source_scope` 无未入库手改与未决 `md_conflict` → 持 `write.lock` 二次检查 `SLOT_CONFLICT`、更新 `memory.scope` + `(meta_updated_at, meta_device)`、更新 `scope_meta`（`target_scope.aliases_json` 吸收 `source_scope` 及原别名，删除 `source_scope` 行）、将迁移记忆排入 `md_outbox` → 释放 `write.lock`（保持 `sync.lock`）→ 发布新路径 Markdown、清理旧 `views/<source_scope>/...` 受管残影并刷新 `INDEX.md` → 更新本机 `local_state.remap_scope()`。

**Verification (after Task 1):**
- Run: `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest tests.test_wave2_core -v`
- Run full regression: `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest discover -s tests -p "test_*.py"`

---

### Task 2 (Batch 2): MCP 精确 7 工具协议闭环

**Codex Delegation:**
- Tool: `codex_run_task`（`sandbox="workspace-write"`）
- Model / Effort: `gpt-6.3-astra` / `high`（标准速度，禁用 `priority`）
- Allowed Scope: `memhub/mcp_server.py`, `tests/test_mcp.py`
- Forbidden: 不改动 `memhub/web.py` / `memhub/web_assets/*` / `memhub/cloud.py`；不破坏 stdout 纯协议帧约束与既有官方客户端/管道测试。

**Key Requirements:**
1. `_tools(agent)` 注册且**仅注册 7 个工具**：
   - `memory_recall`（`scope` 可选，`workspace_path` 可选，其余既有参数保持兼容）
   - `memory_record`（`scope` 可选，`workspace_path` 可选，新增 `force` boolean default `False`、`visibility` enum `["shareable", "private"]`、`pinned` boolean default `False`）
   - `memory_supersede`（`mid` 必选，`expected_vid` 可选，`expected_vuid` 可选（UUID4 pattern），`workspace_path` 可选；`anyOf: [{"required": ["expected_vid"]}, {"required": ["expected_vuid"]}]`）
   - `memory_handoff`（`task`/`title`/`body` 必选，`scope` 可选，`expected_vid` 可选，`expected_vuid` 可选，`visibility`/`pinned`/`workspace_path` 可选）
   - `memory_timeline`（`mid`/`scope`/`kind`/`limit`/`workspace_path` 可选）
   - `memory_sync_md`（`check`/`mid`/`limit`/`workspace_path` 可选；在 `_invoke` 中向 `hub.sync` 传递 `workspace_path` 或忽略无效路径，保持 `sync_md` 行为清晰）
   - `memory_meta`（新增只读工具，参数：`scope` 可选、`workspace_path` 可选）
2. 参数校验 `_validate` 保持严格类型校验（含 `pattern` 正则检查或由服务层精确报错，拒绝 `bool` 当 `int`、拒绝非法 Unicode、`additionalProperties=False`）。
3. `memory_record` 命中 `near_duplicate` 返回 `CallToolResult(is_error=False)`，单 JSON 文本块包含 `status="near_duplicate"` 及候选摘要；复用同一 `request_id` + `force=True` 重试返回 `is_error=False` 且正常写入；业务失败继续返回 `CallToolResult(is_error=True)`。
4. `tests/test_mcp.py` 新增验证：
   - `tools/list` 工具名集合精确等于上述 7 个工具，总数 `== 7`；
   - `memory_meta` 只读返回（含零写入断言）；
   - `memory_recall` / `memory_timeline` 同时包含 `vid` 与 `vuid`；
   - `memory_supersede` / `memory_handoff` 校验 `expected_vuid`（正确通过、错误返 `VERSION_CONFLICT`）；
   - `memory_record` 命中 `near_duplicate` 返回 `is_error=False`、不写 `request_log`、带 `force=True` 同 `request_id` 重试通过；
   - 全工具 `workspace_path` 对齐与冲突提示（绝不误用 MCP `cwd`）。

**Verification (after Task 2):**
- Run: `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest tests.test_mcp -v`

---

### Task 3 (Batch 3): 管理台记忆治理、严格校验打开 Markdown、平台协作规则模板与文档

**Codex Delegation:**
- Tool: `codex_run_task`（`sandbox="workspace-write"`）
- Model / Effort: `gpt-6.3-astra` / `high`（标准速度，禁用 `priority`）
- Allowed Scope: `memhub/platforms.py`, `memhub/web.py`, `memhub/web_assets/index.html`, `memhub/web_assets/app.css`, `memhub/web_assets/app.js`, `README.md`, `docs/USAGE.md`, `tests/test_wave2_web.py`（仅在需要兼容断言时最小修改 `tests/test_web_and_platforms.py`）
- Forbidden: 严禁新增第 4 个左侧主导航；严禁在前端使用 `innerHTML`；严禁让平台接口打开数据库；严禁修改项目外全局配置。

**Key Requirements:**
1. **平台协作规则模板（`memhub/platforms.py`）**：
   - 新增 `render_collaboration_rules(platform, *, root) -> str`，并在 `_card()` 输出中附带 `rules_template`（纯内存文本渲染，不访问 SQLite，不写任何全局配置）。
   - 模板明确包含：先用 `memory_meta` / `memory_recall` 查上下文并传 `workspace_path`；遇到 `near_duplicate` 先比对已有条目优先 `memory_supersede`，确需新建传 `force=true`；续写优先带 `expected_vuid`；`global` / `domain:*` 与 `private` 边界约定（严禁入库账号密码与密钥）。
2. **后端治理 API 与严格打开 Markdown（`memhub/web.py`）**：
   - 严格保持全部 `GET` 零写入：
     - `GET /api/overview` 扩展返回 `actors: [str, ...]`、`scopes` 附带 `display_name`/`aliases`/`active_count`（仍只用 `mode=ro` + `local_state.read_readonly()`）。
     - `GET /api/memories` 扩展支持可选 `actor` 与 `status`（`active` / `with_expired` / `archived` / `recent_7d`），保持兼容既有 `include_expired=0|1`（若同时传冲突参数报 `INVALID_ARGUMENT`）。
   - 新增受 Host + Origin + Cookie + CSRF + `active_writes` 保护的 `POST` 路由：
     - `POST /api/memories/<mid>/archive`：`{"archived": bool}` → `hub.set_archived(mid, archived)`（恢复撞槽返回 409 `SLOT_CONFLICT`）
     - `POST /api/memories/<mid>/pin`：`{"pinned": bool}` → `hub.set_pinned(mid, pinned)`
     - `POST /api/memories/<mid>/visibility`：`{"visibility": "shareable"|"private"}` → `hub.set_visibility(mid, visibility)`
     - `POST /api/memories/<mid>/open-md`：空或 `{}` JSON 体；按数据库 `mid` 解析规范 `relative_path`，严格逐级校验：
       1. `hub.root / "views"` 自身非符号链接/junction/reparse point 且存在；
       2. 从 `views` 到目标 `.md` 文件每一级分量均非 symlink / junction / Windows reparse point；
       3. 目标存在、是普通文件（`S_ISREG`）、扩展名为 `.md`；
       4. `target.resolve().is_relative_to(views_root.resolve())` 为 `True`；
       5. 校验全部通过后调用注入的 `server.md_opener(resolved_path)`（默认 Windows `os.startfile(str(resolved_path))`）；文件不存在返回 404 `NOT_FOUND`，越界/符号链接/非普通文件返回 403 `FORBIDDEN` 或 400 `INVALID_ARGUMENT` 且绝不调用 opener。
     - `POST /api/scopes/merge`：`{"source_scope": str, "target_scope": str, "preview": bool}`；`preview=True` 仅调用只读 `hub.merge_scope(..., dry_run=True)` 返回冲突预览；`preview=False` 执行真正合并，撞槽返回 409 `SLOT_CONFLICT`。
   - `make_server` / `_Server` 新增可选参数 `md_opener=None` 便于隔离测试。
3. **管理台前端克制集成（`index.html`, `app.css`, `app.js`）**：
   - 严守左侧 **3 个主导航**（`记忆浏览` / `同步与备份` / `平台接入`）。
   - 记忆浏览页筛选条：保留搜索与作用域下拉，新增来源 `actor` 下拉、状态下拉（活跃 / 含过期 / 已归档 / 近 7 天），并在作用域旁放克制的「合并作用域」按钮（弹出 `<dialog>` 先预检再确认，撞槽时列出冲突槽位并阻止提交）。
   - 记忆详情卡：展示 `vuid`（简短可复制或元信息）、`pinned`（硬红线置顶徽标）、`visibility`（公开/仅自用徽标）、`archived_at`（已归档徽标），提供 4 个清晰治理按钮：「打开 Markdown」「置顶硬红线 / 取消置顶」「切换公开 / 仅自用」「归档 / 恢复」；保留原有历史版本时间线抽屉/视图与统一 diff。
   - 平台接入页预览卡：增加克制的「接入配置 / 协作规则模板」切换或折叠卡片 + 一键复制按钮。
   - 全程零 `innerHTML`，全部使用 `document.createElement` / `textContent` / `replaceChildren`。
4. **文档更新**：同步更新 `README.md` 与 `docs/USAGE.md` 的 Wave 2 说明。

**Verification (after Task 3):**
- Run: `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest tests.test_wave2_web tests.test_web_and_platforms -v`

---

### Task 4: 全新独立只读 Codex 工程二审、定点修复与本机独立全量验收

**Steps:**
- [ ] 开启**全新独立只读 Codex 线程**（`codex_ask`，`gpt-6.3-astra` + `high`，标准速度），围绕双轴做工程审查：
  - 轴 1（目标与边界合规）：逐项核对 Master Spec Wave 2 与必测清单，确认 3 主导航、MCP 精确 7 工具、`near_duplicate` 不写 `request_log`、Scope 显式优先不误固化、打开 Markdown 严格校验、无越界改动日常数据或全局配置。
  - 轴 2（工程健康）：锁序（`sync.lock -> write.lock`）、符号链接/junction/reparse-point 校验完备性、`mode=ro` 与 `local_state.read_readonly()` 零写盘、预算精算一致性、单测有效性与潜在边界缺陷。
- [ ] 主智能体逐条核实二审报出的线索（过滤误报），复用对应实现线程对必改项定点修复并补齐回归测试。
- [ ] 主智能体本机独立执行最终验收：
  1. `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest discover -s tests -p "test_*.py" -v`
  2. `git diff --check`
  3. `git status --short`（核实无越界改动 `data/`、`views/`、`integrations/`、无残留 `.test-*` 目录）
