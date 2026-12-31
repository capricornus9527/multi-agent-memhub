# 忆桥 MemoBridge · 私人 AI 记忆中枢

[下载 Windows x64 已发布版本](https://github.com/capricornus9527/multi-agent-memhub/releases/latest) · [版本变更](HISTORY.md) · [v1.4.5 发布说明](docs/V1-NOTES.md)

## V1.4.5 更新亮点

- **更正与撤销**。召回、简报和接力核对当前依据。长聊可分批续跑，遇到缺页保留原文。
- **灵感**。可以保存、查找、修订或撤回想法，查看原话与提议来源。个人网页按接收者、项目与类别授权。

### 独立桌宠

- **桌宠成为官方可选组件**。安装器和便携包只包含核心。升级后到「实用工具 → AI 娘办公区」在线装回桌宠，或选择可信来源的本地 `MemoBridge-pet.zip`。原启用标记、配置、角色包和背景均保留。
- **核心和桌宠分别发布**。核心从 `v1.4.4` 起只检查 `vX.Y.Z` 核心包。桌宠从 `pet-v1.0.0` 起单独发布。在办公区点「检查更新」，可直接安装与当前核心兼容的最新桌宠。若更高版本需要新版核心，管理台会提示，仍可使用兼容版。更新核心也会保留已安装的桌宠。
- **桌宠独立更新与卸载**。组件会检查接口与核心兼容范围，安装验活失败会回退。卸载保留个人素材。发布包只提供 SHA-256 完整性校验，未进行代码数字签名。

**主库独占升级至 Schema v6，档案库保持 Schema v1**。升级前停止全部宿主，核验程序与数据的成对恢复点。出现新写入、撤销或权限收紧后，禁止用旧快照覆盖或单独切回旧程序。旧版签名与新签名不同的档案不会自动合并。下载后请核对发布页 SHA-256，旧版迁移详见[安装与升级指南](docs/V1-GUIDE.md)。本页的 `data/` 与 `views/` 均相对用户根。

## 安装与使用

- **Windows x64 桌面版**双击 `MemoBridge-Setup.exe` 安装（支持全新安装与旧版升级，默认提供立即启动与桌面快捷方式）。也可完整解压 `MemoBridge-portable.zip` 后双击 `MemoBridge.exe`。两者均附带预编译 Python 环境，独立窗口需要微软 WebView2 Runtime。无需在浏览器打开。
- **开箱体验优化、虚拟盘兼容与外部自动修订回执修复（V1.3.2）**：修复 Dot / 网页 ChatGPT 低风险自动修订在存在对话档案库时已落库却误报 `TARGET_CHANGED` 的问题；修复 Google Drive 等虚拟盘普通文件 `st_nlink=0` 误判硬链接问题；新增首页 3 步新手引导、随手记自动生成槽位、记忆管家三档快捷预设与三态全局健康状态栏，并修复云盘最近写入显示、命令行管理台只读割裂、子页签归属与响应式排版等真机问题。
- **外部个人助手全自动接入与免打扰入库（V1.3.1）**：独立「外部助手」页支持按需启用 Dot（一键生成跨版本 `dot-memobridge.cmd` 短命 STDIO 入口）与网页 ChatGPT（内置一键下载并核验官方 `tunnel-client`、Windows DPAPI 本机加密凭据与随开关自动无黑框启停保活）；默认开启低风险自动入库（普通增/改/撤直落主库并记入「近期整理」可一键撤回），仅核心红线与冲突进待确认并支持聊天顺口提醒及本地可信 AI 口头代办；「工具与设置」提供开机静默启动到托盘开关，并恢复 DSH `AGENTS.md` 自动简报同步。
- **应用内自动更新与稳定入口**默认开启静默版本检查（24 小时节拍，可随时关闭），发现新版自动弹窗提醒（支持 7 天后再提醒一次，随后转为侧栏安静入口）。兼容版本可一键更新并重启，验活失败时回退到兼容程序。跨主库版本请使用新版 Setup。稳定入口 `MemoBridge.exe` 与 `MemoBridgeMcp.exe` 让后续升级无需再改各 AI 客户端的 MCP 配置。
- **独立对话档案与全历史自动记忆（V1.2）**：在获得授权后，将 Codex、Antigravity（桌面/CLI）、WorkBuddy、DSH 及 ChatGPT 官方导出包增量归档至本机独立档案库 `archive.sqlite3`，支持中文全文检索与遗忘记录防复活；配合后台深度回顾、按需分层简报、只读「关于我」与按创建日自动整理标题，让本地多个 AI 工具共享类似 ChatGPT 网页版的长期理解能力。
- **记忆管家升级、加密换机备份与全新五入口界面（V1.2）**：管理台精简为「我的内容（项目进展 / 个人记忆）+ 系统功能（记忆管家 / 平台与 MCP / 工具与设置）」五入口与深浅双主题；记忆管家支持为日常整理与重要复核分别选择平台和模型，规则同步支持分级授权与保留后续手改的精确撤回；换机备份采用 Windows 原生端到端加密，并与普通云盘快照物理隔离。
- **便携版创建快捷方式**可在启动后右键系统托盘中的忆桥图标。最小化收进托盘，双击图标或原快捷方式恢复窗口。关窗退出管理台，已独立启动的桌宠可继续运行。
- **交给助手安装**可复制[安装任务说明](docs/V1-GUIDE.md#首次安装)。也可先读[版本说明](docs/V1-NOTES.md)了解实测范围。

面向多 AI 工具协同的**本地优先（Local-First）共享记忆中枢、项目管理台与多 AI 圆桌协作台**。

多个本机 AI 客户端（Antigravity、Codex、Claude、Cursor 等任意支持 MCP 或 CLI 的工具）通过各自的 stdio MCP 服务共用同一份本地 SQLite 数据库（`data/hub.sqlite3`），并配有一套开箱即用的本地 Web / 独立 App 管理台。

## 核心能力一览

- [按项目接力](docs/V1-GUIDE.md#接入与恢复)可在明确授权后定位 Codex 或 Antigravity 近期会话。另有按变化整理和三类手动网页简报。
- [AI 娘办公区](https://github.com/capricornus9527/multi-agent-memhub/blob/pet-v1.0.0/addons/pet/README.md)提供 GPT、Gemini、Claude 和 DeepSeek 四套多姿态形象，另有通用角色。采样、历史读取和模型调用须单独开启。

- **跨平台共享记忆**：每条记忆拥有稳定 `mid`、本库版本 `vid` 与跨设备 `vuid`，支持决策 / 避坑 / 事实 / 偏好 / 任务交接五类结构化沉淀、全文检索与双向 Markdown 同步。
- **项目管理与安全归档**：管理台内置「我的项目 / 扫描与整理 / 已归档」三栏面板，支持 Windows 原生文件资源管理器选目录、自动识别已有未关联项目与搬家目录、安全归档（不删文件不删记忆、保留未完交接原貌、历史记忆仍可直接搜索翻阅）及平台参与足迹展示。
- **多 AI 圆桌会议（Wave 7）**：支持本机 CLI 自动席位（Antigravity / Codex，统一只读隔离）、ChatGPT 桌面端 MCP 席位与网页 AI（Gemini / 混元 / 文心等）剪贴板接力并行讨论，群主可随时插话、追加轮次或触发独立冷审。
- **5 秒项目唤醒与接力（Wave 3）**：一键打包项目置顶硬红线、活跃交接、近期决策与个人说明书（自动脱敏且排除 `private`），直接粘贴给任意网页 AI 或空投至 `.memhub/ACTIVE_BRIEF.md`。
- **本地资料目录与桌面收件口（Wave 4）**：物理隔离的本地资料索引（Jupyter / Zotero / 项目文档 / 办公文件夹）与可一键撤销的桌面文件整理助手。
- **多宿主规则治理与私有云盘双机同步（Wave 5 + Cloud）**：动态支持任意自定义宿主 ID 的全局规则与 Skill 漂移检测、冷备迁移，以及基于不可变快照的跨设备云盘同步与可视化冲突裁决。

## 源码开发与本地调试

**环境要求**：Windows 10/11、Python 3.12+（自带 SQLite ≥ 3.45）。核心代码全部使用 Python 标准库，仅 MCP 协议层需安装官方 `mcp==2.3.0`。

### 1. 克隆仓库并准备虚拟环境

将本仓库克隆到本机**任意不含符号链接的普通目录**，在项目根目录打开 PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install mcp==2.3.0
```

### 2. 初始化并启动可交互管理台

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -B -u -X utf8 hub.py preflight --json
# 仅当状态为 empty 或 ready 时继续。升级、冲突或未完成状态见迁出指南。
& $py -B -u -X utf8 hub.py init
& $py -B -u -X utf8 hub.py doctor
& $py -B -u -X utf8 hub.py verify
& $py -B -u -X utf8 hub.py web --app
```

打开管理台后：
- 在「发给 AI」的项目栏点击 **「管理项目」**，可直接通过系统文件资源管理器选择项目目录、扫描整理已有文件夹、置顶常用项目或安全归档旧项目。
- 在「设置与同步 → 平台接入」中一键复制对应平台的 MCP 配置（JSON / TOML）或 CLI 片段，粘贴到你使用的 AI 客户端即可接入（也可自由新增任意自定义 AI 平台）。
- 关闭最后一个窗口后，后台服务默认等待 3 秒自动退出；如需普通浏览器标签页打开，可使用 `hub.py web --open`（按 `Ctrl+C` 停止）。

### 3. 一键生成本机带图标快捷方式

在项目根目录的 PowerShell 运行：

```powershell
.\创建管理台快捷方式.ps1
```

即可在仓库根目录生成带图标的 **MemoBridge 管理台.lnk**（可复制到桌面或固定到开始菜单），以后双击即开。换电脑或移动仓库目录后，在新路径重新运行一次即可；`*.lnk` 已由 `.gitignore` 忽略，不会污染 Git 仓库。若系统限制运行 `.ps1` 脚本，可直接运行 `& $py -B -u -X utf8 hub.py launcher`。

详细操作见[使用手册](docs/USAGE.md)；底层架构、并发锁模型、检索消融与崩溃恢复实测见[设计说明](docs/DESIGN.md)。

## 项目管理、归档与平台泛化

- **稳态顶栏与三栏管理**：顶栏固定展示「置顶 + 最近常用」项目胶囊，切换项目不乱跳顺序；管理弹窗分为 **「我的项目 / 扫描与整理 / 已归档」** 三栏，支持系统原生文件夹选择框。
- **智能目录整理**：扫描常用根目录第一层子文件夹，自动区分「直接关联到已有项目」（避免重复创建空项目）、「可能已搬家的项目」与「尚未收录的新文件夹」，支持批量添加、撤销与「不再推荐」。
- **无损归档与乐观锁恢复**：归档仅隐藏本机顶栏与日常待办，不删硬盘文件、不改未完交接状态；搜索或直达仍可翻阅历史记忆，恢复使用时可逐项勾选是否顺手收起旧交接。
- **彻底泛化**：不绑定特定 AI 客户端，内置 Antigravity / Codex 模板并支持任意自定义平台与动态宿主 ID（含数字开头）。

## 多 AI 圆桌会议（Wave 7）

在管理台切到 **「多 AI 圆桌」** 即可组织多模型并行讨论同一议题（可按需挂载只读项目源码目录）：

- **本机自动席位**：支持调用本机 `codex` / `agy` CLI（只读权限隔离、自动禁写与命令拦截）。每次发言默认限时 300 秒，深度讨论或挂载源码时为 420 秒。席位单独设置的 `timeout_s` 优先。
网页回复按任务回执匹配，可乱序返回。Work 专用连接仅领取本席任务并提交发言，需逐场邀请，能否免重复确认取决于宿主。
- **独立数据隔离**：圆桌记录独立存于 `data/roundtable.sqlite3`，不污染核心记忆库；通过 `roundtable_read` 与 `roundtable_act` 接入 MCP（可写连接默认 8 个记忆工具和 2 个圆桌工具）。

## Wave 4 本地资料总目录与桌面收件口

在「记忆浏览」顶栏从「核心记忆」切到「本地资料目录」。先点「管理来源」添加白名单，再点「增量扫描」。可以按标题、摘录、路径和来源类型查找资料，选中条目查看完整路径与元信息。

- **双层隔离**。核心记忆在 `data/hub.sqlite3`，本机索引和移动日志在 `data/catalog.sqlite3`。目录条目不进入核心记忆或云盘快照，`memory_recall` 不返回目录条目或提示，不干扰核心记忆工具。
- **四类来源**。支持 Jupyter 笔记本、Zotero、项目 README 与 docs、授权办公资料夹。Zotero 仅读本机 API、JSON 快照或 `zotero.sqlite.bak`，不打开或复制活跃的 `zotero.sqlite`。
- **桌面收件口整理助手**。打开「桌面收件口整理」只生成建议。核对目标目录和重名策略后，点击「仅移动勾选文件」。可按批次查看逐项结果并一键撤销。重建目录保留移动日志。

`hub.py catalog` 用于管理来源、扫描与检索。`hub.py inbox` 可扫描、查历史和按批次撤销，确认移动在管理台完成。详见[本地资料总目录与桌面收件口](docs/USAGE.md#本地资料总目录与桌面收件口)。

```powershell
& $py -B -u -X utf8 hub.py catalog sources
& $py -B -u -X utf8 hub.py catalog search '数据来源' --type jupyter
& $py -B -u -X utf8 hub.py inbox history --limit 5
```

## Wave 3 项目唤醒与 5 秒接力

在「记忆浏览」顶部点击「手头在忙什么」里的交接条目，或选择作用域后展开「30 秒项目唤醒卡」。先看置顶硬红线，再看交接、近期决策、避坑和成果摘要。

- **Context Pack / 5 秒接力** 可选写代码、独立冷审、快速交接三个预设，按需附加全局偏好、300 字个人说明书、工作流和履历素材。无 MCP 的项目可直接接收 `.memhub/ACTIVE_BRIEF.md`。
- **网页 AI 反哺** 可复制待提纯包，粘贴回复后预览、逐条勾选并确认入库。详情页的「升格经验」可把经验复制到 `global` 或 `domain:*`，继承原记忆的实时可见性。
- **成果证据账本** 按作用域汇总真实成果。严禁 AI 编造任何未核实的量化数字或指标。

上述出站包统一排除 `private` 并用正则脱敏，分享前请复核内容。本机唤醒卡和 `search` 仍能读取私有记忆。[使用手册](docs/USAGE.md#项目唤醒与接力)列出固定槽位、预设和空投用法。

```powershell
& $py -B -u -X utf8 hub.py note '复核提醒' '先核对数据来源' --scope 演示项目 --pinned
& $py -B -u -X utf8 hub.py search '数据来源' --scope 演示项目
& $py -B -u -X utf8 hub.py brief --scope 演示项目 --preset quick_handoff
```

## Wave 2 记忆治理与协作

「记忆浏览」可按来源和状态筛选，查看版本差异与 `vuid`，打开本机 Markdown，置顶硬红线、切换公开或仅自用、归档或恢复。合并作用域前自动预检，存在槽位冲突时禁止确认。「平台接入」可分别复制接入配置和协作规则模板。

可写 MCP 默认 10 个工具，另可单独授权接力工具。先用 `memory_meta` 和 `memory_recall` 查上下文，传真实项目目录 `workspace_path` 按本机绑定对齐作用域。显式 `scope` 优先，冲突时不覆盖绑定，`global` 和 `domain:*` 永不重映射。

`memory_record` 返回 `near_duplicate` 时先比对候选，优先用 `memory_supersede` 更新，确需新建才复用原请求号加 `force=true`。续写或接续 `memory_handoff` 优先传 `expected_vuid`，兼容 `expected_vid`。用 `memory_timeline` 追溯版本，用 `memory_sync_md` 同步手改。严禁存入账号密码和密钥。

## 同步与备份

**首次从 v3 升到 v4 前，先关闭所有客户端中正在运行的旧版 v3 MCP 进程。** 保留原件，按[升级指南](docs/V1-GUIDE.md)先做预检，再对暂存副本逐级升级。完成后从新版入口重启各客户端。自 v4 起，常驻进程检测到架构版本不匹配时会拒绝写入并返回 `SCHEMA_MISMATCH`。

在管理台「同步与备份」中先同步 Markdown 手改，再配置私有云盘专用目录。源机推送快照，等 Google Drive 同步后在另一台拉取合并。有冲突时对照远端和本地版本裁决，完成后再推送一次。

```powershell
& $py -B -u -X utf8 hub.py cloud config --cloud-dir 'G:\我的云端硬盘\MemoBridge'
& $py -B -u -X utf8 hub.py cloud status
& $py -B -u -X utf8 hub.py cloud push
```

**活跃数据库始终留在本地。** 推送成功表示「已写入本地云盘目录，待 Google Drive 同步」。`private` 仅限制对外出站，私有快照仍包含这些记忆，本机接入的云端模型也可能读取它们。新机重配、自动推送、冲突裁决及独立旧库的 JSONL 合入见[双机同步指南](docs/USAGE.md#云盘快照与双机同步)。

| 位置 | 内容 |
| --- | --- |
| `hub.py`、`memhub/` | CLI、领域服务、数据库与同步、检索、Web、MCP、多 AI 圆桌 |
| `创建管理台快捷方式.ps1` | 跨路径一键生成本机带图标快捷方式 `MemoBridge 管理台.lnk` |
| 程序侧 `integrations/generated/` 与用户侧 `integrations/platforms.json` | 可重建接入片段与个人平台注册分开保存 |
| `data/hub.sqlite3` | 本机权威记忆数据，含不可变历史、幂等结果、同步状态与冲突 |
| `data/roundtable.sqlite3` | 独立多 AI 圆桌会议数据，与核心记忆库隔离 |
| `data/catalog.sqlite3` | 本机资料索引与桌面移动日志，索引可重建，删除库会丢失撤销记录 |
| `data/local_state.json` | 本机设备标识、项目偏好/归档/路径绑定、云盘目录、同步水位与白名单，换机时不要复制 |
| `views/` | 可编辑记忆与自动生成的只读 `INDEX.md` |
| `tests/` | 公开的协议、发行清单、角色资源及平台接入测试 |

## 授权与兼容性

忆桥（MemoBridge）沿用原 MemHub 的用户根、项目声明与视图标记。新接入默认 MCP 服务键为 `capricornus_memobridge`，旧配置应先核对程序路径、参数与资料根，勿按服务名批量替换。同一平台不要重复加载指向同一实例的旧、新条目。

自有代码与应用图标采用 [MIT 许可](LICENSE)。[圆桌头像](memhub/web_assets/rt_avatars/CREDITS.md)、[桌宠台词](https://github.com/capricornus9527/multi-agent-memhub/blob/pet-v1.0.0/addons/pet/DIALOGUE-LICENSE.txt)及第三方依赖各按对应声明处理。见[组件与素材声明](THIRD-PARTY.md)及[签名策略与隐私说明（Code signing policy）](https://github.com/capricornus9527/multi-agent-memhub/blob/HEAD/docs/CODE-SIGNING-POLICY.md)。

## 本地验证

本机验证环境为 Windows、Python 3.12.3、SQLite 3.45.1 与官方 `mcp==2.3.0`。`doctor` 要求 Python ≥ 3.12、SQLite ≥ 3.45。测试在项目根下建立并清理独立的 `.test-*` 目录。

```powershell
& $py -B -u -X utf8 -m unittest discover -s tests -t . -v
```

源码仓库只包含公开测试子集。跨机真实恢复未完成验收，首次尝试请使用专用测试资料并保留原机完整备份。生产回收仍仅预览。
