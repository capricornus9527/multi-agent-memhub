# MemHub Wave 7 设计规格：多 AI 圆桌会议（草案 v1.0）

- **日期**：2026-12-13
- **开发分支**：`feat/roundtable`（基于 `main` `d541cb8` 切出；与室友「可选多平台桌宠」分支并行开发，均走 PR 汇总）
- **状态**：草案 v1.0（已与用户对齐全部产品形态、交互、角色与边界；待 **Antigravity + ChatGPT 网页版 + Gemini 网页版** 三方技术审阅及 **Claude 独立冷审** 后定稿 v1.1，再进入实施计划与编码）
- **依赖与运行约束**：
  - 严格遵守项目 `AGENTS.md`：仅使用 `.venv\Scripts\python.exe -B -u -X utf8`；
  - `memhub/roundtable/` 核心 100% 使用 Python 3.12 标准库，零新增第三方依赖（`mcp==2.3.0` 仅限 `mcp_server.py` 协议层）；
  - 不修改核心记忆库 `data/hub.sqlite3` Schema（保持 `SCHEMA_VERSION = 4`），不污染日常记忆；
  - 严禁逆向任何 AI 网页端、抓 Cookie 或绕过验证码/反爬风控。

---

## 零、人话总览（1 分钟看懂）

「多 AI 圆桌会议」是挂载在 MemHub 驾驶舱「小工具库」第 4 格里的**极简版多 AI 微信群**：

1. **想拉谁上桌就勾谁**：开会前像拉微信群一样勾选嘉宾——支持全自动通道（本机官方 Codex、Antigravity 里的 Gemini/Claude、以及可选配置的 DeepSeek/Gemini 等官方 API），也支持把 **ChatGPT / Gemini 网页版** 作为可选中转席位拉进群。不勾网页版时全程全自动互聊；勾了网页版时无缝混排在同一个群里。
2. **微信式冒泡 + 极简摘要**：每出一条发言从最下方冒泡顶起历史消息，左边带专属头像和名字，气泡里只显示 **`@某某` + 1–2 句极简立场**（如「`@阿蓝` 我反对方案一，支持先做动态构图消融」），长篇大论默认折叠，点气泡才看全文。
3. **网页版零割裂中转**：轮到网页版 AI 时，对应气泡下方/右侧直接亮出 **「一键复制转发给 XX」**；你把网页回复整段粘贴到最底部统一输入框，系统凭提示词协议自动认出是谁说的、@了谁、核心观点是什么，自动换上它的头像和名字冒泡进群并派发给下一位。
4. **聊到一致自动收口 + AI 全权收尾**：参会 AI 在提示词协议里自带「是否达成一致」标记（0 额外模型调用）；达成一致后底部亮出 **「一键结束会议」**。散会后由 **Antigravity（我）全权接手**——自动读完整场记录、定方案，并由我自主判断要不要更新长期记忆、放进哪个项目、要不要导出留档，你不用手工填任何表。
5. **Claude 按需上桌与独立终审**：为 Claude 预留专属席位，平时不勾不耗每周额度；既可中途拉上桌讨论，也能在圆桌达成一致后一键请 Antigravity 里的 Claude 做一次独立冷审。
6. **高颜值一致性 + 头像/名字双方案比稿**：页面背景与配色严格继承现有 Cockpit 驾驶舱的深浅色主题体系；头像与昵称完全解耦成主题包，功能跑通后由 **Antigravity 和 Codex 各做一套美术素材与名字方案**供你直接切换挑选。

---

## 一、产品边界与明确非目标

### 核心范式
- **数据物理隔离**：原始多轮讨论全过程独立存入 `data/roundtable.sqlite3`（仿照 `data/catalog.sqlite3` 隔离模式），**绝不自动写入 `data/hub.sqlite3`**。
- **双入口共用同一会议室**：既可在 MemHub Web 端发起与围观全流程，也可在 Antigravity 对话里口头拉会、实时同步到 Web 看板，并由 Antigravity 通过极简 MCP 工具直接参会与收尾。
- **AI 自治判断收尾**：会议结束后，不要求用户手动填写分类表单；由 Antigravity 读取完整圆桌记录后，结合已有 MemHub 记忆上下文自主判断：最终拍板方案、是否需要新增/更新（`supersede`）长期记忆、归属哪个 `scope`、以及是否导出完整 `.md` 纪要留档。

