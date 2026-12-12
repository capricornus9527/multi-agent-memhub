# MemHub 第二阶段总蓝图：个人 AI 记忆与数字资产中枢（定稿 v2.0）

- **日期**：2026-12-12
- **状态**：已通过 **ChatGPT + Gemini + Claude Opus 5.5** 三方独立冷审并完成瘦身定稿，可开新会话直接进入 Wave 1 实施
- **基线提交**：`5dbc0a3`（`SCHEMA_VERSION = 3`，89 项测试通过）

---

## 一、产品定位与硬性约束

### 1.1 长期定位（5～10 年）
纯 Windows 电脑端主力使用的 **「个人 AI 记忆与数字资产中枢」**：
- **换模型，不换记忆**：Antigravity（总驾驶）、Codex（代码与重活）、WorkBuddy（额度替补）、DSH / 未来新平台、网页版 GPT / Gemini / Claude 围绕同一份个人记忆与项目上下文无缝接力。
- **平时顺手沉淀，未来随时复用**：沉淀硬红线避坑、项目交接、个人工作流（`domain:playbook`）与真实成果证据，方便写简历、面试和跨月捡起旧项目。
- **原文件留在专业软件**：账号密码彻底剥离出 MemHub（不进 AI 记忆库）；外部资料索引与桌面收件口整理放到 **Wave 4**，待前三波稳定后再推进。

