# V1 分发合规清查

**当前结论为暂缓公开。** 本表核对本机文件和声明。负责人已确认自有代码采用 [MIT](../LICENSE)，以独立白名单准备源码，当前仅作未签名小范围试用。未授权公开仓库、发布标签或上传构建物。

## 发布检查的四处命中

|工作树文件|原始证据与处理|
|---|---|
|tests/test_steward_config_diff.py|2 个文本边界，正文为 third-example 或重复占位行，检验摘要及差异不泄露中间行|
|tests/test_wave3_core.py|4 个测试标头，内容为 SECRETDATA、xx 或 HIDDEN，覆盖算法名、换行与赋值上下文|
|tests/test_wave5_prompts.py|2 个标头，含 NEVER_PRINT 和未闭合二进制片段，检验整包继续且单件跳过|
|docs/superpowers/plans/2026-12-13-wave5-phase1-prompt-governance-cli.md|第 207 行为例示判据，改用中文描述|

以上九处没有实际密钥材料。测试统一用 tests/common.py 的 fixture_header 在内存生成相同边界，保留原正文和断言。未修改扫描表达式。当前四文件复扫零命中，历史对象仍命中四个路径以及两份旧接入片段，需另行核查拟公开来源。未做历史改写。已核验 24 个提交、598 个文件对象这一扫描范围，不据此保证仓库全部内容适合公开。

## 运行环境和再分发条件

基线为旧便携包 SHA256 前缀 184b629e41a80702。Wave B 隔离新版前缀 43e926190257fef3 已比对相同的 2662 个运行时文件及 5 个 WebView2 载荷。下列短摘要均为 SHA256 前 16 位，全值在对应包 MANIFEST.json。依赖版本来自项目环境发行元数据，具体声明按包中文字核对。

