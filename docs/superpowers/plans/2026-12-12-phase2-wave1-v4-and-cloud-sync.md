# MemHub Phase 2 Wave 1 实施计划：Schema v4 底座与不可变云盘双机同步引擎

**Goal:** 完成第二阶段总蓝图（定稿 v2.0）的 Wave 1 交付——将数据库安全平滑升级至 `SCHEMA_VERSION = 4`（含 `vuid` 全局版本链、归档/置顶/隐私元数据、整数 `change_seq` 触发器与常驻旧进程 `SCHEMA_MISMATCH` 守卫），构建纯标准库、面向 Google Drive 流式盘安全的不可变快照与双机合并引擎（`memhub/cloud.py` + CLI），并将云同步与双栏冲突裁决克制地集成进桌面管理台「同步与备份」页。

**Architecture:**
- **存储与迁移层（`schema.sql` / `db.py` / `models.py`）**：独立迁移连接在事务外关闭并断言 `foreign_keys=0`，`src.backup()` 留 `.v3.bak`，采用“新建 `*_v4` → 显式拷贝 → 删旧表 → 改名”重建顺序防止外键改写；所有写入口强制校验 `PRAGMA user_version == SCHEMA_VERSION`。
- **服务与本机状态层（`local_state.py` 或 `cloud.py` 内聚、`service.py` / `search.py` / `sync.py` / `cli.py`）**：引入永不跨机同步的 `data/local_state.json`（稳定 `device_id`、云盘同步水位、本机路径映射占位）；`Service` 支持归档/置顶/隐私、`vuid`/`expected_vuid`、以及 `export-jsonl`/`import-jsonl` 无共同祖先逃生口；`doctor` 放宽至 Python ≥ 3.12 / SQLite ≥ 3.45。
- **不可变云盘引擎（`memhub/cloud.py`）**：严禁在 `cloud_dir` 建 `.tmp`；所有备份、清洗、校验、打包在本地 `%TEMP%` 完成；伴随 `.manifest.json` 避免流式盘误下载整包；`push` 永远允许（带 `has_open_conflicts` 标记），`pull` 严守 `sync.lock → write.lock` 锁序、远端为底重放本地版本链（仅落 `version_fork` / `slot_collision` 两类真冲突 + 元数据确定性 LWW 写 `merge_log`），通过 `merged_conn.backup(live_conn)` 在 Windows 句柄占用下原地安全覆写并重刷 `views/` 清理残影。
- **管理台集成（`memhub/web.py` / `memhub/web_assets/*`）**：严格保持左侧 3 导航（`记忆浏览` / `同步与备份` / `平台接入`），在「同步与备份」页整合距上次备份天数、诚实同步状态、Push/Pull/配置与 `version_fork`/`slot_collision` 四裁决双栏视图。

**Tech Stack:** Python 3.12+ 标准库（`sqlite3`, `zipfile`, `hashlib`, `uuid`, `tempfile`, `shutil`, `json`, `threading`, `http.server`）、官方 `mcp==2.3.0`（仅限协议适配器）、原生 HTML5 / CSS3 / ES2020（零外部依赖）。

**Spec:** `docs/superpowers/specs/2026-12-12-phase2-personal-ai-hub-master-spec.md`

## Global Constraints

