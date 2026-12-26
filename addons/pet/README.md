# 🐾 AI 娘办公区

在忆桥管理台打开「小工具库 → 🐾 AI 娘办公区」。右边拱窗和沙发前是休息区，空闲角色会在地毯上走动、歇脚和聊天。左边每人有一张专属电脑桌。开始工作或等待输入时，角色会回到自己的桌后；完工后在工位庆祝几秒，再走回右边。浅色和深色主题分别使用日景和夜景。

把休息中的角色拖到左侧木地板并松手，她会先抗议约 2.2 秒，再加班 30 秒。桌角亮起「加班中」时，拖回右边可让她提前下班；时间到后她也会自己回去。若有真实任务，她会提醒你活还没干完，随后返回工位。拖拽加班仅作用于当前舞台。

点「▶ 试演联动」可看角色到同伴工位旁督工。悬停、点击或用键盘聚焦角色可查看状态。模型角色的状态卡按平台列出任务数和额度，并显示并发总数。百分比显示为进度条，积分或最近用量保留平台原文。「⚙」抽屉内可以选角、调整桌面召唤与退场、复制 Hook 或测试已注册的 CLI 探针。按 Esc 可收起抽屉。

## 首次配置

活动与额度采样、会话活动、随管理台自动启动均默认禁用。需要时在办公区设置逐项开启，使用前先核对本机探针和授权。

把 [AI 自动配置指南](AI_SETUP.md) 交给本机 AI，或按其中的 PowerShell 步骤操作。先确认项目自己的 Python 3.12 虚拟环境可用。运行 `pet provider list --json` 检查注册项和 `errors`，核对启用的命令及联网权限，再执行 `pet enable` 和 `pet desktop start`。分别用 `pet daemon status` 与 `pet desktop status` 确认采样器和浮窗是否运行。按需模式下 `standby=true` 表示正在等待任务。

## 内置角色

Windows 版包含四套使用 CrossPet 格式的内置形象，每套 38 个姿势和一张专属工位图，另有 `generic` 兜底。未识别到模型时可能显示通用形象。若已手动绑定角色或安装同名自定义包，优先使用用户设置。按 [动画契约](animation_spec.json) 播放静态待机、书写、冲刺、忙乱、放松和四帧走路共 6 组动画。每包另有一张独立的 `desk.webp`，不计入姿势。旧版 31 姿势基础包仍支持动作回退。打开「⚙ → 叫她出来」即可选角。

| 角色名称 | 内置角色包 | 播放方式 |
| --- | --- | --- |
| Gemini 娘 | `gemini` | CrossPet 多姿态 |
| GPT 龙娘 | `gpt` | CrossPet 多姿态 |
| Claude 娘 | `claude` | CrossPet 多姿态 |
| DeepSeek 娘 | `deepseek` | CrossPet 多姿态 |

[generic](packs/default/generic/pack.json) 是通用 VPet 包，网页使用轻量精灵图播放动作，用于尚未安装专属包的模型或回退兜底。

## 放出 Windows 桌面浮窗

点击舞台右上角的「放出桌面」即可启动。默认按需召唤，空桌面时进程在后台待命。调用具体模型后，对应角色会出现在独立的透明置顶窗口里。多个平台同时调用同一家族的模型时，共用一只角色。最后一个任务结束后默认空闲 5 分钟退场，再次调用即可重新召出。关闭管理台后桌宠仍可运行，重新打开管理台点「收回桌面」即可退出。

