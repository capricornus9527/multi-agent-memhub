# MemHub Wave 5 设计规格：多宿主提示词与 Skill 只读治理（定稿 v1.1）

- **日期**：2026-12-13
- **基线提交**：`9aef923`（`SCHEMA_VERSION = 4`，317 项测试通过）
- **状态**：已完成 **Antigravity + ChatGPT + Gemini** 三轮架构圆桌、**Claude 源码级独立冷审**，并经本机 Codex（`gpt-6.3-astra` / `high`）完成 `9aef923` 全量接口衔接与只读零写守卫核查；所有 P0/P1 问题与源码落盘边界已全部收敛
- **定位**：Wave 4 稳定之后的受控增量模块（阶段 1 先独立 CLI 验证 2~4 周，阶段 2 再挂入「平台接入」二级子面板）
- **依赖约束**：纯 Python 3.12 标准库，零新增外部依赖，不修改 `hub.sqlite3` Schema，不新增第 4 主导航，不新增第 8 个 MCP 工具

---

## 一、产品边界与明确非目标

### 核心范式：AI 自治闭环（只读账本 + 结构化工单）
- **永久零写入宿主全局目录**：MemHub 绝不直接写入 `~/.gemini`、`~/.codex` 等宿主全局配置目录。
- **修改权与执行权归宿主 AI**：日常由用户在对话中让 Antigravity / Codex 各自修改规则与 Skill；需要跨端对齐或新机初始化时，MemHub 生成结构化工单，交由宿主 AI 经用户明确确认后执行落地。
- **数据面与控制面彻底隔离**：规则与 Skill 永不写入 `hub.sqlite3`，不复用记忆同步引擎与记忆快照 `.zip`。

### 明确非目标（写死防膨胀）
1. **不做多台主力机之间规则的持续双向同步**：仅覆盖「同机多宿主对齐 + 新机一次性冷恢复」。两台主力机各自演化规则时，系统不跨机比对。
2. **不做自定义配置 DSL 与 N 路自动合并算法**：首版内置 `antigravity` 与 `codex` 两套代码内宿主布局定义（`HostLayout`），核心数据模型与比对逻辑按已配置宿主集合遍历，后续正式接入 `workbuddy` 等新平台时只需按其真实目录结构补一条轻量 `HostLayout` 定义即可接入；≥2 个宿主同时分歧时只并列呈现由用户指定基准端，绝不实现 N 路自动合并。
3. **不做 Markdown 条款级 AST 解析与 LLM 语义判重**：仅做围栏感知区块切分、归一化哈希与标准库 `difflib` 行比对；语义合并全部下放给执行工单的宿主 AI。
4. **不做常驻后台监听服务**：禁止文件监听器（watchdog）、定时扫描守护进程、Web 端在线规则编辑器、AI 静默改写规则及强制 AI 变更回执协议。
5. **彻底排除项目级 `AGENTS.md`**：项目规则随各自 Git 仓库走，不参与全局治理与冷备。

---

## 二、启用开关、路径隔离与目录白名单

### 1. 统一授权与路径配置（`data/local_state.json`）
在现有本机私有状态 `memhub/local_state.py`（`LocalState`）中扩展 `_defaults()` 与双向校验逻辑，新增两项纯本机字段（**永不跨机同步**，且同步更新 `tests/test_v4_migration.py` 精确字段集断言）：

```json
{
  "host_roots": {},
  "host_only_overrides": []
}
```

