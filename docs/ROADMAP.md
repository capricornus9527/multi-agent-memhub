# 忆桥 MemoBridge 后续方向

2026-12-16 · 版本划分供规划，具体内容可随实际使用反馈调整。

**V1.0** 先让新用户顺利安装、验证跨助手记忆和断线接力，确保升级与恢复保留个人资料。正式发布前提醒负责人修改并确认名称和图标，详见[发布验收](V1-RELEASE.md)。

| 版本 | 重点 | 预期体验 |
| --- | --- | --- |
| V1.1 | 主动记忆维护、新项目接力与常规软件更新 | 主库升级至 Schema v5。新项目双向接力默认开启（向导透明说明、仅主目录、单项目永久可关），MCP 动态鉴权免重启；应用内默认周/日检查更新、一键下载校验重启并定时安全清理旧版本目录（覆盖安装包/便携版与 Git 预检）；同回合实时升降权 + 3–7 天便宜模型空闲三级分流整理；L0–L3 渐进召回、分类预算、独立探索白纸冷审、MCP 冷启动提速、宿主接入与三层规则只读体检。详见 [V1.1 执行计划](V1.1-PLAN.md)。 |
| V1.2 | 对话档案、回溯与规则按需调整 | 维护完整对话档案、创建日标题护栏、长聊自动章节切分与回跳、按需找回原文（含网页对话标题归档探讨）；支持模型与后端记忆管家按需调整全局规则及项目规则（三层规则授权写回与撤回）。 |
| V1.3 | 记忆互通与双管家 | 纯净聚焦共享记忆库：R0 仅含 A 类确定性小修与调优；主库冻结 Schema v5 保一键原地升级；新增受限外部记忆 MCP（`--propose-only` + 独立 `external_proposals` 人工审批）、Dot 在线本机闭环与可选第二管家（R4 仅落 P0 确定性水位/状态），以及网页版 ChatGPT 官方 Secure MCP Tunnel 优先验权（严格零额外 API 费用 + 个人 Plus 与实验室 Pro 账号严格隔离；管理台极简零打扰）。详见 [V1.3 执行计划](V1.3-PLAN.md)。 |
| V1.4 | 记忆质量与协作打磨 | 深化记忆长期质量度量和多助手体验，完善可选桌宠与圆桌体验。 |
| V2 | 跨平台自主协作 | 将现有 Codex–Antigravity 协作拓展为各平台之间互相调用（倾向以各平台 CLI 为主要调用底座，结合 MCP/ACP 等统一适配）；入口即临时主控（从哪个端对话就由该端暂掌拆解、串行写租约与交接）；以共享的“静态能力标签 + 动态额度/权重路由表”替代写死主从，按平台、账号、模型与实时额度状态委派、降级、接班与独立成果对照。桌宠可呈现真实协作状态。 |

## V1.1 · 新项目自动开通双向接力（已锁定执行）

2026-12-20 负责人最终定案纳入 V1.1 并调整为**默认开启**。目标是让新项目无需逐个手动配置即可无缝双向接力。

- **总开关默认开启（附透明授权说明）。** 首次安装/升级向导默认勾选开启并清晰说明会话读取范围；老用户若此前显式关闭则保留原选择。开启后仅自动登记新项目的主目录（`primary_workspace`），附加目录永不默认授权，不将接力权限扩散为自动写长期记忆。
- **两个方向分别验证 + MCP 动态鉴权。** Codex 和 Antigravity 各自在该项目出现首条有效来源会话后，按事件触发与退避自动核对项目绑定、来源实例、CLI 可执行路径缓存与读取权限。普通可写 MCP 固定注册 `memory_relay` 并在每次调用时实时复核授权，彻底规避运行中开通后需重启宿主的问题；空记忆/无活跃交接时由 `memory_meta` / `memory_recall` 返回轻量 `relay_hint` 防漏调。
- **支持单项目永久关闭。** 关闭后立即停止该项目的历史接力，总开关仍开启时也不能自动重开。换账号、目录重绑或授权失效时暂停并重新核验。

