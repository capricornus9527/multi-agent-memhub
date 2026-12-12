# MemHub Phase 2 Wave 4 实施计划：本地资料总目录 & 桌面收件口整理助手

> **For agentic workers:** 按批次串行委派本机 Codex（当前 `pro` 套餐使用 `gpt-6.3-astra` + `xhigh` 编码实现与 `max` 独立深度二审，`priority` 加速，统一使用 `codex_start_task` + `codex_task_status` 异步轮询）执行实现与补测，随后开全新独立只读 Codex 线程做双轴工程二审与定点修复，最后由主智能体本机独立跑全量验收、完成 Wave 4 本地提交并将全部提交推送至 `origin main`。

**Goal:** 完成第二阶段总蓝图（定稿 v2.0）的 **Wave 4（P1-C · 本地资料总目录 & 桌面收件口整理助手）** —— 严格保持核心记忆库（`data/hub.sqlite3`）与本机资料目录库（`data/catalog.sqlite3`）的双层物理隔离，确保 `catalog.sqlite3` 绝不进核心库与云盘快照、**`memory_recall` 与 MCP 绝不混入或附带目录层提示**；实现白名单增量扫描（Jupyter `.ipynb` / Zotero 无独占锁安全读取 / 项目 `README` 与 `docs/` / 授权办公文档元信息）、默认锁定桌面的「桌面收件口整理助手」（仅建议不自动移、完整移动日志、跨盘/占用/重名安全处理、一键撤销 Undo），以及在管理台「记忆浏览」顶栏用轻胶囊切换 `核心记忆 | 本地资料目录`（严守左侧 3 个主导航不变）。

**Architecture:**
- **独立可重建本机目录库（`memhub/catalog.py`）**：
  - 数据库固定位于 `<root>/data/catalog.sqlite3`，配独立跨进程/进程内写锁 `<root>/data/catalog.lock`、独立 `CATALOG_SCHEMA_VERSION = 1`、独立严格只读 `read_strict()`（当 `catalog.sqlite3` 尚未创建时只读查询直接返回空结构，**绝不创建任何文件、锁或边车**；库存在且 WAL 空闲时走 `mode=ro&immutable=1` 零落盘）。
  - 白名单来源配置仅保存在本机私有状态 `data/local_state.json -> catalog_sources`（永不跨机同步、绝不进云盘快照）。
  - 四类白名单增量扫描器（纯 Python 3.12 标准库，逐级拒绝符号链接/junction/reparse point 且 `followlinks=False`，按 `(mtime_ns, file_size)` 增量跳过未变文件并自动清理已删除条目）：
    1. **Jupyter `.ipynb`（`jupyter`）**：跳过 `.ipynb_checkpoints`/`.git`/`.venv`/`node_modules`/`__pycache__`，解析 JSON 时**彻底跳过 `outputs` 与 `attachments`**，剥离内联 Base64 数据 URI 与超长 Base64 串，仅提炼 Markdown 标题/摘要与轻量代码结构，受单文件大小上限与摘要长度上限保护。
    2. **Zotero（`zotero`）**：**严禁打开或硬拷被独占锁的 `zotero.sqlite`！** 按安全只读优先级读取：① 仅限本机 `127.0.0.1`/`localhost` 的 Zotero 7 本地只读 HTTP API（`api_url`，短超时，绝不访问外网）；② Zotero JSON / CSL-JSON / MCP 导出快照文件（`.json`）；③ 备份库文件 `zotero.sqlite.bak`（仅以 `mode=ro&immutable=1` 只读打开，零锁竞争、不在 Zotero 目录产生 `-wal`/`-shm`）。若配置直接指向活跃 `zotero.sqlite` 文件，明确报错拒绝。
    3. **项目文档（`project_docs`）**：扫描授权项目根目录 `README*` 及 `docs/**` 下的 `.md`/`.txt`/`.rst`（跳过 `.git`/`.venv`/`.memhub` 与链接），提炼标题与有界摘录。
    4. **授权办公资料夹（`office_folder`）**：扫描 `.pdf`/`.docx`/`.doc`/`.pptx`/`.ppt`/`.xlsx`/`.xls`/`.csv`/`.txt`/`.md`（跳过 `~$*` 临时锁文件与链接），收集路径/大小/修改时间/目录层级元信息；对 OOXML（`.docx`/`.pptx`/`.xlsx`）仅安全读取受体积限制的 `docProps/core.xml` 元信息（禁用 DTD/外部实体，防 ZIP 膨胀）；零第三方依赖。
  - **严格双层隔离保证**：`memhub/catalog.py` 绝不读写 `hub.sqlite3`，`memhub/cloud.py` 绝不打包 `catalog.sqlite3`，`memhub/search.py` 与 `memhub/mcp_server.py` 保持零改动（`memory_recall` 绝不混入或附带目录层提示，MCP 精确保持 7 工具）。