- **`host_roots`**：格式如 `{"antigravity": "C:\\Users\\...\\.gemini\\config", "codex": "C:\\Users\\...\\.codex"}`（后续接入 WorkBuddy 等平台时直接追加 `"workbuddy": "..."`）。
  - **空对象 `{}` = 功能完全关闭**：天然承担三项职责——① 公用/临时电脑默认零扫描、零冷备导出、零恢复（取代独立的 `machine_trust` 枚举）；② 兼容 `CODEX_HOME` 等非默认宿主目录（严禁硬编码 `Path.home()`）；③ 自动化测试的隔离目录注入点（严守 `AGENTS.md` 测试不碰全局配置红线）。
  - 键名必须在内置 `HostLayout` 注册表中存在（首版为 `antigravity`、`codex`，后续按各平台实际规则/Skill 目录契约增量注册 `workbuddy` 等），未识别键名拒绝保存；当有效配置宿主数 `< 2` 时仅做单端浏览与体积审计，不触发跨端漂移判定。
  - **加载与配置校验分离**：`LocalState._load()` 仅做类型、注册键名与格式校验（不访问宿主文件系统），避免某个宿主目录暂时离线/卸载时导致 `meta()`、`cloud.status()` 或 Web 只读查询崩溃；在配置保存（`set-root`）和扫描执行时再执行真实路径、非链接/非重解析点、不与 `hub.root/data`/`views`/`integrations` 重叠的校验；增删宿主与例外列表走 `LocalState` 锁内原子编辑，防多进程覆盖丢失。
- **`host_only_overrides`**：扁平规范资产 ID 列表（仅允许 `"global_rules"` 或 `"skills/<name>"`，按 `casefold()` 去重，拒绝 `..`、反斜杠、`.` 开头及控制符），用于声明“多端同名但刻意保持不同”的例外资产，免于跨端漂移比对。

### 2. 扫描白名单与硬排除规则
- **按内置 `HostLayout` 白名单扫描（绝不写死二元分支）**：
  - 每个注册宿主声明 3 项静态路径约定：`rules_file`（全局主规则文件，如 `AGENTS.md`，规范资产 ID 统一为 `"global_rules"`）、`extra_host_rules_glob`（可选，宿主独立专属规则，如 Antigravity 的 `rules/*.md`，全归 `host_only`，资产 ID 为 `host_rules/<host_id>/<rel_posix>`）、`skills_dir`（全局 `skills/` 一级子目录，按 `casefold()` 归一化为 `skills/<name>`）。
  - 首版注册表：
    - `antigravity`: `rules_file="AGENTS.md"`, `extra_host_rules_glob="rules/*.md"`, `skills_dir="skills"`
    - `codex`: `rules_file="AGENTS.md"`, `extra_host_rules_glob=None`, `skills_dir="skills"`
  - 后续接入 `workbuddy` 时，查明其实际规则文件与 Skill 路径后在代码中补 1 条 `HostLayout` 即自动纳入扫描、基线、提醒与冷备，无需改动比对核心。
- **硬排除**：
  - 一切以 `.` 开头的文件与目录（如 `~/.codex/skills/.system`、`.git`、`.env`）；
  - `*.key`、`__pycache__`、`*.pyc`、单文件 `> 1 MB`（`1_048_576` 字节）；
  - 针对 Skill 目录本身的符号链接 / NTFS Junction：**不静默跳过**，通过 `lstat` / `is_symlink()` / `os.path.isjunction()` / `FILE_ATTRIBUTE_REPARSE_POINT` 识别并在报告中标为 `linked`（视为天然一致，免于漂移报警，不推进基线，冷备中按 `linked_skill_dir` 跳过以避免越界跟随）；目录内部任何嵌套符号链接、junction 或重解析点文件/目录一律拒绝读取。

---

## 三、围栏感知切分器与资产归类

### 1. 有状态逐行切分器（适用于全局 `AGENTS.md` 与共享 `SKILL.md`）
使用 Python 标准库实现单趟围栏感知行扫描器（零外部依赖）：
- **代码围栏跟踪**：识别行首 0~3 个空格加 ≥3 个 `` ` `` 或 `~` 开启/闭合围栏（闭合围栏须使用同字符且长度 ≥ 开启围栏，后仅允许空白），围栏内一切行均忽略。**若扫描结束围栏仍未闭合，整份文件标为 `unclassified`**。
- **分区标题识别**：围栏外严格匹配二级标题 `^##[ \t]+宿主专属[ \t]*$`（不解析括号宿主名后缀）。
  - **命中 0 次**：全文暂归 `shared`，附告警 `missing_host_section`。
  - **命中 1 次**：该标题开始进入 `host_only` 区块，**直到遇到下一个 `#` 或 `##` 标题时结束**；若其后仍有内容，后续内容回归 `shared` 并附告警 `content_after_host_section`（防止 AI 往文末追加公共规则被静默吞进专属区）。
  - **命中 ≥2 次**：整份文件标为 `unclassified`，禁止自动判向。