### 明确非目标（写死防膨胀）
1. **不做网页端浏览器扩展 / 油猴脚本 / Headless 自动化驱动**：严禁模拟点击、抓取 Cookie、逆向非公开网页接口或绕过人机验证；网页 AI 仅通过合规的「一键复制提示词 + 统一输入框贴回自动识别」中转。
2. **不要求用户额外安装 `gemini-cli` 或 `claude-cli`**：Antigravity 已原生承载 Gemini 与 Claude 订阅并通过 MCP 直连 MemHub；本机 CLI 适配器首期专注自动发现已有的官方 `codex.exe`，保留扩展接口但不强依赖额外安装。
3. **不做实时双向 WebSocket / SSE 复杂推送框架**：沿用 Python 标准库 `ThreadingHTTPServer` 架构，前端通过轻量增量轮询（`after_id`）实现平滑冒泡刷新，零新增异步框架依赖。
4. **不做跨电脑圆桌记录云同步**：`data/roundtable.sqlite3` 与本机密钥文件 `data/roundtable_secrets.json` 均为纯本机资产，绝不纳入 `cloud.py` 云盘快照。
5. **不做圆桌内直接改写代码仓库或执行本机写命令**：Codex CLI 参会时强制使用只读/禁止写盘模式（仅纯文本讨论），防止多 AI 讨论阶段误改工作区文件。

---

## 二、类微信群聊前端交互、视觉审美与素材比稿解耦

