# 忆桥 V1 组件与素材声明

## 项目文件

自有程序代码与原创双拱应用图标采用 [MIT](LICENSE)。台词按 [DIALOGUE-LICENSE.txt](https://github.com/capricornus9527/multi-agent-memhub/blob/pet-v1.0.0/addons/pet/DIALOGUE-LICENSE.txt) 授权。商标及第三方角色设定归各自权利人，使用品牌名称不表示厂商认可或参与本项目。

项目负责人确认协作者使用 Codex 制作的四套内置角色、专属工位、通用形象及办公场景可随本项目公开分发。四套角色使用 CrossPet 多姿态格式。用户自行导入的素材仍适用各自授权，包括 [CrossPet 的角色许可](https://github.com/lokicorvus/crosspet/blob/43eaeffad8463bcdb19f186603ac87cd35975e2a/characters/LICENSE.md)。圆桌图像的制作与参考来源见[头像署名](memhub/web_assets/rt_avatars/CREDITS.md)。程序许可不授予第三方作品或商标的额外权利。

## Windows 发行物

- Python 3.12.3 及随附组件的声明位于 `runtime/LICENSE.txt`。包括 Windows 二进制的附加条件、PSF 授权与 libffi 声明。安装包按应用需要选择运行文件，未包含开发虚拟环境。
- Microsoft 可再发行代码仅作为本应用的运行依赖提供。使用或再分发本包即表示同意遵守随附 Python Windows 二进制的附加条件及适用的 [Microsoft 分发条件](https://learn.microsoft.com/cpp/windows/redistributing-visual-cpp-files)。不得分离转售、移除版权和许可声明，也不得借微软名义背书。向下游再分发时应向接收人传递同等保护条件。
- Tcl/Tk 8.6 保留 `runtime/tcl/tk8.6/license.terms`，见 [Tcl/Tk 许可](https://www.tcl-lang.org/software/tcltk/license.html)。SQLite 3.45.1 见[公有领域声明](https://sqlite.org/copyright.html)，zlib 1.3.1 见 [zlib 许可](https://zlib.net/zlib_license.html)。
- OpenSSL 3.0.13 使用 [Apache 2.0](https://github.com/openssl/openssl/blob/openssl-3.0.13/LICENSE.txt)，同版许可文本在 `runtime/Lib/site-packages/cryptography-51.0.1.dist-info/licenses/LICENSE.APACHE`。保留 OpenSSL Project Authors 及 OpenSSL Software Foundation 的版权声明。
- WebView2 SDK 1.0.4402.50 的三个可分发组件随附 `licenses/WebView2/LICENSE.txt` 和 `NOTICE.txt`，浏览器运行时使用系统已有组件。
- MCP 2.3.0、pywin32 等运行依赖在 `runtime/Lib/site-packages` 保留各自版本、发行元数据、许可及附加声明。再分发须保留相应版权、许可、免责声明和适用的 NOTICE。不得把项目 MIT 授权扩大到其他组件。
