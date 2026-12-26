"""管理台通过真实回环 HTTP 访问隔离目录、离线 Zotero 和虚拟桌面。"""
import io
import json
import os
from pathlib import Path
import re
import sqlite3
from unittest.mock import patch
from urllib.parse import urlencode
import zipfile

from memhub.cloud import Cloud
from tests.test_interfaces import request
from tests.test_wave3_web import run_dialog_script
from tests.test_web_and_platforms import WebCase

SOURCES = "/api/catalog/sources"
SEARCH = "/api/catalog/search"
SCAN = "/api/catalog/scan"
DESKTOP = "/api/inbox/scan"
HISTORY = "/api/inbox/history"
APPLY = "/api/inbox/apply"
UNDO = "/api/inbox/undo"
ZOTERO = "http://127.0.0.1:23119/api/users/0/items"


class Wave4WebTests(WebCase):
    def setUp(self):
        super().setUp()
        self.desktop = self.folder("虚拟桌面")
        self.enterContext(patch("ctypes.windll.shell32.SHGetFolderPathW",
                                side_effect=AssertionError("不得定位真实桌面")))
        self.calls = []

        def offline(url, *, timeout):
            self.calls.append((url, timeout, self.server.active_writes))
            return io.BytesIO(b'[{"key":"Z1","data":{"title":"OfflinePaper","DOI":"10.1/test"}}]')

        self.start(desktop_dir=self.desktop, catalog_http_opener=offline)

    def folder(self, name):
        path = self.root / name
        path.mkdir()
        return path

    def snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}

    def test_cold_reads_create_nothing_and_never_connect(self):
        self.hub.local_state.path.unlink()
        for lock in (self.root / "data").glob("*.lock"):
            lock.unlink()
        file = self.desktop / "待归位.pdf"
        file.write_bytes(b"document")
        before = self.snapshot()
        self.assertFalse(any(p.name.startswith(("local_state", "catalog.")) or
                             p.name.endswith(("-wal", "-shm")) for p in before))
        with patch("sqlite3.connect", side_effect=AssertionError("空目录不应打开数据库")):
            for url, empty in ((SOURCES, {"sources": []}), (SEARCH, {"items": []}),
                               (HISTORY, {"items": []}), (DESKTOP, None)):
                with self.subTest(url=url):
                    data = self.api(url)
                    if url == DESKTOP:
                        self.assertEqual(data["desktop_dir"], str(self.desktop))
                        self.assertEqual([r["src_path"] for r in data["items"]], [str(file)])
                    else:
                        self.assertEqual(data, empty)
                    self.assertEqual(self.snapshot(), before)

    def test_origin_session_csrf_methods_and_write_lifecycle(self):
        writes = [(SOURCES, "POST"), (SOURCES + "/missing", "DELETE"), (SCAN, "POST"),
                  (APPLY, "POST"), (UNDO, "POST")]
        for path, method in writes:
            for header in ("Host", "Origin", "Cookie", "X-MemHub-CSRF"):
                with self.subTest(path=path, header=header):
                    headers = {**self.write_headers, "Content-Length": "0", header: "bad"}
                    status, _, raw = request(self.server.url, target=path, method=method, headers=headers)
                    self.assertEqual((status, json.loads(raw)["error"]["code"]), (403, "FORBIDDEN"))
            headers = {**self.write_headers, "Content-Length": "65537"}
            status, _, raw = request(self.server.url, target=path, method=method, headers=headers)
            self.assertEqual((status, json.loads(raw)["error"]["code"]), (413, "PAYLOAD_TOO_LARGE"))
        for path in (SOURCES, SEARCH, DESKTOP, HISTORY):
            for headers in ({}, {**self.auth, "Host": "bad"}, {**self.auth, "Origin": "null"}):
                with self.subTest(path=path, headers=list(headers)):
                    self.assertEqual(request(self.server.url, target=path, headers=headers)[0], 403)
        for path, method, allowed in ((SOURCES, "DELETE", "GET, POST"), (SCAN, "GET", "POST"),
                                      (DESKTOP, "POST", "GET"), (SOURCES + "/missing", "GET", "DELETE")):
            status, headers, _ = request(self.server.url, target=path, method=method,
                                         headers=self.write_headers)
            self.assertEqual((status, headers["Allow"]), (405, allowed))
        with self.server.condition:
            self.server.stopping = True
        for path, method in writes:
            error = self.api(path, method=method, status=503)
            self.assertEqual((error["code"], error["retryable"]), ("STOPPING", True))
        self.assertFalse((self.root / "data/catalog.sqlite3").exists())

    def test_invalid_state_is_a_conflict_and_catalog_search_stays_independent(self):
        self.api(SOURCES, dict(source_type="office_folder", path=str(self.folder("资料"))))
        self.hub.local_state.path.write_bytes(b"{broken")
        before = self.snapshot()
        for url, body in ((SOURCES, None), (DESKTOP, None), (SCAN, {})):
            with self.subTest(url=url):
                error = self.api(url, body, status=409)
                self.assertEqual((error["code"], error["retryable"]), ("INVALID_STATE", False))
        self.assertEqual(self.api(SEARCH), {"items": []})
        self.assertEqual(self.api(HISTORY), {"items": []})
        self.assertEqual(self.hub.local_state.path.read_bytes(), before[self.hub.local_state.path][1])

    def test_invalid_parameters_and_live_zotero_rejected(self):
        for path in (SEARCH + "?limit=0", SEARCH + "?limit=abc", SEARCH + "?source_type=unknown",
                     SEARCH + "?q=a&q=b", SEARCH + "?query=x", HISTORY + "?limit=501",
                     HISTORY + "?limit=-1", HISTORY + "?q=x", DESKTOP + "?desktop_dir=x",
                     SOURCES + "?source_id=x"):
            with self.subTest(path=path):
                self.assertEqual(self.api(path, status=400)["code"], "INVALID_ARGUMENT")
        live = self.root / "zotero.sqlite"
        live.write_bytes(b"live")
        for path, payload in (
            (SOURCES, {"source_type": "zotero", "path": str(live)}),
            (SOURCES, {"source_type": "zotero", "api_url": "https://example.invalid/items"}),
            (SOURCES, {"source_type": "zotero", "api_url": ZOTERO, "path": str(self.root)}),
            (SOURCES, {"path": str(self.root)}), (SOURCES, {"source_type": "jupyter", "other": 1}),
            (SCAN, {"rebuild": 1}), (SCAN, {"source_id": "unknown"}), (SCAN, {"force": True}),
            (APPLY, {}), (APPLY, {"moves": [1]}), (UNDO, {"batch_id": "not-an-id"}),
        ):
            with self.subTest(path=path, payload=payload):
                self.assertEqual(self.api(path, payload, status=400)["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.calls, [])
        self.assertEqual(live.read_bytes(), b"live")
        self.api(SOURCES + "/12345678-1234-4123-9123-123456789012", {}, method="DELETE", status=400)
        self.assertFalse((self.root / "data/catalog.sqlite3").exists())
        self.assertEqual(self.api(SOURCES), {"sources": []})

    def test_four_sources_scan_filter_incremental_rebuild_and_remove(self):
        notebooks, project, office = (self.folder(name) for name in ("笔记", "项目", "办公"))
        book = notebooks / "课堂.ipynb"
        book.write_text(json.dumps({"cells": [{"cell_type": "markdown", "source": "# 图学习\n图结构摘要"}]}),
                        encoding="utf-8")
        (project / "README.md").write_text("# 项目指南\n安装流程", encoding="utf-8")
        (office / "周报.pdf").write_bytes(b"pdf")
        sources = [self.api(SOURCES, payload) for payload in (
            dict(source_type="jupyter", path=str(notebooks), label="课程"),
            dict(source_type="zotero", api_url=ZOTERO),
            dict(source_type="project_docs", path=str(project)),
            dict(source_type="office_folder", path=str(office)),
        )]
        self.assertEqual(sources[0]["label"], "课程")
        self.assertEqual(sources[1]["api_url"], ZOTERO)
        self.assertEqual(self.api(SOURCES)["sources"], sources)
        self.assertEqual(self.api(SEARCH)["items"], [])
        self.assertEqual(self.api(SCAN, {}), dict(indexed=4, skipped=0, removed=0, warnings=[]))
        self.assertEqual(self.calls, [(ZOTERO, 3, 1)])
        self.assertEqual(self.api(SCAN, {})["skipped"], 3)
        sid = sources[0]["id"]
        self.assertEqual(self.api(SCAN, {"source_id": sid, "rebuild": True})["indexed"], 1)
        self.assertEqual(len(self.calls), 2)
        before = self.snapshot()
        with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.assertEqual(self.api(SOURCES)["sources"], sources)
            rows = {r["source_type"]: r for r in self.api(SEARCH)["items"]}
            self.assertEqual({k: v["title"] for k, v in rows.items()}, {
                "jupyter": "图学习", "zotero": "OfflinePaper", "project_docs": "项目指南",
                "office_folder": "周报.pdf"})
            self.assertEqual(rows["zotero"]["metadata"], {"key": "Z1", "DOI": "10.1/test"})
            self.assertEqual(rows["office_folder"]["metadata"]["folder"], "办公")
            self.assertEqual(rows["jupyter"]["file_size"], book.stat().st_size)
            self.assertEqual(rows["jupyter"]["path"], str(book))
            self.assertEqual(rows["jupyter"]["mtime_ns"], book.stat().st_mtime_ns)
            query = urlencode(dict(q="图结构", source_type="jupyter", source_id=sid, limit=1))
            self.assertEqual(self.api(SEARCH + "?" + query)["items"], [rows["jupyter"]])
            self.assertEqual(self.api(SEARCH + "?source_type=zotero&source_id=" + sid)["items"], [])
            self.assertEqual(len(self.api(SEARCH + "?limit=2")["items"]), 2)
            self.api(DESKTOP)
            self.api(HISTORY)
            for call in connect.call_args_list:
                self.assertIn("catalog.sqlite3?mode=ro", str(call.args[0]))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.api(SOURCES + "/" + sid, {}, method="DELETE"), {"id": sid, "deleted": True})
        self.assertEqual(self.api(SOURCES)["sources"], sources[1:])
        self.assertEqual(self.api(SEARCH + "?source_id=" + sid)["items"], [])
        self.assertEqual(len(self.api(SEARCH)["items"]), 3)

    def test_catalog_entries_never_enter_memories_recall_or_cloud(self):
        self.hub.record("项目", "fact", "保留核心记忆", "真实内容")
        cloud = Cloud(self.hub)
        cloud.config(self.root / "cloud")
        marker = "OnlyInCatalog456"
        before = self.hub.recall("项目", marker)
        memories = self.api("/api/memories")
        project = self.folder("独立索引")
        (project / "README.md").write_text("# " + marker, encoding="utf-8")
        source = self.api(SOURCES, dict(source_type="project_docs", path=str(project)))
        self.api(SCAN, {"rebuild": True})
        self.assertEqual(self.api(SEARCH + "?q=" + marker)["items"][0]["title"], marker)
        self.assertEqual(self.api("/api/memories"), memories)
        self.assertEqual(self.api("/api/memories?query=" + marker)["items"], [])
        self.assertEqual(self.hub.recall("项目", marker), before)
        snapshot = cloud.push()["snapshot_id"]
        with zipfile.ZipFile(self.root / "cloud/snapshots" / (snapshot + ".zip")) as package:
            self.assertIn("snapshot.sqlite3", package.namelist())
            for name in package.namelist():
                self.assertNotRegex(name, r"catalog|local_state")
                content = package.read(name)
                for value in (marker, source["id"], str(project)):
                    self.assertNotIn(value.encode(), content)

    def test_explicit_moves_locked_desktop_conflicts_log_and_undo(self):
        dest, other = self.folder("归位"), self.folder("伪造桌面")
        self.api(SOURCES, dict(source_type="office_folder", path=str(dest)))
        for folder, name in ((self.desktop, "甲.pdf"), (self.desktop, "乙.pdf"), (self.desktop, "丙.pdf"),
                             (other, "外部.pdf")):
            file = folder / name
            file.write_text(name, encoding="utf-8")
            os.utime(file, ns=(file.stat().st_atime_ns, 1760000000123456700))
        for name in ("甲.pdf", "乙.pdf"):
            (dest / name).write_bytes(b"original")
        before = self.snapshot()
        scan = self.api(DESKTOP)
        self.assertEqual(self.snapshot(), before)
        items = {Path(r["src_path"]).name: r for r in scan["items"]}
        self.assertEqual(set(items), {"甲.pdf", "乙.pdf", "丙.pdf"})
        self.assertTrue(items["甲.pdf"]["conflict"])
        self.assertFalse(items["丙.pdf"]["conflict"])
        self.assertEqual(items["甲.pdf"]["suggested_dst_dir"], str(dest))

        def move(name, policy="rename", confirmed=True):
            row = items[name]
            self.assertEqual(row["mtime_ns_text"], str((self.desktop / name).stat().st_mtime_ns))
            return dict(confirmed=confirmed, src_path=row["src_path"], dst_dir=str(dest),
                        expected_size=row["file_size"], expected_mtime_ns=row["mtime_ns_text"],
                        expected_sha256=row["sha256"], on_conflict=policy)

        outside = other / "外部.pdf"
        forged = dict(confirmed=True, src_path=str(outside), dst_dir=str(dest),
                      expected_size=outside.stat().st_size, expected_mtime_ns=outside.stat().st_mtime_ns,
                      expected_sha256="a" * 64)
        injection = {"desktop_dir": str(other)}
        self.assertEqual(self.api(APPLY, dict(injection, moves=[move("甲.pdf")]), status=400)["code"],
                         "INVALID_ARGUMENT")
        blocked = self.api(APPLY, dict(moves=[forged]))
        self.assertIn("锁定桌面", blocked["items"][0]["error"])
        self.assertTrue(outside.is_file())
        result = self.api(APPLY, dict(moves=[
            move("甲.pdf"), move("乙.pdf", "skip"), move("丙.pdf", confirmed=False)]))
        self.assertEqual((result["moved"], result["skipped"], result["failed"]), (1, 1, 0))
        self.assertEqual([r["status"] for r in result["items"]], ["moved", "skipped"])
        placed = dest / "甲 (1).pdf"
        self.assertEqual(placed.read_text(encoding="utf-8"), "甲.pdf")
        self.assertFalse((self.desktop / "甲.pdf").exists())
        for name in ("乙.pdf", "丙.pdf"):
            self.assertTrue((self.desktop / name).is_file())
        self.api(SCAN, {"rebuild": True})
        batch = result["batch_id"]
        logs = self.api(HISTORY + "?limit=1")["items"]
        self.assertEqual([(r["batch_id"], r["status"]) for r in logs], [(batch, "skipped"), (batch, "moved")])
        self.assertEqual(logs[1]["dst_path"], str(placed))
        self.assertEqual(self.api(UNDO, dict(injection, batch_id=batch), status=400)["code"], "INVALID_ARGUMENT")
        self.assertTrue(placed.is_file())
        undone = self.api(UNDO, dict(batch_id=batch))
        self.assertEqual((undone["undone"], undone["failed"]), (1, 0))
        self.assertFalse(placed.exists())
        for name in ("甲.pdf", "乙.pdf"):
            self.assertEqual((dest / name).read_bytes(), b"original")
            self.assertEqual((self.desktop / name).read_text(encoding="utf-8"), name)
        log = self.api(HISTORY + "?limit=1")["items"][1]
        self.assertEqual(log["status"], "undone")
        self.assertTrue(log["undone_at"])
        self.assertEqual(log["restored_path"], str(self.desktop / "甲.pdf"))

    def test_hash_required_before_any_confirmed_move(self):
        file = self.desktop / "确认.txt"
        file.write_bytes(b"exact")
        row, = self.api(DESKTOP)["items"]
        base = dict(confirmed=True, src_path=str(file), dst_dir=str(self.folder("目标")),
                    expected_size=row["file_size"], expected_mtime_ns=row["mtime_ns_text"])
        valid = dict(base, sha256=row["sha256"].upper())
        for extra in ({}, {"sha256": None}, {"expected_sha256": None, "sha256": row["sha256"]},
                      {"desktop_dir": str(self.desktop), "sha256": row["sha256"]},
                      *({"expected_sha256": v} for v in (None, "", 123, "F" * 63, "g" * 64, "a" * 65))):
            with self.subTest(extra=extra):
                error = self.api(APPLY, {"moves": [valid, base | extra]}, status=400)
                self.assertEqual(error["code"], "INVALID_ARGUMENT")
                self.assertEqual(file.read_bytes(), b"exact")
                self.assertFalse((self.root / "data/catalog.sqlite3").exists())
        result = self.api(APPLY, {"moves": [{"confirmed": False}, valid]})
        self.assertEqual(result["moved"], 1, result)

    def test_stale_confirmation_and_rename_on_undo(self):
        file = self.desktop / "进度.txt"
        file.write_bytes(b"before")
        dest = self.folder("文档")
        row, = self.api(DESKTOP)["items"]
        payload = dict(moves=[dict(confirmed=True, src_path=str(file), dst_dir=str(dest),
                                   expected_size=row["file_size"], expected_mtime_ns=row["mtime_ns"],
                                   expected_sha256=row["sha256"])])
        file.write_bytes(b"edited")
        os.utime(file, ns=(file.stat().st_atime_ns, row["mtime_ns"]))
        stale = self.api(APPLY, payload)
        self.assertEqual(stale["failed"], 1)
        self.assertIn("SHA256", stale["items"][0]["error"])
        self.assertEqual(file.read_bytes(), b"edited")
        row, = self.api(DESKTOP)["items"]
        payload["moves"][0].update(expected_size=row["file_size"], expected_mtime_ns=row["mtime_ns"],
                                   expected_sha256=row["sha256"])
        batch = self.api(APPLY, payload)["batch_id"]
        file.write_bytes(b"new")
        self.assertEqual(self.api(UNDO, {"batch_id": batch})["failed"], 1)
        self.assertEqual(self.api(UNDO, {"batch_id": batch, "on_conflict": "rename"})["undone"], 1)
        self.assertEqual(file.read_bytes(), b"new")
        self.assertEqual((self.desktop / "进度 (1).txt").read_bytes(), b"edited")

    def test_console_reordered_requests_and_exact_move_payload(self):
        path = self.desktop / "精度.pdf"
        path.write_bytes(b"precision")
        os.utime(path, ns=(path.stat().st_atime_ns, 1760000000123456700))
        scan = self.api(DESKTOP)
        row, = scan["items"]
        self.assertNotEqual(int(float(row["mtime_ns"])), row["mtime_ns"])
        folder = self.folder("精确归位")
        row["suggested_dst_dir"] = str(folder)
        js = request(self.server.url, target="/assets/app.js", headers=self.auth)[2].decode()
        cat_fn = js[js.index("async function searchCatalog"):js.index("function renderCatalogList")]
        inbox_fn = js[js.index("async function refreshInbox"):js.index("/* ---------- 工具 4")]
        picker_fn = js[js.index("function bindPicker"):js.index("function modalDirectory")]
        collect_fn = js[js.index("function collectInboxMoves"):js.index("$('inboxApplyBtn').onclick")]
        result = run_dialog_script("""
            const nodes = {}, waiting = [], result = {errors: []};
            const state = {catReqId: 0, inboxReqId: 0, catalogItems: [], inboxData: null};
            function el(tag, cls, text) {
              return {children: [], className: cls || '', textContent: text || '', value: '', checked: false,
                disabled: false, hidden: false, dataset: {},
                replaceChildren() { this.children = Array.from(arguments); },
                append() { this.children.push(...arguments); },
                appendChild(n) { this.children.push(n); return n; },
                querySelector(sel) {
                  for (const c of this.children) {
                    if (c.className && c.className.split(/\\s+/).indexOf(sel.slice(1)) !== -1) return c;
                    if (c.querySelector) { const hit = c.querySelector(sel); if (hit) return hit; }
                  }
                  return null;
                }};
            }
            function $(id) { return nodes[id] || (nodes[id] = el()); }
            const document = {querySelectorAll: () => []};
            function URLSearchParams() { this.set = () => {}; this.toString = () => ''; }
            const fmtDate = String, fmtBytes = String, btn = (t, fn) => el('button', '', t);
            function renderCatalogList() {}
            function renderCatalogDetail() {}
            const api = (path, body) => new Promise((resolve, reject) => {
              waiting.push({path, body, resolve, reject});
            });
        """ + cat_fn + "\n" + picker_fn + "\n" + inbox_fn + "\n" + collect_fn + """
            async function test(scan) {
              const oldQuery = searchCatalog(), freshQuery = searchCatalog();
              waiting.pop().resolve({items: []});
              await freshQuery;
              waiting.pop().reject(new Error('过时查询错误'));
              await oldQuery;
              result.count = $('catalogCount').textContent;

              const oldScan = refreshInbox(), freshScan = refreshInbox();
              const [oldInb, oldHist, freshInb, freshHist] = waiting.splice(0);
              const log = {batch_id: 'batch123456', status: 'undoing', src_path: 'a', dst_path: 'b', created_at: 'now'};
              freshHist.resolve({items: [log]});
              freshInb.resolve(scan);
              await freshScan;
              oldHist.reject(new Error('过时历史错误'));
              oldInb.resolve({items: [], desktop_dir: '过时桌面'});
              await oldScan;

              result.desktop = $('inboxDesktopPath').textContent;
              result.status = $('inboxStatus').textContent;
              const batch = $('inboxHistory').children[0];
              result.history = batch.children[1].textContent;
              const card = $('inboxRows').children[0];
              card.querySelector('.inbox-cb').checked = true;
              card.querySelector('.inbox-conflict').value = 'skip';
              result.moves = collectInboxMoves(state.inboxData.items, [card]);
            }
            test(""" + json.dumps(scan) + """).catch(e => result.errors.push(String(e)));
        """)
        self.assertEqual(result["errors"], [], result.get("status"))
        self.assertIn("共检测到 1 个桌面散落文件", result["status"])
        self.assertEqual(result["count"], "显示 0 条")
        self.assertEqual(result["desktop"], str(self.desktop))
        self.assertIn("撤销待核对", result["history"])
        move, = result["moves"]
        self.assertEqual(move["expected_mtime_ns"], str(path.stat().st_mtime_ns))
        self.assertEqual(move["expected_sha256"], row["sha256"])
        self.assertEqual(move["on_conflict"], "skip")
        self.assertEqual(self.api(APPLY, {"moves": result["moves"]})["moved"], 1)
        self.assertEqual((folder / path.name).read_bytes(), b"precision")

    def test_console_navigation_dialogs_safe_dom_and_javascript_syntax(self):
        html, js, css = (request(self.server.url, target=url, headers=self.auth)[2].decode()
                         for url in ("/", "/assets/app.js", "/assets/app.css"))
        nav, = re.findall(r"<nav\b[^>]*>(.*?)</nav>", html, re.S)
        self.assertEqual(nav.count("<button"), 6)
        self.assertEqual(re.findall(r'data-page="([^"]+)"', nav),
                         ["projects", "profile", "steward", "external", "platforms", "tools"])
        for title in ("项目进展", "个人记忆", "记忆管家", "外部助手", "平台与 MCP", "工具与设置"):
            self.assertIn(title, nav)
        self.assertTrue(any("管理本机资料目录白名单" in d for d in re.findall(r"<dialog\b[^>]*>(.*?)</dialog>", html, re.S)))
        for text in ("data/catalog.sqlite3", "不会混入 AI 长期记忆", "更新索引", "重建索引", "管理目录白名单",
                     "桌面散落文件整理", "仅移动勾选文件", "一键撤销", "重名时自动改名保留"):
            self.assertIn(text, html + js)
        for url in (SOURCES, SCAN, SEARCH, DESKTOP, APPLY, UNDO, HISTORY):
            self.assertIn(url, js)
        self.assertNotRegex(html + js + css, r"(?i)innerHTML|outerHTML|insertAdjacentHTML|document\.write")
        self.assertTrue(run_dialog_script("const result = !!new Function(" + json.dumps(js) + ");"))