## V1.1 · 默认自动更新提醒、一键下载重启与定时清理（已锁定执行）

2026-12-20 负责人最终定案纳入 V1.1，统一覆盖 Windows 安装版/便携版与 Git 源码用户，达到常规桌面软件体验。

- **默认自动检查与提醒。** 全新安装默认开启静默版本检查（24 小时节拍、失败退避、按版本去重、保留隐私说明与手动关闭开关），发现新正式版后主动提醒并展示变更摘要与风险。
- **双稳定入口 + 并存普通版本目录 + 独立更新器。** 根目录保留稳定入口 `MemoBridge.exe`（管理台）、`MemoBridgeMcp.exe`（MCP stdio 转发器，升级后永久免改宿主配置）与 `MemoBridgeUpdater.exe`，程序本体按普通真实目录存于 `versions/vX.Y.Z/`（严禁符号链接/Junction）。下载官方 Release 并强校验包体、清单及逐文件 SHA-256，校验通过后校验 `data_schema_min/max` 兼容性，管理台经 WebView2 自然退出后原子切换活动版本并重启。
- **定时安全清理旧目录 + Git 源码统一预检。** 绝不强杀正在为外部宿主服务的旧版 MCP 进程；保留当前版 + 上一个稳定回退版，更旧版本在管理台启动与空闲检查时确认无占用后自动静默回收。Git 源码用户共用同一提醒 UI 并提供 `_preflight` 安全快进与冲突合并指引。

## V1.1 · 主动记忆维护（三级分流）、Schema v5 与高性价比前移项（已锁定执行）

- **Schema v5 正式落库**：`memory` 新增三级 `constraint_level`（`none` / `core` / `redline`）与五态 `state`（`active` / `implemented` / `considering` / `deferred` / `rejected`）；`version` 新增 `review_after`（复查时间，与 `expires_at` 过期分离）与 `evidence_json`（片段/文件/提交证据引用，支持五态失效校验）；本机派生侧新增召回热度与归一化查重指纹索引。
- **同回合实时升降权 + 便宜模型空闲三级分流**：用户显式表态同回合实时调整 `core` / `importance` / `state`（`redline` 仅显式变更、不因沉默衰减；单次临时破例不震荡权重）。管理台空闲按周期自动巡检（默认 5 天 / 120 小时，可选下限放宽至 1 小时以支持免费积分或充裕额度场景，上限 7 天，无变化 0 调用）：L1 纯本地确定性清理与证据校验；L2 便宜模型处理简单查重/导航摘要/标复查并将重要关键修改写入安静的“整理提案盒”；L3 重要修改默认存提案供人工一键采纳或点按强模型精核，可选开启带额度与频次硬上限的无头强模型自动复核（客观铁证更新可自动落盘留撤回，主观路线与红线仍存裁决卡）。
- **前移与打磨项**：独立探索 / 白纸冷审模式隔离（只放行 `redline` 硬约束与客观材料）、L0–L3 渐进召回 + `memory_meta(detail="compact")` + 分类预算/召回原因/同会话重复注入抑制 + 路径标签/Git 新鲜度信号、MCP 冷启动提速（预编译 `.pyc` + 惰性导入 + `hub.sync` 异步后置）、宿主能力/接入健康与三层规则只读体检、口令差分与「组会伴读」口令、项目管理二批 3 处小修，以及 Dreaming/`sessionFlow` 风格质量回归门禁。

## V1.2 · 模型与后端记忆管家按需调整规则（2026-12-21 前移）

2026-12-21 负责人确定将“三层规则授权写回及撤回”从 V1.3 前移纳入 V1.2 更新目标：

