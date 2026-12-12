# MemHub Phase 2 Wave 3 实施计划：5 秒免配接力、场景预设、网页反哺与成果账本

> **For agentic workers:** 按批次串行委派本机 Codex（当前 `pro` 套餐使用 `gpt-6.3-astra` + `xhigh` 编码实现与 `max` 独立深度二审，可按需开启 `priority`，统一使用 `codex_start_task` + `codex_task_status` 异步轮询）执行实现与补测，随后开全新独立只读 Codex 线程做双轴工程二审与定点修复，最后由主智能体本机独立跑全量验收并完成 Wave 3 本地提交。

**Goal:** 完成第二阶段总蓝图（定稿 v2.0）的 **Wave 3（P1-B · 5 秒免配接力、场景预设、网页反哺与成果账本）** —— 落地全出站统一 `private` 强制排除与纯 Python 正则敏感脱敏、「手头在忙什么」活跃交接条与「30 秒项目唤醒卡」（`mode=ro`、`pinned=1` 置顶为 `⚠️ 已排除方案与硬红线`）、`memhub/context_pack.py`（3 高频预设 + 自由勾选 + `global` `slot="user_card"` 300 字个人说明书）、网页 AI 精华反哺入库（`POST /api/import/preview` 严格只读 + `POST /api/import/apply` 二次强校验 `expected_vuid` 与 `promote` 强制继承原 `visibility`）、待提纯包导出、一键经验升格、成果证据账本、`ACTIVE_BRIEF.md` 5 秒免配接力（自动写入 `.git/info/exclude` 不污染仓库）及极简 CLI `hub.py brief/search/note`。