- **悬停**查看角色名、状态和台词。气泡按来源显示平台、任务数和额度。百分比带剩余进度条，积分和最近用量按平台提供的文字显示，多来源并发时还会显示任务总数。额度项超过屏幕可用高度时，每 5 秒翻一页。
- **右击**可切换「按需召唤」和「常驻桌面」，或切换「空闲 5 分钟退场」和「召出后常驻」。常驻桌面模式沿用「⚙ → 叫她出来」的平台阵容，未选角时优先显示活跃平台，空场默认显示 Codex 与 Antigravity。
- **轻点**摸头会冒出爱心，也会确认完工提醒。按住角色可拎起她，轻放时会弹一下。快速甩出后，她会沿抛物线落下，撞到工作区边界或另一只角色时弹开。拎着她也能碰到同伴。
- **贴边收起**时，把角色拖到工作区左边或右边松手，她会把半个身体藏起来。鼠标靠近时探头，移开约 0.6 秒后缩回。开始工作或等待输入时会完全滑出，完工或空闲满 10 秒后缩回。往屏幕中间拖离边缘 80 像素以上即可解除贴边。
- **快速左右摇晃**会依次触发头晕、警告、鼓腮和红温冒烟。只晃晕时松手，约 2.5 秒就能缓过来。听到警告后再松手，她会闷气约 35 秒。连续摸头两次，第一次软化，第二次原谅并冒出爱心。
- **迷你小帮手**会跟随角色读书、提醒、庆祝或受惊，角色缩回边缘时一起藏好。支持的 CrossPet 包使用 `mini.webp`，每行 20 帧，每帧 136 × 148 像素。
- **自主散步**默认开启。角色空闲时歇脚 3–7 秒，再沿桌面走 2–5 秒，到工作区边缘会转身。鼠标移到角色身上时她会停下，方便点击或拖动。右击角色即可开关自主散步，选择会保存在当前数据根。
- **右击**也可以切换迷你小帮手和物理抛掷与碰撞，演出对话、缩放、归位、隐藏角色或全部退出。管理台「⚙ → 桌面浮窗」也能查看 PID、切换 75%、100%、125%、150% 和全部归位。

