# MemoBridge · Code Signing Policy / 代码签名策略

**Status / 状态** — Signing is disabled by default. This policy describes the proposed process for the MIT-licensed project. It does not claim approval or retroactive signatures on existing releases.

签名默认关闭。本文说明 MIT 开源项目忆桥申请使用的签名流程。现有版本的签名状态以各自发布页和文件数字签名为准。

## Scope and provenance / 范围与来源

Only release artifacts built from the public [capricornus9527/multi-agent-memhub](https://github.com/capricornus9527/multi-agent-memhub) repository by the [release workflow](../.github/workflows/release.yml) on GitHub-hosted `windows-latest` runners are eligible. Local builds, fork builds and externally supplied files are excluded.

仅签署上述公开仓库经 GitHub Actions 官方托管的 `windows-latest` 运行器从源码构建的发布产物。排除本机构建、分叉仓库构建及外部提交的文件。

| Request / 签名请求 | Allowed Authenticode targets / 允许签署的文件 |
| --- | --- |
| 1. Desktop binaries / 桌面程序 | `MemoBridge.exe`, `MemoBridgeMcp.exe`, `MemoBridgeUpdater.exe`, `MemoBridgeWindow.exe` |
| 2. Installer / 安装器 | `MemoBridge-Setup.exe` |

The workflow verifies the four signatures, generates both manifests and the build record from the signed bytes, then embeds the resulting portable ZIP in the installer. After signing the installer, it verifies the signature, refreshes the installer hash in `BUILD.json` and regenerates `SHA256SUMS.txt`. The final audit checks the embedded ZIP against the published portable ZIP. ZIPs are containers only. We never sign or re-sign third-party components such as Python, WebView2 or OpenSSL DLLs.

流水线先验证四个签名，按签后字节生成内外两层清单和构建记录，将便携包原样嵌入安装器。安装器签名并验签后，刷新 `BUILD.json` 的安装器摘要和 `SHA256SUMS.txt`，再次审计内嵌 ZIP 与发布的便携包是否一致。ZIP 仅作容器，随附的 Python、WebView2、OpenSSL 等第三方运行时及 DLL 一律不签署或重签。

## Team and approvals / 团队与审批

The designated maintainer for all three roles is the repository owner [@capricornus9527](https://github.com/capricornus9527). All role holders must enable GitHub 2FA and use MFA for SignPath access before signing is enabled and throughout their tenure.

三个角色均由仓库所有者 [@capricornus9527](https://github.com/capricornus9527) 担任。启用签名前及任职期间，所有成员均须开启 GitHub 双重身份验证，访问 SignPath 也须使用多因素认证。

| Role / 角色 | Responsibility / 职责 |
| --- | --- |
| Committers / 提交者 | Maintain source code, dependencies and build scripts. 维护源码、依赖和构建脚本。 |
| Reviewers / 审查者 | Review every change from non-committers before merge, including workflow changes. 合并前审查非提交者的全部变更，包括工作流。 |
| Approvers / 审批者 | Check the commit, workflow run, file list and version. Manually approve each of the two signing requests in SignPath. 核对提交、工作流运行记录、文件清单及版本，分别在 SignPath 人工批准两次签名请求。 |

## Activation checklist / 获批后启用清单

Follow the [Foundation conditions](https://signpath.org/terms) and [SignPath GitHub integration](https://docs.signpath.io/trusted-build-systems/github). Bind the project to this repository and require GitHub-hosted runners, manual approval and file metadata checks. Enforce product name `忆桥 MemoBridge` and one product version per release. Grant the CI token submitter access only.

按上述官方要求绑定仓库，限定 GitHub 托管运行器、人工审批和文件元数据。产品名称应为 `忆桥 MemoBridge`，同批版本必须一致。CI 令牌只授予提交权限。

Configure **Settings → Secrets and variables → Actions** after approval. Enter slugs exactly as configured in SignPath. / 获批后按 SignPath 中的实际标识填写以下仓库配置。

| Type / 类型 | Name / 名称 | Value / 取值 |
| --- | --- | --- |
| Secret | `SIGNPATH_API_TOKEN` | Submitter API token / 提交者令牌 |
| Variable | `SIGNPATH_ORGANIZATION_ID` | Organization ID / 组织 ID |
| Variable | `SIGNPATH_PROJECT_SLUG` | Project slug / 项目标识 |
| Variable | `SIGNPATH_SIGNING_POLICY_BINARIES` | Desktop signing policy slug / 桌面程序签名策略 |
| Variable | `SIGNPATH_ARTIFACT_CONFIG_BINARIES` | Desktop artifact configuration slug / 桌面程序产物配置 |
| Variable | `SIGNPATH_SIGNING_POLICY_INSTALLER` | Installer signing policy slug / 安装器签名策略 |
| Variable | `SIGNPATH_ARTIFACT_CONFIG_INSTALLER` | Installer artifact configuration slug / 安装器产物配置 |
| Variable | `SIGNPATH_ENABLED` | Set to `true` last. Unset or `false` builds unsigned releases. / 最后设为 `true`，未设或为 `false` 时构建未签名版本。 |

Both configurations must account for the outer ZIP created by `actions/upload-artifact@v4`. The first must open the nested `MemoBridge-binaries.zip` and match exactly the four names above at its root. The second must match only `MemoBridge-Setup.exe` at the outer root. Do not recursively sign embedded files.

两份配置都要匹配 GitHub artifact 的外层 ZIP。第一份进入内层 `MemoBridge-binaries.zip`，仅匹配其根目录中的四个指定文件。第二份仅匹配外层根目录的安装器，禁止递归签署内嵌文件。

Manual runs default to `publish_release=false`. Once signing is enabled, even an unpublished run submits both requests. A signing failure blocks publication. / 手动试跑默认不发布。启用签名后，试跑仍会提交两次签名请求，签名失败将阻止发布。

**Acknowledgement for approved, signed releases / 获批启用后在已签名版本中致谢**

> Free code signing provided by SignPath.io, certificate by SignPath Foundation

[SignPath.io](https://signpath.io/) · [SignPath Foundation](https://signpath.org/)

## Privacy Policy / 隐私说明

MemoBridge is local-first. Databases and memories stay on the user's device by default. MemoBridge has no telemetry or advertising and does not upload user data by default.

忆桥采用本地优先架构，数据库与记忆默认仅保存在用户本机。无遥测、无广告，默认不上传用户数据。

Automatic update checks are enabled by default and can be disabled at any time. They fetch only the public release list from GitHub Releases, without sending memories, project files or database contents. GitHub receives ordinary connection information such as the IP address. Downloading an update is a separate user action. See the [GitHub Privacy Statement](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement).

自动更新检查默认开启，可随时关闭。检查仅向 GitHub Releases 拉取公开版本清单，不上传记忆、项目文件或数据库内容。GitHub 会收到 IP 地址等常规网络连接信息。下载更新需要用户另行操作。

External AI models and private cloud sync directories are used only with explicit user configuration and authorization. Connected clients may forward retrieved content to their model providers. A cloud client may sync snapshots, including private memories, from the selected folder. The active database stays local. Review the selected providers’ privacy policies before enabling these features.

外部 AI 模型和私有云盘目录仅在用户明确配置并授权后使用。已接入的客户端可能将读取的内容传给模型服务商，云盘客户端可能同步指定目录中的快照，包括私有记忆。活跃数据库始终留在本机。启用前请核对所选服务商的隐私政策。
