# 忆桥 MemoBridge Windows 桌面构建

桌面入口由 WinForms 承载 WebView2，调用随包解释器运行同一台本地管理台。启动地址和缓存位置由子进程输出管道传递。WebView2 配置位于用户根的 `cache/WebView2`。最小化保留窗口，关窗后由已有的管理台生命周期逻辑收尾。

## 构建本地预演包

需要 Windows x64、系统 .NET Framework 4.8 编译器、本项目的 Python 3.12.3 和 MCP 2.3.0 环境。构建工具只读取现有运行库和已列明的依赖，按安装记录校验文件。不会复制开发虚拟环境、预制快捷方式或用户目录。

将[微软官方 WebView2 1.0.4402.50 包](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.4402.50)保存在项目的 `.build/webview2/sdk.nupkg`。构建时复核 SHA-256，从包中提取 WinForms、Core、x64 加载器和许可文件。无需全局安装 SDK。

```powershell
& .\.venv\Scripts\python.exe -B -u -X utf8 tools\build_desktop.py --output-dir .test-wave-b-desktop
& .\.venv\Scripts\python.exe -B -u -X utf8 tools\audit_desktop.py --folder .test-wave-b-desktop
```

演练输出目录须为项目根下尚不存在的 `.test-*` 目录。省略 `--output-dir` 会替换 `dist` 中的同名预演产物。`MemoBridge-portable.zip` 包含程序及运行时清单，`MemoBridge-Setup.exe` 嵌入这一份 ZIP。默认审计仍能只读核对历史 MemHub 包。保留同批 BUILD.json、MANIFEST.json、安装器和便携包。可移交候选前比对两份 MANIFEST.json 原始字节和 BUILD.json 中的清单摘要。正式分享前还须核对第三方许可、发布清单、签名及干净 Windows 环境。

## 安装与旧入口

安装器默认新建 `%LOCALAPPDATA%\Programs\MemoBridge`，保留旧安装目录，不登记系统卸载项。开始菜单和桌面使用 `MemoBridge.lnk`，项目脚本使用 `MemoBridge 管理台.lnk`。同名入口的目标、参数或其他属性不符时保留原件，给新入口加序号。旧链接仍指向原处，旧程序移走后请从核对过的安装目录重建入口。

默认资料仍在 `%LOCALAPPDATA%\MemHub`，显式指定过 `--root` 的用户继续使用原路径。遇到多份资料先做预检。旧版占用同一资料根时，先在托盘退出并等待保存完成，再打开新版。

源码的 `web --app` 保留浏览器应用模式供调试。桌面包使用 `MemoBridge.exe`，启动入口按所在安装目录的 `MANIFEST.json` 核对新旧 EXE、解释器与 `hub.py`。本地清单仅用于检查文件一致性，下载来源与发布摘要须另行核对。WebView2 失败后不会自动打开普通浏览器。
