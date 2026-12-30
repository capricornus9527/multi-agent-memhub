# 让 AI 配置忆桥桌宠

在已安装桌宠的桌面版或完整源码树中，把下面这段话发给能访问本机文件和终端的 AI。

> 请按 addons/pet/AI_SETUP.md 为我配置 Windows 桌宠。先检查现有环境，保留我的角色、平台、Hook 和密钥。启用并验证基础桌宠，按本机已有客户端接入。涉及安装、外部配置或账号联网时先说明并征得授权。最后给出验证结果、启动命令和回退方法。

## 1. 定位项目与解释器

先核对仓库约束和用户授权。不能根据说明文件所在位置推断核心版本或解释器。下列命令在同一个 PowerShell 会话中执行。

- **拆分桌面版（安装器或便携包）**。从正在使用的 `MemoBridge.exe` 确认安装根，读取根目录 `active.json` 的 `active`，进入对应的 `versions/<核心版本>/`。使用其中的 `hub.py` 和 `runtime\python.exe`。桌宠指针为 `components/pet/active.json`，组件文件位于 `components/pet/versions/<桌宠版本>/addons/pet/`。两者分别选版。只拿到 `MemoBridge-pet.zip` 时先在管理台办公区安装，不能单独启动或覆盖核心目录。
- **完整源码**。在同时含有 `hub.py`、`memhub/` 和 `addons/pet/` 的源码根使用项目指定的 Python 3.12。核对 `.venv\Scripts\python.exe` 和同目录的 `pythonw.exe`。环境缺失或失效时先取得用户对替代路径的许可，不删除或覆盖环境。
- 启动前检查源码、已有自定义探针和 Hook 是否可信。不要执行来源不明的命令。不要提交本机配置、打印密钥、会话内容或完整探针输出。

```powershell
# 当前目录为已核对的活动核心目录或源码根。仅选择相应布局的解释器。
$exe = if (Test-Path -LiteralPath '.\runtime\python.exe') { '.\runtime\python.exe' } else { '.\.venv\Scripts\python.exe' }
$py = (Resolve-Path -LiteralPath $exe -ErrorAction Stop).Path
$hub = (Resolve-Path -LiteralPath '.\hub.py' -ErrorAction Stop).Path
$flags = @('-B','-u','-X','utf8')
& $py @flags --version
& $py @flags $hub pet packs --json
& $py @flags $hub pet provider list --json
& $py @flags $hub pet desktop status --json
& $py @flags $hub pet daemon status --json
```

每条命令后立即检查 `$LASTEXITCODE`，解析 JSON 并检查业务结果。入口、环境或配置出错时先定位原因，不能用默认值覆盖坏文件。`pet status` 会强制采样，留到信任检查之后。实际使用默认数据根。自选用户目录时将 `--root` 放在 `pet` 前。程序和数据根分开。需要采样时，在管理台按用户选择逐项授权。

## 2. 记录现状，按需配置