- **Frontmatter 规则**：共享 `SKILL.md` 顶部的 YAML Frontmatter 属于 `shared`；若双端确需不同，通过 `host_only_overrides` 显式豁免。

### 2. 归一化与目录指纹
- **文本归一化**（`NORMALIZATION_VERSION = 1`）：对 `shared` 文本去 UTF-8 BOM、统一换行为 `\n`、去除每行行尾空白及首尾空行，计算 `sha256`（不改动正文语义）。`global_rules` 共享区仅做**字符数阈值预警**（默认阈值 `12000` 字符，不做易失准的 Token 估算）。
- **共享 Skill 目录指纹**：遍历 Skill 目录下所有纳入范围的文件，按 `casefold()` 后的 POSIX 相对路径排序生成 `(rel_path, file_sha256)` 序列并整体求 `sha256`。其中 `SKILL.md`（大小写不敏感匹配根级 `SKILL.md`）取其 `shared` 切片哈希；其余能严格按 UTF-8 解码的文本文件做换行与行尾空白归一化，二进制文件按原始字节计算哈希。

### 3. 归类规则（防单边删除静默漏报）
- 若资产已存在于本机 `baseline.json` 中（且不在 `host_only_overrides` 内），**恒归类为 `shared`**；若任意已对齐宿主的文件缺失，记为单边缺失/删除，进入漂移报告。
- 若资产不在基线中：在 **≥2 个已配置宿主中同名出现**（且不在例外名单）归为 `shared`；仅单宿主独有归为 `host_only`（仅在清点报告展示，不触发漂移提醒）。
- 显式取消共享操作：CLI（及阶段 2 管理台）提供 `unshare`（「从基线移除 / 加入 `host_only_overrides`」）动作，用于用户确认将原共享 Skill 降级为单端专属或永久删除。

---

## 四、三方比对基线与判定不变量

### 1. 纯本机基线存储（不入 `hub.sqlite3`，不入冷备）
基线反映的是“本机已配置宿主上次全员对齐时的客观状态”，性质与 `local_state.json` 一致，**严禁跨机恢复**：
- 元数据单文件：`data/governance/baseline.json`（含 `schema_version`、`normalization` 及各共享资产的 `aligned_sha256`、`aligned_hosts`、`aligned_at`、`ancestor_file` 及可选 `file_hashes`），修改时持独立文件锁 `data/governance/baseline.lock`、同目录临时文件 + `fsync` + `os.replace` 原子落盘；
- 共同祖先文本：`data/governance/ancestors/<safe_asset_key>.txt`（仅存纯文本共享区快照，`safe_asset_key` 使用安全小写前缀 + `asset_id` 摘要防 Windows 保留名与路径冲突；用于多端分歧时向 AI 提供 3-way 共同祖先，并在未来归一化版本升级时支持重算哈希免于全量假漂移）。

### 2. 四态判定与推进不变量（自然支持 ≥2 宿主，无 N 路自动合并）
严禁以文件 `mtime` 猜测同步方向。设当前已配置宿主集合为 `S`（数量 ≥ 2），各宿主归一化哈希为 `H[i]`，基线哈希为 `B`，上次参与对齐的宿主集合为 `A = aligned_hosts`：

| 条件 | 判定状态 | 对齐工单行为 |
| --- | --- | --- |
| 任一宿主该 Skill 目录为符号链接 / junction（且非冲突损坏） | `linked` | 视为物理共享，免于漂移报警，不推进基线 |
| 任一宿主解析为 `unclassified` | `unclassified` | 禁止自动判向，提示先人工/AI 修复围栏或重复标题 |
| 全部宿主合法且哈希全相等 | `aligned` | 无漂移；若哈希 `!= B` 或 `A != S`，触发基线推进 |
| **新宿主接入**：`B` 存在、`A` 非空且 `A` 中所有老宿主仍等于 `B`，仅新加入的宿主（不在 `A` 中）偏离或缺失 | `unilateral`（`new_host_onboarding`） | **反向保护**：严禁拿空白/默认新宿主去覆盖老宿主；默认以基线 `B`（已有对齐宿主）为源端，推荐同步给新接入宿主 |
| **单边修改**：`B` 存在且恰好 1 个宿主内容变为新非空内容，其余所有宿主仍等于 `B` | `unilateral`（`single_host_edit`） | 工单默认推荐该变动宿主作为参考源，同步给其余宿主，输出行级 Diff |
| **单边删除**：`B` 存在且恰好 1 个宿主文件缺失，其余宿主仍等于 `B` | `unilateral`（`single_host_delete`） | **中立询问**（不默认推删除）：请用户确认恢复该端、同步删除或移出共享 |
| ≥2 个已对齐宿主同时偏离 `B` 且不全相等，或首次无基线（`B` 为空） | `conflict` | **严禁猜方向**。`B` 为空时标 `uninitialized_conflict`（显示「未初始化分歧」）；`B` 非空时标 `multi_host_conflict`（显示「多端分歧」），中立并列各端原文、共同祖先与行级 Diff，由用户指定基准端 |