桌面模式使用 Python 标准库调用 Windows 自带的 WIC、GDI+ 和分层窗口 API，无需安装图形库。角色包中可用的位图立绘或预览由 WIC 解码；仅有 SVG 等素材时显示原生绘制的徽章。

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -B -u -X utf8 hub.py pet desktop status
& $py -B -u -X utf8 hub.py pet desktop start
& $py -B -u -X utf8 hub.py pet desktop stop
```

需要实际显示窗口时，可以手动前台验证首次绘制或限时运行。两条命令都会自行退出。开发回归仅用项目测试夹具的独立桌面。

```powershell
& $py -B -u -X utf8 hub.py pet desktop run --once
& $py -B -u -X utf8 hub.py pet desktop run --duration-sec 0.6
```

## 更换工作室插画

打开「⚙ → 工作室背景图」，点「准备背景目录」，把图片放进显示的 `data/pet/custom_bg/`，再点「刷新图库」。只打开页面或查看目录路径不会创建文件夹。

| 图片 | 文件名 | 构图 |
| --- | --- | --- |
| 日景、夜景 | `day`、`night`，缺少时使用 `bg` | 建议 1440 × 810，两张图的地板和家具位置对齐 |
| 工位前景 | `desk.webp` / `desk.png`，或按角色 `desk_<id>.webp` | 建议 460 × 363（或 2 倍 920 × 726）透明底；角色包内也可直接放专属 `desk.webp` |

场景背景按 `.webp`、`.png`、`.jpg`、`.jpeg` 的顺序查找。移走相应覆盖图并刷新，即可恢复通用背景或内置插画。

## 换成自己的角色

在设置抽屉点「准备目录」，打开显示的图库路径，为角色包建立独立目录。目录与 `pack.json` 的 `id` 使用合法的模型/角色 ID（例如 `gemini`、`qwen`、`studio_cat`）。放入素材后点「刷新图库」。使用与内置模型家族同名的目录可覆盖对应默认角色。

按需召唤和自定义模型路由均在当前数据根的 `data/pet/config.json` 中通过 `model_mappings` 指定家族与服装包（旧配置中的 `pack_bindings` 仍由后端静默兼容）。

同一目录优先识别带 `character.json` 和姿态图的 CrossPet 包，其次按 VPet 清单或自定义动作目录读取。平台同名的自定义包优先于内置包。

### 可选导入本地 CrossPet 角色

准备包含 `characters/LICENSE.md` 的本地 CrossPet 仓库。在忆桥程序根目录运行以下命令，然后在「⚙ → 自定义角色图库」刷新。第一条导入指定角色。第二条将 GPT 放入独立槽位，适合已经有 Codex 自定义包的情况。

```powershell
$source = Read-Host '请输入本机 CrossPet 仓库路径'
& .\.venv\Scripts\python.exe -B -u -X utf8 hub.py pet import-crosspet $source --characters gpt,gemini,claude
& .\.venv\Scripts\python.exe -B -u -X utf8 hub.py pet import-crosspet $source --characters gpt --map gpt=gpt_crosspet
```

省略 `--characters` 会导入源仓库中可用的十个标准角色，默认沿用各模型家族 ID（如 `gpt`、`gemini`、`claude`、`deepseek`）。结果中的 `imported` 和 `skipped` 分别列出新建和已占用的槽位。每个新包包含本地立绘、原始 `character.json`、`LICENSE.md` 和生成的 `pack.json`，位于 Git 忽略的 `data/pet/custom_packs/<目标 ID>/`。从该上游仓库导入的立绘沿用上游 CC BY-NC-SA 4.0 许可，署名见随包许可。

在「⚙ → 叫她出来」勾选想同场的角色。清空选择后恢复活跃平台或演示阵容。CrossPet 播放器按包内实际姿态切换眨眼、时段问候、阅读、执行命令等动作。拖住角色连续快速左右折返，会依次触发晕眩、生气、鼓脸、红温和闹别扭；点角色摸头可哄好。

要加入走路循环，把面向右侧、画布对齐的 `walk-1.webp`、`walk-2.webp` 等立绘放在角色目录顶层，与 `idle.webp` 同级。网页办公区和 Windows 桌面在走动时按数字顺序以约 6.5 帧/秒循环播放，向左走时镜像角色。少于两张走路帧时优先使用 `running`，缺少时回退到 `idle`。

Windows 桌面通过系统 WIC 解码图片。四只内置角色使用 WebP，系统 WIC 能解码 WebP 时，浮窗可直接显示这些立绘。如果浮窗只显示徽章，可以在自定义角色包中提供同名 PNG，例如 `idle.png` 和 `walk-1.png`。桌面会为对应姿态尝试 PNG，网页仍优先使用 WebP。

### 休息区对话与亲密度

点抽屉中的「聊一句」可试演当前阵容。派单、完工、额度告急和摸头也有对应台词。双人台词随亲密度分为 0–3、4–7、8–10 三档，三人及以上依次发言。内置台词采用 [MIT 许可](DIALOGUE-LICENSE.txt)。

启用后，同场对话为每对角色加一颗心，上限为 10。`data/pet/social.json` 同时记录各角色上报的完工轮数、摸头和摇晃次数。关闭采集时仍可用本地台词试演，亲密度与计数保持原值。

要加入自己的剧本，保存 UTF-8 文件 `data/pet/custom_dialogues.json`。示例会在 Codex 与 Claude 初次熟悉时优先使用。可选的 `cast` 和 `tier` 限定阵容及档位，`trigger` 支持 `idle`、`delegate_supervise`、`done`、`quota_low`、`pat`。每位在场角色至少说一句，`pose` 可填包内姿态名。

```json
{
  "scripts": [{
    "trigger": "idle",
    "cast": ["codex", "claude"],
    "tier": 0,
    "lines": [
      {"platform": "codex", "text": "给你留了靠窗的位置。", "pose": "happy", "emotion": "☀"},
      {"platform": "claude", "text": "正好，窗台还能摊开我的笔记。", "pose": "reading"}
    ]
  }]
}
```

### 可选 LLM 动态台词

本地剧本开箱可用。需要模型时，先启用桌宠，在设置抽屉展开 LLM 设置，填写 OpenAI Chat Completions 兼容的基础地址和模型名，再勾选启用。本机 Ollama 的基础地址示例为 `http://127.0.0.1:11434/v1`，模型名填本机已有模型。默认冷却 900 秒，可设为 60–7200 秒。请求使用 6 秒网络超时，冷却中、网络错误或模型输出格式无效时，直接播放本地剧本。

