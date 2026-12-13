# MemHub Wave 7 设计规格：多 AI 圆桌会议（v1.1 候选定稿）

- **日期**：2026-12-13
- **开发分支**：`feat/roundtable`（基于 `main` `d541cb8` 切出；与室友「可选多平台桌宠」分支并行开发，均走 PR 汇总）
- **状态**：v1.1 候选定稿（已整合 **Gemini 网页版 + ChatGPT 网页版** 三方架构评审有效意见，并经 `memhub/web.py`、`memhub/cloud.py` 及本机 `codex-cli 0.177.1` 实测证伪校正；待 **Claude 独立冷审** 确认后进入实现计划与编码）
- **依赖与运行约束**：
  - 严格遵守项目 `AGENTS.md`：仅使用 `.venv\Scripts\python.exe -B -u -X utf8`；
  - `memhub/roundtable/` 核心 100% 使用 Python 3.12 标准库，零新增第三方依赖（`mcp==2.3.0` 仅限 `mcp_server.py` 协议层）；
  - 不修改核心记忆库 `data/hub.sqlite3` Schema（保持 `SCHEMA_VERSION = 4`），不污染日常记忆；
  - 严禁逆向任何 AI 网页端、抓 Cookie 或绕过验证码/反爬风控。

---

## 零、人话总览（1 分钟看懂）

「多 AI 圆桌会议」是挂载在 MemHub 驾驶舱「小工具库」第 4 格里的**极简版多 AI 微信群**：

1. **想拉谁上桌就勾谁**：支持全自动席位（本机官方 Codex、Antigravity 里的 Gemini/Claude、以及可选的 DeepSeek/Gemini/Ollama 等官方 OpenAI 兼容 API），也支持把 **ChatGPT / Gemini 网页版** 作为可选中转席位拉进群。不勾网页版时全程全自动互聊；勾了网页版时无缝混排进同一个群聊。
2. **微信式实时冒泡 + 极简摘要**：无需手动刷新——打开圆桌时页面自动轻量实时同步（顶部有实时连接绿灯），每出一条发言从最下方冒泡顶起历史消息，左边带专属头像和名字，气泡里只显示 **`@某某` + 1–2 句极简立场**，长篇推理默认折叠，点气泡才展开全文。
3. **网页版零割裂中转**：轮到网页版 AI 时，对应消息下方/右侧直接亮出 **「一键复制转发给 XX」**；你把网页回复整段粘贴到最底部统一输入框，系统按任务绑定与协议头自动识别归属，换上该网页 AI 的头像和名字冒泡入群并触发下一位。
4. **全员自报一致自动收口 + Antigravity 全权收尾**：参会 AI 通过协议头自报是否达成一致（0 额外模型调用）；达成一致后底部亮出 **「一键结束会议」**。散会后由 **Antigravity（我）全权接手**——自动读完整场记录、定方案，并自主判断要不要更新长期记忆、放进哪个项目、要不要导出留档，你不用手工填任何表。
5. **Claude 按需上桌与省额度冷审**：针对每周 2×5h Claude 额度（Opus 5.5 中档约 7–10 次/窗、高档约 3–5 次/窗），平时默认不勾选 Claude；仅在关键议题上桌，或达成一致后点 **「请 Claude 独立冷审」**，后端按极简摘要 + 最近一轮全文分页供给，**1 次输入输出即可完成高质量冷审**。
6. **高颜值一致性 + 头像/名字双方案比稿**：严格继承 Cockpit 现有深浅色主题体系并做低饱和微质感背景；核心功能跑通后，由 **Antigravity 和 Codex 各做一套头像与昵称素材**挂入静态配置目录供你切换挑选。

---

## 一、产品边界、执行平面与明确非目标