**Architecture:**
- **统一出站安全与场景打包层（`memhub/context_pack.py`）**：抽离单一共享出站净化管道 `filter_outbound_rows()` + `redact_outbound_text()`（覆盖私钥/Bearer/主流 API Key/通用密文赋值/JWT/邮箱/手机号/Windows 与 POSIX 本机绝对路径），强制排除全部 `visibility != 'shareable'` 记忆，被 Context Pack、300 字个人说明书（`global` 固定槽位 `slot="user_card"`）、履历素材包（`portfolio.overview` / `portfolio.metrics` / `portfolio.highlights`）、待提纯包、以及 `.memhub/ACTIVE_BRIEF.md` 全口径共同调用；所有只读聚合（唤醒卡、活跃交接条、Context Pack、个人说明书、履历包、待提纯包）严格复用 `Database.read_strict()` 与 `LocalState.read_readonly()`，保证空闲 WAL 冷启动零落盘。
- **网页 AI 反哺与经验升格层（`memhub/importer.py`、`memhub/service.py`）**：解析原始 JSON 或 Markdown 围栏 ```` ```json ```` 块，支持 `record` / `supersede` / `handoff` / `promote` 四类动作。`preview_import()` 严格走 `db.read_strict()` 返回每条目的校验结论、当前 `vuid`、`visibility`、近重/槽位冲突及升格继承的 `effective_visibility`；`apply_import()` 绝不信任前端回传预览状态，在 `Service` 写路径重新校验全部前置条件与 `expected_vuid`；`Service.promote_memory()` 在同一 `db.write()` 事务内原子读取源记忆实时 `visibility` 并强制继承（彻底消除预览到落库期间的并发竞争与 `private` 升格泄密风险）。
- **召回置顶与 5 秒免配接力 / CLI（`memhub/search.py`、`memhub/context_pack.py`、`memhub/cli.py`）**：`recall()` 将满足当前过滤条件的 `pinned=1` 条目置顶排在前面（全量 `pinned=0` 时保持既有排序 100% 不变）；`airdrop_active_brief()` 严格用 `normalize_workspace_path()` 校验目标目录（拒绝符号链接/junction/重解析点），原子写入 `<target>/.memhub/ACTIVE_BRIEF.md`，并定位真实 `.git`（支持普通 `.git/` 目录、worktree/submodule `.git` 指针文件与 `commondir`、子目录相对路径），幂等写入本机 `.git/info/exclude`（绝不触碰 `.gitignore` 或任何仓库受控文件）；`cli.py` 新增极简 `brief` / `search` / `note` 命令。
- **管理台克制集成与协作规则（`memhub/platforms.py`、`memhub/web.py`、`memhub/web_assets/*`）**：严守左侧 **3 个主导航**（`记忆浏览` / `同步与备份` / `平台接入`）、前端零 `innerHTML`、MCP 保持精确 **7 工具**不变。浏览页顶部仅增单一可折叠 `<details id="wakeupCard" class="card">` 承载「手头在忙什么」活跃交接条与「30 秒项目唤醒卡」，其余高频工具（Context Pack + 个人说明书 + 5 秒空投、网页 AI 反哺/待提纯包、成果证据账本、详情页一键升格）通过 `<dialog>` 按需展开，保持日常页面克制清爽。

**Tech Stack:** Python 3.12+ 标准库（`sqlite3`, `pathlib`, `os`, `stat`, `json`, `re`, `tempfile`, `uuid`, `http.server`）、官方 `mcp==2.3.0`（本波次不改 MCP 工具定义）、原生 HTML5 / CSS3 / ES2020（零构建链、零外部资源）。

**Spec:** `docs/superpowers/specs/2026-12-12-phase2-personal-ai-hub-master-spec.md`

## Global Constraints

- 仅用 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8` 执行脚本、CLI 与测试；禁止安装或升级依赖，禁止触碰项目外全局配置。
- 所有测试在项目内 `.test-*` 独立隔离根执行并清理；严禁触碰日常 `data/`、`views/`、`integrations/`。
- 严守 `AGENTS.md` 并发与锁序：`write.lock` 内严禁等待 `sync.lock`；所有只读路径复用 `Database.read_strict()` 与 `LocalState.read_readonly()`，确保空闲 WAL 冷启动零落盘（不生成 `-wal` / `-shm` / `local_state.json`）。
- 严格守住左侧 **3 个主导航**、前端零 `innerHTML` / `outerHTML` / `insertAdjacentHTML`、MCP 工具总数精确为 **7 个**、`SCHEMA_VERSION = 4` 不变。
- 兼容 Wave 1/2 加固基线全部 208 项既有测试。

---

## File Structure

- **Create** `memhub/context_pack.py`: 统一出站 `private` 过滤与纯 Python 正则敏感脱敏；「手头在忙什么」与「30 秒项目唤醒卡」只读聚合；Context Pack 3 高频预设（`coding` / `cold_review` / `quick_handoff`）+ 自由勾选（`global` / `domain:playbook` / 履历素材包）+ `global` `slot="user_card"` 300 字个人说明书；成果证据账本（`portfolio.overview` / `portfolio.metrics` / `portfolio.highlights`）；导出待提纯包；`.memhub/ACTIVE_BRIEF.md` 渲染、原子空投与 `.git/info/exclude` 幂等维护。
- **Create** `memhub/importer.py`: 网页 AI 反哺结构解析（原始 JSON / Markdown 围栏 JSON）、严格 `db.read_strict()` 预览校验（返回当前 `vuid`、近重、槽位冲突、升格继承 `visibility`）、以及重新校验全部前置条件与 `expected_vuid` 的落库执行器。
- **Modify** `memhub/search.py`: `recall()` 支持 `pinned=1` 满足当前过滤条件时置顶呈现（不破坏全 `pinned=0` 既有排序与预算约束）。
- **Modify** `memhub/service.py`: 新增 `promote_memory()`（单事务强校验 `expected_vuid` 并强制继承源记忆实时 `visibility`），并挂接只读与编排入口（`wakeup_card`, `context_pack`, `user_card`, `portfolio_ledger`, `distill_pack`, `airdrop_brief`, `preview_import`, `apply_import`）。
- **Modify** `memhub/cli.py`: 新增极简命令 `brief` / `search` / `note`（及可选 `promote`），严格复用隔离 `root` 与只读路径。
- **Modify** `memhub/platforms.py`: 更新 `render_collaboration_rules()`，补充 `portfolio.overview` / `portfolio.metrics` / `portfolio.highlights` 成果证据账本（严禁 AI 编造量化数字）、`global` `slot="user_card"` 个人说明书与 `ACTIVE_BRIEF.md` 5 秒接力约定（保持零数据库访问）。
- **Modify** `memhub/web.py`: 新增只读接口 `GET /api/wakeup`、`GET /api/context-pack`、`GET /api/user-card`、`GET /api/portfolio`、`GET /api/export/distill`、`POST /api/import/preview`（全走 `read_strict()`，零落盘），以及受 Host/Origin/Cookie/CSRF/`active_writes` 保护的写接口 `POST /api/import/apply`、`POST /api/memories/<mid>/promote`、`POST /api/brief/airdrop`（`import/*` 路由放宽请求体上限至 256 KiB，其余路由保持 64 KiB）。
- **Modify** `memhub/web_assets/index.html`, `memhub/web_assets/app.css`, `memhub/web_assets/app.js`: 保持左侧 3 导航与零 `innerHTML`；在浏览页顶部新增单一可折叠唤醒卡/活跃交接条及配套 `<dialog>` 交互（Context Pack + 个人说明书 + 5 秒空投、网页 AI 反哺/待提纯包、成果证据账本、详情页一键升格）。
- **Modify** `README.md`, `docs/USAGE.md`: 补充 Wave 3 功能与极简 CLI 文档。
- **Create** `tests/test_wave3_core.py`, `tests/test_wave3_web.py`: 完整覆盖 Wave 3 全部必测红线与回归边界。

---

### Task 1 (Batch 1): 统一出站脱敏、Context Pack、唤醒卡、反哺导入引擎、5 秒接力与极简 CLI

**Codex Delegation:**
- Tool: `codex_start_task`（`sandbox="workspace-write"`，异步轮询 `codex_task_status`）
- Model / Effort: `gpt-6.3-astra` / `xhigh`（Pro 套餐，`priority` 加速）
- Allowed Scope: `memhub/context_pack.py`, `memhub/importer.py`, `memhub/search.py`, `memhub/service.py`, `memhub/cli.py`, `tests/test_wave3_core.py`
- Forbidden: 不修改 `memhub/schema.sql` / `SCHEMA_VERSION` / `memhub/mcp_server.py` / `memhub/cloud.py` / `memhub/web.py` / `memhub/web_assets/*`；不触碰日常 `data/`、`views/`、`integrations/` 及全局配置。

**Key Requirements & Interfaces:**
1. **`memhub/context_pack.py`**：
   - **共享出站护栏**：
     - `filter_outbound_rows(rows) -> tuple[list[dict], int]`: 仅保留 `row.get("visibility") == "shareable"`，返回 `(filtered, excluded_private_count)`；所有出站 SQL 同时带 `m.visibility = 'shareable'` 双重保险。
     - `redact_outbound_text(text: str) -> tuple[str, dict[str, int]]`: 纯 Python 正则扫描脱敏，准确替换：
       - 私钥块（`-----BEGIN ... PRIVATE KEY-----` 至 `-----END ... PRIVATE KEY-----`）→ `[已脱敏:私钥]`
       - Bearer / Basic 凭证、JWT（三段 `eyJ...`）、常见厂商密钥前缀（`sk-`、`AIza`、`ghp_`、`github_pat_`、`gho_`、`ghu_`、`ghs_`、`xox[baprs]-`、`AKIA`/`ASIA`、`glpat-`）及通用敏感键值赋值（`api_key`/`secret`/`token`/`password`/`passwd`/`access_key`/`private_key`/`client_secret`/`auth_token`）→ `[已脱敏:密钥]`
       - 电子邮箱 → `[已脱敏:邮箱]`
       - 手机号（含 `+86` / `1[3-9]\d{9}` 等）→ `[已脱敏:手机号]`
       - 本机绝对路径（Windows 盘符路径 `C:\...` / `E:/...`、UNC `\\server\share\...`、POSIX `/Users/...` / `/home/...` / `/root/...`）→ `[已脱敏:本机路径]`
       - 不误伤 `mid`、`vuid`（UUID4）、ISO 时间戳与常规代码标识。
     - 每条出站记忆渲染均附带追溯元信息：`mid`、`vuid`、`created_at`、`actor`（及 `scope`/`kind`/`slot`/`rev`）。
   - **唤醒卡与活跃交接条（严格 `db.read_strict()` + `local_state.read_readonly()`）**：
     - `build_wakeup_card(db, local_state, *, scope=None, reference_time=None) -> dict`：返回：
       - `active_handoffs`（所有活跃未过期 `handoff`，按最近更新倒序；选定 `scope` 时同时返回 `scope_handoffs`）
       - `pinned_redlines`（按 `⚠️ 已排除方案与硬红线` 组织，置顶返回 `pinned=1` 活跃记忆，选定 `scope` 时优先当前 `scope` + `global`）
       - `recent_decisions`、`recent_pitfalls`（非置顶近期条目）、`portfolio_summary`（`portfolio.*` 槽位覆盖情况）、`user_card`（`global` `slot="user_card"` 是否存在及 `visibility` 状态）、`available_playbooks`（含 `domain:playbook` 及库中所有 `domain:*` 作用域）。
   - **300 字个人说明书**：
     - `build_user_card(db, *, reference_time=None) -> dict`：严格 `db.read_strict()` 查询 `scope='global' AND slot='user_card' AND archived_at IS NULL`；若存在且 `visibility='shareable'` 则经 `redact_outbound_text()` 输出 Markdown 文本与元信息（`mid`/`vuid`/`created_at`/`actor`/`redactions`）；若为 `private` 则绝不输出正文并标记 `excluded_private=True`。
   - **Context Pack（3 高频预设 + 自由勾选）**：
     - `PRESETS = ("coding", "cold_review", "quick_handoff")`（分别对应：写代码 / 独立冷审 / 快速交接 & 接力棒）。
     - `build_context_pack(db, *, scope=None, preset="coding", include_global=None, include_user_card=None, playbooks=None, include_portfolio=False, max_chars=24000, reference_time=None) -> dict`：
       - 严格 `db.read_strict()`；`pinned=1` 置顶呈现为独立区块 `## ⚠️ 已排除方案与硬红线`；
       - 严格排除全部 `private`（统计 `excluded_private_count`），全部出站文本过 `redact_outbound_text()`（统计 `redactions`）；
       - 支持自由勾选 `include_global`、`include_user_card`、`playbooks`（如 `["domain:playbook"]`）与 `include_portfolio`（附带履历素材包）。
   - **成果证据账本与履历素材包**：
     - 固定槽位常量 `PORTFOLIO_SLOTS = ("portfolio.overview", "portfolio.metrics", "portfolio.highlights")`。
     - `build_portfolio_pack(db, *, scope=None, reference_time=None) -> dict`：严格 `db.read_strict()`，按作用域聚合三类槽位，严格排除 `private` 并过 `redact_outbound_text()`，生成可直接用于简历/面试的 Markdown 素材包（附 `mid`/`vuid`/时间/`actor` 与禁止编造指标提示）。
   - **导出待提纯包**：
     - `build_distill_pack(db, *, scope=None, limit=30, reference_time=None) -> dict`：严格 `db.read_strict()`，导出 `shareable` 活跃记忆并脱敏，附带供网页 AI 输出规范 JSON（含 `mid`/`expected_vuid` 与 `record`/`supersede`/`handoff`/`promote` 模板）的提示词框架。
   - **5 秒免配接力（空投 `.memhub/ACTIVE_BRIEF.md`）**：
     - `airdrop_active_brief(db, target_dir, *, scope=None, preset="quick_handoff", include_global=False, include_user_card=False, playbooks=None, include_portfolio=False, reference_time=None) -> dict`：
       - 用 `normalize_workspace_path(target_dir)` 严格校验目标目录（非法或含符号链接/junction/reparse point 抛 `INVALID_ARGUMENT`）；
       - 渲染同源出站内容（`private` 强制排除 + `redact_outbound_text()` + `⚠️ 已排除方案与硬红线` 置顶）；
       - 校验 `<target_dir>/.memhub` 与 `ACTIVE_BRIEF.md` 均非符号链接/junction/reparse point，同目录临时文件原子替换写入 `.memhub/ACTIVE_BRIEF.md`；
       - 向上查找所属 Git 仓库根（支持 `.git/` 目录与 worktree/submodule `.git` 指针文件 + `commondir`，同样拒绝跨越符号链接），计算相对路径（如 `.memhub/ACTIVE_BRIEF.md` 或 `sub/.memhub/ACTIVE_BRIEF.md`），幂等追加到 `<git_common_dir>/info/exclude`（保留原内容与换行，不重复写入），**绝不修改 `.gitignore` 或任何仓库跟踪文件**。
2. **`memhub/importer.py`**：
   - `parse_import_payload(raw_text_or_obj) -> list[dict]`：支持 `{"items": [...]}`、顶层列表 `[...]`、或包含 ```` ```json ... ``` ```` 围栏块的网页 AI 回复文本；严格拒绝非法 JSON、空列表、未知 action 或过多条数（如上限 50 条防滥用）。
   - `preview_import(db, raw_payload, *, reference_time=None) -> dict`：严格 `db.read_strict()` 零写入！逐项验证 `record`/`supersede`/`handoff`/`promote`：
     - `supersede`：必须查库返回 `current_vuid`、`current_vid`、`current_title`、`current_visibility`；若提供 `expected_vuid` 则检查是否匹配；若未提供则在预览标出当前 `current_vuid` 供确认后携带（apply 时强制必带）。
     - `handoff`：若同 `(scope, 'handoff', task)` 已有活跃条目则返回 `current_vuid` 与冲突预检。
     - `record`：校验字段与活跃槽位冲突；对 `fact`/`pitfall` 复用 `find_near_duplicates()` 标出近似重复候选。
     - `promote`：校验 `source_mid` 存在且未归档、`target_scope` 为 `"global"` 或 `"domain:*"`（且非空、合法单行）、返回源记忆当前 `current_vuid` 与 `current_visibility`，明确计算 `effective_visibility = source_row["visibility"]`；若输入企图将 `private` 设为 `shareable`，添加明确警告并在输出中强制锁定 `effective_visibility="private"`。
   - `apply_import(service, items) -> dict`：逐条重新校验前置条件（不信任任何预览结果）：
     - `supersede` / `promote` 强制要求合法 UUID4 `expected_vuid`；已存在活跃槽位的 `handoff` 亦强制校验 `expected_vuid`；
     - `promote` 调用 `service.promote_memory(...)`，在写锁事务内复核 `expected_vuid` 并强制继承源记忆实时 `visibility`；
     - 返回逐条执行结果（含新建/更新后的 `mid`/`vid`/`vuid`/`visibility` 或明确错误码，如 `VERSION_CONFLICT`、`SLOT_CONFLICT`、`NEAR_DUPLICATE`）。
3. **`memhub/search.py`**：
   - `recall()`：当存在满足当前 `_filters(...)` 的 `pinned=1` 活跃记忆时，确保其在召回结果中置顶（即使有非空 `query`，同作用域满足过滤条件的 `pinned=1` 硬红线也会被纳入并排在非置顶结果之前；无 `pinned=1` 时排序与分数与基线 100% 一致，且严格受预算 `budget.pack()` 约束）。
4. **`memhub/service.py`**：
   - 新增 `promote_memory(self, source_mid, expected_vuid, target_scope, *, kind=None, slot=None, title=None, body=None, tags=None, importance=None, pinned=None, actor="user", reason=None, archive_source=False, request_id=None, sync=True) -> dict`：
     - 校验 `expected_vuid` 为合法 UUID4、`target_scope` 为 `"global"` 或 `"domain:*"`（`is_reserved_scope(target_scope)`）；
     - 在单一 `self.db.write()` 事务内读取源记忆当前版本：校验存在、未归档、`current.vuid == expected_vuid`（否则抛 `VERSION_CONFLICT`），**强制设置 `visibility = source_row["visibility"]`**，写入目标作用域新记忆（`tags` 自动保留并可补充来源信息，`slot` 撞槽抛 `SLOT_CONFLICT`），可选同事务归档源记忆（`archive_source=True`）；释放 `write.lock` 后按 `sync` 刷新 Markdown。
   - 挂接 `wakeup_card`、`user_card`、`context_pack`、`portfolio_ledger`、`distill_pack`、`airdrop_brief`、`preview_import`、`apply_import`。
5. **`memhub/cli.py`**：
   - `hub.py brief`：支持 `--scope`、`--workspace-path`、`--preset`、`--write <dir>`、`--global`/`--no-global`、`--user-card`/`--no-user-card`、`--playbook`、`--portfolio`、`--json`（不传 `--write` 时纯只读 `read_strict()` 零落盘）。
   - `hub.py search <query>`：支持 `--scope`、`--workspace-path`、`--kind`、`--actor`、`--status`、`--limit`、`--json`（纯只读 `read_strict()`）。
   - `hub.py note <title> [body]`：支持 `--body`、`--scope`、`--workspace-path`、`--kind`（默认 `fact`）、`--slot`、`--tag`、`--visibility`、`--pinned`、`--actor`、`--force`、`--json`。

**Verification (after Task 1):**
- Run: `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest tests.test_wave3_core -v`
- Run full regression: `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest discover -s tests -p "test_*.py"`

---

### Task 2 (Batch 2): Web API、克制管理台 UI、协作规则模板与文档

**Codex Delegation:**
- Tool: `codex_start_task`（`sandbox="workspace-write"`，异步轮询 `codex_task_status`）
- Model / Effort: `gpt-6.3-astra` / `xhigh`（Pro 套餐，`priority` 加速）
- Allowed Scope: `memhub/platforms.py`, `memhub/web.py`, `memhub/web_assets/index.html`, `memhub/web_assets/app.css`, `memhub/web_assets/app.js`, `README.md`, `docs/USAGE.md`, `tests/test_wave3_web.py`（如确需兼容断言最小修改 `tests/test_web_and_platforms.py`）
- Forbidden: 严禁新增第 4 个左侧主导航；严禁在前端使用 `innerHTML` / `outerHTML` / `insertAdjacentHTML`；严禁修改 `memhub/mcp_server.py`（保持精确 7 工具）；严禁让平台接口打开数据库；严禁触碰日常数据与全局配置。

**Key Requirements:**
1. **`memhub/platforms.py`**：
   - 更新 `render_collaboration_rules()`：补充成果证据账本（`portfolio.overview` / `portfolio.metrics` / `portfolio.highlights`，**严禁 AI 编造量化数字**）、`global` `slot="user_card"` 个人说明书、`pinned=1` 硬红线与 `.memhub/ACTIVE_BRIEF.md` / `hub.py brief` 5 秒接力说明；继续保持零数据库接触。
2. **`memhub/web.py`**：
   - 全部只读路由严格走 `db.read_strict()` + `local_state.read_readonly()`（空闲 WAL 冷启动零落盘）：
     - `GET /api/wakeup`（可选 `?scope=...`）
     - `GET /api/context-pack`（`?scope=...&preset=...&include_global=...&include_user_card=...&playbook=...&include_portfolio=...`）
     - `GET /api/user-card`
     - `GET /api/portfolio`（可选 `?scope=...`）
     - `GET /api/export/distill`（可选 `?scope=...&limit=...`）
     - `POST /api/import/preview`（受 Host/Origin/Cookie/CSRF 校验，**绝不写 DB/文件**，走 `db.read_strict()`，允许最大 256 KiB 请求体）
   - 全部写路由严格受 Host + Origin + Cookie + CSRF + `active_writes` 保护：
     - `POST /api/import/apply`（允许最大 256 KiB 请求体，重新校验全部前置条件与 `expected_vuid`，`promote` 强制继承原 `visibility`）
     - `POST /api/memories/<mid>/promote`（必传 `expected_vuid` 与 `target_scope`，调用 `hub.promote_memory()`）
     - `POST /api/brief/airdrop`（校验 `target_dir` 与参数，调用 `hub.airdrop_brief()`）
   - 保持既有路由 64 KiB 请求体限制不变。
3. **前端管理台（`index.html`, `app.css`, `app.js`）**：
   - 左侧严格保持 **3 个主导航**（`记忆浏览` / `同步与备份` / `平台接入`）。
   - `#browse` 顶部仅放单一可折叠 `<details id="wakeupCard" class="card">`：
     - 折叠摘要行显示「手头在忙什么」活跃交接条（可点击定位对应作用域/条目）+ 展开切换「30 秒项目唤醒卡」；
     - 展开后展示 `⚠️ 已排除方案与硬红线`（`pinned=1` 置顶）、活跃交接、近期决策/避坑、成果证据摘要，以及 3 个克制的弹窗入口按钮：「Context Pack / 5 秒接力」「网页 AI 反哺」「成果证据账本」。
   - 「Context Pack / 5 秒接力」弹窗：顶部常驻「一键复制 300 字个人说明书」按钮；3 个预设单选/切换（写代码 / 独立冷审 / 快速交接 & 接力棒）+ 自由勾选（含 `global` 开关、`domain:playbook` 工作流下拉、履历素材包复选框）+ 实时显示 `private` 排除数与正则脱敏计数 + 预览文本与一键复制 + 「5 秒空投 `.memhub/ACTIVE_BRIEF.md`」目标目录输入与提交。
   - 「网页 AI 反哺」弹窗：支持一键生成并复制「待提纯包」；粘贴网页 AI 输出 → 「预览校验」（`POST /api/import/preview`）→ 列表展示每项校验状态、当前 `vuid`、警告与 `effective_visibility`、可勾选条目 → 「确认入库」（`POST /api/import/apply`）。
   - 「成果证据账本」弹窗：按作用域分组呈现 `portfolio.overview` / `portfolio.metrics` / `portfolio.highlights`，醒目注明严禁 AI 编造量化数字，支持一键复制履历素材包。
   - 详情卡 `#reader`：在既有治理按钮旁新增「升格经验」按钮（弹出 `<dialog>` 选择目标 `global` / `domain:playbook` / 自定义 `domain:*`，明确展示将继承原 `visibility`，携带 `expected_vuid` 提交）。
   - 全程零 `innerHTML` / `outerHTML` / `insertAdjacentHTML`，所有 DOM 构建使用 `document.createElement` / `textContent` / `replaceChildren`。
4. **文档更新**：同步更新 `README.md` 与 `docs/USAGE.md`。

**Verification (after Task 2):**
- Run: `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest tests.test_wave3_web tests.test_web_and_platforms -v`

---

### Task 3: 全新独立只读 Codex 双轴二审、定点修复、全量回归与 Wave 3 本地提交

**Steps:**
- [ ] 开启**全新独立只读 Codex 线程**（`codex_start_task`，`sandbox="read-only"`，`gpt-6.3-astra` + `max`，Pro `priority`），围绕双轴做工程审查：
  - 轴 1（目标与边界合规）：核对 Master Spec Wave 3 全部要求与必测清单（全出站 `private` 排除与脱敏一致性、`ACTIVE_BRIEF.md` 写入 `.git/info/exclude` 不污染仓库、`import/preview` 严格只读、`import/apply` 二次强校验 `expected_vuid`、`promote` 继承 `private`、`pinned=1` 置顶、3 主导航、零 `innerHTML`、MCP 精确 7 工具、`hub.py brief/search/note`）。
  - 轴 2（工程健康）：并发与锁序、TOCTOU 窗口、Windows 符号链接/junction/reparse-point 防护、Git worktree/子目录 `info/exclude` 边界、空闲 WAL 冷启动零落盘、正则误伤或漏脱敏、测试覆盖有效性。
- [ ] 主智能体逐条核实二审线索（过滤误报），复用原实现线程定点修复必改项并补齐回归测试。
- [ ] 主智能体本机独立跑通全量 `unittest`、`git diff --check`，核实无残留 `.test-*` 与日常数据零污染后，执行 Wave 3 本地 `git commit`。