### 1.2 硬性工程与界面边界
1. **零重依赖**：核心与 Web 仅用 Python 3.12+ 标准库（官方 `mcp` SDK 仅限协议层），零向量库、零前端构建链、零云端服务、零外网资源；不改全局配置（严守 `AGENTS.md`）。
2. **界面克制**：桌面管理台严格保持 **左侧 3 个主导航**（`记忆浏览` / `同步与备份` / `平台接入`），按波次严控单页交互密度，不做 Web 富文本编辑器（人工改正文仍走 `views/` 双向 Markdown）。
3. **Google Drive 流式盘（`G:\`）边界**：严禁把活跃 SQLite 放进同步盘，严禁在 `G:\` 创建 `.tmp`，严禁将本地盘存在文件等同于云端已上传；每个快照旁放独立小文件 `.manifest.json`，只读查询绝不触发流式盘下载整包 `.zip`。
4. **隐私两级（`shareable` / `private`）**：
   - `private` 本机 MCP 可读、私有云盘快照正常备份换机、**所有外发出站口（Context Pack、个人说明书、履历素材包、`ACTIVE_BRIEF.md`）一律强制排除**，并过同一套纯 Python 正则敏感扫描（密钥/邮箱手机号/本机绝对路径）；
   - 文档与 UI 明确注明：`private` 仅禁对外出站，不代表本机接入的云端模型服务商不可见。
5. **明确不做**：每日 `Pending` 审批收件箱、手工因果图谱、十年足迹常驻大屏、传统表单速记、决策回访状态、账号密码入库、通用多机复杂 DAG/LCA 求解器。

---

## 二、Schema `v4` 与安全迁移（修正全部 P0 底层隐患）

### 2.1 `v3 -> v4` 安全迁移规范（独立迁移连接）
- **独立连接与 `PRAGMA` 顺序**（规避现有 `Database.write()` 强制 `foreign_keys=ON` + `BEGIN IMMEDIATE` 的冲突，以及 SQLite 事务内切换 `foreign_keys` 为 no-op 的陷阱）：
  1. 持有 `write.lock` 后，先用 **`src.backup(bak_conn)`** 生成一致性保护备份 `data/hub.sqlite3.v3.bak`（绝不直接复制文件）；
  2. 打开独立迁移连接（未开启事务），在**事务外**执行 `PRAGMA foreign_keys = OFF`，**读取并断言返回值为 `0`**；
  3. 开启迁移事务，严格按以下顺序重建（**严禁先把旧表 `RENAME TO *_old`**，防止 SQLite 3.26+ 自动把 `md_*` 外键改写指向旧表名）：
     - 先 `DROP VIEW current_version`；
     - 创建新表 `memory_v4`、`version_v4` 及临时映射表 `_vuid_map(vid INTEGER PRIMARY KEY, vuid TEXT NOT NULL)`，一次性为存量 `version` 生成全部 `vuid` 写入 `_vuid_map`；
     - 显式拷贝 `memory` 至 `memory_v4`；按 `vid ASC` 显式保留原 `vid` 拷贝 `version` 至 `version_v4`（连接 `_vuid_map` 同步填入 `vuid` 与 `parent_vuid`，`origin_device` 统一填 `'legacy'`）；
     - `DROP TABLE version; DROP TABLE memory;` → `ALTER TABLE memory_v4 RENAME TO memory; ALTER TABLE version_v4 RENAME TO version;` → `DROP TABLE _vuid_map;`；
     - 创建新表 `hub_meta`、`scope_meta`、`sync_conflict` 及 `current_version` 视图、索引、`version_parent` 触发器、`version_immutable_*` 触发器与 `change_seq` 自增触发器；
  4. 事务内强制 `PRAGMA foreign_key_check` 与 `PRAGMA integrity_check`（异常立刻 `ROLLBACK`，原 `.v3.bak` 完好）；写入 `PRAGMA user_version = 4` 并 `COMMIT`；
  5. **事务外**执行 `PRAGMA foreign_keys = ON`，**读取并断言返回值为 `1`** 并做最终外键复核。
- **常驻旧 MCP 进程防护**：
  - `Database.write()` 与写事务入口强制校验 `PRAGMA user_version == SCHEMA_VERSION`，不匹配立刻抛出 `HubError("SCHEMA_MISMATCH", "数据库架构已升级，请重启本客户端的 MemHub MCP 进程")`；
  - `manifest.schema_version` 必须与本地 `SCHEMA_VERSION` 完全一致才允许 Pull 或合并。

### 2.2 表结构定义（相对 `v3`）
1. **`memory` 表（重建）**：
   - 新增列：
     - `archived_at TEXT`
     - `visibility TEXT NOT NULL DEFAULT 'shareable' CHECK(visibility IN ('shareable','private'))`
     - `pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1))`
     - `meta_updated_at TEXT NOT NULL`（记录最近一次元数据变更的 UTC 时间，用于元数据确定性 LWW 合并）
     - `meta_device TEXT NOT NULL`（配合 `meta_updated_at` 做 `(meta_updated_at, meta_device)` 确定性决胜）
   - 移除表级 `UNIQUE(scope, kind, slot)`，改建部分唯一索引（归档即释放槽位）：
     `CREATE UNIQUE INDEX IF NOT EXISTS memory_active_slot ON memory(scope, kind, slot) WHERE archived_at IS NULL;`
2. **`version` 表（重建）**：
   - 新增列：`vuid TEXT NOT NULL UNIQUE`（UUID4）、`parent_vuid TEXT`、`origin_device TEXT NOT NULL`。
   - 完整防断链约束：`CHECK((rev=1)=(supersedes IS NULL))`、`CHECK((rev=1)=(parent_vuid IS NULL))`、`CHECK(supersedes IS NULL OR supersedes <> vid)`、`CHECK(parent_vuid IS NULL OR parent_vuid <> vuid)`；`version_parent` 触发器校验 `mid`、`rev+1` 与 `vuid = NEW.parent_vuid`。
3. **三张轻量共享新表**：
   - **`hub_meta(key TEXT PRIMARY KEY NOT NULL, int_val INTEGER, text_val TEXT) STRICT`**：
     - `change_seq` 存 `int_val INTEGER`（杜绝文本比较 `'10' < '9'`！），由 `version`/`memory`/`scope_meta`/`sync_conflict` 变更触发器自动 `int_val = int_val + 1`，覆盖所有写路径（含 Markdown 导入、合并与裁决）；更新 `hub_meta` 自身（如 `pending_push` / `pending_merge_parents`）不递增 `change_seq`。
   - **`scope_meta(scope TEXT PRIMARY KEY NOT NULL, display_name TEXT NOT NULL DEFAULT '', aliases_json TEXT NOT NULL DEFAULT '[]', updated_at TEXT NOT NULL, updated_device TEXT NOT NULL) STRICT`**（`dir_hints` 属本机路径属性，移出共享表至 `local_state.json`）。
   - **`sync_conflict`（大幅瘦身：首版仅聚焦 `version_fork` 与 `slot_collision` 两类真冲突！）**：
     ```sql
     CREATE TABLE IF NOT EXISTS sync_conflict(
         id INTEGER PRIMARY KEY,
         fingerprint TEXT NOT NULL,
         entity_type TEXT NOT NULL CHECK(entity_type IN ('version_fork','slot_collision')),
         entity_key TEXT NOT NULL,
         local_json TEXT NOT NULL,
         remote_json TEXT NOT NULL,
         created_at TEXT NOT NULL,
         resolved_at TEXT,
         resolution TEXT CHECK(resolution IS NULL OR resolution IN (
             'keep_remote','keep_local','merged','archive_both'
         ))
     ) STRICT;
     CREATE UNIQUE INDEX IF NOT EXISTS sync_conflict_open_fp
         ON sync_conflict(fingerprint) WHERE resolved_at IS NULL;
     ```
     - `fingerprint` **绝不含快照 ID**：由 `sha256(compact([entity_type, entity_key, sorted([sig_a, sig_b])]))` 计算（`sig` 取对应分支头 `vuid` 与关键字段哈希），确保反复推送检查点或重跑合并 100% 幂等。
4. **本机私有状态 `data/local_state.json`（永不跨机同步）**：
   - `device_id`（稳定 UUID4）、`cloud_dir`、`base_snapshot_id`、`synced_change_seq`、`synced_platforms_hash`、`path_to_scope`、`dir_hints`、`last_push`（含时间，状态卡显示「距上次成功备份 N 天」）、`last_auto_push_at`、`last_auto_skip_reason`、`catalog_sources`（Wave 4）。

---

## 三、极简可靠的不可变云盘快照与双机合并（`memhub/cloud.py`）

> **瘦身核心决策（采纳 Claude Opus 5.5 降复杂建议）**：单人双机场景放弃复杂通用 DAG/LCA/criss-cross 求解器与 20 种冲突组合！
> - **版本链合并**：天然基于 `(mid, vuid, parent_vuid)` 取并集，仅在“同一 `parent_vuid` 长出两个子版本（`version_fork`）”或“两不同 `mid` 抢占同一活跃 `(scope, kind, slot)`（`slot_collision`）”时落入 `sync_conflict`。
> - **可变元数据合并（`scope` / `archived_at` / `visibility` / `pinned` / `scope_meta.display_name`）**：采用确定性 LWW（按 `(meta_updated_at, meta_device)` 决胜，并写入本地可读合并日志 `data/backups/merge_log.<ts>.json` 随时可手动切回），`scope_meta.aliases_json` 自动取并集，彻底省掉 LCA 依赖！

### 3.1 云盘目录与伴随清单（防流式盘误下载整包）
```text
<cloud_dir>\
├── snapshots\
│   ├── <snapshot_id>.zip            # 不可变快照包
│   └── <snapshot_id>.manifest.json  # 同名不可变小文件（几百字节，status 与自愈只读它，不下载 .zip）
└── heads\
    ├── <device_A_id>.json           # 仅 A 机写入（记录 snapshot_id、parent_snapshot_ids、base_snapshot_id、zip_sha256）
    └── <device_B_id>.json           # 仅 B 机写入
