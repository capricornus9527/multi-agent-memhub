# 共享记忆中枢 MemHub

两个本机智能体可以通过各自的 stdio 服务共用同一份 SQLite 数据。记忆有稳定的 `mid`，每次变更新增一个 `vid`。日常检索只返回当前版本，人工可在 Markdown 视图中编辑标题、标签和正文。

## 在项目根目录启动

```powershell
$py = 'e:\codex\多智能体记忆协同\.venv\Scripts\python.exe'
& $py -B -u -X utf8 hub.py init
& $py -B -u -X utf8 hub.py doctor
& $py -B -u -X utf8 hub.py verify
& $py -B -u -X utf8 hub.py web
```

用浏览器打开终端显示的带令牌地址，按 Ctrl+C 停止。需要交接、检索、修改或接入智能体时查阅[使用手册](docs/USAGE.md)。[设计说明](docs/DESIGN.md)记录版本链、检索计分、同步恢复、测试方法和实测数据。

| 位置 | 内容 |
| --- | --- |
| `hub.py`、`memhub/` | CLI、领域服务、数据库与同步、检索、Web、MCP |
| `integrations/` | [Antigravity JSON](integrations/antigravity.json) 和 [Codex TOML](integrations/codex.toml) 接入片段 |
| `data/hub.sqlite3` | 本机权威数据，含不可变历史、幂等结果、同步状态与冲突 |
| `views/` | 可编辑记忆与自动生成的只读 `INDEX.md` |
| `tests/` | 标注语料、自动化测试、独立重压脚本 |

## 本地验证

固定环境为 Windows、Python 3.12.3、SQLite 3.45.1 与官方 `mcp==2.3.0`。测试在项目根下建立并清理独立的 `.test-*` 目录。

```powershell
& $py -B -u -X utf8 -m unittest discover -s tests -t . -v
& $py -B -u -X utf8 tests/bench_scale.py --crash-iters 20
```

不带 `--crash-iters` 时，独立脚本仅跑万条检索、消融和十万条历史版统计。全量套件中的崩溃恢复测试共强杀 43 次，包括 7 个基础故障点各 5 次、3 组二次中断及 2 次冲突裁决中断。