- **铁律不变量**：**仅当 `len(S) >= 2` 且 `S` 中全部已配置宿主均存在、非 `linked`、非 `unclassified` 且哈希完全相等时，才可将 `B` 更新为该哈希、记录 `aligned_hosts = sorted(S)` 并刷新祖先文本；其他任何状态绝不推进基线。**
- 告警透传：`unclassified`、`missing_host_section`、`content_after_host_section` 及全局规则超字符阈值告警均进入报告与提醒指纹（`missing_host_section` / `content_after_host_section` 随资产进入指纹），杜绝结构损坏后静默失效。
- 对齐工单固定提示：「新增共享规则须插在 `## 宿主专属` 之上」。

---

## 五、防刷屏轻提醒状态机（保持 MCP 7 工具与 `Service.meta()` 零写不变）

1. **架构分层与 `93a7593` 只读零写守卫兼容**：
   - `Service.meta()`（服务于 CLI `meta`、Web 只读查询与直接 Python 调用）保持**无条件严格只读零写**，绝不扫描宿主目录或创建回执文件。
   - 漂移快检与回执写入严格限定在 **MCP 协议适配层**（`memhub/mcp_server.py`），通过内部显式传递启动参数 `--agent`（`_serve(hub, tools, agent)` → `_invoke(hub, tools, params, *, agent)`），且仅在 `Service.meta()` 严格读事务成功返回之后执行（避免 `DB_BUSY` 失败时误消费提醒）。
   - `host_roots` 为空（缺失状态、`{}`）或有效宿主 `< 2` 或 `--agent`（小写规范化后）不在已配置 `host_roots` 键集合中时（如默认 `"user"` 或未知 agent），直接返回原 `Service.meta()` 结果，保持 100% 零新增宿主扫描、零 `drift_seen/` 创建。
   - 注：MCP 服务启动阶段既有 `hub.sync(limit=16)` 机制保持不变；Wave 5 零写契约限定于 Wave 5 逻辑本身及单次 `memory_meta` 调用（任何时刻对 `hub.sqlite3` 与宿主目录 100% 零写）。
2. **漂移指纹（不含内容哈希，防编辑期反复打扰）**：
   - `drift_fp = sha256(按 asset_id 排序拼接所有非 aligned/linked 项及含结构告警项的 (asset_id, status, sorted_warnings))[:16]`。
   - 不包含任何内容哈希，仅当漂移资产集合、判定状态或结构告警集合变化时才产生新指纹；若所有资产均 `aligned`/`linked` 且无结构告警，则不产生指纹也不触发提醒。