API Key 优先从环境变量 `MEMHUB_PET_LLM_API_KEY` 读取。抽屉也可把 Key 单独保存到 Git 忽略的 `data/pet/llm_secret.json`。这是本机明文文件，绑定保存时的接口地址，换地址后需要重新输入本地 Key。输入框留空保留已存值，「清除本地 Key」只影响文件中的 Key。打开设置时，服务端只返回是否已配置。

模型调用和使用记忆分别授权，默认都关闭。只有明确选中使用记忆时才提供全局可共享的少量摘要，最多五条。修改接口或模型后请重新核对。

### 使用 VPet 动作包

**直接放序列帧**。同一动作可以按三段分目录，也可以把帧放在动作目录下用作循环。

```text
data/pet/custom_packs/codex/
├── idle/
│   ├── 001_800.png
│   └── 002_120.png
├── move/
│   ├── start/001_120.png
│   ├── loop/001_100.png
│   ├── loop/002_100.png
│   └── end/frame_80ms.png
└── working.webp
```

目录中的 PNG 和 WebP 按自然序号排列。文件名 `001_120.png` 和 `frame_80ms.png` 分别停留 120 和 80 毫秒，未标时长的帧默认 100 毫秒。`idle` 也可命名为 `default`。可替换的动作有 `offline`、`idle`、`move`、`working`、`waiting_input`、`done`、`error`、`touch_head`、`raised`、`supervise`。原有的单张 `avatar.png` 和按状态命名的独立动图也可以使用。

**使用清单**。需要复用素材、指定帧率或切精灵图时，写入 UTF-8 的 `pack.json`。清单优先于目录发现，路径相对于本角色的目录。下面的文件名对应上一例。

```json
{
  "id": "codex",
  "name": "书房龙娘",
  "states": {
    "idle": {
      "loop": {"type": "frames", "frames": [
        {"path": "idle/001_800.png", "duration_ms": 800},
        {"path": "idle/002_120.png", "duration_ms": 120}
      ]}
    },
    "move": {
      "start": {"type": "image", "path": "move/start/001_120.png", "duration_ms": 120},
      "loop": {"type": "frames", "fps": 10, "frames": ["move/loop/001_100.png", "move/loop/002_100.png"]},
      "end": {"type": "image", "path": "move/end/frame_80ms.png", "duration_ms": 80}
    },
    "working": {"type": "webp", "path": "working.webp"}
  }
}
```

三段动作需要 `loop`，`start` 和 `end` 可省略。切换时先播完旧动作的收尾，再播放新动作的起始和循环。摸头只执行一轮循环。缺失的动作使用空闲素材兜底。原有扁平动作声明作为循环片段读取。

每段也可用 `spritesheet`、`gif`、`webp`、`apng` 或 `webm`。精灵图指定 `path`、`frame_width`、`frame_height`、`frame_count`、`fps`，可用从零计数的 `frame_offset` 复用同一图集。动图单轮时长可从文件读取，也可显式给出 `duration_ms`。透明 WebM 的起始与收尾按视频实际结束时刻切换。通用包提供十种动作，可参照它的[动作清单](packs/default/generic/pack.json)和[逐帧图集](packs/default/generic/actions.svg)。


## 命令行