1. 记录 `data/pet/enabled` 标记是否存在、桌宠与采样器原有 PID、运行阶段以及要改动的文件。先在受保护的本地目录备份原文件，记录新建项。写入前复核原文件没有并发变化。损坏、重复键、路径重定向或无法无损合并时暂停相关改动。不要重置整个 `data/pet/`。
2. 核对内置 gpt、gemini、deepseek、claude 和通用 `generic` 五个包。用已核验的 `source` 识别用户自定义包，切勿覆盖用户素材。
3. 保留 `config.json` 内的选角、`model_mappings`、`pack_bindings`、位置、缩放、LLM 和其他设置。首次默认按需召唤，空闲 300 秒退场。按模型家族选择角色，例如 Codex 的 GPT 模型对应 `gpt`。未知模型和 `auto` 不触发模型召唤。自定义映射见 [README](README.md#按模型查看并发任务)。
4. 检查 `provider list` 的 `providers`、`enabled`、`modes`、`quota_pools` 和可选 `errors`。即便退出码为 0，也要处理 `errors`。尊重已禁用项。默认位置可用时无需写注册表。`config.json` 指定了 `providers_file` 时，以数据根下该相对路径为准，否则使用 `data/pet/providers.json`。

## 3. 接入本机已有的平台

只验证存在且获准使用的平台。首次启动采样器前说明启用的探针会周期执行。采样、各平台会话读取和 Qoder CN 原生额度联网需分别授权，默认不联网。保留原有显式选择，冲突时询问用户。

| 平台 ID | 发现与验证 |
| --- | --- |
| `codex` | `CODEX_HOME` 或 `~/.codex`。默认用本地会话，支持 status、quota。无需改 notify。 |
| `antigravity` | `MEMHUB_PET_COCKPIT_DIR` 或 `~/.cockpit_tools`。只提供 quota，分别检查 gemini、claude 池。任务联动可用 Hook。 |
| `workbuddy` | `~/.workbuddy`，支持 status、quota。 |
| `qoder_cn` | 从 `QODER_DATA_DIR`、用户目录的 `.qoder-cn` 和 `.qoder`、本地及漫游应用数据的 Qoder 目录到旧版兼容目录依次查找。数据目录应包含 `AppData/main.sqlite`。 |

配置文件支持顶层 `providers` 或直接按平台 ID 列出。保持原结构，按平台和字段合并，参数数组整体替换。旧字段 `probe_cmd` 应迁移到 `status_cmd`，两者并存且不同则暂停该项。保留 `probe_interval_sec`。用 UTF-8 原子写入，重新读取并复查 `provider list`。不要把模板占位文本写进文件。

下面是只用本地 Qoder 数据的示例。程序会把当前用户根和模式传给内置探针。日常使用由探针自动发现目录，不传 `--data-dir`。该参数仅供隔离测试指定样例目录，隔离模式禁止原生联网查询。用户明确允许原生额度查询并在管理台授权后，才可将额度命令中的 `--no-cli` 改为 `--cli`。

```json
{
  "providers": {
    "qoder_cn": {
      "status_cmd": ["{python}", "-B", "-u", "-X", "utf8", "{repo}/addons/pet/providers/qoder_cn_cli.py", "--mode", "status", "--no-cli"],
      "quota_cmd": ["{python}", "-B", "-u", "-X", "utf8", "{repo}/addons/pet/providers/qoder_cn_cli.py", "--mode", "quota", "--no-cli"]
    }
  }
}
```

按清单中的模式选择命令，替换为实际 ID。缺少记录、未登录和没有有效额度分别报告。退出码 1 且 `ok=false` 时检查原因，退出码 2 时排查参数、路径和读写错误。不要把探针失败标成通过。

```powershell
& $py @flags $hub pet provider test codex --mode status --json
& $py @flags $hub pet provider test workbuddy --mode quota --json
& $py @flags $hub pet provider test antigravity --mode quota --pool gemini --json
& $py @flags $hub pet provider test antigravity --mode quota --pool claude --json
& $py @flags $hub pet provider test qoder_cn --mode status --json
```

### 可选的客户端 Hook

用 `& $py @flags $hub pet hooks antigravity --json` 生成当前机器的片段，也可把目标换成 `claude`、`qoder_cn`、`codex` 或 `cli`。核对生成的解释器、仓库和数据根。移动项目后重新生成。

先核对客户端版本、实际生效的工作区和配置位置。获得授权后，Antigravity 仅合并 `memhub-pet`，Claude 和 Qoder CN 按事件合并 `hooks` 数组，保留匹配器及其他处理器。按事件、命令和参数去重，旧路径归属不明时先询问。Codex 可选 notify 可能暴露命令行中的对话内容，不自动启用或替换。客户端格式不明时仅交付预览。参阅 [接入说明](README.md#接入-antigravity-和其他工具)。

## 4. 启动、复查与回退

```powershell
# 仅在尚未启用且用户要求启用时执行
& $py @flags $hub pet enable --json
# 仅在桌面 available=true 且未运行时启动
& $py @flags $hub pet desktop start --json
& $py @flags $hub pet desktop status --json
& $py @flags $hub pet daemon status --json
```

- `enable` 只打开记录。桌面启动会尝试补启采样器。分别复查两个进程的 `running`、`phase` 和 PID。桌面已运行而采样器未运行时可用 `& $py @flags $hub pet start --json` 补启。不要重启用户原有进程。发现 `daemon.error` 时单独报告。
- `standby=true` 且没有在途任务时，桌面为空是正常现象。用一次获准的真实模型任务检查出现、完工和退场。无法目视时标为未验证。可用 `& $py @flags $hub web --open --no-pet` 单独查看管理台。仅显示徽章时核对 Windows WIC 的 WebP 解码能力，参阅 README 的 PNG 回退说明。
- 终端退出后再复查进程。若宿主会回收子进程，提供含本机完整路径的启动命令供用户在独立 PowerShell 中执行。不要自行添加开机启动。
- 失败时按启动前记录，仅对本次新增进程执行 `pet desktop stop`、`pet stop`。仅在原先关闭且不会影响原有采样器时用 `pet disable` 撤销启用。核对文件未被他人更改后恢复本次备份，保留已有数据。
- 交付时列出环境与数据根、修改和备份位置、可用角色、各平台结果、进程状态及启动和停止命令。区分已通过、跳过、失败和未验证。