### 核心范式（v1.1 关键收口）
- **单一执行平面（杜绝双进程脑裂）**：全系统仅由 `memhub/web.py` 单进程内的 `RoundtableEngine` 统一持有后台工作线程与子进程句柄。`memhub/mcp_server.py`（独立 stdio 子进程）**严禁**自行拉起自动席位线程或 `codex.exe`，仅负责安全读写 `data/roundtable.sqlite3` 并在提交后尝试发送 1 秒短超时的本机内部唤醒信号给运行中的 `web.py`（若 Web 管理台未启动，MCP 写库照常成功并返回提示“已落库，打开 MemHub 管理台即自动推进”）。
- **物理隔离存储**：原始多轮讨论全过程独立存入 `data/roundtable.sqlite3`（独立写锁 `data/roundtable.lock`），**绝不自动写入 `data/hub.sqlite3`**，也不纳入 `cloud.py` 云盘快照（已核实 `cloud.py` 仅打包 `manifest.json`/`memories_latest.jsonl`/`snapshot.sqlite3` 严格白名单）。
- **AI 自治判断收尾**：散会后由 Antigravity 读取圆桌记录，结合 MemHub 既有记忆自主判断最终方案、记忆沉淀与留档，并通过轻量 Saga 保证跨库幂等不重复写入。

### 明确非目标（写死防膨胀）
1. **不做网页端浏览器扩展 / 油猴脚本 / Headless 自动化驱动**：严禁模拟点击、抓取 Cookie、逆向私有接口或绕过人机验证。
2. **不要求用户额外安装 `gemini-cli` 或 `claude-cli`**：Antigravity 已通过 MCP 原生承载 Gemini 与 Claude 订阅；首期本地 CLI 适配器专注本机已有的官方 `codex.exe`。
3. **不做 WebSocket 或复杂异步框架**：沿用现有 `ThreadingHTTPServer` 多线程服务器，前端采用带 `state_version` 的轻量增量轮询实现实时冒泡（窗口切走或最小化自动停轮询），与室友桌宠互不阻塞。
4. **不做跨电脑圆桌记录云同步**：`data/roundtable*` 全部留在本机（已被 `.gitignore` `data/` 覆盖）。
5. **不做圆桌内改写代码仓库或重型企业级自定义 DNS 解析代理**：Codex CLI 严格运行在空目录只读隔离环境；本机 Web 安全直接复用现有 `web.py` 的纵深防线，API 地址仅做务实的 HTTPS/禁重定向/改域名清 Key 护栏。

---

## 二、类微信群聊前端交互、实时机制与视觉审美

