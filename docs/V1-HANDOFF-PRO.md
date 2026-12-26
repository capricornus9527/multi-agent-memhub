## 当前运行状态
- 已于 2026-12-20 正式发布[忆桥 MemoBridge v1.0.0](https://github.com/capricornus9527/multi-agent-memhub/releases/tag/v1.0.0)，GitHub Latest，未签名。负责人接受双机及部分真人项延期。以 [正式验收记录](../dist/MemoBridge-v1.0.0/验收记录.md) 和对应 REGRESSION.json 为准。下方 R3 及更早阶段为历史记录，原待发布结论不再适用。
- 发布树 330 项，原 main 快进至 39e0ed15091702590c3d5f01d788ac8d0d8db0a2，标签同提交。原开发分支和用户未提交内容保留。全量 1,170 项通过，0 失败/错误/跳过，454 个文件同树。旧 dist 样本未覆盖。
- 已正式迁移原三库及资料。两端运行 capricornus_memobridge，新版日常资料根为用户目录下 .memobridge/user，协调目录为 .memobridge/local/MemHub-Control。使用已核对的桌面或开始菜单 MemoBridge 快捷方式。迁移批次 a155c494-28be-4f92-a287-09c722ef2e48。原始备份及规则备份均在用户目录 .memobridge/backups 下。请勿用旧源码入口初始化新库，勿覆盖新增数据。
- 真实宿主切换前已保留入口、规则与配置，原 relay-check 不再是运行目标。历史按项目和方向另行授权，未主动读取日常聊天。后续关注实体双机、跨屏、首次冷启动及用户反馈。
<!-- resume -->

## Pro 阶段 3 · 最终交接

首轮 1163 项 OK，接力适配并行修改造成指纹变化，未采用。独立整包复核使用 gpt-6.3-astra xhigh。初轮两处 P2 为把 stable 视为已公开和遗漏旁置清单比较。合成复现后改为完整枚举正式版本才确认同号发布，未核实时返回未知；构建写出并登记外置清单，漏件及异文均阻断。第二轮发现长标题截断后的差异会误判为时间校正，现核对完整标题摘要且必须更新时间变化。三处已复核关闭。R3 的安装器、便携、内外清单、构建记录及完整源树分别核对。无已确认未修 P0/P1，公开发布仍有未验门槛。

## Pro 阶段 2 · 忆桥 MemoBridge 私测

新生成服务键 `capricornus_memobridge`，旧配置不自动替换。自有代码和应用图标 MIT，圆桌 26 张头像原样保留、署名已按负责人说明更正。保留用户根、协调目录、原协议与唤醒锁。版本仍为 v1.0.0 preview。新试用包位于 `.build/MemoBridge-preview-20261220`，未签名，勿公开。旧 dist 两项摘要未变，项目 .test-* 已清零。

|实物|SHA256|
|---|---|
|MemoBridge-portable.zip|c4ff2ce3a634dd855d5757252756e9728c5f348710967018829d222ecb64dc27|
|MemoBridge-Setup.exe|d0647aed960f269a19d74847c0b54a7369cc231a1de52e943546a7f5e48ac951|
|MANIFEST.json|2d803535e5e48bcf9775719645da4d3bb21b2c6a98d411647f5ea4bfbe247dee|
|BUILD.json|76cec80bb352f566e9e9e300f92a7dbf06ff376dc4ec53ce7a6a3d50ef2a5ee8|
|SOURCE-REVIEW.json|75e53f14e5cd2b8402c46b0eee15b9b457f26c48f85dbb2c3df21dbf295ac003|

- 用项目指定解释器运行 tools/build_desktop.py --output-dir .test-wave-b-memobridge-20261220，tools/audit_desktop.py --folder 同目录，tools/probe_packaged_mcp.py 同目录 --import-timing。输出后移入上述私测目录。tools/source_inventory.py 共 156 项，两处测试常量定义如实保留提示，未创建公开仓库。
- PowerShell 运行 tools/render_icon.ps1 -Check、tools/probe_shortcuts.ps1、tools/probe_desktop.ps1 -Folder 同目录。三窗验证及输入法日志占用处理详见[进度记录](V1-PROGRESS.md)。核验 2805 个载荷，未做真人交互安装。
- 统一集成命令 P -m unittest -v tests.test_release_check tests.test_brand_platforms tests.test_interfaces tests.test_migration_files tests.test_migration.MigrationTests.test_legacy_service_preview_regenerates_separately_and_preserves_registered_alias tests.test_migration.MigrationTests.test_unrecognized_old_snippet_requires_explicit_reconciliation tests.test_runtime tests.test_web_and_platforms tests.test_roundtable_adapters tests.test_wave6_cockpit tests.test_project_management tests.test_steward_config_diff.CollaborationRulesTests tests.test_updates tests.test_history tests.test_mcp.MCPTests.test_official_auto_and_legacy tests.test_v4_migration.MigrationTests.test_stale_writer_and_constraints tests.test_v4_migration.ServiceTests.test_docs_explain_first_upgrade_and_resident_guard tests.test_pet_desktop_summon。215 项通过，0 失败、错误或跳过，205.335 秒。P 指 `& .\.venv\Scripts\python.exe -B -u -X utf8`。这是定向结果；旧 1153 项全量不覆盖本次品牌切换。
- [品牌映射](V1-BRAND-RENAME-MAP.md)和[分发核对](V1-COMPLIANCE-AUDIT.md)已同步。完成真机与许可核实后再做 stable 版同树完整回归与独立整包审查。生产回收仅预览。

## Pro 阶段 1 · 2026-12-20

接手时分支、HEAD、68 修改 / 308 未跟踪 / 2 原暂存删除、dist 两个摘要及 443 文件指纹与下方 Plus 记录一致。当前工具未挂载 memory_meta、memory_recall，未访问日常库。以下 P 代表项目 .venv 的 python.exe -B -u -X utf8。

**桌宠。** 原测试独立重复 5/5 通过，8 个独立根启动观察均从启动器 PID 切换为真实采样 PID，657–781 ms 到 running，860–968 ms 首份状态。未发现心跳判停逻辑。原始失败未留子进程错误。人为让父进程读 daemon.pid 期间暂停 2.5 秒，两个独立根均复现 stopped，另捕获子进程临时文件替换 daemon.pid 时 WinError 5。P -m unittest tests.test_pet_integration.PetCLITests.test_startup_poll_cannot_block_child_registration 原红。addons/pet/daemon.py 在轮询读取时使用同一登记锁，锁外查询进程及休眠，另用等待线程回收启动器。tests/test_pet_desktop_summon.py 失败时显示采样错误。P -W always::ResourceWarning -m unittest tests.test_pet_integration.PetCLITests tests.test_pet_autostart tests.test_pet_desktop_summon tests.test_pet_provider_lifecycle 修后 31 通过，0 失败、错误或跳过，无回收警告。已证实可触发同一症状的竞态，原事故缺证据无法唯一归因。

**MCP。** 同一初始包四次新目录实测（只在内存记录阶段），首次 initialize 在 15 秒门槛超时，SDK 入口导入约 12.23 秒，周检 14.81 秒才启动。其余三次用时 9.917 / 10.260 / 10.344 秒。两次新解包仅导入 updates 与 mcp_server，不开启服务、周检或 stdio 会话，首进程 16.282 / 16.359 秒，CPU 3.422 / 3.719 秒，同目录后续四个全新进程 2.468–2.625 秒，模块数均 638。冷目录导入本身足以耗尽预算，未确认具体系统组件。未调整 15 秒，不保证每次冷启动达标。tools/probe_packaged_mcp.py 增加 initialize 计时、可选 --import-timing、超时阶段与周检状态，stderr 单独写入临时文件。正式候选需在干净专机首次解包和二次启动分开记时，反复超时先定位慢模块与文件读取。

**供已授权专用测试环境使用。** 源码指纹 443 文件 07eeefa47f4436d0314a85eb092f2ca99aa5f5b63c32926c2bfcd7d724eded42。P tools/build_desktop.py --output-dir .test-wave-b-pro-20261220-2，P tools/audit_desktop.py --folder 同目录，P tools/probe_packaged_mcp.py 同目录（分别带及不带 --import-timing）。预演 v1.0.0 preview，2,804 载荷，构建记录、资源、声明和来源比对通过。两次 initialize 分别 14.204 秒和 12.875 秒，首个 meta 125 / 187 ms，10 工具、合成延迟下次提示 v1.2.3。未做本树三窗或真人验证。

实物已移交至项目内 Git 忽略目录 .build/V1-private-test-20261220 并逐件复核，勿公开。按[手册](V1-MANUAL-TEST-RUNBOOK.md)第 1、2 节先测双向。正式品牌和最终实物变更后要重新核验。
- MemHub-portable.zip e7d3b77a0456f15c103beb207052e44e30572b3eeba262216f40989c1be0ebfa
- MemHub-Setup.exe 2d37d9ccc72e06c90d6d13bb5aa54f1d0e793611f4c256258c2677e2ed5b6974
- BUILD.json 87ce1604043e0d415152f245aacf795dc7b5e27a8b073dee19381765ec33cec8
- 内部 MANIFEST.json 18b6230e10159ac1e0ab9edce0e7dab89892a7f29a942e38d3dae55f472ad401

---

# MemHub V1 · 2026-12-20 08:00 Pro 交接

**工作树隔离回归全绿。暂缓正式发布。** 分支 `feat/memory-steward`，HEAD `2197924`。收口检查 68 个已修改、308 个未跟踪文件及原有 2 个暂存删除。保留协作者改动，未提交、推送或改写历史。不要以 HEAD 或现有 dist 代替本树。

|最终证据|结果|
|---|---|
|Windows 隔离全量|1,153 通过，0 失败、0 错误、0 跳过，1,001.421 秒|
|前后同树|443 文件，SHA256 `a9908e36bb6d61abccf0b6f164fb27a567291112a18e9d2eeb6b60d788462d55`。指纹排除本交接页和字节码，算法见下方记录|
|B 实物演练|旧包、新安装和便携共三窗 WebView2 就绪，服务退出 0。模拟目录解包、另名入口、重复启动、主题跨版保留。该包早于后续云盘和圆桌整改|
|D 隔离实物|新 ZIP `47f84a68…`、安装器 `f99ccee8…`，已校验资源和构建记录。真实 stdio 配合合成延迟响应。首次初始化 15 秒超时，未调门槛，复跑成功。未在 D 包重做三窗与真人交互|
|清理与保留|项目根 .test-* 清零。dist 原 ZIP `184b629e…`、原安装器 `68dee29d…` 未变。旧包 v1.0.0 无渠道，需要手动核对首次正式版|

```powershell
& .\.venv\Scripts\python.exe -B -u -X utf8 -m unittest discover -s tests -t . -v
```

## 08:00 直接接手

1. 先运行 `git status --short -uall` 和 `Get-FileHash dist/*`。以[最终设计第 7 节](V1-FINAL-DESIGN.md)为准。确认源码分发边界与[许可缺口](V1-COMPLIANCE-AUDIT.md)，暂不对外分享现有仓库或标签。核实头像可用范围、通用 SVG、ICO、运行时组件和顶层许可。
2. **先提醒负责人确认新名称、唯一服务键及可分发图标。** 依据[品牌映射](V1-BRAND-RENAME-MAP.md)保留稳定存储键和第三方同名配置。未确认前不要改名、换图或冻结。
3. 按[真人测试手册](V1-MANUAL-TEST-RUNBOOK.md)逐项记录 [A–J](V1-RELEASE.md#6-验收表)。先验自然接力四场、双机恢复分叉和两种撤销，再核真实剪贴板、Work 连续两场、干净机器安装升级及桌宠故障。各项均待真人验证。手动接力与工具直调单列，未达设计条件前不写宿主 Hook。生产回收仅预览。
4. 复核两个间歇现象。桌宠启动首轮出现 stopped，单跑及后续全量通过。D 包 MCP 初始化有一次超时，冷启动延迟原因未定。真人复查输入法日志占用、切换时旧服务退出和多窗口提醒。用最终品牌同一批实物重跑全量、安装、升级和整包独立审查，记录签名状态并取得负责人确认后再发布。

## 冷审整改摘要

|阶段|已落实与边界|
|---|---|
|A|短锁控制检查，首屏就绪、真实可见才回执；手改入口保留、同根等待旧服务退出；历史授权加入路径修订，旧授权要重新核验；私有草稿可比较再新增|
|B|隔离构建、运行时清单和编译记录比对。缺主库有水位、半包、快进缺项、取回派生来源不全、冲突相反裁决分别处理；Work 撤权与桌宠停用重验|
|C|29 个依赖、40 份声明、26 张头像及其他资产。四个样例文件工作树复扫零命中，历史仍需复核。32 项压力通过，另 80 次预期 403 与 20 次早断通过|
|D|两名新只读复核员完成终审，主控回归。补目录读取失败、同槽相反裁决、快进截短、来源退出时解绑、会话逐文件授权和草稿保存期编辑。已有剪贴板内容须本人显式重填|

<details>
<summary>Wave A–D 证据、修改文件、复现与命令</summary>

下文 P 均指 `& .\.venv\Scripts\python.exe -B -u -X utf8`。历史轮次按时间顺序保留，验收以页首最终全量为准。

## Wave A · 取证与变更
- A1 更新/桌面/工具已收回，A2 在提交部分线索后平台中断，主控复现并接手。测试统一 P -m unittest。tests.test_updates -k boundary 原 1 错 1 失败，tests.test_updates.UpdateTests.test_startup_waits_for_overview_before_auto 与 tests.test_steward_ui.StewardUITests.test_hidden_builtin_and_cold_start_shortcuts 原 2 失败。tests.test_updates tests.test_v1_review -k wave_a 原 5 失败，另 old_submission 1 失败。tests.test_history -k wave_a 原 2 失败。tests.test_web_and_platforms.LauncherTests -k preserves、tests.test_release_check -k runtime、tests.test_updates -k archive 各原 1 失败。
- memhub/updates.py、web_assets/app.js 及 tests/test_updates.py 分离联网锁与设置锁，按渠道隔离、失效检查不回写、保留离线未展示版，首屏等待令牌，遮挡不回执。候选须声明 stable，旧清单单列 keep_local。tests.test_updates 14 通过，此后新增三进程同根 1 通过，archive 单复测 1 通过。
- memhub/web.py、web_assets/app.js、tests/test_v1_review.py、test_steward_ui.py 纠正会话转交口令，近重复先比较再同号新增，弹窗及回执区分在途请求，17 通过。memhub/history.py、local_state.py 与 tests/test_history.py 增加路径绑定修订，返回前重验，旧授权需重开。tests.test_history tests.test_project_management 22 通过。未将人工矩阵当成宿主实测。
- memhub/launcher.py、tests/test_web_and_platforms.py 同目录临时入口回读、另名保留。LauncherTests 8 通过，子进程解码提示后补充 UTF8。tools/build_desktop.py、audit_desktop.py 与 tests/test_release_check.py 固定核对旧包 2662 运行时路径及内容摘要，2 通过。此为变更检测，不能证明各依赖可分发。
- 全量命令 P -m unittest discover -s tests -t . -v。指纹取 hub.py、AGENTS.md、README.md、创建管理台快捷方式.ps1 和 memhub、addons/pet、desktop、tools、tests、docs 递归普通文件，排除 pyc/pyo 和本档，按相对 POSIX 路径排序，逐项拼路径 UTF8、零字节、内容 SHA256 原始字节再 SHA256。无 git 提交。
A3 desktop/Window.cs、tools/probe_shortcuts.ps1。PowerShell 执行 tools/probe_shortcuts.ps1 原版两次 legacy feedback=False、pending save contender=2，修后 legacy feedback=True、exit feedback=True、pending save contender=3。真实隐藏窗加模拟保存子进程，等服务退出才释放同根事件。

### Wave A 全量原始摘要（同树 438 45a02adcbd93833abe77f45af51fa6454abc58c645509cd12f40d280a2573bc7）
FAIL: test_same_process_summons_retires_and_resummons_one_model (tests.test_pet_desktop_summon.SummonProcessTests.test_same_process_summons_retires_and_resummons_one_model)
FAIL: test_device_state_atomic_and_parallel (tests.test_v4_migration.ServiceTests.test_device_state_atomic_and_parallel)
Ran 1135 tests in 1586.254s
FAILED (failures=2)

### Wave A2 全量摘要
前 438 c049472d1fbde0dfa52afe243195f723fe005120e49f241844f8b3d7ab05a422，后 438 35d0c8dfcd2f991ff4a23e5391b325f1a238a7c79cf9e5254c21ec4f7accbaa8
Ran 1135 tests in 1475.188s
OK

### Wave A3 全量摘要
前 438 35d0c8dfcd2f991ff4a23e5391b325f1a238a7c79cf9e5254c21ec4f7accbaa8，后 438 35d0c8dfcd2f991ff4a23e5391b325f1a238a7c79cf9e5254c21ec4f7accbaa8
Ran 1135 tests in 777.048s
OK
Wave A 回归收口。tests/test_v4_migration.py 设备字段断言补 binding_revisions UUID；桌宠启动单跑通过，未放松条件。第二轮 OK 但 ROADMAP 写入时刻位于测试中，未认定同树。第三轮 1135 通过，0 失败/错误/跳过。

## Wave B · 构建与实物
P tools/build_desktop.py --output-dir .test-wave-b-20261219-f376，P tools/audit_desktop.py --folder .test-wave-b-20261219-f376。旁置 BUILD.json 记录 C#、图标与构建输入、编译器和实物 SHA256，PEReader 核对唯一托管资源，属于本机构建记录比对，不是签名或可重复字节证明。
- 预演 v1.0.0 preview，2804 载荷（136 核心、2662 运行时、5 WebView2、1 记录匹配的 MemHub.exe）。清单 36438f0f6d2f42347db824950f25a8056f9f8e971492567b06b1f1928fcecff6，ZIP 43e926190257fef3685976a6dab9c4853294faa9c624224e543e6695b6c740ef，安装器 639b8fcf93df2b3d4125d7db8f07cb7da20d235bc422309f2fa42cabc3df6a2d。
- P tools/probe_packaged_mcp.py .test-wave-b-20261219-f376，真实随包 Python + MCP stdio，合成延迟 opener，10 工具，首次 meta 156ms 在放行前返回，第二次 v1.2.3，无远端正文。单测量，不是性能比较。
- tools/probe_desktop.ps1 -Folder .test-wave-b-20261219-f376。实际 Setup.Extract、真实 WScript 模拟入口与隐藏 WebView2 159.0.4402.55，中文空格百分号，三窗 online 且用户根匹配、服务退出 0，旧版设置 dark 新安装读回 dark，便携新根 auto，新包两个二次进程唤醒通过，2,804/2,805/2,805 含清单逐项比对。非真人交互。首次探针证人句柄读取需修；后两轮功能断言完成但输入法外部日志锁使脚本清理退出 1，线程禁用 IME 不能保证其他进程不启动。两条直接清理命令被终端策略拒绝，等待占用者自行结束并核对临时根、标记摘要、目录边界和额外内容后，三个探针临时目录及本次构建目录均已清理。tests/test_release_check.py 3 通过，演练副本 C# 摘要变化被拒。
- B1 复现并改 memhub/{migration,cloud,cloud_history,lineage,service}.py、memhub/web_assets/app.js、tests/{test_cloud,test_migration}.py。派生边缺失的历史取回须先合并，预览和写事务复查；半包仅 stat，不声称已核验；无主库有水位拒迁，倒退拒推，快进保护已有 mid；相反裁决重新开冲突。tests.test_cloud -k history_restore_respects / incomplete_pushed / opposing / regressed_watermark / cannot_drop_local 及 tests.test_migration -k missing_main_with_cloud 原各 1 失败。取回与回执 10、半包头与自动推送 6、只读及 Web 11、裁决和快进 7、迁移与水位 3 通过。
- B2 回传三条后平台中断。改 memhub/roundtable/{clipboard_relay,participant}.py、addons/pet/collectors.py、tests/test_{roundtable_clipboard,work_participant,pet_collectors}.py。P -m unittest tests.test_roundtable_clipboard.ClipboardTests.test_resume_preserves_user_copy tests.test_work_participant tests.test_pet_collectors.PetCollectorTests.test_stop_before_process_probe 原 3 失败，修后 3 通过。已有网页待办需手动重填，撤权编号去空白，采样锁内核修订。P -m unittest tests.test_roundtable_clipboard tests.test_work_participant tests.test_pet_collectors tests.test_cloud tests.test_cloud_history 84 项 1 失败。确认并发写应先报 VERSION_CONFLICT，调序后 tests.test_cloud -k dirty_views_and_write -k cannot_drop_local -k opposing 3 通过。
- 演练包早于 B1/B2 整改，不能当最新工作树实物。
### Wave C 压力复测
P -m unittest tests.test_concurrency tests.test_migration.MigrationTests.test_process_exit_at_each_transition_resumes_exactly_once tests.test_migration.MigrationTests.test_rollback_survives_process_exit tests.test_migration.MigrationTests.test_simulated_volume_boundary_then_reinstall_preserves_three_stores tests.test_cloud.CloudTests.test_five_crash_windows_and_frozen_watermark tests.test_cloud.CloudTests.test_branch_and_slot_four_resolutions_and_repeat_fingerprints tests.test_cloud.CloudTests.test_opposing_resolutions_need_reconciliation tests.test_cloud.CloudTests.test_fast_forward_edit_after_db_replace_accepts_trusted_old_header tests.test_pet_autostart tests.test_pet_desktop_summon tests.test_pet_collectors.PetCollectorTests.test_stop_before_process_probe
................................
----------------------------------------------------------------------
Ran 32 tests in 115.071s

OK
Wave C 修订 tests/common.py、tests/test_{steward_config_diff,wave3_core,wave5_prompts}.py 与 docs/superpowers/plans/2026-12-13-wave5-phase1-prompt-governance-cli.md。P -m unittest tests.test_wave3_core.RedactionTests tests.test_steward_config_diff.ConfigDiffTests 15 通过。新增 tests/test_web_and_platforms.py 的 80 次拒绝与 20 次早断。P -m unittest tests.test_web_and_platforms.WebSecurityTests.test_loopback_rejections_and_early_disconnects tests.test_wave5_prompts.ExportTests.test_selective_skip_single_read_and_raw_bytes 2 通过。P tools/release_check.py 核心 136 项，当前测试样例待复核分组已清，历史仍有规则命中。
C1 docs/V1-BRAND-RENAME-MAP.md；C2 docs/V1-MANUAL-TEST-RUNBOOK.md（18 段 PowerShell 和 42 条参数解析，不走业务执行）。主控 docs/V1-COMPLIANCE-AUDIT.md。三档相对链接通过，人工与分发权待确认。

## Wave D · 终审处理
两名独立只读复核均在额度恢复后原席位收尾。D1 实物声明 71 个摘要匹配，工具及相关定向 23 项通过。D2 独立隔离基线 27 通过。主控确认和修正如下。
- tools/audit_desktop.py 核对 D1 演练包，原明细与统计 1 断言失败，修后 matched 一致。memhub/installation.py、updates.py、tests/test_runtime.py、test_updates.py 处理旧资料目录、候选目录不可读及异常清单，旧清单同名替换需人工复核。初次异常清单 1 错，目录与替换 3 失败。
- memhub/roundtable/clipboard_relay.py、tests/test_roundtable_clipboard.py。暂停重开后旧内容会被覆盖，原测试 1 失败。仅在锁内确认空剪贴板后首次自动填入，已有内容须显式重填。首轮相关 43 项中旧预期 1 失败，改验先保留再重填。memhub/history.py、tests/test_history.py 补来源退出后的绑定重验。addons/pet/collectors.py、tests/test_pet_collectors.py 会话排序、读取及模型补读每次新开文件前在锁内核对修订。memhub/web_assets/app.js、tests/test_updates.py 遮挡解除补展示回执。原各 1 失败，P -m unittest tests.test_pet_collectors tests.test_roundtable_clipboard tests.test_history tests.test_updates tests.test_v1_review 75 通过。
- memhub/cloud.py、tests/test_cloud.py 防同一记忆快进截短并重开同槽相反裁决。memhub/web_assets/app.js、tests/test_v1_review.py 提交期间只读，失败可继续编辑。原各 1 失败。P -m unittest tests.test_cloud tests.test_v1_review tests.test_receipts -k opposing -k fast_forward -k readonly_until -k four_resolutions -k review_and_host 11 通过。docs/V1-MANUAL-TEST-RUNBOOK.md 明确置顶依现有元数据裁决，私有始终收紧。
P tools/build_desktop.py --output-dir .test-wave-b-d2-20261220，临时 ZIP 47f84a68f59e81a04f4779455a16fbce0bf54220361134995f49abc52837220a，安装器 f99ccee8d92c4c4cc757d7af782cfe576be7d2998baec7a2c75381c8ce45857b。P tools/probe_packaged_mcp.py .test-wave-b-d2-20261220 首轮 initialize 的 15 秒门槛超时，未改门槛，原样复跑 10 工具、延迟响应期间首个 meta 125 ms、随后 v1.2.3。启动延迟原因未定位。D1/D2 两个临时输出均已清理，无正式制包。

### Wave D1 全量摘要
前 443 a9908e36bb6d61abccf0b6f164fb27a567291112a18e9d2eeb6b60d788462d55，后 443 a9908e36bb6d61abccf0b6f164fb27a567291112a18e9d2eeb6b60d788462d55
Ran 1153 tests in 1001.421s
OK

</details>

<details>
<summary>最初批次 0–4 的工作树与旧包基线（仅历史对照）</summary>

## 0 · 工作树基线
只新增本档 docs/V1-HANDOFF-PRO.md。git status --short -b -uall / git rev-parse --short HEAD 得 feat/memory-steward 2197924，66 修改、297 未跟踪、2 旧接入片段暂存删除。保留原状。Get-FileHash dist/* 的 SHA256 如下。
- MemHub-portable.zip 184B629E41A80702FA93FF8490C5A761FA97C62FC28DAAF47DE29A278FCCD597
- MemHub-Setup.exe 68DEE29D1992325CD6BBD09A3AD7EB9943F31C48929577A66FDA2C47D184FDB8

与旧预演相符。1110 通过 1 跳过仅桌面前，35 项仅上次桌面定向。MCP 未挂载，Service(initialize=False) 默认根无库、项目根 MIGRATION_REQUIRED，未迁移。SQLite mode=ro 核对项目 V1 标题，历史状态由本轮授权取代。
下文 P 指 PowerShell 中的 `& .\.venv\Scripts\python.exe -B -u -X utf8`。P -m unittest tests.test_updates 原版 5 通过，0 失败/跳过。
- 必改提醒、切换指引、授权及接力可见性。既有锁、预检、回执、撤权先测后改。
- 按第 6 节允许外围降级，保留手动接力。真人宿主、双机、品牌、冷审与冻结待 Pro。禁止 Hook。
- 下一入口 memhub/updates.py 的 run、_report 与首页。

## 1 · 版本与提醒
改 memhub/{updates,version,mcp_server,web}.py、memhub/web_assets/{index.html,app.js}、tools/{release_check.py,probe_release_link.ps1}、tests/test_updates.py、docs/V1-GUIDE.md 和本档。构建共用 _manifest 注入 channel，仍 preview。旧同意失效，分入口选择，跨连接共锁。发现后首页可见再回执，meta 仅读本机版本。
- P -m unittest tests.test_updates -k only_public 原逻辑第二次读取 notify=False，1 失败。首次联测 6 项 1 失败（JSRT 无事件注册方法），改用 onvisibilitychange。
- P -m unittest tests.test_updates tests.test_release_check tests.test_mcp.MCPTests.test_meta_readonly_after_startup 共 9 通过 0 失败/跳过。含四线程、同号、暂缓、离线、旧授权、设置 UI。P -c "from memhub.updates import _latest,_NoRedirect,request; print((_latest(request.build_opener(_NoRedirect()).open) or {}).get('version'))" 原筛选返回 None。
- & ./tools/probe_release_link.ps1 退出 0。隐藏 WebView2 159.0.4402.55 对照同策略合成 v1.0.1，DOM click 新窗 1、Handled=True、导航 0。改复制固定地址。未点真实发行包或真人剪贴板。
- 冷审首页遮挡、跨窗口同时展示与退出时序、MCP 首次响应及跨进程竞争。下一入口 5.2 _archive 与 desktop/Shortcuts.cs。

## 2 · 首开、并装与回退
改 desktop/{Shortcuts,Window,Setup}.cs、tools/probe_shortcuts.ps1、memhub/updates.py、memhub/web_assets/app.js、docs/V1-GUIDE.md、tests/{test_mcp,test_updates,test_wave6_cockpit}.py 与本档。旧入口无可验证生成登记，原件一律保留，冲突另名并回读。根事件兼容旧版，唤醒另验程序路径、二进制与清单。备份与恢复沿用迁移器停写、校验、回退，常规并装用指南人工停写备份检查，不自动覆盖。
- P -m unittest tests.test_updates -k archive 原来漏报 my-notes.txt，1 失败。P -m unittest tests.test_runtime tests.test_updates tests.test_migration 首跑 51 项 5 错误（截尾见硬链接、联接 WinError 5，另三项未保留详情），同组沙箱外 51 通过 0 失败/跳过，含中断恢复和模拟跨卷。其后新增测试单跑。
- P -m unittest tests.test_wave6_cockpit -k empty_start、P -m unittest tests.test_updates -k home_requires、P -m unittest tests.test_mcp -k only_shows 各 1 通过。P -m unittest tests.test_web_and_platforms.PlatformTests.test_generate_refuses_partial_batch_on_manual_edit tests.test_web_and_platforms.PlatformTests.test_rollback_disables_only_unchanged_files_published_by_this_batch 2 通过。均无失败跳过。
- & .\tools\probe_shortcuts.ps1 原有同名抛 IOException，修后退出 0。真实 WScript.Shell 隔离 .lnk、编译 C#、子进程事件，旧件和手改工作目录逐字节保留，另名目标/参数/工作目录回读、二进制及清单变化阻断。未测真实菜单、旧版反向点击、实体跨卷。
- 下一入口 memhub/web.py _write、receipts.py、platforms.py 与 web_assets。

## 3 · 私有草稿、核验与人工接力
改 memhub/{platforms,web,receipts}.py、memhub/web_assets/{index.html,app.js}、tests/{test_v1_review,test_steward_config_diff}.py 和本档。保留手工旧语义。首次建档/会话提炼只交草稿，本机逐条确认，服务端固定 private，不允许指定可见性或覆盖原槽。回执比对请求与版本链，不回显正文。人工矩阵仅本页有效，不自动认证宿主。手动检查复用 History.relay，仅返回状态和时间。没有 Hook。
- 原有历史、回执、简报、圆桌、模板 17 通过。P -m unittest tests.test_v1_review tests.test_steward_config_diff.CollaborationRulesTests 初测 3 失败（新路由 404、旧模板），改后剩模板 909>840，精简后通过。
- P -m unittest tests.test_history tests.test_receipts tests.test_wave3_web.ReadTests.test_web_briefs_confirm_only_the_reviewed_recipient_and_visible_changes tests.test_wave3_web.OutboundTests.test_prepared_copy_rechecks_memory_attachment_and_scope tests.test_roundtable_engine.EngineTests.test_queued_turn_rechecks_visibility_before_sending tests.test_roundtable_web_mcp.RoundtableHttpTests.test_revoked_context_cannot_be_refilled_replayed_or_claimed tests.test_steward_config_diff.CollaborationRulesTests tests.test_v1_review tests.test_steward_ui tests.test_steward_core.StewardTests.test_partial_handoff_retains_body_and_omitted_column tests.test_roundtable_store.StorageTests.test_finalize_respects_context_withdrawal_before_and_after_write 共 33 通过 0 失败/跳过。并发更正只追加一版，原请求重试回同 vuid，私有链保留。三用途先确认再增量，改私有或归档后旧预览复制和确认均 409。原有圆桌排队、撤回和收尾复核沿用。
- 冷审请求记录缺失与旧版映射、浏览器异步回执、授予到撤权间在途结果、剪贴板与实际送达间隙。模型语义、桌面→CLI 可见性及自动选工具未验。下一入口 tools/release_check.py FILES 与 tools/build_desktop.py runtime_files。

## 4 · 分发范围与断点

新增 tools/audit_desktop.py 和本档。P tools/audit_desktop.py 退出 0，--details 可按路径查看类别、实物及来源 SHA256。仅核对旧实物，未运行安装器或覆盖 dist。

|范围|对账结果|发布前仍须处理|
|---|---|---|
|核心|P tools/release_check.py 检查 Git，另用 tools.release_check.build 在项目 .test-core-* 临时目录复核。当前白名单 136 项，文档断链 0，清单 a7a7ac1053a243f919f41fe4d0c0c1ac45b077389623eb88281c03e9acf99741，预演 ZIP 610482045d5dd7710ae8f762134f566a10fa91b998f9b25ac4e79b42a5a944af，已清理|旧包 127 相同，8 改动（指南、mcp_server、platforms、receipts、updates、web、app.js、index.html），缺 version.py。旧清单 v1.0.0 无渠道|
|桌面|旧包 2803 载荷逐项摘要通过，清单 10b42aa5ff2a9a800f2d54eb659c21123e184b564b57bef990b44dea04fdca0e。安装器恰有一份相同 ZIP。2662 个运行时文件、WebView2 三个二进制及 LICENSE/NOTICE 与本机来源相同。29 个依赖有 40 个许可或声明文件|MemHub.exe 编译来源未证，安装器需另验资源与签名。核对 Python、VC 运行时、Tcl/Tk、SDK 和传递依赖再分发条件，存在声明不等于获准|
|素材|26 张圆桌头像的原归类已更正，参见 V1-COMPLIANCE-AUDIT.md。dialogue.py 的 MIT 仅适用于原台词。通用形象 2 个 SVG，图标 1 个 ICO|核实非商业适用范围、署名及相同方式共享，图标及通用 SVG 逐项确权，改图后重新审核摘要。不得混入个人包|
|公开源码|24 提交、598 对象。排除素材计数索引 12、未跟踪 160、历史 178，有交集。历史两个接入片段，三处测试文件与旧计划命中检查规则|未作个人数据结论。复核 tests/test_{steward_config_diff,wave3_core,wave5_prompts}.py 及 docs/superpowers/plans/2026-12-13-wave5-phase1-prompt-governance-cli.md。仓库无顶层许可文件，确认授权并准备独立干净来源，包含桌面源码及构建说明，勿直接公开当前仓库或标签源码包|

原批次全量 1121 项，1118 通过、3 失败。模板与宿主名称取值修正后 26 项通过，详见后续同树全量。

</details>