- **按需调整全局规则与项目规则**：支持对话模型及后端记忆管家在识别到规则冗余、冲突、过长或层级错位（如项目细节误写进全局规则）时，按需发起对全局规则（如宿主共享规则段）与项目规则（如 `AGENTS.md`）的调整。
- **分级授权与精确撤回**：默认适中（`moderate`），明确指令、低风险机械整理及常规细节微调可直接写回并留流水。红线增删、扩大授权、跨层搬迁、语义冲突、主动新增原则和疑似路径失效须先展示差异、理由与影响文件并确认，临时离线不代表失效。全部确认（`strict`）档逐笔确认。跨宿主只同步显式共享区及 L0 指针，保留宿主专属内容，项目规则仅按明确指令调整，禁止写入动态记忆。逐文件原子替换，保留完整备份与行级差异，撤回保留后续编辑，重叠冲突交用户裁决。

## V1.3 · 记忆互通与双管家（2026-12-25 `/grill-me` 最终拍板）

2026-12-24 经 Dot 反方复核与首轮收口、2026-12-25 经二次 `/grill-me` 补齐工程与体验细节后最终锁定，完整实施计划见 [V1.3 执行计划](V1.3-PLAN.md)（新增圆桌席位、邮件唤醒、通用 Skills 自动提炼、非 Codex 标题写回宿主侧栏、个人画像/首页大改版与 R5 Drive 全自动同步均正式顺延）：

- **核心先落范围**：`R0`（仅纳入 A 类 4 项确定性小修与调优：DSH 简报同步排查、WorkBuddy/DSH CLI 探测超时与挂起、管家限额与 CLI 核验报错拆分、深度回顾默认上限与 `codex_quota` 超时调优）+ `R1`（`--propose-only` 受限外部记忆 MCP 与独立 `external_proposals` 人工审批盒）+ `R2`（Dot 在线本机零依赖 CLI 闭环与可选第二管家）+ `E1/R3`（网页 ChatGPT 官方 Secure MCP Tunnel 优先最小合成验权）；`R4` 仅落 P0 确定性水位/状态与手动触发。
- **数据与升级契约**：主库继续冻结 Schema v5（保持 `v1.1.0–v1.2.3` 一键原地应用内升级与无损回退）；外部身份、scope 白名单、`external_proposals`（含幂等账本与回执）与 R4 水位全部落独立原子 JSON 文件，物理隔绝旧 `steward.json` 防 `_Patrol.scan / auto_upgrade` 误消费。
- **账号隔离、零费用与权限红线**：
  - **个人 Plus vs 实验室 Pro 严格隔离**：网页 ChatGPT 隧道与 Dot 仅允许绑定个人 Plus / Personal workspace，严禁将个人记忆与实验室 Pro 网页版互通；配置页、引导与接入提示词均显式标注账号归属并做防误绑提醒。
  - **严格零额外 API 费用**：官方隧道免费支持读写则全接、免费仅支持读则优雅降级为网页只读；若需 API 充值则直接放弃网页直连，专注本地 + Dot，不加做 Drive 同步。
  - Web 与 Dot 分设独立外部身份（默认关闭，不复用圆桌 `web_chatgpt`），按显式白名单授权 `scope`（含可选 `global`），服务端统一强制过滤 `private` 并脱敏；外部提案默认人工一键采纳/忽略，仅版本或语义冲突/手动精核时才调 L3；本地第一管家（L2→L3）实时链路完全独立。
- **管理台极简零打扰 UI**：保持左侧 5 个主导航不变；「平台与 MCP」集中管理外部助手开关、白名单、账号提醒、一键生成接入提示词与状态；「记忆管家」不增第二管家新状态卡，统一审核提案卡片（带来源徽标与来源筛选）。
- **推进顺序**：先零 Codex 额度完成 E1 个人 Plus 合成隧道验权并锁定 `docs/V1.3-PLAN.md`，待 Codex 额度重置后按清单串行实施与隔离验收。

## 待定版本

