# 共享记忆中枢 MemHub

多个本机智能体通过各自的 stdio 服务共用同一份 SQLite 数据。记忆有稳定的 `mid`，每次续写生成本库版本号 `vid` 和跨设备版本标识 `vuid`。日常检索返回未归档的当前版本。标题、标签和正文可在 Markdown 视图中编辑。

## 在项目根目录启动

```powershell
$py = 'e:\codex\多智能体记忆协同\.venv\Scripts\python.exe'
& $py -B -u -X utf8 hub.py init
& $py -B -u -X utf8 hub.py doctor
& $py -B -u -X utf8 hub.py verify
& $py -B -u -X utf8 hub.py launcher
```

首次运行 `launcher` 后，双击项目内的 **MemHub 管理台.lnk**，即可浏览记忆、比较版本、同步 Markdown、处理冲突和导出平台配置。关闭最后一个窗口后，服务默认等待 3 秒自动退出。也可直接运行 `& $py -B -u -X utf8 hub.py web --app`。

在普通浏览器中使用 `web --open`，或用 `web` 打印启动地址，这两种模式按 Ctrl+C 停止。详细操作见[使用手册](docs/USAGE.md)。[设计说明](docs/DESIGN.md)记录版本链、检索计分、同步恢复、测试方法和实测数据。

## Wave 4 本地资料总目录与桌面收件口

在「记忆浏览」顶栏从「核心记忆」切到「本地资料目录」。先点「管理来源」添加白名单，再点「增量扫描」。可以按标题、摘录、路径和来源类型查找资料，选中条目查看完整路径与元信息。

- **双层隔离**。核心记忆在 `data/hub.sqlite3`，本机索引和移动日志在 `data/catalog.sqlite3`。目录条目不进入核心记忆或云盘快照，`memory_recall` 不返回目录条目或提示，MCP 保持 7 个工具。
- **四类来源**。支持 Jupyter 笔记本、Zotero、项目 README 与 docs、授权办公资料夹。Zotero 仅读本机 API、JSON 快照或 `zotero.sqlite.bak`，不打开或复制活跃的 `zotero.sqlite`。
- **桌面收件口整理助手**。打开「桌面收件口整理」只生成建议。核对目标目录和重名策略后，点击「仅移动勾选文件」。可按批次查看逐项结果并一键撤销。重建目录保留移动日志。

