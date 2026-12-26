# V1 品牌改名映射

按[最终设计 §7.1](V1-FINAL-DESIGN.md#71-冻结前必须由负责人决定名称与图标)核对。2026-12-20 负责人确认「忆桥（MemoBridge）」、新接入键 `capricornus_memobridge`，授权原创图标。当前实施范围为工作树与隔离预演，不自动切换用户配置。正式冻结和上线须另行验收。

## 展示与发行

证据路径均相对仓库根目录。箭头右侧是新入口。旧配置、存储位置和内部协议仅按表内规则兼容。

| 原入口 → 忆桥目标 | 联动点与证据 |
|---|---|
| 安装 MemHub、MemHub.exe、MemHub-Setup.exe、MemHub-portable.zip → 忆桥 MemoBridge、MemoBridge.exe、MemoBridge-Setup.exe、MemoBridge-portable.zip | `desktop/Setup.cs`、`tools/build_desktop.py`、`tools/audit_desktop.py`。内嵌资源 `MemHub.zip` 可保持，编译、解包、审计须同名。重建输出摘要及来源记录 |
| 启动画面、窗口、错误框、任务栏、托盘菜单及提示、桌宠窗口 → 新名 | `desktop/Window.cs`、`memhub/launcher.py`、`addons/pet/desktop/win32_pet.py`。诊断仍显示实际程序与资料路径 |
| `memhub/web_assets/icon.ico` → 同路径原创双拱图标（tools/render_icon.ps1） | `tools/build_desktop.py` 嵌入两个 EXE，安装器、窗口、托盘及安装版链接取 EXE 图标，源码链接和 `memhub/web_assets/index.html` 的页签与侧栏引用 ICO。记录来源、分发依据、摘要 |
| MemHub 管理台、提示、示例口令、协作规则、生成索引标题 → 新名 | `memhub/web_assets/index.html`、`app.js`（同目录）、`memhub/platforms.py`、`markdown.py`、`cloud.py`（后两者同属 memhub）。仅更新产品文案与新生成模板，保留用户口令、已有正文和手改视图 |
| 使用说明、更新提示、下载链接与 Release 资产 → 新名及实发文件名 | `README.md`、`desktop/README.md`、`addons/pet/README.md`、`docs/V1-GUIDE.md`、`docs/V1-RELEASE.md`、`memhub/updates.py`。安装说明只给指定来源和对应 SHA-256，历史记录保留当时名称 |

## 入口与稳定标识

| 旧标识 | 兼容映射与边界 | 证据 |
|---|---|---|
| `%LOCALAPPDATA%\Programs\MemHub`、自选父目录下的 MemHub | 新装使用 MemoBridge 子目录，要求空缺的新路径。旧目录原地保留，预检同时识别旧、新 EXE 和保留目录。当前无系统卸载登记，不能推定升级身份 | `desktop/Setup.cs`、`memhub/config.py`、`memhub/installation.py` |
| 桌面、开始菜单 `MemHub.lnk`、带序号副本、项目内 `MemHub 管理台.lnk` | 新建 MemoBridge.lnk 或 MemoBridge 管理台.lnk，指向对应新程序和原资料根。旧链接按目标、参数、工作目录、图标与安装来源核验，明确展示旧版去向及新入口。不同目标或手改项保留并另起序号，禁止静默改指 | `desktop/Shortcuts.cs`、`memhub/launcher.py`、`tools/probe_shortcuts.ps1` |
| `创建管理台快捷方式.ps1`、`hub.py launcher`、旧 EXE 路径 | 保留脚本和 CLI 调用方式，按已核实的安装目录识别新旧启动器。旧路径失效时提示重建入口，禁止按显示名搜索替代程序。同步更新脚本内 EXE 探测与运行时选择 | 同名脚本、`hub.py`、`memhub/launcher.py`、`memhub/config.py` |
| `%LOCALAPPDATA%\MemHub`、显式 `--root`、`%LOCALAPPDATA%\MemHub-Control` | 延续用户根、协调根与原锁域。保留根内 `data/installation.json`、`data/hub.sqlite3`、`views`、`integrations`、`cache/WebView2`。旧安装内资料或新旧根并存有冲突时先预检，停止自动初始化、搬移或合并 | `memhub/config.py`、`installation.py`、`coordination.py`、`migration.py`、`web.py`（同目录） |
| `Local\MemHub-`、`MemHub-AutoPush-`、桌宠进程标识 | 保留按根互斥与任务命名，程序路径和指纹继续区分唤醒对象。同根异版占用须提示退出，不能唤醒错误版本或另开写入者。旧计划任务还需核对实际命令，避免重复推送 | `desktop/Window.cs` 的 AcquireInstance、`memhub/cloud.py`、`addons/pet/desktop/manager.py` |
| `.memhub.json`、`.memhub/ACTIVE_BRIEF.md`、`MEMHUB:BEGIN/END`、`memhub:v1` | 保留项目绑定、简报位置、视图解析标记和迁移暂存前缀 `.memhub-stage-`，避免丢失旧关联或误判冲突 | `memhub/scope.py`、`platforms.py`、`markdown.py`、`migration.py`（同目录） |
| Python 包 `memhub`、`MEMHUB_*`、`X-MemHub-*`、`memhub_session_*`、`window.MemHub*` | 保留模块路径、环境变量、HTTP 与前端桥接协议，包括桌宠和圆桌。会话照常重新认证 | `hub.py`、`memhub/web.py`、`memhub/web_assets/app.js`、`addons/pet/web_stage.js` |
| `capricornus9527/multi-agent-memhub`、`MANIFEST.json`、版本与渠道 | 保持指定更新源、Git 来源校验与清单格式。若另批迁仓，独立核验 API、发布页、远端及摘要。核心白名单、桌面构建和审计分别同步 | `memhub/updates.py`、`memhub/version.py`、`tools/release_check.py`、`tools/build_desktop.py`、`tools/audit_desktop.py` |

## MCP 同名保护

1. `memhub/platforms.py` 原先生成 Codex 的 `[mcp_servers.memhub]` 与 Antigravity 的 `mcpServers.memhub`。新接入默认改用 `capricornus_memobridge`，接入前核对占用情况。现有自定义键保留。区分客户端键、`memhub/mcp_server.py` 的 `Server("memhub")` 和 `memory_*` 工具名，后两者优先延续。
2. 参照 `memhub/migration_snippets.py` 分析旧模板。核对可信安装来源、解释器、`hub.py` 绝对路径、参数顺序、隐式或显式根、隔离模式、agent 与平台登记。名称或模板形状相符不足以证明归属。仅对已核实的本产品段生成旧键到新键的差异预览，片段只在项目内生成。
3. 第三方同名段、子表、其他服务及手改字段原样保留。归属不明、配置混合或新键已占用时停止自动替换，提示人工合并。不得由别名放宽圆桌读写权限，复核 `memhub/roundtable/adapters.py` 的禁用逻辑。

## 改名后验收清单

- [ ] 隔离根覆盖全新安装、旧安装并存、退出后移除程序再重装、双根冲突及手改链接。逐个打开新旧入口，比对程序路径、版本、资料根和唤醒结果。在多档缩放、重启及旧图标缓存场景检查任务栏、托盘、开始菜单、桌面与管理台。参考 `tools/probe_desktop.ps1`、`tools/probe_shortcuts.ps1`。
- [ ] 用合成旧库验证口令、项目绑定、简报、检索与视图回写。两端同时配置第三方同名段与本产品新键，重启后分别召回同一测试标记，核对第三方及手改段未变，授权变化先重新核验。参考 `tests/test_migration_files.py`、`tests/test_web_and_platforms.py`、`tests/test_roundtable_adapters.py`、`tools/probe_packaged_mcp.py`。
- [ ] 分开核对核心和桌面包，更新探针内硬编码文件名并保留旧版样本断言。核对安装器内嵌包、便携包、清单、Release 链接、更新提示及校验值。参考 `tests/test_release_check.py`、`tests/test_updates.py`、`tools/probe_release_link.ps1`。保存实际版本、摘要和验收结果。