3. **每宿主各提醒一次 + 内核原子回执锁**：
   - 在 MCP 进程内存中按 `(host, abs_path) → (size, mtime_ns, parsed_result)` 缓存解析结果避免重复读盘（仅作读缓存键，绝不参与方向判定）。
   - 检出需提醒指纹时，将回执目录锚定于 `hub.root / "data" / "drift_seen"`（校验父目录非重解析点且不与任何宿主目录重叠），对规范化宿主 ID `host`（必属 `HostLayout` 安全 ASCII 标识符，严禁直接拼接未校验的 `--agent`）执行 OS 原子创建：
     `os.open(drift_seen_dir / f"{drift_fp}.{host}.seen", os.O_CREAT | os.O_EXCL | os.O_WRONLY)` 并立即关闭描述符：
     - 仅独占创建成功时在 `memory_meta` 返回字典中附带可选字段 `prompt_drift`（含 `drift_fp`、`host`、受影响资产摘要及建议执行的 CLI 命令 `hub.py prompts brief`）；
     - 并发进程或后续对话命中 `FileExistsError` 静默不附带 `prompt_drift`；
     - 任何目录只读或 IO / 状态异常静默降级，绝不阻断 `memory_meta`。
   - 显式检查（CLI `prompts check` 非 `--readonly` 模式 / 阶段 2 管理台刷新）顺手清理 `data/drift_seen/` 中不属于当前活跃 `drift_fp` 的过期 `.seen` 文件（若目录尚不存在则不创建）。

---

## 六、独立冷备产物与「新机装配工单」

### 1. 与 Wave 1 记忆快照彻底解耦
为了不破坏 `memhub/cloud.py` 对记忆快照 `.zip` 的固定文件名集合与 `schema_version` / 冲突校验，且避免 `auto_push` 后台任务扫描宿主目录或被敏感扫描阻断记忆备份：
- **云盘冲突扫描隔离补丁（核查必改）**：收窄 `memhub/cloud.py:_catalog()` 的冲突副本检查，将全根 `directory.rglob("* (1).*")` 改为仅扫描云盘根目录直接子项及快照引擎专属的 `snapshots/`、`heads/` 目录，**禁止递归进入 `portable/`**，确保 `portable/` 中的云盘冲突副本绝不会触发 `CLOUD_CONFLICT_COPY` 阻断 `cloud.pull()` 或污染 `cloud.status()`。
- **独立目录与流式盘安全发布**：存放在 `<cloud_dir>/portable/<device_id>_<utc_ts_us>.zip` 与同名轻量伴随清单 `<device_id>_<utc_ts_us>.manifest.json`（先在本地临时区——生产为 `%TEMP%`，`.test-*` 隔离根为其内部隔离临时目录——打包、计算 `zip_sha256`/`zip_size`/`content_sha256`，再通过独占 `xb` 流式拷贝至云盘并 `fsync`，最后独占发布清单；严禁在云盘创建 `.tmp`，并校验 `portable/` 非重解析点且不与宿主目录重叠）。
- **写出时机与去重**：仅在已配置 `host_roots`、有效 UUID4 `device_id`（直接只读 `LocalState(root).read_readonly()`，绝不触发 `Service.device_id` 隐式初始化）且已配置 `cloud_dir` 时，于显式治理路径（`prompts check` 或 `prompts export`）检测到 `content_sha256` 较本设备最新有效 `portable` 清单发生变化（或显式 `--force`）时按需写出；写出失败仅在治理报告中提示，绝不影响记忆备份，不修改 `heads/`、`change_seq`、`last_push` 或任何同步水位，绝不接入 `auto_push`。
- **打包内容与选择性密钥过滤**：按已配置宿主白名单收录各宿主全局主规则文件、专属规则子目录与 `skills/`（归档内按 `<host_id>/<rel_posix>` 组织，**只记逻辑相对路径、绝不收录 `baseline/` 与 `local_state.json`**）。打包前单次读取验证后文件字节并复用 `memhub/context_pack.py:redact_outbound_text(text, slot=False)`：
  - **仅当命中 `counts.get("密钥")` 或 `counts.get("私钥")` 时跳过该单个文件**（不因 `"本机路径"`、`"邮箱"`、`"手机号"` 误杀正常规则与 Skill），并在报告与清单统计中列出相对路径、命中类别与计数（绝不输出原文），不中止整包生成；
  - 未命中的文件直接写入**同一次读取的原始字节**（防 TOCTOU）；非 UTF-8 二进制文件检查原始字节不含 PEM 私钥头 `b"PRIVATE KEY-----"` 后按原字节打包。