### 1. 入口与防冲突布局
- 替换 [index.html](file:///e:/codex/多智能体记忆协同/memhub/web_assets/index.html#L284-L287) 中「小工具库」的第 4 格占位卡 `placeholder-tile`，新增标签卡 **「💬 多 AI 圆桌」**（`data-tool="roundtable"`），挂入 `<article id="tool-roundtable" class="card rt-root" hidden></article>` 容器。
- 所有圆桌界面 DOM 渲染、事件交互和样式均独立置于 `memhub/web_assets/roundtable.js` 与 `memhub/web_assets/roundtable.css`，与室友桌宠分支互不干扰。

### 2. 视觉审美与 Cockpit 主题一致性
- **主题无缝继承**：全部颜色、字体、圆角与阴影均基于 `app.css` 现有 CSS 变量（`data-theme="auto|light|dark"` 自动切换），绝不引入突兀的硬编码亮/暗配色。
- **群聊画布微质感背景**：
  - 浅色模式：极低饱和温润纸感底色 + 若隐若现的点阵/细网格纹理，搭配高对比柔和气泡卡片与克制阴影，阅读久不疲劳；
  - 深色模式：沉稳深石墨画布 + 细腻边框高光层次，保证长时间围观辩论护眼且有精致感。
- **克制的角色视觉区分**：每位参会 AI 拥有独立的柔和语义强调色（用于头像外环、`@提及` 胶囊和气泡左侧 3px 细边，而非高饱和花哨背景），气泡排版呼吸感充足。

### 3. 核心交互流（微信式群聊体验）
- **左侧轻栏（窄侧边，可折叠）**：
  - 「＋ 发起新圆桌」按钮（弹窗仅需填：议题、勾选本次上桌嘉宾、选 3 档思考力度、可选关联项目背景）；
  - 历史圆桌列表（显示议题标题、进行中/已达成一致/已归档状态徽标、参与人数）；
  - 底部「⚙️ 席位与外观」入口（配置可选官方 API Key、检查本机 Codex 状态、一键切换头像/名字主题包）。
- **右侧主群聊舞台**：
  - **顶部群信息条**：议题标题 + 在桌嘉宾头像排（悬停显示模型/状态：发言中脉冲点 / 等转发橙点 / 已一致绿点）+ 轮次与共识进度胶囊（如 `第 2 轮 · 共识 2/3`）+ 「暂停 / 继续」「请 Claude 终审」快捷操作。
  - **中间冒泡消息流**：
    - 新消息到达时以轻柔向上滑入动效从**最底部**出现，自动把历史消息往上顶（若用户正在往上翻看旧消息，不强制抢滚动条，底部显示「↓ 有新消息」小胶囊）；
    - 每条气泡结构：左侧 **头像 + 名字**；气泡顶行展示 **`@目标`** 胶囊 + 状态小标（`讨论中` / `已达成一致`）；正文**默认仅展示 1–2 句极简摘要**（如「`@阿蓝` 我不同意换静态图，支持保留动态构图并补消融实验」）；底部极轻的「展开全文」开关，点开才看长篇详细论证。
    - **系统提示气泡**（居中浅灰条，类微信群系统消息）：展示轮次切换、某嘉宾已达成一致、单席位超时重试/跳过按钮。
  - **网页中转「一键复制」挂件**：
    - 当系统生成待转发给某位网页 AI（如 ChatGPT 网页版、Gemini 网页版）的任务时，在触发该转发的最新消息**下方或右侧**（以及底部状态条）直接亮出按钮：**「📋 一键复制转发给 <名字>」**；点击即把包含最新上下文与格式约束的完整提示词写入剪贴板，并标记为“已复制，等待粘贴回复”。
    - 对于 Antigravity / Claude MCP 席位，同样提供极短 **「📋 复制唤醒口令」** 备用按钮（比如切到 Claude 窗口时直接贴一句“请接手圆桌 `#ID` 的 Claude 席位”即可，无需手贴长文）。
  - **底部统一输入栏 + 一键结束**：
    - **单输入框双模式**：
      1. 用户直接输入普通话发送 → 以**群主（你）**身份冒泡入群，自动广播给所有在桌 AI 作为纠偏指示；
      2. 用户粘贴网页版 AI 回复发送 → 后端解析协议头自动归属到对应网页嘉宾，**用该网页嘉宾的头像和名字冒泡入群**，并自动唤醒下一位自动席位继续讨论。若偶发网页 AI 漏写协议头，后端返回待认领提示，输入框上方内联弹出一步点击条「识别未确定，这条是谁说的？[ChatGPT] [Gemini] [我自己]」，点一下立即归位。
    - **一键结束会议**：当全体在桌嘉宾标记达成一致、或到达安全轮次上限、或用户随时想收口时，底部显著浮现 **「✅ 一键结束会议」** 按钮。点击后会议锁定为 `ready_to_finalize` 并生成一条 `kind="finalize"` 待收尾任务，同时前端立刻弹出**一键复制的极短收尾口令**（如 `圆桌 #RT-xxx 已结束，请读取完整记录并自动定案沉淀`）；你把它发给 Antigravity（或在 Antigravity 窗口随口说“圆桌结束了，帮我收尾”），Antigravity 即通过 `roundtable_read` 读取完整记录，全权定方案并自主判断是否更新长期记忆、放进哪个项目、是否导出留档，完成后调用 `roundtable_act(action="finalize")` 回写最终结论。

### 4. 美术素材与名字双方案比稿机制
- 席位身份与展示层完全数据驱动：所有名字、角色简称、语义色与头像文件均存放在 `memhub/web_assets/roundtable_avatars/<pack_id>/`（含 `pack.json` + `.svg`/`.png` 头像文件）。
- 首期实现先内置 `default` 极简矢量占位包保证功能端到端可用；待用户提供参考灵感后，由 **Antigravity 产出 `pack_antigravity`**、同时通过 Codex 产出 **`pack_codex`**，在「席位与外观」里提供一键切换预览，由用户拍板最终默认主题包。

---

## 三、席位模型、4 类通道适配器与 3 档思考力度

### 1. 预置核心席位（每次开会自由勾选）
| 席位 ID | 默认类型 | 通道适配器 | 角色定位与额度特性 |
|---|---|---|---|
| `antigravity` | 自动 / MCP | `mcp_agent` | 默认群主/主持人兼 Gemini 席位，复用 Antigravity 现有订阅，0 额外费用 |
| `codex` | 自动 / 本机 CLI | `codex_cli` | 本机官方 Codex（GPT 系列），复用 Codex 订阅，0 额外 API 费用 |
| `claude` | 按需 / 终审 MCP | `mcp_agent`（可切 `web_relay` / `openai_compat`） | 专属 Claude 席位；平时默认不勾选以保护每周额度，支持按需参会或散会前「一键请 Claude 独立冷审」 |
| `web_chatgpt` | 网页中转 | `web_relay` | ChatGPT 网页版视角，勾选即启用一键复制转发 + 统一框粘贴回传 |
| `web_gemini` | 网页中转 | `web_relay` | Gemini 网页版视角，勾选即启用一键复制转发 + 统一框粘贴回传 |
| `custom_api_*` | 自动 / 官方 API | `openai_compat` / `gemini_api` | 用户可按需新增任意官方 API 席位（DeepSeek、Gemini 免费/付费 API、Kimi、Qwen、Ollama 等） |

### 2. 四类标准适配器实现（100% Python 标准库）
1. **`codex_cli`（本机官方 Codex）**：
   - 自动发现顺序（只读探测，不修改任何全局配置）：席位显式路径 → 环境变量 `CODEX_BIN` → `~/.codex/config.toml` 解析 WindowsApps 路径 → PowerShell 只读查询 `(Get-AppxPackage OpenAI.Codex).InstallLocation` → `shutil.which("codex")`。
   - 调用方式：子进程无交互模式（`codex exec`，配置只读沙箱 `--sandbox read-only`、关闭写工具审批、传 `--output-last-message` 到隔离临时文件、显式设超时与 UTF-8 编码），确保只输出观点、绝不修改任何代码文件。
2. **`openai_compat`（通用 OpenAI 兼容官方 API）**：
   - 使用标准库 `urllib.request` + `ssl` 发送 `/chat/completions` POST 请求，支持自定义 `base_url`、`model`、`api_key_ref`、推理强度映射与超时控制，一次打通 DeepSeek、OpenAI、Kimi、Qwen、SiliconFlow、OpenRouter 与本地 Ollama。
3. **`gemini_api`（Google Gemini 官方 REST API）**：
   - 使用标准库 `urllib.request` 直连 `generativelanguage.googleapis.com/v1beta/models/<model>:generateContent`（API Key 通过请求头 `x-goog-api-key` 传递，避免出现在 URL 日志里）。
4. **`mcp_agent` 与 `web_relay`（外部协作席位）**：
   - `mcp_agent`：在数据库中生成一条待响应回合槽位，Antigravity（Gemini 或 Claude 窗口）通过 MCP 工具读取上下文并直接提交发言；
   - `web_relay`：生成含完整上下文和极简协议头的待转发文本，挂到前端「一键复制转发」按钮，等待用户粘贴回传后通过解析器入群。

### 3. 三档大白话思考力度 + AI 实时判断
前端不暴露晦涩参数名，统一提供 3 档大白话力度开关（底层由各适配器映射到具体参数，如 Codex `model_reasoning_effort`、API 模型或 `reasoning_effort` / `thinkingBudget`、网页端发信首行的建议提示）：
- **🟢 快速脑暴（`fast`）**：轻量模型 / 低思考强度，出点子快、最省额度；
- **🔵 日常深入（`balanced`，默认）**：中等思考强度，质量与消耗最均衡；
- **🟣 硬核深研（`deep`）**：强推理模型 / 高思考强度，用于架构拍板、论文难点与严谨审查。

**双触发策略**：
- **Web 端发起**：默认直接沿用 `balanced`（或用户预设），1 秒点选即可升降档；
- **Antigravity 发起**：由 Antigravity 在开会前根据议题复杂度实时建议或选定最合适的档位与参会席位，并在开会首条说明理由，防止杀鸡用牛刀烧额度。

---

## 四、零额外额度提示词协议与共识收敛状态机

### 1. 极简发言协议（0 额外模型调用生成摘要与群聊流）
所有发往参会 AI（包括给网页版生成的提示词）的末尾均统一附带极简格式约束，要求回复最顶部包含 4 行结构化头，空一行后再写详细论证：

```text
【发言人】<席位名称或ID>
【回应】@<目标嘉宾名称或全员>
【一句话核心】<限 45 字以内，直接表态：支持/反对/补充什么>
【是否达成一致】否（剩余分歧：<限 25 字>）  # 或：是

<正文详细论证，前端默认折叠，点击气泡展开>
```

- **解析与容错规则（`protocol.py`）**：
  - 兼容全角/半角括号、中英文冒号、Markdown 加粗（如 `**【发言人】**`）及轻微字段缺失；
  - 若 `【一句话核心】` 缺失，自动安全截取正文第一句（≤ 60 字）作为气泡摘要，保证界面永不空白；
  - 若粘贴自统一输入框的文本无法确定 `【发言人】`（网页 AI 偶发忘记输出头部），后端返回 `status: "needs_attribution"` 与原文缓存草稿，前端弹出一步归属点选条，用户点一下对应头像即完成归属入群；
  - 针对**自动席位**（Codex / API），系统已明确知道调用的是哪个席位 ID，即使模型漏写 `【发言人】` 也能 100% 强制归属不出错。

### 2. 共识驱动收敛状态机
每场会议的状态流转：`draft` → `running` ⇄ `waiting_external`（等待网页粘贴或 MCP 席位发言）⇄ `paused` → `consensus_reached` → `ready_to_finalize` → `finalized`（可随时 `archived`）。

- **第 1 轮（独立破题）**：所有勾选席位互不可见本轮彼此草稿，各自基于议题 + 可选项目共享背景发表初始立场，避免锚定效应与随大流。
- **第 2..N 轮（互相挑刺与收敛）**：每位嘉宾看到前几轮所有人的完整核心摘要（以及最近一轮的全文论证），针对性 `@` 某位嘉宾反驳、补漏洞或整合折中方案，并在头部标记 `【是否达成一致】`。
- **自动收口与防失控刹车**：
  - **共识收口**：当第 `r >= 2` 轮结束后，所有本轮活跃参会席位均标记 `consensus = true`，状态自动切入 `consensus_reached`，停止继续烧额度，并在底部高亮 **「✅ 一键结束会议」**；
  - **最大轮次刹车**：默认 `max_rounds = 5`（开会可调范围 `2..8`）；到达上限仍未全员一致时自动切入 `paused`，弹出清晰选项「继续追加 2 轮」或「带着现有分歧一键结束由我定案」；
  - **并发与顺序策略**：
    - 同一轮内，纯自动席位（Codex / 多个 API）在独立工作线程中并发/限流执行，谁先出结果谁立刻从底部冒泡，**无需死等最慢一家**；
    - 网页中转席位在同一轮开始时即可并发生成待转发包（第 1 轮立即全部给出；第 2 轮起等前置自动席位本轮就绪后一次性打好最新包），最大限度减少用户反复复制次数。
  - **单席位容错**：每个自动席位默认单轮超时 120 秒（可配置）；网络错误、429 限流、API Key 失效或 CLI 退出非零时，绝不中断整场会议——在群聊里插入一条红色轻量系统提示，附 **「重试该席位」** 与 **「本轮跳过」** 按钮；支持任意时刻「暂停/取消运行中任务」（通过 `generation_token` 丢弃已取消回合的迟到回包，杜绝幽灵气泡）。

---

## 五、物理隔离存储、隐私过滤与密钥安全

### 1. 独立数据库 `data/roundtable.sqlite3`
严格复用 `memhub/db.py` 的跨进程文件锁 + 进程内线程锁 + WAL 无自动检查点 + 转义 `mode=ro` URI 只读模式，使用独立锁文件 `data/roundtable.lock`（**硬红线：严禁在持有 `hub.sqlite3` 写锁期间获取 `roundtable.lock`，反之亦然，杜绝死锁**）。

核心 `STRICT` 表设计（`ROUNDTABLE_SCHEMA_VERSION = 1`）：
- `rt_meeting`：`meeting_id` (PK), `title`, `topic`, `scope` (可为空，表示不绑项目), `effort` (`fast|balanced|deep`), `max_rounds`, `current_round`, `status`, `avatar_pack`, `participant_ids_json`, `context_snapshot` (开会时固化的非隐私背景摘要), `final_summary`, `finalize_note`, `created_at`, `updated_at`, `finalized_at`
- `rt_seat`：`seat_id` (PK), `adapter_type` (`mcp_agent|codex_cli|openai_compat|gemini_api|web_relay`), `display_name`, `avatar_key`, `accent_color`, `enabled`, `is_default_selected`, `config_json` (不含明文密钥，仅存 `base_url` / `model_map` / `secret_ref` 等非敏参数), `sort_order`, `updated_at`
- `rt_message`：`msg_id` (INTEGER PK AUTOINCREMENT，前端增量轮询游标), `meeting_id` (FK), `round_no`, `seat_id` (含 `host` 群主 / `system` 系统), `sender_name`, `target_seat_id`, `target_label`, `summary` (极简气泡文本), `full_text` (折叠全文), `consensus` (`0|1|NULL`), `dissent_note`, `msg_type` (`speech|host_interject|system|error|review`), `created_at`
- `rt_relay_task`：`task_id` (PK), `meeting_id` (FK), `round_no`, `seat_id`, `kind` (`web_relay|mcp_turn|claude_review|finalize`), `prompt_text`, `status` (`pending|copied|completed|skipped|cancelled`), `trigger_msg_id`, `created_at`, `updated_at`

### 2. 隐私隔离与密钥安全红线
- **背景出站脱敏**：开会绑定某 MemHub 项目时，仅通过现有 `context_pack`（内部强制过滤 `visibility != 'private'`）抓取共享背景；`private` 记忆与本机敏感路径配置绝不注入圆桌上下文。
- **密钥隔离存储**：所有官方 API Key 统一存在本机 `data/roundtable_secrets.json`（已被 `.gitignore` 忽略，写入采用同目录临时文件原子替换），永不写入 `hub.sqlite3`、`roundtable.sqlite3` 或前端页面源码；Web 接口读取席位配置时仅返回脱敏状态（`has_key: true, key_hint: "sk-...4a2f"`），异常日志统一脱敏拦截 Key 与认证头。
- **免费层 API 显式提醒**：配置 `gemini_api` 时界面明确提示“Google 免费层接口可能用于模型改进，涉密议题请勿勾选该席位”。

---

## 六、防冲突模块化边界与 MCP 极简扩展

### 1. 文件落点与公共文件改动控制（防与室友桌宠分支冲突）
| 类别 | 文件路径 | 改动范围 |
|---|---|---|
| **新增后端子包** | `memhub/roundtable/__init__.py`、`store.py`、`protocol.py`、`adapters.py`、`engine.py`、`web_api.py`、`personas.py` | 全新独立文件，0 冲突 |
| **新增前端资源** | `memhub/web_assets/roundtable.js`、`roundtable.css`、`roundtable_avatars/default/*` | 全新独立文件，0 冲突 |
| **新增测试集** | `tests/test_roundtable_store.py`、`test_roundtable_protocol.py`、`test_roundtable_engine.py`、`test_roundtable_web_mcp.py` | 全新独立文件，0 冲突 |
| **极薄公共挂载点** | `memhub/web.py` | 仅增加 `/api/roundtable/*` 前缀路由委托与 `/assets/roundtable*` 白名单静态放行（≤ 20 行） |
| **极薄公共挂载点** | `memhub/mcp_server.py` | 注册 2 个正交圆桌 MCP 工具（详见下文，≤ 35 行） |
| **极薄公共挂载点** | `memhub/web_assets/index.html`、`app.js` | 仅引入 `roundtable.css`/`roundtable.js`、替换第 4 格占位卡与挂载容器（各 ≤ 15 行） |

### 2. MCP 极简 2 工具设计（保持上下文轻量、读写分离）
为了避免给 Antigravity / Codex 注入过多工具 Schema 膨胀日常上下文，仅在 `memhub/mcp_server.py` 新增 **2 个读写分离的工具**（严格沿用 `mcp==2.3.0` 的 stderr 日志与 `CallToolResult(is_error=True)` 失败规范）：
1. **`roundtable_read`**（只读）：
   - `action="list"`：列出活跃/待收尾/历史圆桌摘要；
   - `action="detail"`：读取指定 `meeting_id` 的议题、席位、当前待办任务及完整历史发言（支持 `include_full=true` 供收尾定案或 Claude 冷审阅读全部论据）。
2. **`roundtable_act`**（写操作）：
   - `action="create"`：由 Antigravity 口头直接发起一场圆桌（自动指定议题、席位、思考力度、可选项目），立刻同步到 Web 群聊看板；
   - `action="post"`：以指定 `mcp_agent` 席位（如 `antigravity` 或 `claude`）提交本轮发言或冷审意见，自动唤醒下一环节；
   - `action="finalize"`：当用户点击「一键结束会议」后，Antigravity 读完记录并自主完成判断与记忆沉淀（调用现有 `memory_record`/`memory_supersede`）后，回写最终方案摘要并将会议标为 `finalized`。

---

## 七、测试策略与验收门禁

所有测试均在项目内独立临时根（`tmp_path`）执行，绝不接触日常 `data/hub.sqlite3`、全局 `~/.codex` / `~/.gemini` 配置或发起真实外网 API 请求：

1. **存储与锁安全测试（`test_roundtable_store.py`）**：WAL 并发读写锁、`mode=ro` 只读查询、事务回滚、`roundtable_secrets.json` 原子写入与脱敏返回、验证不初始化也不修改 `hub.sqlite3`。
2. **提示词协议与解析容错测试（`test_roundtable_protocol.py`）**：标准协议头解析、全角/Markdown 漂移解析、漏头返回 `needs_attribution` + 认领补全、绑定项目时验证 `private` 记忆 100% 被剥离。
3. **状态机与适配器测试（`test_roundtable_engine.py`）**：
   - 使用 Mock 适配器模拟纯自动多轮讨论 → 第 2/3 轮全员 `consensus=true` 自动收口；
   - 模拟死磕分歧 → 到达 `max_rounds` 自动刹车暂停 → 追加轮次恢复；
   - 模拟混排网页席位 → 生成转发包 → 统一输入框粘贴后自动归属并唤醒下一位自动席位；
   - 模拟单席位超时/HTTP 500 报错 → 不影响其他席位 → 重试/跳过恢复；
   - 模拟用户中途暂停/取消 → 迟到线程回包被 `generation_token` 丢弃；
   - 测试 `codex_cli` 路径发现纯函数（不调用真实 Codex）与 `openai_compat` / `gemini_api` 本地回环 HTTP Server 协议测试。
4. **Web API 与 MCP 端到端测试（`test_roundtable_web_mcp.py`）**：增量轮询 `after_id`、`/assets/roundtable_avatars/*` 目录穿越防御、`roundtable_read` / `roundtable_act` 经 `mcp_server` 真实 stdio 子进程跑通「创建 → 发言 → 网页粘贴 → 结束 → 收尾回写」全闭环。
5. **回归门禁**：执行项目全量测试（确保 Wave 1–6 既有测试含 Web 100/100 回归全绿）+ `hub.py verify` 返回 `ok: true`。

---

## 八、供外部三方（ChatGPT / Gemini 网页版）与 Claude 重点挑刺清单

欢迎评审方重点针对以下 6 个最易踩坑的架构点严格找茬：
1. **并发状态机与多回合竞态**：后台线程池跑自动席位 + 前端增量轮询 + 用户随时插话/暂停/跳过 + 网页粘贴并存，是否存在状态覆盖、重复触发同一轮或死锁隐患？
2. **协议头解析脆弱性**：不同模型（尤其网页端 ChatGPT/Gemini）偶发不严格按 `【发言人】` 输出时，现有容错与人工认领兜底是否够稳、有没有更抗漂移的格式设计？
3. **Codex CLI 无交互调用边界**：Windows 下通过 `subprocess` 调用 WindowsApps `codex.exe exec --sandbox read-only` 在编码、超时进程树清理（防僵尸子进程）、鉴权与并发调用（是否会触发 Codex 本地状态库锁冲突）上有无暗坑？
4. **双锁与 SQLite 隔离**：`roundtable.sqlite3` 与 `hub.sqlite3` 完全分锁，但 `create` 时需读取 `hub.sqlite3` 生成 `context_pack`，如何在调用顺序上彻底杜绝任何跨锁死锁？
5. **MCP 2 工具粒度 vs 幂等性**：`roundtable_read` + `roundtable_act` 是否需要 `request_id` / 轮次幂等键防重试重复发言？
6. **密钥与本地 HTTP 接口安全**：本机 `127.0.0.1` Web 服务暴露 `/api/roundtable/*` 与密钥写入接口时，是否需要沿用现有 `web.py` 的 Origin/Host 校验防本机 DNS Rebinding / CSRF 攻击？