```
- **绝不在 `G:\` 建 `.tmp`**：所有热备、清理、校验、打包在本地 `%TEMP%` 完成后一次性拷贝至 `snapshots/`，写 `.manifest.json` 再写本机 `heads/<device_id>.json`。
- **ZIP 内容**：
  - `snapshot.sqlite3`（本地 `%TEMP%` 副本清空 `md_state`/`md_intent`/`md_outbox`/`md_conflict`/`request_log` 与 `hub_meta` 中 `pending_push`/`pending_merge_parents`，保留 `sync_conflict`，执行 `PRAGMA journal_mode=DELETE; VACUUM; foreign_key_check; integrity_check`）；
  - `platforms.json`（若存在）；
  - `memories_latest.jsonl`（当前版本可读冷备；完整历史由 `snapshot.sqlite3` 承载）；
  - `manifest.json`（含 `format_version=1`, `schema_version=4`, `snapshot_id`, `parent_snapshot_ids`, `device_id`, `created_at`, `change_seq`, `db_sha256`, `has_open_conflicts: bool`, `memory_count`, `version_count`）。
- **`heads/<device_id>.json` 自愈**：缺失或损坏时只读扫描 `snapshots/*.manifest.json` 重建本机头指针，零整包下载、绝不覆写他机指针。

### 3.2 清晰的 Push / Auto-Push / Pull 规则与 Windows 锁安全
1. **`push` 一律允许，只阻断 `pull` 与合并（消除备份盲区）**：
   - `push` 只是只增不覆盖地追加不可变快照，永远安全——即使本机存在未决 `md_conflict` 或 `sync_conflict` 也允许备份兜底，但在 `manifest.json` 明确标注 **`has_open_conflicts: true`**，对端一律拒绝 `pull` 该半成品快照；
   - 同步基准永远使用快照生成瞬间冻结的 **`manifest.change_seq`**（严禁读实时 `db.change_seq`）；
   - 崩溃安全顺序：本地打包并写 `hub_meta.pending_push` → 拷 `.zip` 与 `.manifest.json` → 写本机 `heads/` → 核验 `heads/` 已指向该快照 → 更新 `local_state.json`（对齐 `manifest.change_seq`）→ 最后清理 `hub_meta.pending_push` 与 `pending_merge_parents`。重启时以 `heads/` + `pending_push` 幂等续完；
   - 状态如实标注 **「已写入本地云盘目录，待 Google Drive 同步」**，状态卡醒目显示 **「距上次成功备份 N 天」**。
2. **`auto-push` 节流与安全边界**：
   - 持本机单实例锁；**空闲 ≥ 10 分钟且距上次自动推送 ≥ 1 小时**、有未备份变更且 `cloud_dir` 可写时静默追加快照（不覆写他机指针，绝不自动 Pull 或合并）。
3. **Pull 与双机合并（定死「远端为底、本地重放」+ Windows `backup()` 覆写）**：
   - **前置校验与锁顺序**：严格遵循 `AGENTS.md` 锁序——**先持 `sync.lock`，在同一 `sync.lock` 内检查本地 `views/` 无未入库手改且无未决 `md_conflict`/`sync_conflict`**（杜绝检查与替换之间的竞态窗口！），再持 `write.lock`；同时核对远端 `manifest.schema_version == SCHEMA_VERSION` 且 `has_open_conflicts == false`；若目标 `.zip` 未就绪或 SHA-256 不匹配报「云盘同步中」；发现 `* (1).*` 冲突副本触发警报。
   - **合并前双保险**：在 `write.lock` 内先用 `backup()` 留 `data/backups/hub.sqlite3.pre_pull.bak`；若本机存在未推送变更，先追加一份本地检查点快照（`has_open_conflicts` 如实标注）。
   - **在 `%TEMP%` 构造最终目标库（绝不在运行库直接删改分叉行）**：
     - **快进 Pull**：直接使用通过完整性校验的远端 `snapshot.sqlite3`；
     - **分叉合并**：以远端 `snapshot.sqlite3` 为底本拷贝至 `%TEMP%/merged.sqlite3`，按 `(mid, vuid, parent_vuid)` 重放本机未出现在底本中的版本链：
       - 导入新 `memory` 前先经目标库 `scope_meta.aliases` 归一化防旧 Scope 复活；
       - 无分叉新版本按 `parent_vuid` 映射目标 `vid` 插入；
       - 同 `parent_vuid` 产生分叉 → 保持远端主链不动，本地完整分叉链写入 `sync_conflict(entity_type='version_fork')`（按内容 `fingerprint` 幂等）；
       - 两不同 `mid` 抢占同一活跃 `(scope, kind, slot)` → 保留远端活跃，本地完整载荷写入 `sync_conflict(entity_type='slot_collision')`；
       - `memory` 可变元数据按 `(meta_updated_at, meta_device)` 确定性 LWW 合并并记录可读 `merge_log.<ts>.json`；`scope_meta.aliases_json` 取并集；`platforms.json` 浅层并集（同 ID 冲突留远端并存 `data/backups/platforms.conflict.<ts>.json`）；
       - 设置 `change_seq = max(local_change_seq, remote_change_seq) + 1`，写入 `hub_meta.pending_merge_parents = [remote_id, local_id]`；全量重建 FTS5 并通过 `foreign_key_check` & `integrity_check`。
   - **Windows 安全原子落地（解决句柄占用无法换文件问题）**：
     - 仍在 `sync.lock` → `write.lock` 内，使用 **`merged_conn.backup(live_conn)`** 将 `%TEMP%/merged.sqlite3` 原地安全覆写进正在运行的 `data/hub.sqlite3`（关闭并清空本机 `md_state`/`request_log`）；
     - 释放 `write.lock`（保持 `sync.lock`），按新库重刷 `views/` 与 `INDEX.md` 并清理旧 Scope 子目录下不再映射的受管 `.md` 残影（被编辑器占用文件入 `md_outbox` 延后刷新，绝不回滚 DB）；
     - 快进 Pull 成功时对齐 `local_state.json -> synced_change_seq = new_db.change_seq`（防冗余回推）；分叉合并后不对齐，等待产出双亲合并快照 `S_M`。
   - **裁决落库（仅两类，语义极其清晰）**：
     - `version_fork`：`keep_remote`（留远端主链，本地链存档于 `local_json`）；`keep_local` / `merged`（主链尾部追加 `rev+1`）；`archive_both`（归档该 `mid`）。
     - `slot_collision`：`keep_remote`（本地 `mid` 完整导入为已归档态）；`keep_local`（同事务先归档远端占槽 `mid` 释放唯一索引，再导入激活本地 `mid`）；`merged`（选定主 `mid` 写合并版并归档另一 `mid`）；`archive_both`（双方 `mid` 均真实入库且全部归档）。
   - **无共同祖先旧库逃生口**：提供 `hub.py export-jsonl` / `hub.py import-jsonl` 一次性命令，可将独立历史库按新记忆安全合入目标库。
   - **`rules` 打包与恢复边界**：严守 `AGENTS.md` 绝不修改 `~/.gemini` / `~/.codex` 全局配置！规则备份移出 Wave 1，后续若提供仅打包通过密钥扫描的白名单文件，恢复时也**只解包到项目内 `backups/restored_rules/`** 供用户手动采用。

---

## 四、四波次实施路线（每波严控界面密度与范围）

### Wave 1（P0 · `v4` 底座与双机不可变云盘引擎）
- `v3 -> v4` 独立迁移连接与 `PRAGMA foreign_keys` 事务外校验、`SCHEMA_MISMATCH` 旧进程守卫、`change_seq` 整数列与触发器、`Service` 扩展（归档/置顶/隐私/可选 `expected_vuid`）、`doctor` 放宽为 Python ≥ 3.12 / SQLite ≥ 3.45、`export-jsonl`/`import-jsonl` 逃生命令。
- `memhub/cloud.py` + `cli.py`（`cloud config/status/push/pull/auto-push` + 节流定时任务 + 新机重配命令）+ 管理台「同步与备份」页集成（距上次备份天数、推送/拉取按钮、`version_fork`/`slot_collision` 双栏裁决）。

### Wave 2（P1-A · 记忆治理、Scope 对齐与 MCP 7 工具闭环）
- **MCP 7 工具**：既有 6 工具 + 新增 1 个只读 `memory_meta(scope?, workspace_path?)`；`recall`/`timeline` 同时输出 `vid` 与 `vuid`，`supersede`/`handoff` 过渡期同时接受 `expected_vid` 与可选 `expected_vuid`（提供 `expected_vuid` 时强校验，逐步过渡零破坏现有调用）。
- **写前近似查重**：`fact`/`pitfall` 新建前同 `scope` FTS5 预检；命中返回 `is_error=False, status="near_duplicate"` 及已有条目摘要且**绝不写入 `request_log`**（确保带 `force=true` 复用同 `request_id` 重试正常通过）。
- **Scope 自动对齐（防误判固化）**：所有工具接受可选 `workspace_path`（绝不误用 MCP `cwd`；无效/符号链接路径忽略且不写映射）：
  - 显式传入 `global` 或 `domain:*` 永不重映射；
  - 显式传入的 `scope` 永远优先，若与 `.memhub.json`（从 `workspace_path` 向上查找 ≤5 层，**包含 `.git` 所在目录后停止**）或 `local_state.path_to_scope` 冲突，仅返回对齐建议提示、**不覆盖写映射**；
  - 仅在未显式指定或确认一致时回写本机 `path_to_scope` 与 `dir_hints`；`scope_meta` 仅存跨机 `aliases` 与 `display_name`。
- **管理台治理**（单页上限克制）：来源 `actor` 与状态筛选（活跃/含过期/已归档/近 7 天）、详情页「打开 Markdown（严格校验 `views/` 内非符号链接）」「归档/恢复」「置顶硬红线」「公开/仅自用」、安全「合并 Scope（预检 `SLOT_CONFLICT`）」、平台页协作规则模板。

### Wave 3（P1-B · 5 秒免配接力、场景预设、网页反哺与成果账本）
- **「手头在忙什么」活跃交接条 +「30 秒项目唤醒卡」**（纯只读 `mode=ro` 聚合，顶部单一可折叠卡片不占版面）；`pinned=1` 在召回、唤醒卡与 Context Pack 中置顶呈现为 `⚠️ 已排除方案与硬红线`。
- **Context Pack（`memhub/context_pack.py`）**：
  - 首版精简为 **3 个高频预设**（**写代码 / 独立冷审 / 快速交接 & 接力棒**）+ 自由勾选（含 `global` 开关、**履历素材包**选项、**`domain:playbook`** 工作流下拉）；
  - **「300 字个人说明书」**明确实现为 `global` 下的固定槽位 `slot="user_card"`（由用户或 AI 随时维护更新，弹窗顶部提供一键复制按钮，不靠无模型魔法动态生成）；
  - 所有出站通道（Context Pack、个人说明书、履历包、`ACTIVE_BRIEF.md`）**共用同一套 `private` 强制过滤 + 纯 Python 正则敏感扫描脱敏**；上下文包每条附带 `mid` + `vuid` + 时间 + `actor`。
- **网页 AI 精华「反哺入库」+「导出待提纯包」**：
  - `POST /api/import/preview`（严格 `mode=ro` 解析校验并返回当前 `vuid`）→ 用户勾选确认 → `POST /api/import/apply`（Host + Origin + Cookie + CSRF + `active_writes` 保护，**重新校验全部前置条件与 `expected_vuid`**，经 `Service` 入库；`promote` 动作**强制继承原记忆的 `visibility`** 防止 `private` 升格泄密）。
- **「一键经验升格」+「成果证据账本」**（`portfolio.overview` / `portfolio.metrics` / `portfolio.highlights` 约定，协作规则严禁 AI 编造量化数字）+ **「5 秒免配接力」**（一键空投 `.memhub/ACTIVE_BRIEF.md` 强制过滤 `private` 并自动写入目标仓库本机 `.git/info/exclude` 不改仓库文件；配套极简 CLI `hub.py brief/search/note`）。

### Wave 4（P1-C · 前三波稳定后再开启：本地资料总目录 & 桌面收件口整理助手）
- **严格双层隔离**：独立本机可重建库 `data/catalog.sqlite3`，不进核心库与云盘快照；「记忆浏览」顶栏轻胶囊切换 `核心记忆 | 本地资料目录`；**`memory_recall` 绝不混入或附带目录层提示**，彻底守住隔离。
- **白名单增量扫描**：Jupyter `.ipynb`（跳过 `outputs`/Base64/`.ipynb_checkpoints`）、Zotero（优先通过 Zotero 7 本地只读 API / 已有 Zotero MCP / `zotero.sqlite.bak`，绝不硬拷被独占锁的 `zotero.sqlite`）、项目 `README`/`docs/` 与授权资料夹办公文档（Word/PDF/PPT/Excel 路径与元信息）。
- **「桌面收件口整理助手」**：默认锁定 `桌面`（Desktop），定时或一键扫描散落文件并生成 **「归位建议清单」**（绝不未经确认移动文件），支持**完整移动操作日志 + 一键撤销（Undo）**，妥善处理跨盘移动、文件被占用和目标重名。

---

## 五、各波次核心必测清单（全在 `.test-*` 隔离根执行）

- **Wave 1**：独立连接迁移（外键 `ON→OFF(0)→重建→ON(1)` 断言、非先改名旧表防外键重写、`.v3.bak` 由 `backup()` 生成、迁移失败回滚、非法外键与断链被拒）；常驻旧版本连接写库返回 `SCHEMA_MISMATCH`；`change_seq` 整数触发器递增且写 `hub_meta` 自身不标脏；Push 5 崩溃点（含并发 MCP 写入时用 `manifest.change_seq` 判脏、伴随 `.manifest.json` 零整包下载自愈）；Windows 句柄打开场景下 `sync.lock → write.lock` 内 `src.backup(live_conn)` 覆写 + `views/` 脏检防竞态 + 旧 Scope 残影清理；`push` 允许带 `has_open_conflicts=true` 且对端拒 `pull`；`version_fork` & `slot_collision` 四裁决（含无快照 ID 指纹幂等、`archive_both` 双 `mid` 真实入库）；LWW 元数据合并日志；`auto-push` 节流；`export-jsonl`/`import-jsonl`；`doctor` 最低版本门槛。
- **Wave 2**：`near_duplicate` 不写 `request_log` 且 `force=true` 同 `request_id` 重试成功；`expected_vuid` 强校验；Scope 对齐（`global`/`domain:*` 永不重映射、显式 `scope` 冲突不写映射、`.memhub.json` 含 `.git` 层止步、`dir_hints` 留本机）；合并 Scope 撞槽位返 `SLOT_CONFLICT`；MCP 工具总数精确 7 个；打开 Markdown 越界/符号链接拒绝。
- **Wave 3**：`private` 在 Context Pack / 个人说明书 / 履历包 / `ACTIVE_BRIEF.md` 全口径排除 + 正则脱敏；`ACTIVE_BRIEF.md` 写入 `.git/info/exclude` 不污染仓库；`import/preview` 严格 `mode=ro`、`import/apply` 重新校验 `expected_vuid`；`promote` 继承 `private` 不泄密；`pinned=1` 置顶；唤醒卡与交接条 `mode=ro`；`hub.py brief/search/note`。
- **Wave 4**：`catalog.sqlite3` 与核心库零污染；Jupyter 跳过大输出与 checkpoints；Zotero 无锁撕裂安全读取；桌面收件口仅建议不自动移、跨盘/重名/占用安全处理与一键撤销。