- **桌面收件口整理助手（`memhub/inbox.py`）**：
  - 默认锁定当前用户的 Windows 桌面目录（独立测试支持显式注入隔离根内虚拟桌面目录，生产路由默认锁定真实桌面且支持注入 `desktop_provider` 便于隔离测试）；扫描阶段**严格只读零写入**，跳过 `.lnk` 快捷方式、`desktop.ini`、隐藏/系统文件、子目录、链接/重解析点与 `~$*` 临时文件，按类型与规则生成「归位建议清单」（每条附 `src_path`、分类、`suggested_dst_dir`、冲突预检、大小、`mtime_ns`、`sha256`）。
  - 确认执行 `apply_inbox_moves()`：**绝不自动移动未确认文件**；逐条校验源仍在桌面内且非链接、大小与修改时间未变；目标目录合法非链接、不重叠 `hub.root/data`/`views`/`.git` 且禁止在 `G:\` 流式盘创建 `.tmp`；完整处理三大 Windows 边界：
    1. **目标重名**：绝不覆盖已有文件！`on_conflict="rename"` 自动原子分配 `stem (1).ext` / `stem (2).ext`；`on_conflict="skip"` 跳过并保留双方文件。
    2. **文件被占用**：遇共享违例/锁占用（`WinError 32/33` / `PermissionError`）或跨盘拷贝后删除源失败时，立即回滚清理目标临时/副本文件，保持源文件完好，记录清晰失败日志并安全继续后续条目。
    3. **文件移动**使用仅共享读的 Windows 句柄。同卷通过 `FileRenameInfo` 不覆盖改名。跨卷（`EXDEV` 或跨盘符）独占创建暂存副本，执行 `flush`、`fsync` 并复核 SHA256，再按句柄改名。通过 `FileDispositionInfo` 删除源文件，删源失败时按副本句柄回滚。
  - `data/catalog.sqlite3` 的 `inbox_batch` 记录批次运行和完成状态。`inbox_move_log` 在移动和撤销前分别提交 `pending` 和 `undoing`，记录实际候选路径、文件身份和 SHA256。`undo_inbox_batch(batch_id)` 只处理完成批次，按逆序核验文件后恢复，不覆盖已有文件。
- **管理台与 CLI 集成（`memhub/cli.py`、`memhub/web.py`、`memhub/web_assets/*`）**：
  - 严守左侧 **3 个主导航**（`记忆浏览` / `同步与备份` / `平台接入`），仅在「记忆浏览」顶栏增加轻胶囊切换 `核心记忆 | 本地资料目录`；前端全程零 `innerHTML` / `outerHTML` / `insertAdjacentHTML`。
  - CLI 增加 `hub.py catalog sources/add-source/remove-source/scan/search` 与 `hub.py inbox scan/history/undo`。确认移动走管理台或 Python API。只读命令走 `initialize=False` 且冷启动零落盘。

**Tech Stack:** Python 3.12+ 标准库（`sqlite3`, `pathlib`, `os`, `stat`, `json`, `zipfile`, `xml.etree.ElementTree`, `urllib.request`, `hashlib`, `uuid`, `ctypes`, `http.server`）、原生 HTML5 / CSS3 / ES2020（零外部依赖）。

**Spec:** `docs/superpowers/specs/2026-12-12-phase2-personal-ai-hub-master-spec.md`

## Global Constraints

- 仅用 `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8` 与 Python 3.12 标准库；禁止安装或升级依赖，禁止触碰日常 `data/`、`views/`、`integrations/` 及任何全局配置。
- 所有测试均在项目内 `.test-*` 隔离根执行并在交付前彻底清理；桌面整理测试必须使用隔离根内的模拟桌面目录，**严禁读取或修改用户真实桌面文件！**
- 严格守住双层隔离：绝不改动 `memhub/schema.sql`（`SCHEMA_VERSION = 4`）、绝不改动 `memhub/mcp_server.py`（MCP 精确 7 工具）、绝不改动 `memhub/search.py`（`memory_recall` 绝不混入或附带目录层提示）、绝不把 `catalog.sqlite3` 纳入 `memhub/cloud.py` 快照。
- 严格守住左侧 **3 个主导航**、前端零 `innerHTML` / `outerHTML` / `insertAdjacentHTML`、只读路径冷启动零落盘。
- 兼容 Wave 3 基线 `a1f553a` 全部 265 项既有测试。

---

## File Structure

- **Create** `memhub/catalog.py`: 独立本机可重建目录库 `data/catalog.sqlite3`（独立锁、`read_strict()` 零落盘、FTS5 检索、重建）+ `LocalState.catalog_sources` 白名单管理 + 四类增量扫描器（`jupyter` / `zotero` / `project_docs` / `office_folder`）。
- **Create** `memhub/inbox.py`: 默认锁定桌面的「桌面收件口整理助手」：只读归位建议扫描、确认后安全移动（同盘/跨盘 `sha256` 校验、占用探测与回滚、目标重名绝不覆盖）、完整移动日志（落 `catalog.sqlite3`）与一键撤销（Undo）。
- **Modify** `memhub/local_state.py`: 补充白名单来源校验与原子读写辅助（`catalog_sources` 及可选 `inbox_rules` 仅留本机，严格兼容既有结构与 `read_readonly()` 零落盘）。
- **Modify** `memhub/cli.py`: 新增 `catalog`（`sources` / `add-source` / `remove-source` / `scan` / `search`）与 `inbox`（`scan` / `history` / `undo`）子命令，只读命令严守冷启动零落盘。
- **Modify** `memhub/web.py`: 新增目录与收件口路由（只读 `GET /api/catalog/sources`、`/api/catalog/search`、`/api/inbox/scan`、`/api/inbox/history` 全走零落盘只读路径；写路由 `POST /api/catalog/sources`、`DELETE /api/catalog/sources/<id>`、`POST /api/catalog/scan`、`POST /api/inbox/apply`、`POST /api/inbox/undo` 全受 Host/Origin/Cookie/CSRF/`active_writes` 保护；`make_server` 支持可选 `desktop_dir` 注入供隔离测试，默认锁定系统桌面）。
- **Modify** `memhub/web_assets/index.html`, `memhub/web_assets/app.css`, `memhub/web_assets/app.js`: 严守左侧 3 主导航与零 `innerHTML`；在「记忆浏览」顶栏新增轻胶囊切换 `核心记忆 | 本地资料目录`，目录视图支持检索/按来源筛选/白名单管理/增量扫描与「桌面收件口整理助手」弹窗（勾选建议、改目标路径、确认移动、查看日志与一键撤销）。
- **Modify** `README.md`, `docs/USAGE.md`: 更新 Wave 4 本地资料总目录与桌面收件口整理助手文档（明确双层隔离边界）。
- **Create** `tests/test_wave4_core.py`, `tests/test_wave4_web.py`: 全覆盖 Wave 4 必测清单与边界场景。

---

### Task 1 (Batch 1): 独立 `catalog.sqlite3`、四类白名单增量扫描器、桌面收件口整理助手与 CLI

**Codex Delegation:**
- Tool: `codex_start_task`（`sandbox="workspace-write"`，异步轮询 `codex_task_status`）
- Model / Effort: `gpt-6.3-astra` / `xhigh`（Pro 套餐，`priority` 加速）
- Allowed Scope: `memhub/catalog.py`, `memhub/inbox.py`, `memhub/local_state.py`, `memhub/cli.py`, `tests/test_wave4_core.py`
- Forbidden: 严禁改动 `memhub/schema.sql`、`memhub/mcp_server.py`、`memhub/search.py`、`memhub/cloud.py`、`memhub/service.py`、`memhub/web.py`、`memhub/web_assets/*`；严禁读写用户真实桌面或日常 `data/`/`views/`/`integrations/`。

**Key Requirements:**
1. **`memhub/catalog.py`**：
   - `Catalog(root)`：独立 `data/catalog.sqlite3` + `data/catalog.lock`，WAL 模式（禁自动检查点，与 `AGENTS.md` 同级别锁纪律），严格 `read_strict()` 零落盘（库文件不存在时直接返回空结果且绝不创建目录/库/锁）。
   - `list_sources()`（严格只读零落盘）、`add_source(source_type, *, path=None, api_url=None, label=None)`、`remove_source(source_id)`、`scan(*, source_id=None, rebuild=False)`、`search(query="", *, source_type=None, source_id=None, limit=50)`。
   - **Jupyter 扫描**：跳过 `.ipynb_checkpoints`/`.git`/`.venv`/`node_modules`/`__pycache__`；绝不索引 `outputs` 与 `attachments`；剔除内联 Base64；大文件与损坏 JSON 安全降级记录警告不崩溃；支持增量跳过未变文件与删除已移除文件记录。
   - **Zotero 安全读取**：
     - 严格支持 `api_url`（仅允许 `http://127.0.0.1:<port>/...` 或 `http://localhost:<port>/...`，可注入 `http_opener` 供离线单测）、`.json` 导出快照、以及 `zotero.sqlite.bak`（仅以 `mode=ro&immutable=1` 打开，零锁竞争、不写边车）；
     - 严禁打开或复制活跃 `zotero.sqlite`（若配置直接指向 `zotero.sqlite` 立即抛 `INVALID_ARGUMENT` 拒绝；扫描目录时跳过 `zotero.sqlite` 仅读取 `zotero.sqlite.bak` 或 `.json`）。
   - **项目文档 & 办公资料夹扫描**：全链路拒绝符号链接/junction/reparse point，跳过 `~$*` 临时文件，OOXML 仅安全读 `docProps/core.xml`（防 XXE / 防 ZIP 膨胀）。
   - **隔离验证**：确认 `cloud.push()` 打包的快照 ZIP 中绝对不包含 `catalog.sqlite3`，`Service.recall()` 绝对不返回目录层条目或提示。
2. **`memhub/inbox.py`**：
   - `resolve_desktop_dir(override=None)`：未传 `override` 时返回当前用户桌面路径（生产默认锁定桌面）；传入 `override` 时经 `normalize_workspace_path` 严格校验。
   - `scan_desktop_inbox(root, *, desktop_dir=None, rules=None)`：严格只读，绝不移动或修改任何文件；跳过 `.lnk`/`desktop.ini`/隐藏系统文件/目录/符号链接/`~$*`；生成「归位建议清单」并计算文件大小、`mtime_ns`、`sha256`、建议目标目录（可结合白名单目录或规则）与重名冲突提示。
   - `apply_inbox_moves(root, moves, *, desktop_dir=None, move_op=None)`：
     - 仅执行显式确认的条目；逐条校验 `src_path` 仍在 `desktop_dir` 内、非链接/非 `.lnk`/非隐藏、且与确认时的 `expected_size`/`expected_mtime_ns` 一致；校验 `dst_dir` 非链接、非 `G:\` 流式盘、不重叠 `hub.root/data`/`views`/`.git`；
     - 妥善处理**目标重名**（`rename` 原子生成 `stem (1).ext` 绝不覆盖，`skip` 跳过）、**跨盘移动**（独占暂存、`fsync`、校验 SHA256、按句柄改名和删源，删源失败立即回滚目标）、**文件被占用**（Windows `WinError 32/33` / `PermissionError` 保持源完好、清残影、记日志不中断批处理）。
     - 成功移动记录写入 `data/catalog.sqlite3 -> inbox_move_log`（带 `batch_id`、`sha256`）。
   - `inbox_history(root, *, limit=20)`（严格只读零落盘）与 `undo_inbox_batch(root, batch_id, *, desktop_dir=None, on_conflict="error", move_op=None)`：
     - 按逆序校验 `dst_path` 非链接且当前 `sha256 == 日志 sha256` 后移回原 `src_path`（同样完整支持跨盘/占用/原位重名不覆盖），更新 `status='undone'`。
3. **`memhub/cli.py`**：新增 `catalog` 与 `inbox` 子命令（只读子命令 `initialize=False` 零落盘）。

**Verification (after Task 1):**
- Run: `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest tests.test_wave4_core -v`

---

### Task 2 (Batch 2): Web API、管理台轻胶囊目录视图与桌面收件口弹窗及文档

**Codex Delegation:**
- Tool: `codex_start_task`（`sandbox="workspace-write"`，异步轮询 `codex_task_status`）
- Model / Effort: `gpt-6.3-astra` / `xhigh`（Pro 套餐，`priority` 加速）
- Allowed Scope: `memhub/web.py`, `memhub/web_assets/index.html`, `memhub/web_assets/app.css`, `memhub/web_assets/app.js`, `README.md`, `docs/USAGE.md`, `tests/test_wave4_web.py`
- Forbidden: 严禁新增第 4 个左侧主导航；严禁前端使用 `innerHTML` / `outerHTML` / `insertAdjacentHTML`；严禁修改 `memhub/schema.sql`、`memhub/mcp_server.py`、`memhub/search.py`、`memhub/cloud.py`；严禁测试触碰用户真实桌面或日常数据。

**Key Requirements:**
1. **`memhub/web.py`**：
   - `make_server(..., desktop_dir=None, catalog_http_opener=None)` 支持隔离测试注入虚拟桌面与离线 Zotero 本地 API opener，生产默认锁定真实桌面。
   - 只读 `GET` 路由（全零落盘，无 `catalog.sqlite3` 时绝不建库/建锁）：
     - `GET /api/catalog/sources`
     - `GET /api/catalog/search`（`?q=...&source_type=...&source_id=...&limit=...`）
     - `GET /api/inbox/scan`（严格只读返回桌面归位建议清单，不移动文件）
     - `GET /api/inbox/history`
   - 受 Host + Origin + Cookie + CSRF + `active_writes` 保护的写路由：
     - `POST /api/catalog/sources`
     - `DELETE /api/catalog/sources/<id>`
     - `POST /api/catalog/scan`（支持 `{"source_id": ..., "rebuild": bool}`）
     - `POST /api/inbox/apply`（仅执行用户确认勾选条目）
     - `POST /api/inbox/undo`（`{"batch_id": ..., "on_conflict": "error"|"rename"}`）
2. **管理台前端（`index.html`, `app.css`, `app.js`）**：
   - 左侧严格保持 **3 个主导航**（`记忆浏览` / `同步与备份` / `平台接入`）。
   - 仅在「记忆浏览」顶栏加轻量分段胶囊切换 **`核心记忆 | 本地资料目录`**；切到「本地资料目录」时隐藏核心记忆列表区、展示目录视图（顶部注明双层隔离：独立 `data/catalog.sqlite3`、不进核心记忆与云盘、不混入 AI 召回；含搜索框、来源类型筛选、增量扫描、重建索引、「管理来源」弹窗、「桌面收件口整理」弹窗）。
   - 「桌面收件口整理」弹窗：显示锁定桌面路径、「扫描建议」按钮、仅建议提示、可勾选建议列表（含目标目录输入框、冲突策略与占用提示）、「确认移动勾选文件」按钮、以及「最近移动记录 & 一键撤销」列表；附请求序号防乱序。
   - 全程零 `innerHTML` / `outerHTML` / `insertAdjacentHTML`。
3. **文档**：同步更新 `README.md` 与 `docs/USAGE.md`。

**Verification (after Task 2):**
- Run: `e:\codex\多智能体记忆协同\.venv\Scripts\python.exe -B -u -X utf8 -m unittest tests.test_wave4_web tests.test_web_and_platforms -v`

---

### Task 3: 全新独立只读 Codex 双轴二审、定点修复、最终全量验收与推送

**Steps:**
- [ ] 开启**全新独立只读 Codex 线程**（`codex_start_task`，`sandbox="read-only"`，`gpt-6.3-astra` + `max` + `priority`），双轴深审 Wave 4 全部实现与测试（重点核查双层隔离、`memory_recall` 与云盘快照零污染、Jupyter 跳过 `outputs`/Base64/checkpoints、Zotero 绝不硬拷/打开活跃 `zotero.sqlite`、桌面收件口零自动移动/跨盘/占用/重名/Undo、冷启动零落盘、3 主导航、零 `innerHTML`）。
- [ ] 主智能体逐条核实线索并派 Codex 定点修复必改项。
- [ ] 主智能体本机独立跑通最终全量 `unittest`、`git diff --check`，确认零 `.test-*` 残留、日常 `data/`/`views/`/`integrations/` 零污染、用户真实桌面零触碰。
- [ ] 完成 Wave 4 本地 `git commit`，并将 Wave 1/2 加固 + Wave 3 + Wave 4 一并 `git push origin main`。