### 2. 新机解包与装配工单四条死护栏
- 仅在新机显式配置 `host_roots` 后，方可只读扫描 `<cloud_dir>/portable/*.manifest.json` 列出或选择冷备包（按时间戳倒序，忽略无伴随有效清单的孤立 `.zip`）。
- 选定冷备包后校验 ZIP `sha256` 与清单一致，严格过滤归档路径（拒绝绝对路径、`..`、符号链接外链条目、`baseline/`、`local_state.json` 及超限体积膨胀），解包至项目隔离目录 `data/staging/restore_<bundle_id>/`。
- 生成工单时在此环节对解包出的 UTF-8 文本嗅探 Windows 绝对路径（`[A-Za-z]:\\...` 及 `[A-Za-z]:/...`），生成路径核对表（日常漂移检查不做路径嗅探），并只读比对当前新机 `host_roots` 标出目标同名已有文件清单。
- **工单强制四条护栏**（结构化字段与渲染文本同时强制包含）：
  1. **先审后写**：必先输出原样写入清单、路径/盘符替换对照表、单列的可选过时/冗余精简建议（**默认全部否决**）；
  2. **默认保真**：除经确认的路径替换外，未获逐项批准严禁删改或重写老规则；
  3. **禁静默覆盖**：目标目录已有同名文件时必先输出 Diff 由用户选覆盖 / 合并 / 跳过；
  4. **确认门禁与验真**：未收到明确授权严禁调用写文件工具；获准写入前先备份目标旧文件，原样还原的文件写后校验 SHA-256，改过本机路径的文件展示最终 Diff。

---

## 七、分阶段验证与测试要点
1. **阶段 1（CLI 先行）**：通过极简 CLI 子命令组 `hub.py [--root ROOT] prompts ...`（含配置 `roots` / `set-root` / `remove-root` / `override` / `unshare` 与治理主流程 `check` / `brief` / `export` / `restore-brief`）配合 `.test-*` 隔离根中的模拟 `host_roots` 跑通并验证 2~4 周。`prompts` 命令组在 `cli.py:dispatch()` 中独立早返回分派，全程无需打开核心 `hub.sqlite3`。
2. **阶段 2（UI 收编）**：稳定后挂入「平台接入」二级子面板，保持左侧 3 导航低密度布局。
3. **核心必测项**（全部通过 `host_roots` 注入隔离目录，严禁触碰真实 `~/.gemini` / `~/.codex`）：
   - 空配置（缺失状态 / 旧状态 / `{}`）：CLI、MCP `memory_meta`、核心 `Service.meta()` 全部零宿主扫描、零 `drift_seen/` 创建、文件快照零变化；
   - 围栏未闭合 / 重复 `## 宿主专属` → `unclassified`；`## 宿主专属` 后接新 `#`/`##` 标题 → 回归 `shared` + `content_after_host_section`；无 `## 宿主专属` → 全文 `shared` + `missing_host_section`；共享区字符数超阈值预警；
   - 已在基线的共享 Skill 被单端删除 → 报 `unilateral`（`single_host_delete`）不静默降级；`.system` 等点目录、`*.key`/`*.pyc`/`__pycache__`/`>1MB` 与内部嵌套链接自动排除；`host_only_overrides` 与 `unshare` 生效；Skill 级 symlink/junction 标 `linked`；
   - 所有已配置宿主均合法且哈希相等时推进基线、`aligned_hosts` 与 `ancestors/`，其余任何状态绝不推进；无基线分歧显示「未初始化分歧」；
   - 新宿主（通过扩展注册表测试第 3 宿主如 `workbuddy`）首次加入 `host_roots` 时，以老基线 `B` 推荐同步给新宿主（绝不反向覆盖老宿主）；单边删除中立询问不推删除；
   - `memory_meta` 多进程并发 `O_EXCL` 按已配置宿主各触发 1 次、`drift_fp` 编辑期内容改写不刷屏、未知/`user` agent 跳过提醒、只读异常静默降级，且直接调用 `Service.meta()` 始终零写；
   - 独立 `portable/` 冷备不污染 `snapshots/`、不阻断 `cloud.push()` / `pull()` / `status()`（含 `portable/` 下出现 `* (1).*` 冲突副本场景）、单文件命中密钥/私钥仅跳过不中止整包（含本机路径的正常规则不被误杀）、无云盘 `.tmp`、按需哈希去重、`restore-brief` 隔离解包 + Windows 绝对路径嗅探 + 四条护栏完整输出。