- CPython 3.12.3 与标准库随 runtime/LICENSE.txt。保留许可链、版权、改动说明，逐项复查所带三方组件，参照 [Python 3.12 许可](https://docs.python.org/3.12/license.html)。额外检查 libcrypto、libssl、libffi、SQLite、zlib 的版本与适用声明，不能仅凭主许可放行。
- VC 运行时来自现用 CPython 安装目录。vcruntime140.dll 与 vcruntime140_1.dll 需留存合法来源及适用的再分发清单，按 [微软分发指引](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files) 核实。当前缺单独授权证据，暂缓分发。
- Tcl/Tk 8.6 用于目录选择，包内发现 tk8.6/license.terms。需保留版权、授权和免责声明，对照 [Tcl/Tk 许可](https://www.tcl-lang.org/software/tcltk/license.html) 补核 Tcl 与扩展所需的声明，特别是没有单独命中 Tcl 主许可的部分。
- [WebView2 SDK 1.0.4402.50](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.4402.50) 的 Core、WinForms、x64 Loader 配套 LICENSE 和 NOTICE。保留两文件、版权及免责声明，未经许可不作背书。未附浏览器运行时，另依 [微软部署说明](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution) 核实目标系统和分发路径。
- 下表 [MIT](https://opensource.org/license/mit) 保留版权和许可，[BSD-3-Clause](https://opensource.org/license/bsd-3-clause) 另保留条件与免责声明，禁止借名背书。[Apache-2.0](https://www.apache.org/licenses/LICENSE-2.0) 附完整文本，保留适用归属及 NOTICE，有修改须标明。[MIT-0](https://opensource.org/license/mit-0) 无一般署名要求，cffi 仍需核对目录例外。PSF 系列保留对应原文、版权及适用的修改摘要。cryptography 双许可须记录适用选择，暂保留全部文件。pywin32 各子组件分开核对，不以单一包标签覆盖。

### 29 个发行依赖和 40 份声明

从 runtime/Lib/site-packages/ 下的发行元数据目录取相对路径。含 AUTHORS 和 README，40 是声明文件数。个别组件在元数据目录以外另有许可，例如 win32comext 下的 MAPIStubLibrary。归档内额外声明也须随相应文件保留。

|包与版本|许可标识|声明路径及摘要|
|---|---|---|
|annotated-types 0.8.0|MIT|licenses/LICENSE · fe1049884b1a0d93|
|anyio 4.16.0|MIT|licenses/LICENSE · 5361ac9dc58f2ef5|
|attrs 26.1.0|MIT|licenses/LICENSE · 882115c95dfc2af1|
|cffi 2.1.1|MIT-0|licenses/LICENSE · 5ba24ddc57067f92|
|click 8.5.1|BSD-3-Clause|licenses/LICENSE.txt · 9a8ad106a394e853|
|cryptography 51.0.1|Apache-2.0 OR BSD-3-Clause|licenses/LICENSE · 3e0c7c091a948b82<br>licenses/LICENSE.APACHE · aac73b3148f6d1d7<br>licenses/LICENSE.BSD · 602c4c7482de6479|
|h11 0.16.0|MIT|licenses/LICENSE.txt · 37db5bb85926db28|
|httpcore2 2.18.1|BSD-3-Clause|licenses/LICENSE.md · c4df125c807b0613|
|httpx2 2.18.1|BSD-3-Clause|licenses/LICENSE.md · 7e7d6dbaf7fe160d|
|idna 3.22|BSD-3-Clause|licenses/LICENSE.md · 1a9a4f0e3d479a27|
|jsonschema 4.26.0|MIT|licenses/COPYING · 4f92a015a13c4d1a|
|jsonschema-specifications 2025.9.1|MIT|licenses/COPYING · 42dcd63495f87b4e|
|mcp 2.3.0|MIT|licenses/LICENSE · 5e13dbbc1d120fc2|
|mcp-types 2.3.0|MIT|licenses/LICENSE · 5e13dbbc1d120fc2|
|opentelemetry-api 1.46.1|Apache-2.0|licenses/LICENSE · c71d239df91726fc|
|pycparser 3.12|BSD-3-Clause|licenses/LICENSE · 0a9e78156ae8b96c|
|pydantic 2.14.4|MIT|licenses/LICENSE · a9e186f3ca16b5ee|
|pydantic_core 2.50.5|MIT|licenses/LICENSE · fbe7f615f18d135c|
|PyJWT 2.15.1|MIT|licenses/AUTHORS.rst · 925ce43461029eed<br>licenses/LICENSE · 797a7a20231d4c43|
|python-multipart 0.0.34|Apache-2.0|licenses/LICENSE.txt · cfc7749b96f63bd3|
|pywin32 312|PSF|licenses/adodbapi/license.txt · 5ea2f23c7f00c300<br>licenses/com/License.txt · fad39c18fc3825fa<br>licenses/com/win32comext/mapi/src/MAPIStubLibrary/LICENSE · 1c4cf44d2fb8bf2d<br>licenses/isapi/README.txt · 41383bcc95edb813<br>licenses/pythonwin/License.txt · a74d826efb242db0<br>licenses/pythonwin/Scintilla/License.txt · 57ec79bbeab4fd1c<br>licenses/pythonwin/pywin/idle/LICENSE.txt · a0fa1e7b8a423005<br>licenses/win32/License.txt · a74d826efb242db0|
|referencing 0.37.0|MIT|licenses/COPYING · 42dcd63495f87b4e|
|rpds-py 2026.9.1|MIT|licenses/LICENSE · 8bcb72c82ea8ae74|
|sse-starlette 3.7.1|BSD-3-Clause|licenses/AUTHORS · c2ff63d2ecf128bb<br>licenses/LICENSE · 80af6bfccbebd2c1|
|starlette 1.10.0|BSD-3-Clause|licenses/LICENSE.md · dcb95677a0224024|
|truststore 0.10.5|MIT|licenses/LICENSE · 33be7b7e8fa4fd19|
|typing_extensions 4.16.0|PSF-2.0|licenses/LICENSE · 3b2f81fe21d181c4|
|typing-inspection 0.4.5|MIT|licenses/LICENSE · 804b59b25f2c31bd|
|uvicorn 0.56.0|BSD-3-Clause|licenses/LICENSE.md · efe1acf3e62fb99c|

## 图像与台词

**2026-12-20 来源更正。** 负责人确认，圆桌 13 个 AI 形象的「绘本柔光 Q 版」与「趴桌萌贴 Q 版」共 26 张头像由 Codex 和 Antigravity 绘制，未直接取用 CrossPet 图片。[最初的设计](superpowers/specs/2026-12-13-roundtable-design.md)第 28 行也安排两端各制作一套。提交 `9ac2bfd` 同时引入两套图片与[旧署名说明](../memhub/web_assets/rt_avatars/CREDITS.md)，其中的“裁切缩放”与负责人说明冲突。现撤回此前将全套一律认作 CrossPet 改编的结论。清单确认的是文件身份，不能证明创作过程。

两套头像已保留，随包说明与风格描述已更新。正式分发前继续核实输入素材及角色设定来源。若有具体条目确实使用上游授权作品，再逐项对照[上游固定提交](https://github.com/lokicorvus/crosspet/blob/43eaeffad8463bcdb19f186603ac87cd35975e2a/characters/LICENSE.md)与 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)。上游桌宠角色包、群主个人头像及产品图标另列，不能互相推定。

下表路径相对 memhub/web_assets/rt_avatars/，每格为一个原文件与摘要。

|绘本|贴纸|
|---|---|
|storybook_antigravity.webp · 491b1a5deda41b4f|sticker_antigravity.webp · ce22b32280019f63|
|storybook_claude.webp · a76b8c81e8c2e994|sticker_claude.webp · 7990974a2e68d22f|
|storybook_claude_saint.webp · ac1f0fa0b4632e44|sticker_claude_saint.webp · b2704fa87f2790c2|
|storybook_codex.webp · 846bb91a2b467cb2|sticker_codex.webp · 7cec18db4a07c0fd|
|storybook_deepseek.webp · 85a4c08094879152|sticker_deepseek.webp · 48b7b5e110e3e4da|
|storybook_doubao.webp · 7abb3c7c7cb2254f|sticker_doubao.webp · 6c034a05d7cbfdb9|
|storybook_glm.webp · feaf726f9b71abad|sticker_glm.webp · 3f56bbdd0fe8a046|
|storybook_grok.webp · a3d499136c2e34aa|sticker_grok.webp · c3f59ee3d2287ae2|
|storybook_kimi.webp · ef4169fcc47c1cbe|sticker_kimi.webp · 43d0a70e76e66374|
|storybook_minimax.webp · e5f2c6544d8fb686|sticker_minimax.webp · e79bb03c025f060a|
|storybook_qwen.webp · 3d5106b198f661f2|sticker_qwen.webp · 595e6b4bd42bafc7|
|storybook_web_chatgpt.webp · 07b9948c1fe78c86|sticker_web_chatgpt.webp · 50f04e2e1d8bf431|
|storybook_web_gemini.webp · 43a9e6178ff7f1c1|sticker_web_gemini.webp · 5d5af8f5ee5886cc|

原台词按 [DIALOGUE-LICENSE.txt](../addons/pet/DIALOGUE-LICENSE.txt) 保留 MIT 文本和署名，仅覆盖 dialogue.py 对应原创台词。通用 SVG 对照项目 2c4d102，旧图标与头像摘要对照 2197924。提交可定位文件，不能替代创作或授权凭据。通用角色的两个 SVG 仍需补充分发依据。旧 ICO 已从当前发行清单替换。

|文件|摘要|
|---|---|
|addons/pet/DIALOGUE-LICENSE.txt|d8b77e54b5764d07|
|addons/pet/dialogue.py|f047def20ac0b142|
|addons/pet/packs/default/generic/actions.svg|5ae32d612ab5c299|
|addons/pet/packs/default/generic/avatar.svg|2386e8a8d7efc215|
|memhub/web_assets/icon.ico|ab1d99e983f8de13|

### 忆桥图标与新版载荷

上表 ICO 为改名前基线。新 `memhub/web_assets/icon.ico` 由 [render_icon.ps1](../tools/render_icon.ps1) 用几何曲线绘制，未使用旧图、文字字体或外部图片。源脚本和该图标使用项目 MIT 许可。包含 16、20、24、32、40、48、64、96、128、256 像素 PNG 图层。本机 PowerShell 7 运行 `./tools/render_icon.ps1 -Check` 可复核。新 ICO 的 SHA256 为 `f31ed504820a23be9879bd9ed854691ba879d53647566668ae37da863a01d6fa`。按旧 ZIP 逐项比对仅 ICO 不同，图像集合摘要为 `cafe08d0c46f4304e4448301d365bd2a6ca94a58e79ac9ad9d8b1e3bff168d66`。顶层 LICENSE 新增为随包载荷。

## 独立源码仓库的候选清单

运行 `& .\.venv\Scripts\python.exe -B -u -X utf8 tools/source_inventory.py` 可只读列出候选路径和 SHA256。2026-12-20 清点 156 项，137 项核心运行文件、19 项构建源码与测试等附加文件。实际预演 ZIP 中 137 项均匹配，附加文件均未进入运行包。扫描保留两处“本机标记”提示，已核对为 tools/release_check.py 中检查用常量的定义与 tools/build_desktop.py 中检查该常量的分支。未减弱运行包检查。清单仍为内部核对材料，不据此自动建库、上传或发版。旧项目历史与索引不纳入新仓库。

### 移交条件

1. 独立空目录从 tools/release_check.py 的 FILES **逐文件**取当前所需代码、schema、网页与随包说明，另核排除未确权素材。不能直接按仓库根或 Git 标签自动源码包分发。公开来源确认前不上标签。
2. 另审 desktop/Setup.cs、Window.cs、Shortcuts.cs、README.md，tools/build_desktop.py、audit_desktop.py、release_check.py、render_icon.ps1 和必要测试探针。测试按文件复核合成数据再列入，附经批准的顶层许可、组件声明及构建说明。环境锁定材料只给版本、来源和摘要，不复制本机环境。
3. 排除 .git、日常数据、视图、接入片段、配置、用户资料、历史聊天、日志、测试临时根、.venv、.build、dist、个人素材及未列名文件。分别检查拟公开历史、索引、未跟踪文件和嵌入资源。旧轮素材命中 12 / 160 / 178 有交集，不能相加。
4. 新建隔离输出，记录 OS、CPU 架构、Python、SDK、编译器及源码 SHA256。对照 BUILD.json、核心及桌面清单、安装器唯一资源、两个外层文件摘要、渠道、签名和发布说明。用相同实物复做安装、升级和召回。旁置记录仅供本机追溯，不能当作独立签名。构建输入改变须重新核对。保持 public_ready=false，等待许可、品牌和真人验收。
