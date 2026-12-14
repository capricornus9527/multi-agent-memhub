# MemHub 项目管理、平台泛化与归档改造技术实现计划（最终可执行版）

- **状态**：已通过本机 Codex（`gpt-6.3-astra` / `high` / `read-only` / Thread `01a273a3-696d-7c91-b426-bba0c2ce524c`）双轴独立冷审并吸收全部 P0/P1/P2 修订，**可直接按 6 个独立单元顺序执行**
- **关联体验规格**：[2026-12-14-project-management-ux-and-generalization-spec.md](file:///e:/codex/多智能体记忆协同/docs/superpowers/specs/2026-12-14-project-management-ux-and-generalization-spec.md)
- **关联圆桌**：体验圆桌 `04e9a3b7d14448b885ab05f56b1dd337`（4 轮全员共识）、技术圆桌 `28486405ed8a4695aae282855df6c8e6`（`web_gemini` + `web_chatgpt` 架构边界输入 + 本机源码筛查）、开工前计划过稿圆桌 `0bd04a584b4842ce8c217960e0ba69cc`（3 轮全员共识）
- **日期**：2026-12-14

---

## 一、架构硬红线与锁定边界

1. **运行环境**：仅使用 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8` 与 Python 3.12 标准库；不新增依赖、不改全局配置、不修改任何外部 AI 平台私有配置、不向用户项目目录写入 `.memhub.json` / `AGENTS.md`。
2. **并发锁序与防死锁（P0-2 修订）**：
   - 既有仓库在 `cloud.py:632-636, 673-679, 691-701` 存在 `cloud.lock → sync.lock → platforms.lock → DB write.lock → local_state.lock` 既有路径；本次不改动云盘崩溃恢复语义。
   - **所有新增项目管理代码严禁反向锁序**：绝对禁止持有 `local_state.lock` 等待 DB 写锁或 `sync.lock`；所有新增双存储操作采用**两阶段无嵌套加锁**（先写 DB 提交关连接释放 DB 写锁，再写 `local_state`；`device_id` 在进入 DB 写事务前预先读取）。目录扫描全程在锁外执行。
3. **跨存储一致性边界与前置原语（P0-1 + 过稿圆桌修订）**：
   - 在 Unit 3 提前落地跨模块共享的 `local_state` 只读快照函数（供 `web`/`search`/`service`/`context_pack`/`mcp_server` 五处共用，物理隔绝持 `local_state.lock` 进 DB）、锁内条件更新原语、唯一内部 `scope` 分配与 `can_remove` 判定；Unit 5 仅做路由编排与 409 映射。
   - 明确不宣称 DB + `local_state.json` 两阶段操作天然原子；创建、移出、归档撤销、批量撤销统一使用**身份凭证 + 锁内条件更新**，并显式返回 `ok` / `skipped` / `pending`（部分成功可安全重试，绝不整块覆盖状态或静默误删）。
   - **零后端持久化撤销栈（减法）**：批量导入与刚归档撤销仅由前端内存暂存当次返回的身份凭证与 `archived_at`，直接复用 `/api/projects/remove`（单/批共用逐项处理器）与 `/api/projects/update`；归档凭证保证单调防同刻碰撞（覆盖「归档 A → 恢复 → 同刻再归档 B → 点 A 旧撤销」必返 `skipped`）；同名同路径移出后重建须使旧身份凭证失效且不继承孤立 `project_prefs`。
4. **只读连接与协议**：只读查询使用转义后的 `mode=ro` URI；`mcp==2.3.0` stdout 仅输出协议帧；全部测试使用项目内独立临时根。
5. **明确延期至第二批（严守分期不膨胀）**：网页端归档项目新建交接轻提示、胶囊右键/「⋯」快捷菜单、搜索框无结果即新建、顶栏临时活动位、Schema v5 跨机归档同步、删除墓碑与分布式事务。

---

## 二、数据模型与 Schema v4 兼容性

保持 `SCHEMA_VERSION = 4` 与 `scope_meta` 原样 5 列（`scope, display_name, aliases_json, updated_at, updated_device`），零 DDL：

1. **共享库 `scope_meta`（随 v4 云盘快照同步）**：
   - 承载跨设备项目身份（含 0 记忆纯主题项目登记行）、`display_name`、`aliases_json`；既有触发器 `change_seq_scope_meta_*` 自动推进同步序号。
   - **明确兼容边界**：正常快照及分叉合并保留独立空项目，沿用既有元数据 LWW 与别名规则；空项移出不承诺跨设备永久删除（分叉合并允许重新出现）。
2. **本机 `data/local_state.json`（`_defaults() | saved` 向后兼容）**：
   - 既有：`path_to_scope`、`dir_hints`
   - 新增（严格结构校验，兼容旧状态无这些键的加载）：
     - `project_prefs`: `dict[scope, {"archived_at": str|None, "pinned": bool, "origin_dir_name": str}]`（**删去无消费者的 `last_rebound_at`**）
     - `scan_roots`: `list[str]`（记住常用扫描根目录，首项为上次选择）
     - `ignored_dirs`: `list[str]`（规范化路径列表，仅屏蔽推荐，绝不拦截手动添加或 AI 记事）
   - **`merge_scope()` 联动**：合并 `source -> target` 时，以 `target` 既有 `project_prefs` 为准（不因旧源归档意外归档目标），清除 `source` 偏好；合并至 `global` / `domain:*` 时清除源偏好且不为保留作用域创建偏好；聚合读取阶段**禁止仅凭 `project_prefs.keys()` 复活已不存在的项目**。

---

## 三、关键工程设计（已吸收全部 P0/P1 修订）

### 1. 项目身份分配、多路径绑定与旧路径复用（P0-4 + P1）
- **唯一内部 `scope` 分配**：在 DB 写事务内统一检查 `memory.scope`、`scope_meta.scope`、有效 `aliases`、保留名及本机现存绑定，与 `scope_meta` 插入同事务完成；允许同名 `display_name`（内部 `scope` 自动去重如 `demo-2`，本机单设备不串味；不承诺跨设备双端并发新建同名的强隔离）。
- **对齐 `resolve_scope()`**：绑定路径前复用 `scope.py` 的 `resolve_scope()` 核验祖先绑定与 `.memhub.json`；若发现 `.memhub.json` 指向其他规范作用域，明确返回冲突拒绝绑定（不静默修改配置文件）。
- **项目管理独立路径校验薄层**：不收紧共享函数 `normalize_workspace_path()`（保留圆桌测试对普通 `sub/..` 的预期）；在项目管理入口前额外校验原始输入拒绝相对路径、含 `..` 分量及纯盘符根目录，再调用 `normalize_workspace_path()` 校验普通目录与防 symlink/junction/reparse point。
- **多路径项目保留**：`paths` 为完整绑定集合，`workspace_path` 仅在唯一且双向一致时提供；重绑按具体 `old_path` 精确替换（失联旧路径按已保存的规范字符串比对，不要求其仍存在于磁盘），保留其余绑定路径；本机锁内二次核对目标路径归属，禁止覆盖他人占用；全解绑作为独立显式动作。

### 2. 安全移出空项与批量导入撤销（P0-1 + P1）
- **空项移出边界（`can_remove`）**：后端在 DB 写锁内原子核验四项全满足——① `memory` 无行（外键保证无 `version`/交接）、② `scope_meta.aliases_json` 不含有效别名重定向、③ 无未决 `sync_conflict`、④ 非保留作用域；否则返回 `409 Conflict`（确保 `web.py` `_STATUS` 映射到位，不落 500）。独立圆桌库记录不级联删除。
- **创建与撤销凭证**：`batch_add` 每项返回创建凭证 `{scope, workspace_path, updated_at, updated_device}`；`undo_batch_add` 先在 DB 写锁内条件核验凭证 + 满足 `can_remove` 后删 `scope_meta`，释放 DB 锁后在 `local_state.lock` 内逐项条件清理（仅当路径仍指向该 `scope` 且未变化时移除，不碰 `ignored_dirs`）；若期间已有新记忆或绑定变化，跳过该项并逐项返回 `removed` / `skipped` / `pending`。

### 3. 归档解耦、乐观锁恢复与全链路过滤（P0-3 + P1）
- **全链路归档过滤矩阵**：
  - 同步覆盖 `web.py`、`search.py`、`service.py` 与 **`context_pack.py`**（首页交接统计卡、动态横幅 `wakeupData.active_handoffs`、未指定项目的日常上下文包均默认排除已归档项目）。
  - `browse`（`GET /api/memories`）：新增独立开关 `include_archived_scopes`（与单条 `include_archived`、`include_expired`、`status` 正交），默认过滤必须放在 SQL 排序、计数与 `LIMIT` **之前**——优先采用 SQLite 3.45.1 原生 `scope NOT IN (SELECT value FROM json_each(?))`（开工时用项目 `.venv` 实测确认，确保计数、分页、结果标记共享**同一次**归档快照，零动态 SQL 拼装）；带搜索词 `query` 或显式指定 `scope` 时默认包含已归档项目并附 `scope_archived: true`；过渡期保持 `overview` 既有键向后兼容，同步修正前端 [app.js:1133](file:///e:/codex/多智能体记忆协同/memhub/web_assets/app.js#L1133) 的 `data.total` → `data.total_matched`。
  - `recall`（MCP）：保留现有作用域边界（不做跨项目全库召回），在 [search.py:378-381](file:///e:/codex/多智能体记忆协同/memhub/search.py#L378-L381) 调用 `pack()` **之前**附加 `scope_archived` 字段，保证字节预算准确。
  - `memory_handoff`（MCP）：在服务层基于解析后的规范 `scope` 写入首次写入时的 `"scope_archived": true` 并存入 `request_log.result_json` 保证幂等回放一致；项目归档本身不构成拒写原因（保留原有槽位/版本冲突错误）。
- **乐观锁恢复旧交接（P0-3）**：
  - 提供按 `scope` 查询完整未完交接的方法（不依赖首页前 100 条截断）。
  - 恢复参数使用 `archive_handoffs: [{"mid": "...", "expected_vuid": "..."}]`（用跨机稳定的 `vuid` 而非本库 `vid`）；在同一 DB 写事务内校验 `mid` 归属目标规范 `scope`、`kind='handoff'`、当前未归档且**当前交接槽位版本** `current_version.vuid` 匹配，仅更新命中项的 `archived_at`/`meta_updated_at`/`meta_device`，**释放 DB 写锁后**再调用一次 `Sync.refresh_index()`（严守锁序红线）；不匹配项跳过并反馈。若 DB 提交成功而本机解档失败返回 `pending`，重试仅按原归档标记补做本机解档，不重提旧 `expected_vuid` 且不覆盖后续新归档。即时撤销归档不传任何收起名单。

### 4. HTTP API 路由设计与性能边界（P0 路由 + P1/P2）
- **采用现有动作式 `POST` 路由**（零侵入复用 `web.py` 现有路由派发、CSRF、Origin 与 `_body()` 严格校验，不强改 `do_PATCH`）：
  - `GET /api/overview`（扩展 `scopes`：增加 `archived_at`、`pinned`、`origin_dir_name`、`paths`、`active_handoff_count`、`can_remove`、`actors`——其中 `actors` 基于 `version` 历史表聚合且将 `user`/`human` 人工来源与平台 `agent` 区分，**不在每次首页 overview 同步探测全盘 `os.path.isdir`**，避免离线盘拖慢首页！）
  - `POST /api/projects`（新建项目）
  - `POST /api/projects/update`（编辑显示名 / 重绑或解绑指定 `old_path` / 置顶 / 归档 / 撤销 / 恢复及乐观锁收起旧交接；归档与重绑均返回一次性善后回执 `{former_name, old_paths, new_paths, actors}`）
  - `POST /api/projects/remove`（移出纯空项，返回明确状态与 409 冲突）
  - `POST /api/projects/status`（管理弹窗打开时按需核验各项目目录在线状态 `ok`/`missing`/`unbound`、按 `(scope, actor)` 分组聚合 `MAX(created_at)` 返回真实参与平台足迹与最近活跃日期，以及获取指定项目完整未完交接列表用于恢复弹窗）
  - `POST /api/projects/scan-dirs`（锁外第一层只读扫描，单根上限 500；同时校验 `is_symlink()` 与 `os.path.isjunction()`，单条 `PermissionError`/`OSError` 跳过不拖垮整批，不整批屏蔽点开头合法目录；搬家候选仅按失联 `old_path` 末级名优先、`origin_dir_name` 兜底做大小写不敏感精确匹配，不拿 `display_name` 匹配、不做模糊打分；多根去重排序、单离线根不阻断其余根；搬家候选与未收录互斥；忽略目录同时退出两组；同名多项目候选不默认勾选）
  - `POST /api/projects/organize`（按 `action` 独立白名单校验：`save_scan_roots` / `ignore_dir` / `unignore_dir` / `rebind_only` / `rebind_and_archive` / `batch_add`；提交期双重复核路径仍非 symlink/junction 且可访问、写入前做批内目标路径冲突预检、单条突变拦截不拖垮同批合法项；遵守 64 KiB 请求体上限，前端按 UTF-8 JSON 字节自动分批提交并合并单条汇总善后回执与撤销凭证；批量导入撤销由前端持凭证复用 `/api/projects/remove`；所有布尔字段严格 `type(v) is bool`）

### 5. 宿主与平台彻底泛化 + 圆桌小修（P0-5 + P0-6 + P1）
- **统一宿主布局解析（P0-5）**：
  - 在 `prompts.py` 拆分为 `validate_host_id(host_id)`（支持 `^[a-z0-9][a-z0-9_-]{0,47}$`，排除 Windows 保留名及 `portable.py` 保留名 `baseline`）与 `resolve_host_layout(host_id, *, layouts=HOST_LAYOUTS)`（优先显式注入布局，未命中回退通用 `AGENTS.md + skills`）。
  - 贯通 `prompts.py:598-605`、`local_state.py:64-72`、`prompt_drift.py:12,77-93`（对齐数字开头 ID 正则、改按已授权 `host_roots` 判断）与 `portable.py:93-107,158-165,335-351,497-508`（冷备 ZIP 保留路径安全核验并支持动态宿主透传）。
- **平台注册表统一兼容解析（P0-6）**：
  - `platforms.py` 移出硬编码 `dsh`、`workbuddy`（内置保留 `antigravity`、`codex`，保留无参 `generate_configs()` 旧兼容路径），弱化 `platforms.py:189` 对 `.memhub.json` 的强调（保留 `.memhub/ACTIVE_BRIEF.md` 主动简报规则）。
  - 提取统一解析与迁移函数供 `platforms._read()`、`cloud.py:799-820`（校验）与 `cloud.py:825-837`（分叉合并）共同调用：对已知退役预设（`dsh`/`workbuddy`）的旧 `overrides` 差量用原默认字段补齐为完整 `custom` 项（仅内存兼容，下次保存时规范化落盘，拒绝未知键与同 ID 静默覆盖，保持 `platforms_sha256` 一致）。
- **前端状态拆分与去催促（P1）**：
  - 前端以 `all` 为单一数据源 + 稳定顶栏 ID 顺序纯函数派生 `activeProjectScopes()`（日常/圆桌/合并）与 `topProjectScopes()`（置顶 + 最近常用，已归档即便保留 `pinned` 也不进顶栏，搜索翻阅已归档项不改变顶栏顺序，同名项目的选择/缓存/状态回填一律按内部 `scope` 建键，修正仅 1 项目时无法切回“全部项目”的回弹）；`memScope` 独立于 `cmdScope`；`/status` 异步回填带请求序号/`AbortController` + `(scope, path)` 校验防晚到覆盖。
  - **删除 `renderDynamicBanner()` 中 `staleDays >= 3` 的进度催促分支**（保留真实 Markdown/云盘冲突提示）。
  - 修正 `scopeHintsMap()` 统一读 `overview.scopes[].paths`（多路径让用户选择）。
  - 全面泛化 `index.html:193,206,394,469` 与 `app.js:411,655,1007,1027` 中写死双平台的通用文案。
- **圆桌 `workWarning` 剥离与本机席位源码只读适配（P1 + 新增确认）**：
  - 保留 `roundtable.js:13,753,1158-1162` 面向人类的 UI 警告；从 `roundtable.js:745-752`（复制唤醒口令，保留 `for_seat_id` 隔离指令）与 `protocol.py:14,93-94`（MCP 回合提示词）移除该警告；读取旧持久化待回复 MCP 任务时在只读返回层剥离该固定警告行，不动历史数据。
  - **调高圆桌 `codex`（及挂载源码时本机席位）`timeout_s`**：[adapters.py:290,347](file:///e:/codex/多智能体记忆协同/memhub/roundtable/adapters.py#L290) 默认 `120.0s` 在挂载只读源码目录时易触发硬超时；调整挂载 `workspace_dir` 时的默认超时（如 `codex` 默认或源码模式提升至 `360s`–`480s`，仍尊重显式 `config_json.timeout_s`）。
  - **统一放行 `agy` 只读查阅能力（只读不改）**：[adapters.py:371](file:///e:/codex/多智能体记忆协同/memhub/roundtable/adapters.py#L371) 当前写死 `--settings '{"toolPermission":"strict"}'` 会拦死只读文件查阅；调整为**无论是否显式传 `workspace_dir`，圆桌 `agy` 均允许只读查阅（充分利用桌面模型的本地上下文能力），但严禁写文件、删文件或任何修改性 shell 执行**。开工前先实测本机 `agy --help` 核实只读/禁写精确参数，并补单测锁定禁止写入边界。
- **跨机器本机快捷方式引导（随 Unit 1/6 收口）**：继续保持 `.gitignore` 忽略 `*.lnk`（避免硬编码绝对路径污染仓库）；提供跨路径一键生成本机带图标 `.lnk` 的小入口（调用既有 [launcher.py](file:///e:/codex/多智能体记忆协同/memhub/launcher.py#L69-L91) `create_shortcut`）并在 `README.md` 第一屏补齐“打开可交互管理台与生成本机快捷方式”说明，方便他人 clone 到任意路径后直接使用。

---

## 四、6 个独立可验收实施单元（按顺序执行）

| 顺序 | 实施单元 | 核心改动文件 | 核心验收门禁（独立临时根 `unittest`） |
|---|---|---|---|
| **Unit 1** | 圆桌提示词小修与本机席位只读适配 | `roundtable/protocol.py`, `roundtable/store.py`, `roundtable/adapters.py`, `web_assets/roundtable.js`, `tests/test_roundtable_protocol.py`, `tests/test_roundtable_web_mcp.py`, `tests/test_roundtable_adapters.py` | UI 保留警告；复制口令与 MCP `turn_prompt`（含旧待回复任务）均不含警告且保留 `for_task_id`/`for_seat_id`；源码模式 `codex` 超时调高、`agy` 统一允许只读查阅且严格禁止写文件与修改性执行 |
| **Unit 2** | 宿主与平台注册表泛化 | `prompts.py`, `prompt_drift.py`, `portable.py`, `local_state.py`, `platforms.py`, `cloud.py`, `tests/test_wave5_prompts.py`, `tests/test_web_and_platforms.py`, `tests/test_cloud.py` | 动态宿主（含数字开头）扫描/漂移/冷备全链路；`baseline` 保留名拦截；旧 `dsh`/`workbuddy` 差量本机+云盘快照拉取/合并兼容 |
| **Unit 3** | 本机状态、项目身份与 `merge_scope` | `local_state.py`, `service.py`, `scope.py`, `tests/test_v4_migration.py`, `tests/test_wave2_core.py`, `tests/test_cloud.py` | 新状态字段校验与旧文件兼容；唯一 `scope` 分配对齐 `resolve_scope()`；多路径精确重绑；`merge_scope` 清理偏好；v4 空项目往返/分叉重现测试 |
| **Unit 4** | 归档解耦、乐观锁恢复与全链路检索 | `service.py`, `search.py`, `context_pack.py`, `mcp_server.py`, `tests/test_wave3_web.py`, `tests/test_mcp.py` | 首页/唤醒卡/默认浏览 SQL 级过滤；带 `query`/显式 `scope` 直搜直看；`recall` 预算前附 `scope_archived`；MCP 写 handoff 幂等附 `scope_archived`；`expected_vuid` 乐观锁恢复旧交接 |
| **Unit 5** | 项目管理动作式 HTTP API 与目录整理 | `web.py`, `tests/test_wave2_web.py`, `tests/test_web_and_platforms.py`, 新增项目管理切片测试 | 全部 `POST` 路由 CSRF/Origin/严格类型校验；锁外第一层扫描防 symlink/junction；批量搬家/撤销竞态与部分成功；非空项移出返 `409`；GET 只读零落盘 |
| **Unit 6** | 前端管理台 UI 与全站文案泛化 | `web_assets/index.html`, `web_assets/app.js`, `web_assets/app.css`, `tests/test_wave6_cockpit.py` | 顶栏稳态与三集合拆分；管理弹窗按需探测与「从文件夹添加或整理」；删除 3 天催促；修正 `total_matched` 与 `scopeHintsMap`；平台足迹与单条汇总回执；JSRT 语法与 DOM 安全全绿 |