### 1. 防冲突挂载与实时同步机制
- 替换 [index.html](file:///e:/codex/多智能体记忆协同/memhub/web_assets/index.html#L284-L287) 中「小工具库」的第 4 格占位卡，新增标签 **「💬 多 AI 圆桌」**（`data-tool="roundtable"`）与容器 `<article id="tool-roundtable" class="card rt-root" hidden></article>`。
- 全部圆桌前端逻辑与样式独立放在 `memhub/web_assets/roundtable.js`、`memhub/web_assets/roundtable.css` 与静态素材目录 `memhub/web_assets/roundtable_avatars/`。
- **如何确认实时显示**：
  - 仅在用户位于「多 AI 圆桌」视图且页面可见（`document.visibilityState === "visible"`）时开启轻量轮询 `GET /api/roundtable/meetings/<id>/poll?after_id=N&state_version=V`（活跃推进时 1.2s、空闲等待时降频至 3s；离开圆桌或最小化即停轮询，返回瞬间补拉）。
  - 轮询响应不仅返回新增 `messages`，只要 `state_version` 变化即附带紧凑状态快照（`status`、`pause_reason`、`current_round`、`running_seat_ids`、`active_tasks`），彻底消除“仅靠 `msg_id` 导致脉冲灯/暂停态/待转发态不刷新”的假死问题。
  - 顶栏显示实时连接指示灯（🟢 `实时同步中` / 🟡 `已暂停` / 🔴 `本机服务断开`）与正在思考席位的呼吸脉冲灯。

### 2. 视觉审美与安全渲染规范
- **Cockpit 主题无缝继承**：全部配色、字体、圆角与阴影均基于 `app.css` 现有主题变量（自动响应「自动 / 浅色 / 深色」切换）；群聊画布区配备低饱和微质感背景（浅色温润纸感细点阵、深色沉稳石墨层次），每位 AI 用克制的柔和语义色区分头像光环、`@提及` 胶囊和气泡细边。
- **不可信输入安全渲染**：所有 AI 回复（含网页粘贴、Codex、API 返回）默认严格通过 `textContent` 渲染，严禁直接 `innerHTML` 注入；SVG 头像仅允许通过 `<img src="/assets/roundtable_avatars/...">` 加载白名单静态文件，静态响应附带 `Content-Security-Policy: default-src 'none'; sandbox` 与目录穿越/符号链接拦截。
- **头像与名字比稿轻量解耦**：首期不建复杂主题包管理引擎，仅由前端读取一份静态 `avatars.json`（定义席位默认昵称、语义色与静态头像路径），用默认占位图标跑通主链路；核心稳定后再直接放进 Antigravity 与 Codex 两套静态素材供用户二选一。

### 3. 类微信群聊交互细节
- **底部冒泡与折叠正文**：新消息从最下方平滑滑入顶起历史（用户主动上翻旧消息时不抢滚动条，底部提示「↓ 有新消息」）；左侧展示头像+名字，气泡顶行展示 `@目标` 胶囊，正文默认只显示 1–2 句极简摘要，点「展开全文」查看详细论证。
- **网页版一键复制与统一粘贴回传**：
  - 待转发给网页 AI 的任务在对应消息下方/右侧挂出 **「📋 一键复制转发给 <名字>」** 按钮（带单向发件哨兵与任务回执码）；若群主中途插话导致已复制的旧转发包过时，前端高亮提示「群主已插话，点此复制最新版」。
  - 最底部**统一输入框**两用：直接打字 = 群主插话；粘贴网页 AI 回复 = 后端优先按任务回执码归属并自动用该网页 AI 的头像与名字冒泡入群。若偶发网页回复漏写协议头或同时有多个待回复网页任务导致无法唯一确定，后端**无状态**返回 `{status: "needs_attribution", candidates: [...]}`，原文本保留在输入框中，上方内联弹出一步点击条，点一下对应头像即带 `forced_seat_id` 提交归位。
- **一键结束会议与 Claude 冷审**：
  - 会议达成「全员自报一致」或达轮次上限（或用户随时想收口）时，底部出现 **「✅ 一键结束会议」** 与可选的 **「🔍 请 Claude 独立冷审」**。
  - 点击「一键结束会议」将会议置为 `paused (pause_reason="ready_to_finalize")`，生成 `finalize` 任务并弹出一键复制的极短收尾口令发给 Antigravity（在 Antigravity 窗口里随口说“圆桌收尾”亦可直接触发），由 Antigravity 读记录、定方案并自主判断是否沉淀长期记忆与导出留档。

---

## 三、席位模型、统一适配器与 3 档思考力度

### 1. 预置席位（开会自由勾选；建会时固化配置快照）
| 席位 ID | 默认勾选 | 通道适配器 | 角色与额度策略 |
|---|---|---|---|
| `antigravity` | ✅ | `mcp_agent` | 默认群主/主持人兼 Gemini 席位，走 Antigravity 订阅 |
| `codex` | ✅ | `codex_cli` | 本机官方 Codex（GPT 系列），走 Codex 订阅，0 额外 API 费 |
| `claude` | ⬜（按需/冷审） | `mcp_agent`（可切 `web_relay` / `openai_compat`） | 专属 Claude 席位，保护每周 2×5h 额度，按需拉会或散会前单次独立冷审 |
| `web_chatgpt` | ⬜（按需） | `web_relay` | ChatGPT 网页版视角，勾选即启用一键复制转发 + 统一回贴 |
| `web_gemini` | ⬜（按需） | `web_relay` | Gemini 网页版视角，勾选即启用一键复制转发 + 统一回贴 |
| `custom_api_*` | ⬜（按需） | `openai_compat` | 任意官方 OpenAI 兼容 API（含 DeepSeek、Google Gemini OpenAI 兼容端点、Kimi、Qwen、本地 Ollama） |

- **会议席位快照**：创建会议时将参会席位的非敏感配置（`seat_id`、`adapter_type`、`display_name`、`model`、`effort` 映射）固化至 `rt_meeting.participants_snapshot_json`，避免会中修改全局席位导致历史记录漂移。

### 2. 三类核心适配器（v1.1 收敛简化，100% Python 标准库）
1. **`codex_cli`（经本机 `codex-cli 0.177.1` 实测校正）**：
   - **发现优先级**：席位显式路径 → `CODEX_BIN` → `shutil.which("codex")` → `~/.codex/config.toml`（用 `tomllib` 解析）→ PowerShell 只读查 `(Get-AppxPackage OpenAI.Codex).InstallLocation` 拼接 `app\resources\codex.exe`（已在本机实测验证：`AppExecAlias` 不存在，真正的官方可执行文件位于 `OpenAI.Codex_*\app\resources\codex.exe`）。
   - **启动前能力自检**：首次启用时执行 `codex.exe exec --help` 缓存并校验必需参数存在（`--sandbox`、`--ephemeral`、`--ignore-user-config`、`--ignore-rules`、`--skip-git-repo-check`、`--output-last-message`），缺项则拒绝启用自动席位并给出明确原因。
   - **严格物理只读隔离（实测全部原生支持）**：
     ```text
     codex.exe exec -C <专属空目录> --skip-git-repo-check --sandbox read-only \
       --ephemeral --ignore-user-config --ignore-rules --color never \
       -o <任务独立临时输出文件> -
     ```
     - 通过 `stdin` UTF-8 管道传入提示词（彻底规避 Windows 32KB 命令行长度上限与命令行泄露）；
     - 空目录隔离 + `--ignore-user-config` + `--ignore-rules` 确保 Codex **不加载项目 `AGENTS.md`、不加载任何含写权限的外部 MCP/Hooks、无法读取 `data/hub.sqlite3` 与密钥文件**；
     - 可选按能力开启 `--output-schema <schema.json>` 强制结构化输出，大幅降低解析漂移。
   - **Windows 进程树清理与并发串行锁**：
     - 纯标准库 `ctypes` 创建 Win32 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`），`shell=False` + `CREATE_NO_WINDOW` 启动并纳入 Job；超时或取消时调用 `TerminateJobObject` 连同全部孙进程一并清零（不依赖不完整的 `Popen.terminate()`）；
     - 使用独立跨进程文件锁 `data/roundtable_codex.lock` 串行化本机 Codex CLI 调用，避免多任务交叠撞击 `~/.codex` 内部 SQLite 与认证状态。
2. **`openai_compat`（统一覆盖 DeepSeek / Gemini 官方兼容端点 / Kimi / Qwen / Ollama）**：
   - 首期合并 `gemini_api` 至 `openai_compat`（Google 官方提供 `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions`），减少一套重复 HTTP 协议与测试负担；
   - 使用标准库 `urllib.request` + 禁用自动重定向处理器；外部地址强制 `https://` 且禁止 URL 内嵌账密，仅 `127.0.0.1` / `localhost` 放行 `http://`（供本地 Ollama）；修改席位 `base_url` 的 `scheme/host/port` 时后端强制清空原绑定 Key 要求重填；
   - 配置 Gemini 免费层时界面显式提示「免费层数据可能用于模型改进，涉密议题勿勾」。
3. **`mcp_agent` 与 `web_relay`**：
   - `mcp_agent`：落库 `waiting_external` 任务，由 Antigravity（Gemini 或 Claude 窗口）经 MCP 拉取上下文并提交结果；
   - `web_relay`：落库待转发任务并生成带发件哨兵与任务编号的提示词，由用户在统一输入框贴回。

### 3. 三档大白话思考力度
统一抽象 `effort = fast | balanced | deep`（🟢 快速脑暴 / 🔵 日常深入默认 / 🟣 硬核深研），映射完全下沉至各适配器内部（如 Codex 的模型/思考参数、API 模型映射、网页端发信首行建议；不支持某档的供应商透明提示不造假）。Web 端默认沿用 `balanced` 或用户预设；Antigravity 发起时由 Antigravity 按议题复杂度实时建议并说明。

---

## 四、可信归属协议、两阶段屏障与原子状态机

### 1. 身份与协议分离（绝不信任模型自报身份）
- **身份权威源**：发言人 `seat_id`、会议 `meeting_id`、轮次 `round_no` 一律由系统任务记录 `rt_task` 决定，模型输出的文本字段**永不覆盖系统身份**。
- **防误贴发件提示词**：所有生成的网页发件包顶部固定带单向哨兵 `<<<RT_PROMPT>>>`，后端收到粘贴文本若检测到该哨兵直接拦截提示「你贴入了发件提示词，请粘贴 AI 的回复」。
- **抗漂移机器可读回复头**（零额外模型调用）：
  ```text
  <<<RT_REPLY>>>
  TASK: T42
  TARGET: codex
  CONSENSUS: NO
  DISSENT: 动态构图消融方案尚未敲定
  SUMMARY: @阿蓝 反对换静态图，建议先补动态构图消融实验。
  <<<RT_BODY>>>
  （此处为完整详细论证，前端默认折叠）
  ```
  - 解析器先剥离外层代码围栏与行首 `*`/`>`/`-` 修饰，**仅在回复前 1200 字（或首个 `<<<RT_REPLY>>>` 到 `<<<RT_BODY>>>` 区间）**匹配，避免正文引用他人内容污染解析；
  - `CONSENSUS` 严格整值匹配 `YES`（或独立单字 `是`），任何模糊表述（如“基本一致但建议改一下”）一律保守记为 `NO` / `NULL`，严防提前误散会；
  - 若 `SUMMARY` 缺失，安全截取正文首句（≤ 60 字）用于气泡展示；网页回贴按 `TASK` 编号 → 唯一 `copied/waiting_external` 任务候选 → 返回 `needs_attribution` 前端一步点选归属。

### 2. 精简 4 主态 + 原子并发控制
- **会议状态收口为 4 主态 + 子原因**：
  - `active`（推进中或等待外部回复）
  - `paused`（`pause_reason`: `manual` | `consensus`（界面称「全员自报一致」）| `max_rounds` | `ready_to_finalize`）
  - `finalized`（Antigravity 已完成定案与收尾回写）
  - `archived`（已归档）
- **三权分立并发令牌（严禁混用）**：
  1. `state_version`（`rt_meeting` 每次状态/任务变更原子 `+1`）：用于 SQLite 条件更新（`WHERE meeting_id=? AND state_version=?`）乐观并发控制及前端增量轮询；
  2. `generation_epoch`（取消/作废回合时原子 `+1`）：所有自动线程与 MCP 回写须校验当前 `epoch`，过期迟到结果静默丢弃；
  3. `request_id`（所有写接口与 MCP 写操作幂等键）：唯一约束拦截网络重试引起的重复建会、重复发言与重复收尾。
- **两阶段轮次屏障与清晰控制语义**：
  - **第 1 轮（独立破题）**：各席位互不见本轮他人草稿；第 `2..N` 轮先**阶段一**并发跑完本轮全部自动席位（先出先冒泡），待全部自动席位进入终态（`completed`/`skipped`）后，**阶段二**一次性为所有 `mcp_agent` 与 `web_relay` 生成最新转发包（最大限度减少用户反复复制）。
  - **共识收口铁律**：仅在 `round_no >= 2`、本轮无任何 `pending`/`running`/`failed`/`waiting_external` 席位、且至少 ≥ 2 个有效发言席位全部自报 `CONSENSUS = YES` 时，自动切入 `paused (pause_reason="consensus")`；默认 `max_rounds = 5`（可调 `2..8`），到上限自动停入 `paused (pause_reason="max_rounds")` 供用户追加 2 轮或直接结束。
  - **暂停 / 取消 / 插话明确定义**：
    - **暂停（Pause）**：停止派发新任务，允许已运行的外部任务自然完成并保存结果，但不推进下一轮；
    - **取消（Cancel）**：原子递增 `generation_epoch` 使旧回包失效，并对运行中的 Codex Job Object 强杀、将无法瞬间中断的 HTTP 请求标为 `cancel_requested` 直至退出；
    - **群主插话（非破坏式）**：不强杀已飞行的本轮线程，直接冒泡入群并自动带入下一轮及尚未生成的转发包；对本轮尚未完成的 `web_relay` 任务打 `stale=1` 标记提示用户可重新复制最新版。
  - **崩溃恢复**：`web.py` 启动初始化 `RoundtableEngine` 时，扫描库中残留 `status='running'` 的孤儿任务，统一置为 `interrupted`（绝不盲目自动重调 API 重复烧钱），由用户在群聊里一键决定「重试」或「跳过」。

---

## 五、物理隔离存储、跨库安全与本机安全基线

### 1. 独立数据库 `data/roundtable.sqlite3`（`ROUNDTABLE_SCHEMA_VERSION = 1`）
复用 `memhub/db.py` 的跨进程文件锁 + 进程内线程锁 + WAL 锁内显式事务 + 锁内 `PRAGMA wal_checkpoint(PASSIVE)`（每 20 次写入及收尾节点主动执行，遵守 `AGENTS.md` 禁用自动检查点红线且杜绝 WAL 膨胀）+ 转义 `mode=ro` URI 只读查询。使用独立锁 `data/roundtable.lock`。

- **跨锁防死锁硬约束（代码级强制）**：
  - 进程内线程本地追踪当前持有锁集合：持有 `hub.sqlite3` 锁时申请 `roundtable.lock`（或反向）直接抛出内部断言错误，测试强制覆盖；
  - **建会顺序**：先只读 `hub.sqlite3` 调用现有 `context_pack`（自动剔除 `private` 记忆）并记录 `source_change_seq`，彻底关闭 `hub` 连接后，再获取 `roundtable.lock` 写入 `rt_meeting`；
  - **外部 I/O 铁律**：严禁在持有 `roundtable.lock` 或 SQLite 事务期间执行任何 HTTP 请求或 `codex.exe` 子进程，必须严格遵循「短事务抢槽 → 释锁执行外部 I/O → 短事务校验 `epoch`/`state_version` 回写」。

核心 `STRICT` 表：
- `rt_meeting`：`meeting_id` (PK), `title`, `topic`, `scope`, `effort`, `max_rounds`, `current_round`, `status`, `pause_reason`, `state_version`, `generation_epoch`, `participants_snapshot_json`, `context_snapshot`, `source_change_seq`, `final_summary`, `finalize_request_id`, `linked_memory_ids_json`, `export_path`, `created_at`, `updated_at`, `finalized_at`
- `rt_seat`：`seat_id` (PK), `adapter_type`, `display_name`, `avatar_key`, `accent_color`, `enabled`, `is_default_selected`, `config_json` (无明文密钥), `sort_order`, `updated_at`
- `rt_task`（统一覆盖自动席位、MCP、网页中转、Claude 冷审与收尾）：`task_id` (PK), `meeting_id` (FK), `round_no`, `seat_id`, `kind` (`auto_turn|web_relay|mcp_turn|claude_review|finalize`), `attempt_no`, `generation_epoch`, `status` (`pending|running|waiting_external|completed|failed|skipped|cancel_requested|cancelled|interrupted`), `stale` (`0|1`), `prompt_text`, `error_text`, `result_msg_id`, `started_at`, `finished_at`, `created_at`, `updated_at`；建唯一约束 `(meeting_id, round_no, seat_id, kind, generation_epoch)`。单席位失败/中断重试采用**原地原子更新**（`WHERE task_id=? AND status IN ('failed','interrupted')` 置回 `pending` 并 `attempt_no = attempt_no + 1`），既杜绝重复建任务，又保留完整尝试计数。
- `rt_message`：`msg_id` (INTEGER PK AUTOINCREMENT), `meeting_id` (FK), `task_id`, `round_no`, `seat_id`, `sender_name`, `target_seat_id`, `target_label`, `summary`, `full_text`, `consensus` (`0|1|NULL`), `dissent_note`, `msg_type` (`speech|host_interject|system|error|review`), `created_at`
- `rt_idempotency`：`request_id` (PK), `op`, `args_hash`, `response_json`, `created_at`（保障 MCP/Web 重试幂等不写重）

### 2. 跨库收尾轻量 Saga（防重复写入长期记忆）
散会点击「一键结束会议」后由 Antigravity 执行收尾：
1. 读取圆桌记录（分页读摘要/必要全文）→ 确认会议 `finalize_request_id`；
2. 如需写入或更新 `hub.sqlite3` 长期记忆，使用确定性派生的 `request_id` 调用现有 `memory_record` / `memory_supersede`，拿到真实写入的 `mid`/`vid` 列表；
3. 独立调用 `roundtable_act(action="finalize", finalize_request_id=..., final_summary=..., linked_memory_ids=[...], export_path=...)` 原子落库并置为 `finalized`；
4. 若步骤 3 中途断链重试，凭 `linked_memory_ids` 与 `memory_record` 幂等键避免重复沉淀，且不把“AI 决定写”与“已真实写入”混为一谈。

### 3. 本机 Web 安全与密钥边界（复用现有防线，不做过度重型轮子）
- **直接复用 `memhub/web.py` 已有防线（已核实源码）**：`web.py` 已在入口统一强制监听 `127.0.0.1`、精确校验 `Host == 127.0.0.1:<port>` 与 `Origin == server.origin`（第 820–825 行）、写请求强制校验随机 `X-MemHub-CSRF` 与 `HttpOnly` Session Cookie（第 720–723 行）、强制 `Content-Type: application/json`、全站 `CSP`/`nosniff`/`no-store`（第 690–693 行）。`/api/roundtable/*` 全部纳入该原生入口链自动继承，不另造重复轮子。
- **本机 MCP 内部唤醒认证**：`web.py` 启动时在 `data/roundtable_runtime.json` 原子记录 `{port, pid, wake_token}`（关闭时清理）；`POST /api/roundtable/internal/wake` 是唯一允许绕过浏览器 Cookie/Origin/CSRF 的内部免密路径，入口严格放行条件为：`path == "/api/roundtable/internal/wake"`、`Host == 127.0.0.1:<port>`、无 `Origin` 头且常时比较匹配 `X-MemHub-Internal: <wake_token>`，且该接口只做无业务载荷的“触发引擎检查待跑任务”通知。其余全部 `/api/roundtable/*` 100% 走原有浏览器 Cookie + Host + Origin + CSRF 校验链。
- **密钥隔离存储**：API Key 存入本机 `data/roundtable_secrets.json`（由独立锁 `data/roundtable_secrets.lock` 保护同目录临时文件原子替换；Windows 下使用标准库 `ctypes` 调 Win32 DPAPI `CryptProtectData`/`CryptUnprotectData` 绑定当前用户加密存储，零外部依赖）；Web 接口只返回 `has_key: true/false`（不返任何片段或明文），错误日志统一脱敏拦截认证头与密钥。

---

## 六、防冲突模块化边界与 MCP 极简 2 工具

### 1. 文件落点与公共修改预算（防与室友桌宠分支冲突）
| 类别 | 文件路径 | 说明 |
|---|---|---|
| **新增后端子包** | `memhub/roundtable/__init__.py`、`store.py`、`protocol.py`、`adapters.py`、`engine.py`、`web_api.py`、`win_job.py` | 100% 独立新文件，0 冲突 |
| **新增前端资源** | `memhub/web_assets/roundtable.js`、`roundtable.css`、`roundtable_avatars/avatars.json` + 默认占位 `.svg` | 100% 独立新文件，0 冲突 |
| **新增测试集** | `tests/test_roundtable_store.py`、`test_roundtable_protocol.py`、`test_roundtable_engine.py`、`test_roundtable_web_mcp.py` | 100% 独立新文件，0 冲突 |
| **极薄公共挂载点** | `memhub/web.py` | 仅在 `_route`/`_get`/`_post`/`_delete` 增加 `/api/roundtable/*` 委托与 `/assets/roundtable*` 静态白名单放行，及 `_Server` 生命周期启停 `RoundtableEngine` |
| **极薄公共挂载点** | `memhub/mcp_server.py` | 仅注册 `roundtable_read` 与 `roundtable_act` 2 个工具并委托给 `memhub.roundtable` |
| **极薄公共挂载点** | `memhub/web_assets/index.html`、`app.js` | 仅引入 `roundtable.css`/`roundtable.js`、替换第 4 格占位卡与单行工具切换初始化钩子 |

### 2. MCP 极简 2 工具（省上下文、防重放、省 Claude 额度）
1. **`roundtable_read`**（只读）：
   - `action="list"`：仅返回会议列表摘要；
   - `action="detail"`：默认返回会议元信息 + 待办任务列表 + **全部消息的极简摘要 + 最近 1 轮全文**（**严禁默认返回 `rt_task.prompt_text`**）；支持 `after_msg_id`、`limit`、`include_full`、`max_chars` 分页控制，让 **Claude 独立冷审单次调用即可看全核心内容，不爆周额度**。
2. **`roundtable_act`**（写操作，强制 `request_id` 幂等）：
   - `action="create"`：由 Antigravity 发起圆桌并按需自动推荐档位，写库后尝试本机唤醒 `web.py`；
   - `action="post"`：必须携带 `meeting_id`、`task_id`、`generation_epoch`；系统校验该任务属于当前待响应的 `mcp_agent` 或 `claude_review` 席位（禁止冒充其他席位）。若 `task.kind == "claude_review"`，落库 `msg_type="review"` 且**不推进轮次、不唤醒自动席位**；
   - `action="finalize"`：携带 `finalize_request_id`、`final_summary`、`linked_memory_ids`、`export_path` 完成收尾闭环。

---

## 七、测试与验收门禁

全部测试在项目内独立临时根（`tmp_path`）执行，不碰日常库、全局配置或真实外网 API，使用 `threading.Event` 构造确定性竞态测试：

1. **存储、双锁与密钥测试（`test_roundtable_store.py`）**：WAL 并发读写锁 + 主动 `PASSIVE` 检查点、嵌套跨锁检测断言、DPAPI 加解密往返与脱敏返回、验证不初始化/不修改 `hub.sqlite3` 且不被 `cloud.py` 打包。
2. **协议与归属容错测试（`test_roundtable_protocol.py`）**：哨兵拦截误贴发件提示词、围栏/Markdown 漂移解析、模糊中文共识词保守判 `False`、漏头无状态返回 `needs_attribution`、绑定项目 `private` 记忆 100% 过滤。
3. **并发状态机与崩溃恢复测试（`test_roundtable_engine.py`）**：
   - 两线程竞争同任务仅一胜出；暂停/跳过与迟到回包同时发生不覆盖状态；取消递增 `generation_epoch` 丢弃迟到结果；服务重启残留 `running` 置 `interrupted` 不重烧；
   - 两阶段轮次屏障（自动席位先并发冒泡 → 统一生成网页转发包）、群主插话打 `stale=1`、失败席位阻断共识收口、到达 `max_rounds` 自动刹车；
   - Codex 能力探测与路径发现单测、Win32 Job Object 终止子进程树实测（以临时睡眠子进程验证孙进程清零）、`openai_compat` 本地回环 HTTP 测试（含拒绝跨域重定向与改 `base_url` 清 Key）。
4. **Web 安全、实时轮询与 MCP 闭环测试（`test_roundtable_web_mcp.py`）**：
   - 验证 `/api/roundtable/*` 自动受 `Host`/`Origin`/`X-MemHub-CSRF` 保护、恶意 `Host`/`Origin` 返回 403、`internal/wake` 校验 `X-MemHub-Internal`、`/assets/roundtable_avatars/*` 防目录穿越与 `sandbox` CSP；
   - `poll?after_id&state_version` 增量推送消息与状态变化；
   - 经 `mcp_server` 真实 stdio 子进程跑通「`create` → `post`（含 `request_id` 重放幂等与过期 `epoch` 拒绝）→ `claude_review`（不推轮次）→ `finalize`（Saga 幂等）」全闭环。
5. **回归门禁**：全量 pytest 通过（含既有 Wave 1–6 Web 100/100 回归）+ `hub.py verify` 返回 `ok: true`。