在仓库根目录运行以下 PowerShell 命令。CLI 的 `enable` 打开事件记录，`start` 启动独立采样器，`disable` 会关闭记录并停止采样。

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -B -u -X utf8 hub.py pet enable
& $py -B -u -X utf8 hub.py pet start
& $py -B -u -X utf8 hub.py pet status
& $py -B -u -X utf8 hub.py pet packs
& $py -B -u -X utf8 hub.py pet disable
```

程序和用户数据分开。自选用户根时在 `pet` 前使用 `--root <程序外的绝对目录>`。测试样例的会话目录仅用于显式隔离启动。

### 接入 Antigravity 和其他工具

1. 启用办公区，在「⚙ → 上报片段」点击「复制 Antigravity Hook」，也可运行 `pet hooks antigravity` 预览同一份 JSON。
2. 手动将其中的 `memhub-pet` 条目合入 Antigravity 工作区的 `.agents/hooks.json`，保留文件中原有的其他条目。[Antigravity Hooks 官方文档](https://antigravity.google/docs/hooks/)
3. 在该工作区开始一个会调用工具的任务。`--stdin-hook` 从最多 64 KiB 的输入中读取 `modelName` 和 `conversationId`。在 `PreInvocation` 中，`invocationNum` 是从 0 开始的模型调用序号，同一轮工具往返可有多个序号。`gemini-*` 召出 Gemini 娘，`claude-*` 召出 Claude 娘，`auto` 跳过。工具事件可刷新工作状态，`Stop` 上报完工，Hook 向宿主回复单行 `{}`。[Antigravity 事件字段](https://antigravity.google/docs/hooks/)

**Qoder CN** 可在同一抽屉点击「复制 Qoder CN Hook」，或运行 `hub.py pet hooks qoder_cn`。将输出的 `hooks` 成员合入项目的 `.qoder/settings.json`。CLI 用 `UserPromptSubmit` 上报任务开始，工具事件提供心跳，`PostModelSwitch` 提供切换后的模型，`QueryEnd` 上报本次请求的结束原因。Qoder CN IDE 支持其中一部分事件；各入口的可用事件见官方说明。[Qoder CN CLI Hooks](https://docs.qoder.cn/cli/hooks) · [Qoder CN IDE Hooks](https://docs.qoder.cn/user-guide/hooks)

模型切换只表明选中了目标模型。若选项是 `Auto` 或未映射的显示名，桌宠跳过该名称。已知对应关系的自定义模型别名可配置在 `model_mappings`。同会话有多个并发回合时，保留宿主提供的 `turn_id` 或 `request_set_id`，可让心跳与结束事件准确关联到原回合。

Claude Code 可用 `pet hooks claude`。运行 `pet hooks cli` 可复制 WorkBuddy 和 Qoder CN 各自调用 `deepseek-v4-pro` 的示例，以及单次探针诊断命令。指定 `--platform dsh` 时输出该平台的开始、工具调用和完成三条命令。

### 按模型查看并发任务

`pet status --json` 同时提供旧版平台卡片 `platforms` 和按模型家族聚合的 `characters`。例如 WorkBuddy 和 Qoder CN 调用 DeepSeek 时共用一只角色，两边各有自己的任务数与额度。同一平台切换到另一家族的模型时，其新任务归入对应角色。

```powershell
& $py hub.py pet emit --platform workbuddy --model deepseek-v4-pro --session-id s1 --run-id r1 --state working
& $py hub.py pet emit --platform qoder_cn --model deepseek-v4-pro --session-id s2 --run-id r2 --state working
& $py hub.py pet emit --platform workbuddy --model deepseek-v4-pro --session-id s1 --run-id r1 --state done
```

第三条只结束 WorkBuddy 的回合，Qoder CN 继续计数。长任务用同一组平台、会话和回合 ID 上报心跳。结束事件省略 `--run-id` 时，会释放该模型家族在该平台和会话下的活跃回合。空模型、`auto`、`router` 和未知模型跳过角色路由。

`data/pet/config.json` 中的 `model_mappings` 支持精确模型名和末尾 `*` 前缀。比如 `{"my-model-*":"deepseek","my-model-v2":{"model_family":"deepseek","pack_id":"winter"}}` 会给 v2 选择独立服装，其余版本使用家族默认服装。缺少目标包时从已安装包回退。

Windows 桌面的 `summon_mode` 默认是 `"on_demand"`，只显示 `visible=true` 的角色。全部回合结束后，`idle_hide_sec` 从最近活动起计时，默认 300 秒，可设为 0 到 86400 的整数。设为 0 表示本次会话召出后常驻。`"always"` 沿用桌面平台阵容。网页自动选角时优先展示可见模型，手动选角及旧快照继续支持平台阵容。

**Codex 默认通过本机会话同步任务状态与额度。** 状态探针按日志中的活动时间筛选 rollout，并只读合并 `CODEX_HOME`（默认 `~/.codex`）下 `state_5.sqlite` 与 `thread_history_1.sqlite` 的线程模型、回合状态和时间。指定 `--sessions-dir` 时只读该目录。额度从最近修改的 8 份会话中选取同账号的有效窗口。需要实时查询时，可将 Codex 的 `quota_cmd` 设置为 `["{python}","-B","-X","utf8","{repo}/addons/pet/providers/codex_cli.py","--mode","quota","--live"]`。实时探针调用 `account/rateLimits/read`，3 秒内无有效结果则回读会话额度。[Codex App Server 官方协议](https://developers.openai.com/codex/app-server/)

**Antigravity 读取 Cockpit Tools 当前所选账号的额度。** 桌宠从 `~/.cockpit_tools` 只读查询 5 小时和周窗口，可用 `MEMHUB_PET_COCKPIT_DIR` 指定 Cockpit 目录。平台卡显示 Gemini 池，按需召唤的 Gemini 和 Claude 角色分别展示对应池的可用窗口。

### 注册和测试 CLI 探针

```powershell
& $py -B -u -X utf8 hub.py pet provider list --json
& $py -B -u -X utf8 hub.py pet provider test antigravity --mode quota --pool claude --json
& $py -B -u -X utf8 hub.py pet provider test workbuddy --mode status --json
```

内置注册项为 `codex`、`antigravity`、`workbuddy`、`qoder_cn`。Antigravity 的两个角色来源分别使用 `gemini`、`claude` 池。WorkBuddy 分别报告仍有效的模型窗口和最近一次模型调用用量。Qoder CN 默认额度探针可能通过已有原生 CLI 联网查询账户额度，继承进程认证，启动日志和配置放在临时目录。仅有文件登录或缺少 CLI 时，可以从本地库读取最近回合的已用积分。额度和回合都不可用时，探针返回 `ok: false` 及原因，顶层 `hub.py` 沿用退出码 1。

Qoder CN 可通过 `QODER_DATA_DIR` 指定包含 `AppData/main.sqlite` 的目录。脚本显式传入 `--data-dir` 时只读指定库，需要原生额度查询时另加 `--cli`。仅设置环境变量不会关闭原生查询。使用 `--no-cli` 限制为本地读取，详见 [离线示例](AI_SETUP.md#3-接入本机已有的平台)。

把注册表放在当前数据根的 `data/pet/providers.json`，也可在桌宠配置中用 `providers_file` 指定相对数据根的路径。同名平台按字段覆盖，新 ID 直接加入。例如，已有一个能输出协议 JSON 的 `tools/studio_probe.py` 时，可用以下配置接入。

```json
{
  "providers": {
    "studio_cli": {
      "label": "工作室 CLI",
      "status_cmd": ["{python}", "-B", "{repo}/tools/studio_probe.py", "--mode", "status"],
      "quota_cmd": ["{python}", "-B", "{repo}/tools/studio_probe.py", "--mode", "quota"]
    }
  }
}
```

两个命令均使用参数数组，可按需只配置其中一个。`{root}` 代表当前数据根，多池平台在 `quota_pools` 声明池名，再把 `{pool}` 作为参数传给脚本。覆盖内置项时，用空数组关闭该模式，或用 `"enabled": false` 停用整项。

守护进程后台刷新探针，每个采样周期将 `characters`、各来源的租约和额度一起原子发布到 `data/pet/state.json`。首次快照可能先于探针返回，后续周期会发布已取得的结果。角色根据工具心跳或探针记录的原始活动时间续租。连续观察到某平台退出，或该租约满 180 秒无新心跳时，其他平台仍继续计数。`pet provider test` 可同步执行单次采样。

运行 `pet stop` 或 `pet disable` 时，daemon 会取消自己的排队任务，回收在途探针和子进程，等工作线程退出后再释放 `daemon.pid`。在 Windows 上，探针进程树归入同一 Job，daemon 意外退出时系统也会回收它们。

每次执行只向 stdout 写一个 UTF-8 JSON 对象。`platform` 与注册 ID 一致，时间戳使用 Unix 秒。以下是同一探针在两种模式下的示例输出。

**额度（`--mode quota`）**。默认池名为空字符串。每项提供 `remaining_percent`（0 到 100）或 `text`，也可以同时提供。重置时间和窗口分钟数可省略。

```json
{"ok":true,"platform":"studio_cli","pool":"","updated_at":1797200000,"items":[{"label":"5小时","remaining_percent":62,"window_minutes":300,"resets_at":1797218000},{"label":"最近用量","text":"0.06 积分"}]}
```

**状态（`--mode status`）**。每个回合的 `state` 取 `working`、`done`、`idle` 或 `error`。重复采样同一记录时保留其原始活动时间，避免把过期任务续成活跃状态。

```json
{"ok":true,"platform":"studio_cli","updated_at":1797200000,"runs":[{"session_id":"s1","run_id":"r1","model":"deepseek-v4-pro","state":"working","tool":"read_file","updated_at":1797199998}]}
```

未登录或没有可用数据时可返回 `{"ok":false,"platform":"studio_cli","reason":"未登录"}`。用以下命令核对新平台，也可在网页设置抽屉选择对应探针测试。

```powershell
& $py hub.py pet provider test studio_cli --mode quota --json
& $py hub.py pet provider test studio_cli --mode status --json
```

在已登录的管理台中，`GET /api/pet/providers` 返回平台 ID、显示名、启用状态、模式和额度池。即使请求成功，也要检查可选的 `errors`，无效平台可能已被跳过。单次测试使用同源的 `POST /api/pet`，沿用管理台的 CSRF 校验，请求体示例为 `{"action":"provider_test","platform":"studio_cli","mode":"quota"}`。可用的 Hook 片段在 `GET /api/pet` 的 `data.hooks` 中。

如需在回合结束时立即上报，可用 `pet hooks codex` 预览可选即时提醒。Codex 会把通知 JSON 经命令行传入子进程，其中可能包含用户输入和助手回复，具有进程查看权限的本机工具可能看到这些参数。桌宠只识别回合完成事件。

## 数据与状态

角色状态来自本机进程名、桌宠事件和 Codex 本地会话遥测。Codex 额度只取有效窗口的用量百分比、窗口长度和重置时间；缺少有效额度或平台不支持时，页面自动隐藏额度条。采集器跳过凭据文件，桌宠快照不包含对话正文。桌宠配置、事件和快照保存在当前数据根的 `data/pet/`。工位随在场阵容排成两排。

仅在桌宠已启用时，打开忆桥 MemoBridge 管理台会自动启动后台采样器和桌面浮窗，运行 `pet desktop start` 也会补启采样器。本次只开管理台可用 `web --no-pet`。查询 `pet desktop status` 只读查看当前状态。浮窗读取采样器的快照，缺少运行中的采样器时使用只读内存采样。缩放与拖动位置分别保存在 `config.json` 的 `desktop_scale` 和 `desktop_positions`。迷你小帮手、物理和自主散步开关分别保存在 `desktop_mini_helper`、`desktop_physics` 和 `desktop_stroll`，均默认开启。