- 仅使用 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8` 运行 CLI、测试与验收；禁止安装/升级依赖，禁止修改项目外全局配置（`~/.gemini` / `~/.codex` 等）。
- 严格遵守 `AGENTS.md` 锁序：**严禁在 `write.lock` 内等待 `sync.lock`**；Pull 全程按 `sync.lock → write.lock` 持锁并在同一 `sync.lock` 内完成 `views/` 脏检、DB 替换与视图重刷。
- 绝不在 `cloud_dir` 内创建 `.tmp` 文件；只读查询与 `heads/<device_id>.json` 自愈只读 `.manifest.json`，绝不打开或下载 `.zip`。
- 推送同步基准一律采用冻结的 `manifest.change_seq`，严禁读取实时 `db.change_seq`。
- 所有测试与验证仅在项目内 `.test-*` 独立隔离临时根执行（含模拟云盘目录 `.test-*/cloud`），交付前清理临时目录，绝不触碰日常 `data/`、`views/`、`integrations/`。

---

### Task 1: Schema `v4`、`v3 -> v4` 安全迁移与旧进程守卫

**Files:**
- Modify: `memhub/schema.sql`
- Modify: `memhub/db.py`
- Modify: `memhub/models.py`
- Test: `tests/test_v4_migration.py`（新建）

**Key Requirements:**
1. `SCHEMA_VERSION = 4`；`schema.sql` 完整定义 `v4` 表结构、约束、索引、视图与触发器：
   - `memory`：新增 `archived_at TEXT`、`visibility TEXT NOT NULL DEFAULT 'shareable' CHECK(visibility IN ('shareable','private'))`、`pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0,1))`、`meta_updated_at TEXT NOT NULL`、`meta_device TEXT NOT NULL`；移除表级 `UNIQUE(scope, kind, slot)`，改建部分唯一索引 `memory_active_slot ON memory(scope, kind, slot) WHERE archived_at IS NULL`。
   - `version`：新增 `vuid TEXT NOT NULL UNIQUE`、`parent_vuid TEXT`、`origin_device TEXT NOT NULL`；完整防断链 `CHECK((rev=1)=(supersedes IS NULL))`、`CHECK((rev=1)=(parent_vuid IS NULL))`、`CHECK(supersedes IS NULL OR supersedes <> vid)`、`CHECK(parent_vuid IS NULL OR parent_vuid <> vuid)`；`version_parent` 触发器同时校验 `mid`、`rev+1` 与 `vuid = NEW.parent_vuid`。
   - 新增三张 `STRICT` 表：`hub_meta`（初始化 `('change_seq', 0, NULL)`）、`scope_meta`、`sync_conflict`（含 `sync_conflict_open_fp` 局部唯一索引，仅允许 `version_fork` / `slot_collision` 与 4 种裁决）。
   - `change_seq` 自动递增触发器覆盖 `memory` / `version` / `scope_meta` / `sync_conflict` 的 `INSERT`/`UPDATE`/`DELETE`，更新 `hub_meta` 自身绝不递增 `change_seq`。
2. `Database.initialize()` 独立连接迁移：
   - 持有 `write.lock`；若 `user_version == 0` 直接新建 `v4`；若 `user_version in (1, 2)` 先升 `v3` 再执行 `v3 -> v4`。
   - `v3 -> v4` 严格按规格 §2.1：
     1. 通过 `src.backup(bak_conn)` 写入一致性保护备份 `data/hub.sqlite3.v3.bak`（绝不直接文件复制）；
     2. 打开独立迁移连接（未开事务），在事务外执行 `PRAGMA foreign_keys = OFF` 并读取断言 `== 0`；
     3. 开启 `BEGIN IMMEDIATE`：`DROP VIEW current_version` → 建 `memory_v4`/`version_v4`/`_vuid_map` → 为存量 `version` 生成 UUID4 `vuid` → 显式拷贝 `memory` 与按 `vid ASC` 保留原 `vid` 拷贝 `version`（`origin_device='legacy'`，`meta_device='legacy'`）→ `DROP TABLE version; DROP TABLE memory;` → `ALTER TABLE ... RENAME TO ...` → `DROP TABLE _vuid_map` → 创建新表/视图/索引/触发器；
     4. 事务内强制 `PRAGMA foreign_key_check` 与 `PRAGMA integrity_check`，失败立刻 `ROLLBACK`（`.v3.bak` 完好）；设 `PRAGMA user_version = 4` 并 `COMMIT`；
     5. 事务外执行 `PRAGMA foreign_keys = ON`，读取断言 `== 1` 并做最终 `foreign_key_check`。
3. `Database.write()` 写入口强制校验 `PRAGMA user_version == SCHEMA_VERSION`，不匹配立刻抛出 `HubError("SCHEMA_MISMATCH", "数据库架构已升级，请重启本客户端的 MemHub MCP 进程")`。

---

### Task 2: 本机状态、`Service` 扩展、`doctor` 放宽与 JSONL 逃生口

**Files:**
- Create: `memhub/local_state.py`（或在 `memhub/cloud.py` 前置抽离，确保 `service.py` 可无循环依赖读取稳定 `device_id`）
- Modify: `memhub/service.py`
- Modify: `memhub/search.py`
- Modify: `memhub/sync.py`
- Modify: `memhub/cli.py`
- Test: `tests/test_v4_migration.py`, `tests/test_interfaces.py`（更新兼容断言）

**Key Requirements:**
1. `data/local_state.json`（永不跨机同步，原子写 + 独立锁）：保存 `device_id`（稳定 UUID4）、`cloud_dir`、`base_snapshot_id`、`synced_change_seq`、`synced_platforms_hash`、`path_to_scope`、`dir_hints`、`last_push`、`last_auto_push_at`、`last_auto_skip_reason`、`catalog_sources`。
2. `Service` 扩展（保持既有 89 项测试与外部契约向后兼容）：
   - 写版本自动填充 `vuid`（UUID4）、`parent_vuid`、`origin_device`；建记忆自动填充 `meta_updated_at`、`meta_device`、可选 `visibility`（默认 `'shareable'`）、`pinned`（默认 `0`）。
   - `supersede()` / `handoff()` 接受可选 `expected_vuid`，传入时与当前 `vuid` 强校验（不匹配抛 `VERSION_CONFLICT`）。
   - 新增元数据治理方法：`set_archived(mid, archived)`（归档释放槽位、恢复时撞槽抛 `SLOT_CONFLICT`）、`set_pinned(mid, pinned)`、`set_visibility(mid, visibility)`，统一更新 `(meta_updated_at, meta_device)` 并保持检索/Markdown 一致。
   - `recall()` / `browse()` 默认过滤 `archived_at IS NULL`（`browse()` 支持 `include_archived=False` 可选开关），输出包含 `vuid`/`parent_vuid`/`origin_device`/`archived_at`/`visibility`/`pinned`。
   - `verify()` 扩展核查 `vuid`/`parent_vuid` 链一致性、`change_seq` 整数合法性、外键与完整性。
3. `doctor` 放宽为 Python ≥ 3.12（`sys.version_info >= (3, 12)`）与 SQLite ≥ 3.45（`sqlite3.sqlite_version_info >= (3, 45, 0)`）。
4. `hub.py export-jsonl` / `hub.py import-jsonl` 逃生命令：导出当前版本与元数据为 UTF-8 JSONL，并支持将无共同祖先的独立历史库安全合入目标库（生成新 `mid`/`vuid`、优雅处理槽位冲突并刷新 FTS/views）。

---

### Task 3: 不可变云盘快照与双机合并引擎（`memhub/cloud.py` + CLI）

**Files:**
- Create: `memhub/cloud.py`
- Modify: `memhub/sync.py`（提供在 `sync.lock` 内重刷全部受管 `views/` 与清理旧 Scope 残影的辅助方法）
- Modify: `memhub/cli.py`（接入 `cloud config|status|push|pull|auto-push|conflicts|reconfig|schedule`）
- Test: `tests/test_cloud.py`（新建）

**Key Requirements:**
1. **目录与伴随清单**：`<cloud_dir>\snapshots\<id>.zip` + `<id>.manifest.json`、`<cloud_dir>\heads\<device_id>.json`。严禁在 `cloud_dir` 建 `.tmp`；`status` 与 `heads/<device_id>.json` 自愈只读 `.manifest.json`，零 `.zip` 读取；扫描 `* (1).*` 冲突副本触发警报。
2. **ZIP 内容**：`snapshot.sqlite3`（经 `backup()` 到 `%TEMP%`，清空 `md_*`/`request_log` 与 `hub_meta` 中 `pending_push`/`pending_merge_parents`，保留 `sync_conflict`，执行 `journal_mode=DELETE; VACUUM; foreign_key_check; integrity_check`）、`platforms.json`（若存在）、`memories_latest.jsonl`、`manifest.json`（含 `format_version=1, schema_version=4, change_seq, has_open_conflicts, db_sha256` 等）。
3. **Push 崩溃安全与规则**：
   - 有未决 `md_conflict` 或 `sync_conflict` 仍允许推送，标注 `has_open_conflicts=true`；
   - 同步水位永远使用冻结的 `manifest.change_seq`；
   - 5 个故障注入点覆盖：`pending_push` 落库 → 拷 `.zip` → 写 `.manifest.json` → 写 `heads/` → 核验并更新 `local_state.json` → 清理 `pending_push`/`pending_merge_parents`；重启幂等续完；
   - 状态如实返回「已写入本地云盘目录，待 Google Drive 同步」与 `days_since_last_push`。
4. **Auto-Push 节流**：本机单实例锁；默认空闲 ≥ 10 分钟且距上次自动推送 ≥ 1 小时、有未备份变更且 `cloud_dir` 可写时静默追加快照（绝不自动 Pull 或覆写他机头指针）。配套 `cloud schedule`（安全生成/配置定时任务，支持 `--dry-run` 便于隔离测试）与 `cloud reconfig`（新机重配命令，绝不越界写全局配置）。
5. **Pull 与双机合并**：
   - 严格持锁顺序：`sync.lock` → 同锁内校验 `views/` 无手改且无未决 `md_conflict`/`sync_conflict` → 校验远端 `schema_version == 4`、`has_open_conflicts == false`、无 `* (1).*`、`.zip` SHA-256 完整 → 按需先推本地检查点 → 在 `%TEMP%` 构造目标库 → 持 `write.lock` 二次核对本地 `change_seq` 未被并发写推进、生成 `data/backups/hub.sqlite3.pre_pull.bak`（via `backup()`）、执行 `merged_conn.backup(live_conn)` 原地覆写并清本机 `md_*`/`request_log`、合并 `platforms.json`（冲突备份 `platforms.conflict.<ts>.json`）→ 释放 `write.lock`（保持 `sync.lock`）→ 重刷 `views/`/`INDEX.md` 并清理旧 Scope 受管 `.md` 残影（被占用入 `md_outbox`，绝不回滚 DB）→ 更新 `local_state.json`。
   - 分叉合并逻辑：以远端 `snapshot.sqlite3` 为底本重放本地增量；导入新 `memory` 前按 `scope_meta.aliases` 归一化；无分叉沿 `parent_vuid` 接入；同 `parent_vuid` 分叉写 `sync_conflict(version_fork)`；活跃槽位冲突写 `sync_conflict(slot_collision)`；`fingerprint` 不含快照 ID 保证 100% 幂等；可变元数据按 `(meta_updated_at, meta_device)` 确定性 LWW 并落可读 `data/backups/merge_log.<ts>.json`；`scope_meta.aliases_json` 取并集；设 `change_seq = max + 1`、`pending_merge_parents = [remote_id, local_id]`、重建 FTS5 并通过外键与完整性检查。
6. **双类冲突四裁决**：完整实现 `version_fork` 与 `slot_collision` 的 `keep_remote` / `keep_local` / `merged` / `archive_both`（含同事务归档远端释放唯一索引、`archive_both` 双 `mid` 均真实入库且归档）。

---

### Task 4: 管理台「同步与备份」页集成与文档更新

**Files:**
- Modify: `memhub/web.py`
- Modify: `memhub/web_assets/index.html`
- Modify: `memhub/web_assets/app.css`
- Modify: `memhub/web_assets/app.js`
- Modify: `README.md`
- Modify: `docs/USAGE.md`
- Test: `tests/test_web_and_platforms.py`（或新增 `tests/test_cloud_web.py`）

**Key Requirements:**
1. 保持左侧 **3 个主导航**，第二导航展示为「同步与备份」，整合 Markdown 同步与云盘快照同步。
2. Web API 严格遵循只读/写隔离与 Host/Origin/Cookie/CSRF/`active_writes` 保护：
   - `GET /api/cloud/status`（严格只读 `mode=ro` + `.manifest.json`，绝不写文件、绝不读 `.zip`）
   - `GET /api/cloud/conflicts`（严格只读 `mode=ro`）
   - `POST /api/cloud/config`、`POST /api/cloud/push`、`POST /api/cloud/pull`、`POST /api/cloud/conflicts/<id>/resolve`
3. 前端零 `innerHTML`，展示「距上次成功备份 N 天」、诚实状态文案、Push/Pull/配置操作、以及 `version_fork` / `slot_collision` 双栏对比与四裁决交互。
4. 更新 `README.md` 与 `docs/USAGE.md` 的 Wave 1 使用说明（含隐私边界说明与云盘命令示例）。

---

### Task 5: 独立工程二审、定点修复与全量验收

**Steps:**
- [ ] 使用全新独立 Codex 只读线程对 Wave 1 全部新增与改动文件做工程正确性、锁序、迁移安全性、状态机恢复与边界复核。
- [ ] 复用实现线程对二审发现的必改问题定点修复并补回归测试。
- [ ] Antigravity 本机运行全量 `unittest`、`git diff --check`、检查 `changed_files` 范围与 `.test-*` 临时目录清理，确认 0 失败、未触碰日常数据与全局配置。
