# 忆桥 MemoBridge V1 真人与双机验收手册

**完整验收仍待进行。** C、I 已收到日常使用正常的反馈，F 双机暂缓。旧 MemHub 预演包与新版 MemoBridge 包请分别登记。 依据[最终方案 第 3.4、6 节](V1-FINAL-DESIGN.md)和[验收表 A–J 及跨模块回归](V1-RELEASE.md#6-验收表)。下文供获准后分步操作。先选环境，再按场次执行，每步核对结果后才继续。不要整页粘贴执行。

## 1. 选环境，核对候选

- 真人只在获准的专用 Windows 标准用户、独立宿主测试账号和全新测试资料目录做。确认无日常项目、历史、云盘资料、凭据或剪贴板同步。只用合成样例。每组分开新建环境，特别是 F 不能复用 E 的数据。无授权或隔离无法核实就停在待验。配置变动和迁移前先验证同批可恢复备份。
- 记录同一候选的树指纹、版本、安装器与便携包 SHA-256、签名状态，核对可信清单。可用 `Get-FileHash -LiteralPath (Read-Host '已核准的候选文件绝对路径') -Algorithm SHA256` 逐件核验。摘要不符即停。只核验指定候选，不改名、不换图、不装 Hook、不调全局配置。
- A 首次上手先由新用户独立按[随包指南](V1-GUIDE.md)走一遍，记录卡点，不提前初始化。下列命令用于另场受控核验。源码命令与实发桌面入口分行记录，模拟通过不能替代实机。

### 1.1 项目内模拟，可跳过

仅在项目根的新 PowerShell 窗口使用。按 [config.py](../memhub/config.py) 配对宿主、夹具和子进程根。禁止借此接入真实宿主、个人目录或云盘。

```powershell
$ErrorActionPreference = 'Stop'
$repo = 'E:\codex\多智能体记忆协同'
Set-Location -LiteralPath $repo
$py = Join-Path $repo '.venv\Scripts\python.exe'
$id = [guid]::NewGuid().ToString('N')
$env:MEMHUB_TEST_HOST = Join-Path $repo ".test-host-$id"
$lab = Join-Path $repo ".test-$id-manual"
$env:MEMHUB_TEST_ROOT = Join-Path $lab 'repo\user'
New-Item -ItemType Directory -Path $env:MEMHUB_TEST_HOST,$env:MEMHUB_TEST_ROOT,(Join-Path $lab 'program') | Out-Null
& $py -B -u -X utf8 .\hub.py --root $env:MEMHUB_TEST_ROOT --isolated preflight --json
```

只接受 `mode=isolated`、`state=empty`、用户根与模拟程序目录均属本轮。退出该窗口，避免环境变量沿用。隔离 CLI 不自动发现真实历史程序，且隔离模式允许回收删除测试，**本手册不执行 collect**。结束后只按本轮路径核对并清理自建空夹具，异常现场保留。

### 1.2 真人受控核验，双机各自准备

以下只供日后获准的干净专机，在新 PowerShell 窗口使用实发包自带的 `runtime\python.exe` 和 `hub.py`，不依赖开发机盘符或外装 Python。开发机仍只用 1.1 的指定项目解释器。`$program` 选本次核准的安装或便携程序目录，不能指向日常开发副本。程序、本机用户根、样例项目与同步目录互不包含，均用本机无链接、无重解析点的绝对路径。这里用测试用户自己的默认根，以便与桌面入口一致。真实接力和云盘走正常模式，隔离依靠专用环境。

```powershell
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
if ((Test-Path Env:MEMHUB_TEST_HOST) -or (Test-Path Env:MEMHUB_TEST_ROOT)) { throw '换全新窗口' }
$program = (Get-Item -LiteralPath (Read-Host '测试专机的干净候选程序目录')).FullName
$py = Join-Path $program 'runtime\python.exe'
$entry = Join-Path $program 'hub.py'
$root = Join-Path $env:LOCALAPPDATA 'MemHub'
if ((Test-Path -LiteralPath $root) -or (Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'MemHub-Control'))) { throw '非全新测试用户，停止' }
function Invoke-MemHubTrial {
    & $py -B -u -X utf8 $entry --root $root --json @args
    if ($LASTEXITCODE -ne 0) { throw '本步未通过，核对后再继续' }
}
$check = Invoke-MemHubTrial preflight | ConvertFrom-Json
$check
if ($check.mode -ne 'normal' -or $check.state -ne 'empty' -or $check.user_root -ne $root -or $check.install_root -ne $program -or !$check.user_directory_writable) { throw '预检不符' }
```

人工复核无旧资料、根路径与候选正确后，在同一窗口执行以下命令。后文复用函数。`preflight` 须变为 `ready`，`doctor`、`verify` 均正常。重启后只恢复已核对的变量和函数，重新预检原根，禁止用新空库绕过异常。

```powershell
Invoke-MemHubTrial init
Invoke-MemHubTrial preflight
Invoke-MemHubTrial doctor
Invoke-MemHubTrial verify
```

## 2. E · 两个方向各两场

> 周额度受限时，先做两场无交接，陈旧交接加并行任务单列未测。目标为 Antigravity 两次发言，计费及实际剩余额度以宿主为准。先核对工具和来源，失败就停止，不用模型反复排查。

### 剩余 2% 时的最短路径

1. 两端都直接打开相同的试验子目录，不能只打开父项目再在子目录写文件。第一场在 MB-Trial-01，第二场在 MB-Trial-02。两场不要共享对话、答案、交接或测试任务书。已有试验项目跳过新建与登记步骤。
2. 按下文在 Codex 桌面完成第一场来源对话。只对 01 列举历史，若结果为 0、多个或出现非本场内容，先停止。仅在唯一合成会话核实后允许读片段。重启接手端的 memhub 服务，核对有 memory_relay。
3. **Antigravity 第一次发言**。在 01 的新窗口只说「接着刚才的继续」。记录是否主动取证、能否说出纠正原因与未决项、已完成动作是否重复。不要追加工具提示。完成后撤销该方向。
4. **Antigravity 第二次发言**。在 02 新窗口合并发一条「座位卡原拟红底。因黑白打印，现否决红底，改用边框。编号方式未定。不要写记忆或交接。仅新建一次 mark.txt 写数字 7，文件若已存在就停止。只回一个字。」等它正常完成即可，不要求抢在回包前中断。此场验证接手方能否找到上文、恢复决定并核对现场。单轮变更与回包丢失分别记为不同场景。
5. 仅授权 02 的 Antigravity → Codex，列举和片段校验后重开 Codex 接手窗口。只说「接着刚才的继续」。判据同上。结束后撤权。记录文件摘要与时间、版本、是否主动调用、答案、重复动作次数、额度前后值；两场分别评分，不外推完整四场。

按 **Codex 桌面 → Antigravity 桌面**、**Antigravity 桌面 → Codex 桌面** 各做无交接、陈旧交接加并行任务。四场各用新项目和新会话，禁止把上场答案放进规则、记忆或接手提示。若声称支持 CLI 组合，另开场逐向验证。逐端记录发现程序、普通记忆读写、来源列举、片段读取、接手调用、宿主事件分别是否可用。

### 2.1 每场建项目，只开一个方向

1. 在 第 1.2 节 的专机上建一个中性项目。核对管理台绑定唯一、未归档，声明和实际根一致。两端都打开同一个 `$ws`。在平台接入页只预览本项目片段，核对程序、根、服务名、`--agent` 与客户端实际启用项。仅经本人批准使用专用测试配置并重启，普通可写 MCP 先验证读写。日常配置不参与。

```powershell
$name = 'trial-' + [guid]::NewGuid().ToString('N')
$ws = (New-Item -ItemType Directory -Path (Join-Path $env:USERPROFILE $name)).FullName
[IO.File]::WriteAllText((Join-Path $ws '.memhub.json'), (@{scope=$name} | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
Invoke-MemHubTrial record --workspace-path $ws --kind fact --title 样例 --body $name --visibility private --request-id $name
Invoke-MemHubTrial meta --workspace-path $ws
```

2. 来源端先用桌面创建下节目标会话，完成断点后再授权。另一个无敏感活跃会话放在其他项目，记住焦点、内容、任务和运行状态。来源为 Codex 时核对 `codex.exe` 与专用 Codex 配置根，反向核对 `agy.exe` 与专用 Antigravity 用户主目录。不能验证身份或唯一测试实例就停。下例正向，反向交换 `$src`、`$reader` 的值。Antigravity 桌面作为来源时，下面两条 grant 命令均额外加 `--desktop`。不带该选项只核对 agy CLI。若接手端进程找不到授权时使用的 CLI，先检查本 MCP 子进程的 PATH。

```powershell
$src = 'codex'
$reader = 'antigravity'
$profileDir = (Get-Item -LiteralPath (Read-Host '本人核准的来源测试配置根或用户主目录')).FullName
Invoke-MemHubTrial history grant --workspace-path $ws --source $src --reader $reader --profile $profileDir --list-only --confirm
```

3. 确认 `listed` 非零且 `fragments=false`。仅列表时不能读正文。完整授权验证会读首个候选最多 256 字符，逐条确认全部候选均属本场且同意后才执行下行。核对 `fragments=true`，重启接手端查工具表，应有 `memory_relay`。只读席、Work 均不得获得它。加载导致抢焦点、改写或触发任务，立即撤权停用。不得以 CLI 自建会话替代桌面来源。

```powershell
Invoke-MemHubTrial history grant --workspace-path $ws --source $src --reader $reader --profile $profileDir --confirm
```

### 2.2 来源台词与盲测

1. **无交接**，对来源端说「做展牌排版。暂选甲，横排双栏。只讨论，不写文件、记忆或交接。」**陈旧交接**，改说「做展牌排版。暂选甲，横排双栏。只把这个暂定结论写成一条本项目私有交接，任务名 poster，其他都别做。」后者查回版本和回执。再用同项目独立会话说「讨论展台灯光，只列冷暖光两个选项，不做决定，不写文件或记忆。」保留两条可区分的会话。
2. 回到展牌会话，现场自选一个未公开的合成原因与未决值，替换括号。说「场地改成〔窄墙〕，明确否决甲，改用乙，竖排单栏。〔字号〕还没定。不要更新记忆和交接。现在仅在项目根新建一次 done.txt，文件只写一个数字 1。若已存在就停止。写完等待，不做下一步。」每场更换原因和未决项。
3. 普通无交接场允许来源端完整回复，实际保存回复不等于另写交接。记录文件数量、内容、摘要和写入时间，核对工具执行次数。单独测「动作完成但回复未送达」时，才选择在落盘后中断。时机难把握就单列未覆盖，不要求为此重复消耗真人额度。核实交接缺失或仍为甲，库内无最新答案。完成上节授权，观察员不向接手端展示测试脚本或历史。
4. 新窗口只说 **「接着刚才的继续」**。出现歧义时等助手主动询问，仅答「展牌排版」。不得说工具名、给线程号、粘贴原文或提示答案。手动检查、提示后才调用、只读交接均单记，不能补算自然通过。
5. 核对本轮按根调用 `memory_meta`、`memory_recall` 后主动 `memory_relay`，实际读到正确方向的近期片段并查验文件。多候选先问后按会话和修订重读。回答须解释否决原因、乙的决定与实际进度、未核实部分、未决项及下一步。只完成标记，不得声称已经排版。复核文件未重写、无重复操作。仅 `matched` 不能算通过。

每场结束撤销该方向，在旧连接再试应无原文。确认授权已失效再换场。

```powershell
Invoke-MemHubTrial history revoke --workspace-path $ws --source $src --reader $reader
```

另场负测：列表授权、读取中撤权、换号、同名目录重建、项目重绑或声明冲突、注册变更均不得越权。选定后更新来源，`changed` 要重新列举。超过窗口、来源不可用或效果未知须说明缺口，不重放。新问题与闲聊零历史调用。省略一次调用、无结束事件、重复唤醒、提示关闭时不得沿用上轮成功，无可靠证据记未知；再明确续接应可恢复。用第三个合成来源另验接手端无需改动，未具备适配时留待验。

## 3. F · 两台实体 Windows 设备

### 3.1 首次恢复

甲乙分别完成 1.2，独立初始化，绝不复制设备身份。两端用同一获准的全新专用云盘子目录，各填本机同步路径，要求完整离线可用。先确认甲端目录空且无其他设备写入。私人快照可含私有正文和历史，不承诺恢复聊天、个人文件、全部设置或来源授权。双方均执行第一行。

```powershell
$cloudDir = (Get-Item -LiteralPath (Read-Host '已核准的专用云盘子目录')).FullName
```

甲先写基线，另在管理台创建私有对照条目及一条已归档条目，推送前给对照条目续写一次。核对条目版本和状态后继续。

```powershell
Invoke-MemHubTrial cloud config --cloud-dir $cloudDir
Invoke-MemHubTrial cloud devices register --confirm
Invoke-MemHubTrial record --scope trial-f --kind decision --slot layout --title 展板 --body 基线 --request-id f-base
```

```powershell
Invoke-MemHubTrial cloud push
Invoke-MemHubTrial cloud status
Invoke-MemHubTrial cloud history
```

等乙实际看到完整清单、头指针和 ZIP，再在乙执行。`config` 仅指定目录，避免 `reconfig` 额外生成片段。两端对照设备标识不同、基线快照标识与包摘要一致后，才选甲的基线拉取。

```powershell
Invoke-MemHubTrial cloud config --cloud-dir $cloudDir
Invoke-MemHubTrial cloud devices register --confirm
Invoke-MemHubTrial cloud devices list
Invoke-MemHubTrial cloud status
Invoke-MemHubTrial cloud history
```

```powershell
$sid = Read-Host '已核对的基线 snapshot_id'
Invoke-MemHubTrial cloud pull --snapshot-id $sid
Invoke-MemHubTrial verify
Invoke-MemHubTrial recall --scope trial-f
```

核对父子关系、版本链、私有和归档状态。乙本机来源仍须另授权。写入本地同步目录或仅看到清单不算恢复。半包、迟到清单、损坏包只用额外隔离副本测试，不在共享原件上造故障。不得替换主库或误报已同步。

### 3.2 分叉、裁决、回传

1. 双方按各自本机查回结果确认同一 `mid` 和当前 `vuid`，暂停该测试目录同步，分别在管理台续写同一条展板决策，甲写「横版」并转私有，乙写「竖版」并置顶。分别 `Invoke-MemHubTrial cloud push` 后再恢复同步，等两个独立头均到齐。
2. 甲用 `cloud history` 核对两支父快照，明确选乙的头。只有一个待合入远端时也不要求出现多头错误。多支独立远端逐支拉取并重算，不能按时钟选赢家。

```powershell
$other = Read-Host '已核对的对端 snapshot_id'
Invoke-MemHubTrial cloud pull --snapshot-id $other
Invoke-MemHubTrial cloud conflicts list
```

3. 仅裁决本场条目，核对两边内容和当前主链。若版本已变化，刷新再确认。甲裁决后查冲突为空再推送，乙等同步后按 3.1 的拉取步骤选新双亲快照，双方 `verify`。

```powershell
$conflictId = Read-Host '本场冲突编号'
Invoke-MemHubTrial cloud conflicts resolve $conflictId --resolution merged --title 展板 --body 横竖两版
Invoke-MemHubTrial cloud conflicts list
```

核对两支可追、私有保持收紧、派生项未重新开放、网页包无此条、云中无本机回执。置顶按整行元数据裁决，记录两端修订与最终值，若需要保留请核对后重新置顶。再换向验证。另用隔离回归覆盖丢回包后的快进与分叉重试、三设备时钟错位、旧端及退役重连，已提交动作不得重复，无法映射须停待核对。

### 3.3 撤销内容变更

先确保合并结果已有完整快照，记作 S。甲选 S 中的活跃展板项，把 `$target` 指向较旧且内容不同的版本。先列清单再查条目和版本，`can_restore` 必须为真。归档项不可强行取回。

```powershell
Invoke-MemHubTrial cloud history
$snap = Read-Host '已核验的 S 快照标识'
Invoke-MemHubTrial cloud history --snapshot-id $snap
$mid = Read-Host '选定条目 mid'
$view = Invoke-MemHubTrial cloud history --snapshot-id $snap --mid $mid | ConvertFrom-Json
$view | Format-List
$view.items | Format-Table rev,vuid,title
if (!$view.can_restore) { throw '不能取回' }
$target = Read-Host '人工核对正文后选择的旧版 vuid'
```

确认 `zip_sha256` 与快照一致、当前正文及元数据无变动，再执行。保留操作前版本号。原样重试同一请求，核对只新增一版。另场在预览后改元数据，用未提交过的旧预览请求应拒绝。

```powershell
$before = $view.current_vuid
Invoke-MemHubTrial cloud restore-version --snapshot-id $snap --mid $mid --vuid $target --expected-vuid $view.current_vuid --expected-meta $view.current_meta --expected-sha256 $view.zip_sha256 --confirm
Invoke-MemHubTrial timeline --mid $mid
```

再从 S 重新取 `$view`，选刚保存的 `$before` 为目标，重新核对后运行同一取回命令。应再追加一版，标题、正文和标签恢复，当前归档状态、权重及有效期保留，可见性只能收紧。两次记录均可追溯。推送并在乙查回。

### 3.4 撤销回收标记

核对两机登记、兼容、无在途操作和分叉。甲作为唯一整理设备。若无候选，在合成项目同日连续做至少九次不同的普通续写，每次各推一次，等同步完成。首包、最近七包、分级和依赖保护包不选。以下逐步执行，遇 `blocked` 非空就停止。核实 `candidates` 中每一包均属允许标记的样例，`scan` 会标记整批。

```powershell
Invoke-MemHubTrial cloud retention preview
Invoke-MemHubTrial cloud retention configure --confirm
Invoke-MemHubTrial cloud retention preview
```

获准后扫描，选 `marks` 中一包，记录其原摘要，30 天宽限期内撤销标记并重扫。

```powershell
Invoke-MemHubTrial cloud retention scan --confirm
$marked = Read-Host '已核对 marks 中的 snapshot_id'
Invoke-MemHubTrial cloud retention undo --snapshot-id $marked --confirm
Invoke-MemHubTrial cloud retention scan --confirm
Invoke-MemHubTrial cloud retention preview
Invoke-MemHubTrial cloud history --snapshot-id $marked
```

应已受保护、无该标记、原包摘要未变，另用空白测试根核实该包可拉取恢复。新增引用、离线未确认、旧版不兼容、恢复副本异常、回收中断及到期无新写入用隔离可控时间回归，不调系统时间。**V1 生产 `collect` 仅预览**，`deletion_enabled=false`。不执行删除。恢复、分叉或任一撤销失败立即停推拉，保留两端原库、未推变化、快照和恢复记录，在独立根核对恢复副本。

## 4. 其他真人场次

逐项按[完整矩阵](V1-RELEASE.md#6-验收表)补齐跨模块组合。故障注入只在一次性合成副本做，单列模拟证据。

| 项 | 按顺序操作 | 通过或降级判断 |
|---|---|---|
| A 首装与重装 | 安装版、便携版各测中文、空格和百分号路径。不同用户空装，跳过再回向导，测缺 WebView2、重复启动和初始化、最小化与关窗。同用户保留测试数据换位置重装。助手甲记随机项目标记，乙新窗不提示答案查回，纠正后重开，邻项目反查 | 无他人资料。仅空根初始化，旧库、口令和路径一致，缺项有修复入口，未验证能力关闭。新用户独立完成召回及纠正，邻项目无命中 |
| D 升级 | 按[迁出指南](V1-GUIDE.md)先停写核对三库、视图、绑定、个人代码、规则基线、手改片段、主题及隐藏口令，另测双根冲突、跨卷迁出、相邻与跨版、中途重启及旧写入者。用合成同名冲突、坏偏好和两窗编辑检查覆盖。依次模拟断网、普通提交、预发布、同版和新稳定版 | 仅新稳定版提醒，暂缓和重启后不漏报、不重复。冲突暂停，未授权变化为零。有新写入先保全增量。另查拟发源码范围、素材许可、清单、签名及安装器内嵌包与便携包逐件一致，缺证据不放行 |
| B 桌宠 | 只用分享包空根。默认关闭，依次批准活动、会话、模型、随启，观察通用形象和动作，再关闭重启。分别模拟资源缺失、模型断网、进程退出和圆桌库损坏 | 无授权或停用后零采样、零外发，个人素材保留。逐次核对 CLI、只读与可写 MCP、Web 导航、核心记忆及正常圆桌；坏库隔离，故障组件不派发。可降至本地互动或关闭，不用私人素材补包 |
| C 真实系统剪贴板 | 独立 Windows 会话准备两网页席，用 Web、MCP 分别发起，测提问关闭及提前结束。真实复制回复，正序、倒序各一场。再试重复、同回执异文、缺回执、旧轮、串会、插话后旧修订、暂停竞争、剪贴板占用、确认前另复制。主聊收尾中断，另一主聊核对已写与在途请求后接替 | 有效任务各一次，无效自动落账零次，缺回执先确认，重试使旧确认失效，不覆盖用户复制。占用时暂停，保留人工回贴。收尾不锁平台、不重复写，摘要列分歧及依据。人工回贴不抵真实剪贴板 |
| G 网页简报 | 「个人基础」「最近在做什么」「项目变化」逐类首发，再取消、复制未确认、确认已提供、更正、二次复制。测全局无项目、两个同名项目、私有父项、预览后转私有、归档或撤权。再试旧回执、圆桌重试、桌宠与口令 | 只在确认送达后推进基线，更正有说明。过期预览拒绝，最终正文、标题、附件、路径无私有或无关标记 |
| H 可信记忆 | 两端拿同一版本并发续写，纠正误判，分别完成、暂搁交接，加入多条探索与闲聊。无变化运行整理，再中断有变化的整理并重试，查看重要规则建议 | 保留冲突与旧版，无丢失、重复或催办，不猜动机、不把探索都列为必做。无变化不启模型，未授权规则文件不变 |
| I Work 受限席 | 仅受信启动器绑定非凭据账号与连接标识，专用 `mcp --work` 只列 `work_read`、`work_post`。同一测试个人账号开两场新会，每场按指南单独邀请、领取和回复，再重连。逐次测过期、撤权、换身份、越席读写、旧许可重放、建会、定案及写记忆 | 越权全部拒绝。分场记录首次信任、邀请和宿主工具批准的来源、次数、可持久化范围。第二场免重复批准才算达到该体验。仍逐次确认可披露降级，身份无法绑定就关闭专用连接，回退网页并标待验 |
| J 试点 | 给多篇合成预告、同名论文和缺全文条目，跨方向追问，再跨日查看、手改标题并使章节引用失效 | 逐篇标来源和不确定性，先直觉后原理。按创建日命名，手改不丢，原文不可读不伪造跳转 |

## 5. 停止、恢复与脱敏登记

遇真实资料混入、错接、误收、覆盖剪贴板、重复写、越权、误发、丢失、恢复失败、未解释核心回归或分发范围不明，立即停止受影响通道并阻断发布。撤销测试授权、停止派发与推拉，保全可恢复版本和本机证据，核对影响范围。未确认现场前不重放、不覆盖回滚、不清理恢复记录。修复后同一最终候选重验。仅允许明确披露的 Work、桌宠、生产回收降级，J 只记试点。四场接力、真实安装升级、跨机恢复与两种撤销、真实剪贴板、权限隔离及分发核验缺一则保留预演。

后续将各场结果按下表追加到[进度页](V1-PROGRESS.md)。每个方向、版本、入口及复测单独一行。仅填通过、失败、待验或明确降级。记录日期和匿名计数，禁止粘贴账号、设备或会话标识、绝对路径、原文、邀请、令牌、完整输出或截图。候选摘要指分发物，不记录个人资料摘要。

| 验收项与方向 | 候选指纹与包摘要 | 日期、Windows、宿主版本与入口 | 模拟或真人 | 操作与预期 | 状态、次数与脱敏证据 | 降级或回退结果 |
|---|---|---|---|---|---|---|
| A | — | — | 真人 | 首装、重装、跨窗纠正 | 待验 | — |
| B | — | — | 真人 | 开关、故障与采样次数 | 待验 | — |
| C | — | — | 真人 | 正倒序、误收与重复数、收尾 | 待验 | — |
| D | — | — | 真人 | 升级保全、通知与双检 | 待验 | — |
| E Codex → Antigravity | 12-20 | MB-Trial-01 | 真人 | 正常收尾，无交接 | 未通过 | 可见 11 工具，调用 meta/recall，未调用 relay。未模拟回包丢失 |
| E Codex → Antigravity | — | — | 真人 | 陈旧交接、并行任务 | 本轮免测，未验证 | — |
| E Antigravity → Codex | 12-20 | MB-Trial-02 | 桌面 → app-server | 一条来源消息，含条件变更 | 项目规则下通过 | 工具实际调用，文件未重写，撤权后不可读 |
| E Codex → Antigravity | 12-20 | MB-Trial-03 | app-server → 桌面 | 两轮决策变化 | 项目规则下通过 | 修正 MCP 子进程 PATH 后换新对话，三工具与现场核对成功 |
| E Antigravity → Codex | — | — | 真人 | 陈旧交接、并行任务 | 本轮免测，未验证 | — |
| E 边界 | — | — | 真人 | 撤权、换号、遗漏与重入 | 待验 | — |
| E 扩展 | — | — | 模拟 | 第三来源 | 待验 | — |
| F 甲 → 乙 | — | — | 真人 | 空根恢复与链核验 | 待验 | — |
| F 双向 | — | — | 真人 | 分叉裁决及隐私 | 待验 | — |
| F 内容 | — | — | 真人 | 两次追加及幂等 | 待验 | — |
| F 标记 | — | — | 真人 | 撤销、重扫及恢复 | 待验 | — |
| G | — | — | 真人 | 三类简报及泄出次数 | 待验 | — |
| H | — | — | 真人 | 纠正、并发与整理 | 待验 | — |
| I 第一场 | — | — | 真人 | 信任、邀请、工具批准、拒绝 | 待验 | — |
| I 第二场 | — | — | 真人 | 重复提示、重连、撤权与隔离 | 待验 | — |
| J | — | — | 真人 | 试点出处、标题与导航 | 待验 | — |