- **V2 多智能体协作技术调研：T3 Code（V2 候选方向，暂不改代码、不锁定方案）**（2026-12-24）：面向“将现有 Codex–Antigravity 协作拓展为各平台之间互相调用（倾向走各平台 CLI 底座）”的 V2 目标，调研 [pingdotgg/t3code](https://github.com/pingdotgg/t3code)（MIT 源码许可，BYOS 本地控制面架构），重点参考其 Orchestration V2 架构、统一 Agent 适配层（驱动多平台 CLI）与 ACP（Agent Client Protocol）协议、跨平台任务委派（含权限分级）、上下文接力、任务状态与事件日志、Git worktree 并行隔离机制；结合 MemoBridge 现有圆桌、记忆共享与任务接力能力，评估可复用的设计及互补集成方式（如记忆/交接层与编排执行层解耦、CLI/MCP/ACP 互操作），避免重复实现已成熟的编排功能。
- **记忆机制前沿调研与经验证的 Skills 自动提炼（V1.4+ 后续版本待办，不影响 V1.3）**（2026-12-24）：结合 V1.3 实际实现，调研 *Task-Specific Agent Memory*、*Anti-Persistence*、*Execute-Distill-Verify* 和 *MemCryst* 等论文，重点探索经验适用范围、事实与推断分离、错误记忆纠正、任务反馈及经验证的 Skills 自动提炼机制；优先复用现有双管家与记忆审核体系，评估实际收益与实现成本，避免重复建设与过度设计。
- **跨平台 MCP 服务管理**（2026-12-17，低优先级，不纳入 V1 收尾）。参考 Cockpit Tools 的「MCP 服务」页，每行一个服务，每列一个平台（如 Codex、Antigravity）。可搜索服务、筛选平台，查看各平台的启用、停用或未配置状态，直接添加或切换服务，并标出同一服务在不同平台的配置差异。

## 开源参考

从使用问题出发核对上游版本、许可、Windows 兼容性、隐私和成本。语义检索、向量库及额外模型服务按实测缺口评估。

- [OpenAI Codex `codex-rs/memories`](https://github.com/openai/codex/tree/main/codex-rs/memories)（Apache-2.0）与 ChatGPT Dreaming V3 用于对照两阶段解耦（抽取/整合）、渐进导航摘要、冷却/额度护栏（`guard.rs`）及时效性评估维度。
- [HarryHeYu/sessionFlow](https://github.com/HarryHeYu/sessionFlow)（MIT）用于对照片段级证据五态校验与跨助手隐藏约束四组对照实验（`continuity-proof`）。
- [Gentleman-Programming/engram](https://github.com/Gentleman-Programming/engram)（MIT）用于对照 `review_after` 复查机制与项目边界保护。
- [Fqh22/workspace-memory](https://github.com/Fqh22/workspace-memory) 用于对照工作区 Git 新鲜度信号、路径绑定标签与 Prompt-Cache 友好前缀。
- [Velopack](https://github.com/velopack/velopack)（MIT）与 [Squirrel.Windows](https://github.com/Squirrel/Squirrel.Windows)（MIT）用于对照 Windows 稳定入口、并行版本目录、失败回退与旧版延迟清理（不照搬其强杀包内进程策略）。
- [腾讯 Hy-Memory / MemHub](https://github.com/Tencent-Hunyuan/Hy-Memory)（Apache-2.0，不支持 Windows）与 [Hindsight](https://github.com/hindsightai/hindsight)（MIT）用于对照授权分层、事实与判断分离和后台整理。
- [shibing624/memhub](https://github.com/shibing624/memhub)（Apache-2.0）与 [OpenViking](https://github.com/volcengine/OpenViking)（核心 AGPL-3.0，仅借鉴思路）用于对照记忆演化、分层检索和上下文预算。
- [Agent HUD](https://github.com/jazzenchen/agent-hud-open)（Apache-2.0）用于对照安装引导、平台能力矩阵与只读探测。
- [ReefRuan/AgentReflect](https://github.com/ReefRuan/AgentReflect)（AGPL-3.0-only，仅研究思路，留 V2 评估）。
- [pingdotgg/t3code](https://github.com/pingdotgg/t3code)（MIT，留 V2 评估）用于对照 Orchestration V2 编排架构、统一 Agent 适配层与 ACP 协议、跨平台任务委派、上下文接力、任务状态与事件日志，以及 Git worktree 并行隔离与互补集成边界。