`hub.py catalog` 用于管理来源、扫描与检索。`hub.py inbox` 可扫描、查历史和按批次撤销，确认移动在管理台完成。详见[本地资料总目录与桌面收件口](docs/USAGE.md#本地资料总目录与桌面收件口)。

```powershell
& $py -B -u -X utf8 hub.py catalog sources
& $py -B -u -X utf8 hub.py catalog search '数据来源' --type jupyter
& $py -B -u -X utf8 hub.py inbox history --limit 5
```

## Wave 3 项目唤醒与 5 秒接力

在「记忆浏览」顶部点击「手头在忙什么」里的交接条目，或选择作用域后展开「30 秒项目唤醒卡」。先看置顶硬红线，再看交接、近期决策、避坑和成果摘要。

- **Context Pack / 5 秒接力** 可选写代码、独立冷审、快速交接三个预设，按需附加全局偏好、300 字个人说明书、工作流和履历素材。无 MCP 的项目可直接接收 `.memhub/ACTIVE_BRIEF.md`。
- **网页 AI 反哺** 可复制待提纯包，粘贴回复后预览、逐条勾选并确认入库。详情页的「升格经验」可把经验复制到 `global` 或 `domain:*`，继承原记忆的实时可见性。
- **成果证据账本** 按作用域汇总真实成果。严禁 AI 编造任何未核实的量化数字或指标。

上述出站包统一排除 `private` 并用正则脱敏，分享前请复核内容。本机唤醒卡和 `search` 仍能读取私有记忆。[使用手册](docs/USAGE.md#项目唤醒与接力)列出固定槽位、预设和空投用法。

```powershell
& $py -B -u -X utf8 hub.py note '复核提醒' '先核对数据来源' --scope 演示项目 --pinned
& $py -B -u -X utf8 hub.py search '数据来源' --scope 演示项目
& $py -B -u -X utf8 hub.py brief --scope 演示项目 --preset quick_handoff
```

## Wave 2 记忆治理与协作

「记忆浏览」可按来源和状态筛选，查看版本差异与 `vuid`，打开本机 Markdown，置顶硬红线、切换公开或仅自用、归档或恢复。合并作用域前自动预检，存在槽位冲突时禁止确认。「平台接入」可分别复制接入配置和协作规则模板。

MCP 共 7 个工具。先用 `memory_meta` 和 `memory_recall` 查上下文，传真实项目目录 `workspace_path`，按 `.memhub.json` 或本机映射对齐作用域。显式 `scope` 优先，冲突时不覆盖绑定，`global` 和 `domain:*` 永不重映射。

`memory_record` 返回 `near_duplicate` 时先比对候选，优先用 `memory_supersede` 更新，确需新建才复用原请求号加 `force=true`。续写或接续 `memory_handoff` 优先传 `expected_vuid`，兼容 `expected_vid`。用 `memory_timeline` 追溯版本，用 `memory_sync_md` 同步手改。严禁存入账号密码和密钥。

## 同步与备份

**首次从 v3 升到 v4 前，先关闭所有客户端中正在运行的旧版 v3 MCP 进程。** v3 没有架构守卫。关闭后运行 `init`，迁移前会通过 SQLite 热备生成 `data/hub.sqlite3.v3.bak`。升级后用新版重启各客户端的 MemHub MCP。自 v4 起，常驻进程检测到架构版本不匹配时会拒绝写入并返回 `SCHEMA_MISMATCH`。

在管理台「同步与备份」中先同步 Markdown 手改，再配置私有云盘专用目录。源机推送快照，等 Google Drive 同步后在另一台拉取合并。有冲突时对照远端和本地版本裁决，完成后再推送一次。

```powershell
& $py -B -u -X utf8 hub.py cloud config --cloud-dir 'G:\我的云端硬盘\MemHub'
& $py -B -u -X utf8 hub.py cloud status
& $py -B -u -X utf8 hub.py cloud push
```

**活跃数据库始终留在本地。** 推送成功表示「已写入本地云盘目录，待 Google Drive 同步」。`private` 仅限制对外出站，私有快照仍包含这些记忆，本机接入的云端模型也可能读取它们。新机重配、自动推送、冲突裁决及独立旧库的 JSONL 合入见[双机同步指南](docs/USAGE.md#云盘快照与双机同步)。

| 位置 | 内容 |
| --- | --- |
| `hub.py`、`memhub/` | CLI、领域服务、数据库与同步、检索、Web、MCP |
| `integrations/` | Antigravity、Codex、预留或自定义平台的接入片段及可选的 `platforms.json` |
| `data/hub.sqlite3` | 本机权威数据，含不可变历史、幂等结果、同步状态与冲突 |
| `data/catalog.sqlite3` | 本机资料索引与桌面移动日志，索引可重建，删除库会丢失撤销记录 |
| `data/local_state.json` | 本机设备标识、云盘目录、同步水位与来源白名单，换机时不要复制 |
| `views/` | 可编辑记忆与自动生成的只读 `INDEX.md` |
| `tests/` | 标注语料、自动化测试、独立重压脚本 |

## 本地验证

本机验证环境为 Windows、Python 3.12.3、SQLite 3.45.1 与官方 `mcp==2.3.0`。`doctor` 要求 Python ≥ 3.12、SQLite ≥ 3.45。测试在项目根下建立并清理独立的 `.test-*` 目录。

```powershell
& $py -B -u -X utf8 -m unittest discover -s tests -t . -v
& $py -B -u -X utf8 tests/bench_scale.py --crash-iters 20
```

不带 `--crash-iters` 时，独立脚本仅跑万条检索、消融和十万条历史版统计。全量套件中的崩溃恢复测试共强杀 43 次，包括 7 个基础故障点各 5 次、3 组二次中断及 2 次冲突裁决中断。
