"""只在项目内临时根使用模拟资料、桌面和云盘。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import ctypes
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import _winapi
import zipfile

from memhub import catalog, inbox
from memhub.catalog import Catalog
from memhub.cloud import Cloud
from memhub.config import Runtime, runtime
from memhub.inbox import (apply_inbox_moves, inbox_history, resolve_desktop_dir, scan_desktop_inbox,
                          undo_inbox_batch)
from memhub.local_state import LocalState
from memhub.models import HubError, compact
from memhub.service import Service
from tests.common import ENTRY, FLAGS, PYTHON, environment, isolated


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.catalog = Catalog(self.root)
        self.data = self.root / "data"

    def folder(self, name):
        path = self.root / name
        path.mkdir(parents=True)
        return path

    def invalid(self, fn, *args, **kwargs):
        with self.assertRaises(HubError) as error:
            fn(*args, **kwargs)
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")

    def junction(self, link, target):
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(link.rmdir)
        self.assertTrue(link.is_junction())


class CatalogTests(IsolatedCase):
    def test_catalog_rechecks_user_root_before_creating_database(self):
        user = self.folder("用户")
        catalog = Catalog(user)
        other = self.folder("未授权")
        user.rmdir()
        self.junction(user, other)
        self.invalid(catalog.add_source, "office_folder", path=self.folder("样例"))
        self.assertEqual(list(other.iterdir()), [])

    def test_source_requires_same_fixture_even_after_registration(self):
        other = Path(self.enterContext(isolated()))
        (other / "越界.txt").touch()
        self.invalid(self.catalog.add_source, "office_folder", path=other)
        self.assertFalse(self.data.exists())
        folder = self.folder("授权目录")
        (folder / "旧索引.txt").touch()
        source = self.catalog.add_source("office_folder", path=folder)
        self.assertEqual(self.catalog.scan()["indexed"], 1)
        self.catalog.state.update(catalog_sources=[dict(source, path=str(other))])
        report = self.catalog.scan()
        self.assertEqual(report["indexed"], 0)
        self.assertTrue(report["warnings"])
        self.assertFalse(self.catalog.search()["items"])

    def test_short_final_base64_line_and_adjacent_prose(self):
        folder = self.folder("折行")
        first = "YWJj" * 19
        text = "\n".join(["# 校验", first, "YWJj" * 13, "正文", first, first, "keep"])
        (folder / "摘要.ipynb").write_text(compact({"cells": [dict(cell_type="markdown", source=text)]}),
                                         encoding="utf-8")
        self.catalog.add_source("jupyter", path=folder)
        self.catalog.scan()
        row, = self.catalog.search()["items"]
        self.assertEqual(row["summary"], "# 校验 正文 keep")

    def test_notebook_checkpoint_roots_escaped_keys_and_wrapped_base64(self):
        folder = self.folder("课程")
        checkpoints = self.folder("课程/.IPYNB_checkpoints")
        child = self.folder("课程/.IPYNB_checkpoints/旧版")
        (child / "旧版.ipynb").write_text('{"cells":[]}', encoding="utf-8")
        for base in (checkpoints, child):
            with self.subTest(base=base):
                self.invalid(self.catalog.add_source, "jupyter", path=base)
        huge = "9" * 5000
        wrapped = "\r\n".join(["YWJj" * 19] * 4 + ["dGFpbA=="])
        source = "# 有效标题\n" + wrapped + "\n![图](data:image/png;base64," + wrapped + ")\n保留正文"
        book = ('{"cells":[{"cell_type":"markdown","source":' + compact(source)
                + r',"\u0061ttachments":{"data":' + huge + r'},"\u006futputs":[{"n":' + huge + '}]}]}')
        (folder / "有效.ipynb").write_text(book, encoding="utf-8")
        self.catalog.add_source("jupyter", path=folder)
        self.assertEqual(self.catalog.scan()["warnings"], [])
        item, = self.catalog.search()["items"]
        self.assertIn("保留正文", item["summary"])
        self.assertNotRegex(item["summary"], "YWJj|dGFpbA|base64")

    def test_sqlite_integer_overflow_is_per_file(self):
        folder = self.folder("时间")
        for name in ("超时", "超大", "正常"):
            (folder / (name + ".txt")).touch()
        self.catalog.add_source("office_folder", path=folder)
        plain = catalog.plain_file

        def extreme(path):
            info = plain(path)
            if path.stem == "正常":
                return info
            return SimpleNamespace(st_mtime_ns=2**63 if path.stem == "超时" else 1,
                                   st_size=2**63 if path.stem == "超大" else 1, st_ino=info.st_ino)

        with patch.object(catalog, "plain_file", extreme):
            result = self.catalog.scan()
        self.assertEqual(len(result["warnings"]), 2, result)
        self.assertEqual([i["title"] for i in self.catalog.search()["items"]], ["正常.txt"])

    def test_ooxml_archive_and_directory_limits_before_metadata(self):
        folder = self.folder("归档")
        with zipfile.ZipFile(folder / "条目.docx", "w") as package:
            for index in range(10000):
                package.writestr(str(index), b"")
            package.writestr("docProps/core.xml", "<a/>")
        with (folder / "体积.xlsx").open("wb") as stream:
            stream.truncate(50 * 1024**2 + 1)
            with zipfile.ZipFile(stream, "w") as package:
                package.writestr("docProps/core.xml", "<a/>")
        self.catalog.add_source("office_folder", path=folder)
        with patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("不应读取 core.xml")):
            result = self.catalog.scan()
        self.assertEqual(len(result["warnings"]), 2, result)
        self.assertEqual(result["indexed"], 0)

    def test_scanners_pin_single_verified_stream(self):
        folder = self.folder("混合")
        (folder / "README.md").write_bytes(b"docs")
        (folder / "本子.ipynb").write_bytes(b'{"cells":[]}')
        (folder / "快照.json").write_bytes(b'[{"title":"Paper"}]')
        (folder / "报告.pdf").touch()
        with zipfile.ZipFile(folder / "汇总.docx", "w") as package:
            package.writestr("docProps/core.xml", "<a><title>标题</title></a>")
        for kind in ("project_docs", "office_folder", "jupyter", "zotero"):
            self.catalog.add_source(kind, path=folder)
        opened, create, raw_open = [], _winapi.CreateFile, io.open

        def pin(path, access, share, security, disposition, flags, template):
            handle = create(path, access, share, security, disposition, flags, template)
            if Path(path).parent == folder:
                opened.append(Path(path))
                self.assertTrue(flags & 0x00200000)
                self.assertEqual(share, 1)
                with self.assertRaises(PermissionError):
                    Path(path).rename(folder / "替换")
            return handle

        def no_reopen(path, *args, **kwargs):
            if isinstance(path, (str, Path)):
                self.assertNotEqual(Path(path).parent, folder, "资料不得按路径重开")
            return raw_open(path, *args, **kwargs)

        with patch.object(_winapi, "CreateFile", pin), patch("io.open", no_reopen):
            result = self.catalog.scan()
        self.assertEqual(result["indexed"], 6, result)
        self.assertCountEqual(opened, [*folder.iterdir(), folder / "README.md"])

    def test_replacement_between_lstat_and_open_never_reaches_parser(self):
        folder = self.folder("文献")
        path = folder / "导出.json"
        path.write_bytes(b"[]")
        self.catalog.add_source("zotero", path=path)
        create = _winapi.CreateFile

        def replace(name, *args):
            if Path(name) == path:
                path.rename(folder / "原件")
                path.write_bytes(b'[{"title":"outside"}]')
            return create(name, *args)

        with patch.object(_winapi, "CreateFile", replace), \
                patch.object(catalog, "_zotero_items", side_effect=AssertionError("已换件")):
            result = self.catalog.scan()
        self.assertEqual(len(result["warnings"]), 1, result)
        self.assertEqual(self.catalog.search()["items"], [])

    def test_bootstrap_survives_first_business_rollback(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.catalog.write() as conn:
                conn.execute("INSERT INTO catalog_meta VALUES('a','b',0,1)")
                conn.execute("INSERT INTO catalog_meta VALUES('a','b',0,1)")
        with self.catalog.read_strict() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM catalog_meta").fetchone()[0], 0)
        self.assertEqual(self.catalog.search()["items"], [])

    def test_missing_database_preserves_readonly_whitelist(self):
        source = self.catalog.add_source("jupyter", path=self.folder("笔记"))
        self.catalog.path.unlink()
        before = {p: p.stat().st_mtime_ns for p in self.data.iterdir()}
        self.assertEqual(self.catalog.list_sources()["sources"], [source])
        self.assertEqual(self.catalog.search()["items"], [])
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.data.iterdir()})

    def test_remove_source_sql_and_state_failures_are_retryable(self):
        folder = self.folder("办公")
        (folder / "原稿.pdf").touch()
        source = self.catalog.add_source("office_folder", path=folder)
        self.catalog.scan()
        with self.catalog.write() as conn:
            conn.execute("""CREATE TRIGGER stop_delete BEFORE DELETE ON catalog_meta
                            BEGIN SELECT RAISE(ABORT,'delete failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "delete failed"):
            self.catalog.remove_source(source["id"])
        self.assertEqual(self.catalog.list_sources()["sources"], [source])
        self.assertEqual(len(self.catalog.search()["items"]), 1)
        with self.catalog.write() as conn:
            conn.execute("DROP TRIGGER stop_delete")
        with patch.object(self.catalog.state, "edit_catalog_sources", side_effect=OSError("state")):
            with self.assertRaisesRegex(OSError, "state"):
                self.catalog.remove_source(source["id"])
        self.assertEqual(self.catalog.list_sources()["sources"], [source])
        self.assertEqual(self.catalog.search()["items"], [])
        self.catalog.remove_source(source["id"])
        self.assertEqual(self.catalog.list_sources()["sources"], [])
        self.assertTrue((folder / "原稿.pdf").exists())

    def test_revoked_source_filtered_then_purged(self):
        folder = self.folder("文档")
        (folder / "README.md").write_bytes(b"revoked")
        source = self.catalog.add_source("project_docs", path=folder)
        self.catalog.scan()
        self.catalog.state.update(catalog_sources=[])
        self.assertEqual(self.catalog.search("revoked", source_id=source["id"])["items"], [])
        self.assertEqual(self.catalog.search()["items"], [])
        self.invalid(self.catalog.scan, source_id=source["id"])
        self.assertEqual(self.catalog.scan()["removed"], 1)
        with self.catalog.read_strict() as conn:
            for table in ("catalog_meta", "catalog_item", "catalog_fts"):
                self.assertEqual(conn.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)

    def test_active_wal_and_concurrent_source_updates(self):
        folders = [self.folder(f"目录{i}") for i in range(5)]
        for folder in folders:
            (folder / "索引.txt").touch()
        with ThreadPoolExecutor(max_workers=4) as pool:
            sources = list(pool.map(lambda p: Catalog(self.root).add_source("office_folder", path=p), folders))
        self.assertCountEqual(self.catalog.list_sources()["sources"], sources)
        with self.catalog.read() as reader:
            self.assertEqual(reader.execute("SELECT count(*) FROM catalog_item").fetchone()[0], 0)
            self.assertEqual(self.catalog.scan()["indexed"], 5)
            self.assertGreater((self.data / "catalog.sqlite3-wal").stat().st_size, 0)
            self.assertEqual(len(self.catalog.search("索引")["items"]), 5)
            self.assertEqual(reader.execute("SELECT count(*) FROM catalog_item").fetchone()[0], 0)
        self.assertFalse((self.data / "hub.sqlite3").exists())

    def test_cold_and_idle_reads_leave_no_files(self):
        self.assertEqual(self.catalog.list_sources()["sources"], [])
        self.assertEqual(self.catalog.search("例子")["items"], [])
        self.assertEqual(list(self.root.iterdir()), [])
        with self.catalog.write() as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0], 0)
            self.assertTrue(conn.in_transaction)
        self.assertEqual({p.name for p in self.data.iterdir()}, {"catalog.lock", "catalog.sqlite3"})
        self.assertEqual(self.catalog.search()["items"], [])
        with self.catalog.read_strict() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            tables = {r["name"]: r["strict"] for r in conn.execute("PRAGMA table_list")}
            for name in ("catalog_item", "catalog_meta", "inbox_move_log", "inbox_batch"):
                self.assertEqual(tables[name], 1)
            self.assertIn("catalog_fts", tables)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM catalog_item")
        self.assertEqual({p.name for p in self.data.iterdir()}, {"catalog.lock", "catalog.sqlite3"})

    def test_no_core_recall_or_snapshot_pollution(self):
        hub = Service(self.root)
        hub.record("项目", "fact", "真实核心", "不能污染", sync=False)
        cloud = Cloud(hub)
        cloud.config(self.root / "cloud")
        query = "catalogOnly321"
        before = hub.recall("项目", query)
        seq = hub.verify()["change_seq"]
        folder = self.folder("项目文档")
        (folder / "README.md").write_text("# " + query, encoding="utf-8")
        source = self.catalog.add_source("project_docs", path=folder, label="私有目录")
        self.assertEqual(LocalState(self.root).read_readonly()["catalog_sources"], [source])
        self.catalog.scan()
        self.assertEqual(self.catalog.search(query)["items"][0]["source_id"], source["id"])
        self.assertFalse(hub.db.path.samefile(self.catalog.path))
        self.assertEqual(hub.recall("项目", query), before)
        self.assertEqual(hub.verify()["change_seq"], seq)
        with hub.db.read_strict() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertFalse(conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'catalog%'").fetchall())
        snapshot = cloud.push()["snapshot_id"]
        with zipfile.ZipFile(self.root / "cloud" / "snapshots" / (snapshot + ".zip")) as package:
            self.assertIn("snapshot.sqlite3", package.namelist())
            for name in package.namelist():
                self.assertNotIn("catalog", name)
                self.assertNotIn("local_state", name)
                content = package.read(name)
                for private in (query, source["id"], source["path"]):
                    self.assertNotIn(private.encode(), content)
        self.catalog.remove_source(source["id"])
        self.assertEqual(self.catalog.list_sources()["sources"], [])
        self.assertEqual(self.catalog.search(query)["items"], [])
        self.assertEqual(LocalState(self.root).read_readonly()["base_snapshot_id"], snapshot)

    def test_notebook_incremental_filter_rebuild_and_delete(self):
        folder = self.folder("笔记")
        notebook = folder / "实验.ipynb"
        cells = [dict(cell_type="markdown", source=["# 模型摘要\n", "![图](data:image/png;base64,ZGF0YQ==)\n",
                                                   "A" * 500, "\n训练笔记"], attachments={"a": "秘密附件"}),
                 dict(cell_type="code", source="def train_model(x):\n    return '代码正文'",
                      outputs=[{"text": "输出污染" * 100000}])]
        notebook.write_text(compact({"cells": cells}), encoding="utf-8")
        for skip in (".ipynb_checkpoints", ".git", ".venv", "node_modules", "__pycache__"):
            (self.folder("笔记/" + skip) / "skip.ipynb").write_bytes(notebook.read_bytes())
        (folder / "坏.ipynb").write_text("{", encoding="utf-8")
        (folder / "乱码.ipynb").write_bytes(b'{"cells":[{"cell_type":"markdown","source":"\\ud800"}]}')
        with (folder / "大.ipynb").open("wb") as stream:
            stream.truncate(64 * 1024**2)
        source = self.catalog.add_source("jupyter", path=folder)
        first = self.catalog.scan()
        self.assertEqual(first["indexed"], 1, first)
        self.assertEqual(len(first["warnings"]), 3)
        one, = self.catalog.search("摘要 train_model", source_type="jupyter")["items"]
        self.assertEqual(one["title"], "模型摘要")
        self.assertIn("训练笔记", one["summary"])
        for unwanted in ("输出污染", "秘密附件", "代码正文", "base64", "ZGF0YQ", "A" * 100):
            self.assertNotIn(unwanted, compact(one))
            self.assertEqual(self.catalog.search(unwanted)["items"], [])
        again = self.catalog.scan(source_id=source["id"])
        self.assertEqual((again["indexed"], again["skipped"]), (0, 1))
        notebook.write_text(compact({"cells": [dict(cell_type="markdown", source="# 新模型")]}),
                            encoding="utf-8")
        self.assertEqual(self.catalog.scan()["indexed"], 1)
        self.assertFalse(self.catalog.search("train_model")["items"])
        self.assertEqual(self.catalog.scan(rebuild=True)["indexed"], 1)
        self.assertEqual(len(self.catalog.search("新模型")["items"]), 1)
        notebook.unlink()
        self.assertEqual(self.catalog.scan()["removed"], 1)
        self.assertEqual(self.catalog.search()["items"], [])

    def test_docs_office_whitelist_and_links(self):
        docs = self.folder("工程/docs/设计")
        for relative in ("README", "README.zh.md", "docs/设计/a.rst", "docs/设计/b.txt",
                         "docs/计划.md", "docs/跳过.py", "额外.md", "docs/~$锁.md",
                         "docs/.git/a.md", "docs/.venv/b.txt", "docs/.memhub/c.rst"):
            file = self.root / "工程" / relative
            file.parent.mkdir(exist_ok=True)
            file.write_text("说明 " + relative, encoding="utf-8")
        office = self.folder("办公/报表")
        for ext in ("pdf", "doc", "ppt", "xls", "csv", "md", "txt", "exe"):
            (office / ("资料." + ext)).write_text("不读取正文", encoding="utf-8")
        (office / "~$锁.docx").touch()
        for ext in ("docx", "pptx", "xlsx"):
            with zipfile.ZipFile(office / ("总结." + ext), "w") as z:
                z.writestr("docProps/core.xml", '<core xmlns:dc="urn:dc"><dc:title>季度总结</dc:title>'
                           '<dc:creator>张三</dc:creator></core>')
                z.writestr("word/document.xml", "不读取正文")
        outside = self.folder("外部/深层")
        (outside / "越界.md").touch()
        for path in (office, docs):
            self.junction(path / "跳转", outside.parent)
            self.invalid(self.catalog.add_source, "office_folder", path=path / "跳转" / "深层")
            os.link(outside / "越界.md", path / "硬链接.md")
        self.catalog.add_source("project_docs", path=self.root / "工程")
        source = self.catalog.add_source("office_folder", path=office.parent)
        result = self.catalog.scan()
        self.assertEqual(len(self.catalog.search(source_type="project_docs")["items"]), 5, result)
        self.assertEqual(len(self.catalog.search(source_id=source["id"])["items"]), 10)
        self.assertFalse(self.catalog.search("越界")["items"])
        self.assertFalse(self.catalog.search("不读取正文")["items"])
        rows = self.catalog.search("季度总结 张三")["items"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["metadata"]["creator"], "张三")
        self.assertEqual(rows[0]["metadata"]["folder"], "报表")

    def test_notebook_skips_decoding_outputs_and_attachments(self):
        folder = self.folder("复杂笔记")
        deep = '[{"text":"输出污染 } ]","number":' + "8" * 5000 + "}]"
        # 输出中的超长整数超过默认解码限制，source 字符串内含 JSON 字面量。
        text = ('{"cells":[{"cell_type":"markdown","source":"# 有效标题\\n示例 \\"outputs\\": [1]",'
                '"attachments":{"x":' + deep + '}},{"cell_type":"code","outputs":' + deep +
                ',"source":"class ValidModel: pass"}]}')
        (folder / "摘要.ipynb").write_text(text, encoding="utf-8")
        self.catalog.add_source("jupyter", path=folder)
        self.assertEqual(self.catalog.scan()["warnings"], [])
        one, = self.catalog.search("ValidModel")["items"]
        self.assertIn('"outputs": [1]', one["summary"])
        self.assertNotIn("输出污染", compact(one))

    def test_removed_single_export_and_damaged_replacement(self):
        export = self.root / "快照.json"
        export.write_text('[{"title":"文献快照"}]', encoding="utf-8")
        self.catalog.add_source("zotero", path=export)
        self.assertEqual(self.catalog.scan()["indexed"], 1)
        export.unlink()
        self.assertEqual(self.catalog.scan()["removed"], 1)
        self.assertFalse(self.catalog.search("文献快照")["items"])
        notebook = self.folder("笔记") / "笔记.ipynb"
        notebook.write_text('{"cells":[{"cell_type":"markdown","source":"历史摘要"}]}', encoding="utf-8")
        source = self.catalog.add_source("jupyter", path=notebook.parent)
        self.assertEqual(self.catalog.scan(source_id=source["id"])["indexed"], 1)
        notebook.write_text("{", encoding="utf-8")
        self.assertTrue(self.catalog.scan(source_id=source["id"])["warnings"])
        self.assertFalse(self.catalog.search("历史摘要")["items"])

    def test_ooxml_bounded_xml(self):
        folder = self.folder("office")
        for name, text in (("dtd", '<!DOCTYPE a [<!ENTITY e "禁止实体">]><a><title>&e;</title></a>'.encode("utf-16")),
                           ("zip", b"<a><title>" + b"X" * 1024**2 + b"</title></a>")):
            with zipfile.ZipFile(folder / (name + ".docx"), "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("docProps/core.xml", text)
        self.catalog.add_source("office_folder", path=folder)
        self.assertEqual(len(self.catalog.scan()["warnings"]), 2)
        self.assertFalse(self.catalog.search("禁止实体")["items"])

    def test_zotero_api_and_url_validation(self):
        url = "http://127.0.0.1:23119/api/users/0/items?limit=5"
        calls = []

        def opener(address, *, timeout):
            calls.append(address)
            self.assertLessEqual(timeout, 5)
            return io.BytesIO(compact([{"key": "X", "data": {"title": "离线论文", "date": "2026"}}]).encode())

        catalog = Catalog(self.root, http_opener=opener)
        for bad in ("https://localhost:7/api", "http://localhost/api", "http://localhost:7@remote/api",
                    "http://127.0.0.1:7.evil/api", "http://example.com:7/api", "http://localhost:0/api",
                    "http://user:secret@localhost:7/api", "http://localhost:80\\@evil/api", "file:///x",
                    "http://localhost:7/api?key=secret", "http://localhost:7/api?access%5Ftoken=secret"):
            self.invalid(catalog.add_source, "zotero", api_url=bad)
        self.assertFalse(self.data.exists())
        self.invalid(catalog.add_source, "jupyter", api_url=url)
        for address in (url, url.replace("127.0.0.1", "localhost")):
            source = catalog.add_source("zotero", api_url=address)
            self.assertEqual(catalog.scan(source_id=source["id"])["indexed"], 1)
        self.assertEqual(calls, [url, url.replace("127.0.0.1", "localhost")])
        self.assertEqual(len(catalog.search("离线论文")["items"]), 2)

    def test_zotero_backup_json_never_opens_live(self):
        folder = self.folder("Zotero # %")
        live = folder / "zotero.sqlite"
        live.write_bytes(b"never touch")
        self.invalid(self.catalog.add_source, "zotero", path=live)
        backup = folder / "zotero.sqlite.bak"
        with closing(sqlite3.connect(backup)) as conn:
            conn.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE items(itemID INTEGER PRIMARY KEY, key TEXT);
                CREATE TABLE fields(fieldID INTEGER PRIMARY KEY, fieldName TEXT);
                CREATE TABLE itemDataValues(valueID INTEGER PRIMARY KEY, value TEXT);
                CREATE TABLE itemData(itemID INTEGER,fieldID INTEGER,valueID INTEGER);
                INSERT INTO items VALUES(1,'ABC');
                INSERT INTO fields VALUES(1,'title');
                INSERT INTO itemDataValues VALUES(1,'备份文献');
                INSERT INTO itemData VALUES(1,1,1);
            """)
        export = folder / "导出.json"
        export.write_text(compact([{"title": "第一篇", "author": [{"family": "张", "given": "三"}]},
                                   {"title": "第二篇"}]), encoding="utf-8")
        original = {p.name: p.read_bytes() for p in folder.iterdir()}
        connect, opening = sqlite3.connect, io.open

        def guarded_connect(path, *args, **kwargs):
            if "zotero.sqlite" in str(path):
                self.assertEqual(path, backup.as_uri() + "?mode=ro&immutable=1")
                with self.assertRaises(PermissionError):
                    backup.rename(folder / "被替换")
            return connect(path, *args, **kwargs)

        def guarded_open(path, *args, **kwargs):
            self.assertNotEqual(path, live)
            return opening(path, *args, **kwargs)

        self.catalog.add_source("zotero", path=folder)
        handle = _winapi.CreateFile(str(live), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            with patch("sqlite3.connect", guarded_connect), patch("io.open", guarded_open):
                result = self.catalog.scan()
                self.assertEqual(result["indexed"], 3, result)
                self.assertFalse(result["warnings"])
                self.assertEqual(self.catalog.scan()["skipped"], 2)
        finally:
            _winapi.CloseHandle(handle)
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, original)
        self.assertEqual(len(self.catalog.search("备份文献")["items"]), 1)
        export.write_text(compact({"items": [{"data": {"title": "新文献"}}]}), encoding="utf-8")
        self.catalog.scan()
        self.assertEqual({i["title"] for i in self.catalog.search()["items"]}, {"新文献", "备份文献"})


class InboxTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.desktop = self.folder("模拟桌面")
        self.target = self.folder("收藏")
        self.file = self.desktop / "简报.pdf"
        self.file.write_bytes(b"original")

    def scan(self):
        return scan_desktop_inbox(self.root, desktop_dir=self.desktop, rules={"default": str(self.target)})

    def move(self, file=None, **changes):
        file = file or self.file
        info = file.stat()
        return dict(confirmed=True, src_path=str(file), dst_dir=str(self.target), expected_size=info.st_size,
                    expected_mtime_ns=info.st_mtime_ns, on_conflict="rename") | changes

    def apply(self, *moves, **kwargs):
        return apply_inbox_moves(self.root, list(moves), desktop_dir=self.desktop, **kwargs)

    def undo(self, batch, **kwargs):
        return undo_inbox_batch(self.root, batch, desktop_dir=self.desktop, **kwargs)

    def test_cannot_move_into_program_or_another_fixture(self):
        program = runtime(self.root).install_root / "memhub"
        program.mkdir(parents=True)
        other = Path(self.enterContext(isolated()))
        checkout = self.folder("工作树/docs")
        (checkout.parent / ".git").touch()
        for target in (program, other, self.folder("integrations/片段"), checkout):
            with self.subTest(target=target):
                self.assertEqual(self.apply(self.move(dst_dir=str(target)))["failed"], 1)
                self.assertEqual(list(target.iterdir()), [])
                self.assertEqual(self.file.read_bytes(), b"original")
        self.invalid(scan_desktop_inbox, self.root, desktop_dir=other)

    def test_normal_mode_locks_desktop_and_protects_entire_data_root(self):
        paths = Runtime(self.folder("安装"), self.folder("用户"))
        targets = [self.folder("安装/memhub"), self.folder("用户/data/staging"),
                   self.folder("用户/插件资源")]
        self.invalid(scan_desktop_inbox, paths, desktop_dir=self.desktop)

        def fake_lookup(_hwnd, _id, _token, _flags, buffer):
            buffer.value = str(self.desktop)
            return 0

        with patch("ctypes.windll.shell32.SHGetFolderPathW", side_effect=fake_lookup), patch.dict(os.environ):
            os.environ.pop("MEMHUB_TEST_HOST")
            result = apply_inbox_moves(paths, [self.move(dst_dir=str(d)) for d in targets])
        self.assertEqual(result["failed"], len(targets))
        self.assertEqual(self.file.read_bytes(), b"original")
        self.assertTrue((paths.user_root / "data/catalog.sqlite3").is_file())
        self.assertTrue(all(not list(folder.iterdir()) for folder in targets))

    def test_source_pinned_until_rename_or_cross_volume_delete(self):
        def probe(src, dst):
            with self.assertRaises(PermissionError):
                src.rename(src.with_suffix(".other"))
            with self.assertRaises(PermissionError):
                src.unlink()
            raise OSError(errno.EXDEV, "不同卷")

        result = self.apply(self.move(), move_op=probe)
        self.assertEqual(result["moved"], 1, result)
        self.assertEqual(self.undo(result["batch_id"], move_op=probe)["undone"], 1)
        self.assertEqual(self.file.read_bytes(), b"original")

    def test_running_batch_rejects_undo_before_last_item(self):
        second = self.desktop / "最后.txt"
        second.write_bytes(b"second")
        paused, resume = Event(), Event()

        def pause(src, dst):
            if src == second:
                paused.set()
                if not resume.wait(6):
                    raise AssertionError("撤销未在批次运行中返回")

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.apply, self.move(), self.move(second), move_op=pause)
            try:
                self.assertTrue(paused.wait(5))
                logs = inbox_history(self.root)["items"]
                self.assertEqual([r["status"] for r in logs], ["pending", "moved"])
                batch = logs[0]["batch_id"]
                with self.assertRaisesRegex(HubError, "移动批次尚未完成，请稍后撤销") as error:
                    self.undo(batch)
                self.assertEqual(error.exception.code, "CONFLICT_PENDING")
                self.assertFalse(self.file.exists())
            finally:
                resume.set()
            self.assertEqual(future.result()["moved"], 2)
        self.assertEqual(self.undo(batch)["undone"], 2)

    def test_legacy_v1_batch_backfilled_only_on_write(self):
        batch = self.apply(self.move())["batch_id"]
        with self.catalog.write() as conn:
            conn.execute("DROP TABLE inbox_batch")
            conn.execute("ALTER TABLE inbox_move_log DROP COLUMN intent_id")
        self.assertEqual(inbox_history(self.root)["items"][0]["batch_id"], batch)
        with self.catalog.read_strict() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_schema WHERE name='inbox_batch'").fetchone())
        # v1 旧日志仅有摘要，不能证明当前文件仍是原件。仍须在首次写入补齐批次。
        result = self.undo(batch)
        self.assertEqual((result["undone"], result["failed"]), (0, 1))
        self.assertIn("身份", result["items"][0]["error"])
        with self.catalog.read_strict() as conn:
            row = conn.execute("SELECT status FROM inbox_batch WHERE batch_id=?", (batch,)).fetchone()
            self.assertEqual(row["status"], "completed")
        self.assertFalse(self.file.exists())
        self.assertEqual((self.target / self.file.name).read_bytes(), b"original")

    def test_intent_commit_failure_prevents_move_and_undo(self):
        with self.catalog.write() as conn:
            conn.execute("""CREATE TRIGGER stop_intent BEFORE INSERT ON inbox_move_log
                WHEN new.status='pending' BEGIN SELECT RAISE(ABORT,'pending'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "pending"):
            self.apply(self.move())
        self.assertEqual(self.file.read_bytes(), b"original")
        self.assertEqual(list(self.target.iterdir()), [])
        with self.catalog.write() as conn:
            conn.execute("DROP TRIGGER stop_intent")
            conn.execute("""CREATE TRIGGER stop_undo BEFORE UPDATE ON inbox_move_log
                WHEN new.status='undoing' BEGIN SELECT RAISE(ABORT,'undoing'); END""")
        batch = self.apply(self.move())["batch_id"]
        with self.assertRaisesRegex(sqlite3.IntegrityError, "undoing"):
            self.undo(batch)
        self.assertFalse(self.file.exists())
        self.assertEqual(inbox_history(self.root)["items"][0]["status"], "moved")
        self.assertEqual((self.target / self.file.name).read_bytes(), b"original")

    def test_interrupted_before_undo_retries_once_across_threads(self):
        batch = self.apply(self.move())["batch_id"]

        def stop(src, dest):
            log, = inbox_history(self.root)["items"]
            self.assertEqual(log["status"], "undoing")
            self.assertEqual(Path(log["restored_path"]), self.file)
            raise RuntimeError("撤销中断")

        with self.assertRaisesRegex(RuntimeError, "撤销中断"):
            self.undo(batch, move_op=stop)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.undo, [batch, batch]))
        self.assertCountEqual([r["undone"] for r in results], [0, 1])
        self.assertEqual(self.file.read_bytes(), b"original")

    def test_interrupted_final_updates_reconcile_actual_renames_once(self):
        (self.target / self.file.name).write_bytes(b"keep")
        with self.catalog.write() as conn:
            conn.execute("""CREATE TRIGGER interrupt BEFORE UPDATE ON inbox_move_log
                WHEN new.status IN ('moved','undone') BEGIN SELECT RAISE(ABORT,'interrupt'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupt"):
            self.apply(self.move())
        log, = inbox_history(self.root)["items"]
        batch = log["batch_id"]
        self.assertEqual(log["status"], "pending")
        self.assertEqual(Path(log["dst_path"]), self.target / "简报 (1).pdf")
        self.assertEqual(log["sha256"], hashlib.sha256(b"original").hexdigest())
        with self.catalog.read_strict() as conn:
            row = conn.execute("SELECT * FROM inbox_batch WHERE batch_id=?", (batch,)).fetchone()
            self.assertEqual(row["status"], "completed")
            self.assertTrue(row["finished_at"])
        self.assertFalse(self.file.exists())
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupt"):
            self.undo(batch)
        self.assertEqual(inbox_history(self.root)["items"][0]["status"], "undoing")
        self.assertEqual(self.file.read_bytes(), b"original")
        with self.catalog.write() as conn:
            conn.execute("DROP TRIGGER interrupt")
        self.assertEqual(self.undo(batch)["undone"], 1)
        self.assertEqual(self.undo(batch)["undone"], 0)
        self.assertEqual(inbox_history(self.root)["items"][0]["status"], "undone")
        self.assertEqual((self.target / self.file.name).read_bytes(), b"keep")

    def test_cross_volume_undo_reconciles_renamed_copy_without_repeating(self):
        def exdev(src, dst):
            raise OSError(errno.EXDEV, "不同卷")

        batch = self.apply(self.move(), move_op=exdev)["batch_id"]
        self.file.write_bytes(b"keep")
        with self.catalog.write() as conn:
            conn.execute("""CREATE TRIGGER stop_final BEFORE UPDATE ON inbox_move_log
                WHEN new.status='undone' BEGIN SELECT RAISE(ABORT,'stop'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stop"):
            self.undo(batch, on_conflict="rename", move_op=exdev)
        log, = inbox_history(self.root)["items"]
        restored = self.desktop / "简报 (1).pdf"
        self.assertEqual((log["status"], Path(log["restored_path"])), ("undoing", restored))
        with self.catalog.write() as conn:
            conn.execute("DROP TRIGGER stop_final")
        self.assertEqual(self.undo(batch)["undone"], 1)
        self.assertEqual(self.undo(batch)["undone"], 0)
        self.assertEqual(self.file.read_bytes(), b"keep")
        self.assertEqual(restored.read_bytes(), b"original")
        self.assertEqual(set(self.desktop.iterdir()), {self.file, restored})

    def test_interrupted_before_move_cannot_claim_another_file(self):
        def interrupt(src, dst):
            raise RuntimeError("中断")

        with self.assertRaisesRegex(RuntimeError, "中断"):
            self.apply(self.move(), move_op=interrupt)
        log, = inbox_history(self.root)["items"]
        self.assertEqual(log["status"], "pending")
        self.file.rename(self.root / "另存")
        other = self.target / self.file.name
        other.write_bytes(b"original")
        for _ in range(2):
            self.assertEqual(self.undo(log["batch_id"])["failed"], 1)
            self.assertEqual(other.read_bytes(), b"original")
            self.assertFalse(self.file.exists())
        self.assertEqual(inbox_history(self.root)["items"][0]["status"], "pending")

    def test_undo_when_project_or_cloud_under_desktop(self):
        nested = self.folder("模拟桌面/MemHub")
        cloud = self.folder("模拟桌面/云盘")
        LocalState(nested).update(cloud_dir=str(cloud))
        result = apply_inbox_moves(nested, [self.move()], desktop_dir=self.desktop)
        self.assertEqual(result["moved"], 1)
        undo = undo_inbox_batch(nested, result["batch_id"], desktop_dir=self.desktop)
        self.assertEqual(undo["undone"], 1, undo)
        self.assertEqual(self.file.read_bytes(), b"original")

    def test_invalid_restore_location_rejected_before_move(self):
        for name in ("data", "views", ".git", "cloud"):
            with self.subTest(name=name):
                self.desktop = self.folder(name + "/桌面")
                self.file = self.desktop / "保留.txt"
                self.file.touch()
                LocalState(self.root).update(cloud_dir=str(self.root / "cloud"))
                self.assertEqual(self.apply(self.move())["failed"], 1)
                self.assertTrue(self.file.exists())

    def test_restore_must_not_take_reserved_directory_name(self):
        # 云盘目录暂时不存在时，改名恢复也不能占用其路径。
        batch = self.apply(self.move())["batch_id"]
        self.file.write_bytes(b"keep")
        reserved = self.desktop / "简报 (1).pdf"
        LocalState(self.root).update(cloud_dir=str(reserved))
        self.assertEqual(self.undo(batch, on_conflict="rename")["failed"], 1)
        self.assertFalse(reserved.exists())
        self.assertEqual(self.file.read_bytes(), b"keep")
        self.assertEqual((self.target / self.file.name).read_bytes(), b"original")

    def test_readonly_filter_and_explicit_confirmation(self):
        for name in ("desktop.INI", "快捷.LNK", "~$锁.docx", "隐藏", "系统"):
            (self.desktop / name).touch()
        for name, mask in (("隐藏", 2), ("系统", 4)):
            self.assertTrue(ctypes.windll.kernel32.SetFileAttributesW(str(self.desktop / name), mask))
        self.folder("模拟桌面/子目录")
        self.junction(self.desktop / "目录联接", self.target)
        (self.target / "来自外部").touch()
        os.link(self.target / "来自外部", self.desktop / "链接")
        (self.target / self.file.name).write_bytes(b"other")
        before = {p: p.stat().st_mtime_ns for p in self.desktop.iterdir()}
        paths = runtime(self.root)
        self.assertEqual(resolve_desktop_dir(self.desktop, paths=paths), self.desktop)
        self.invalid(resolve_desktop_dir, self.desktop / "目录联接", paths=paths)
        item, = self.scan()["items"]
        self.assertEqual(Path(item["src_path"]), self.file)
        self.assertEqual(item["sha256"], hashlib.sha256(b"original").hexdigest())
        self.assertTrue(item["category"])
        self.assertTrue(item["conflict"])
        self.assertFalse(item["occupied"])
        self.assertEqual(inbox_history(self.root)["items"], [])
        self.assertEqual(self.apply(self.move(confirmed=False), self.move(confirmed=1))["moved"], 0)
        self.assertFalse(self.data.exists())
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.desktop.iterdir()})

    def test_rename_skip_undo_and_rebuild(self):
        occupied = self.target / self.file.name
        occupied.write_bytes(b"other")
        (self.target / "简报 (1).pdf").write_bytes(b"other1")
        self.assertEqual(self.apply(self.move(on_conflict="skip"))["skipped"], 1)
        self.assertEqual(self.file.read_bytes(), b"original")
        result = self.apply(self.move())
        self.assertEqual(result["moved"], 1, result)
        dest = self.target / "简报 (2).pdf"
        self.assertFalse(self.file.exists())
        self.assertEqual(dest.read_bytes(), b"original")
        self.assertEqual(occupied.read_bytes(), b"other")
        self.catalog.scan(rebuild=True)
        first, second = inbox_history(self.root)["items"]
        self.assertEqual((first["status"], second["status"]), ("moved", "skipped"))
        self.assertEqual(first["sha256"], hashlib.sha256(b"original").hexdigest())
        self.assertEqual(Path(first["dst_path"]), dest)
        batch = result["batch_id"]
        dest.write_bytes(b"tampered")
        error = self.undo(batch)
        self.assertIn("sha256", error["items"][0]["error"].lower())
        self.assertEqual(dest.read_bytes(), b"tampered")
        dest.write_bytes(b"original")
        self.file.write_bytes(b"new")
        self.assertEqual(self.undo(batch)["failed"], 1)
        self.assertTrue(dest.exists())
        self.assertEqual(self.undo(batch, on_conflict="rename")["undone"], 1)
        self.assertEqual(self.file.read_bytes(), b"new")
        self.assertEqual((self.desktop / "简报 (1).pdf").read_bytes(), b"original")
        log = inbox_history(self.root)["items"][0]
        self.assertEqual(log["status"], "undone")
        self.assertTrue(log["undone_at"])
        self.assertEqual(self.undo(batch)["undone"], 0)

    def test_boundaries_and_stale_confirmations(self):
        outside = self.root / "越界.md"
        outside.touch()
        self.junction(self.root / "转向", self.target)
        cloud = self.folder("云盘")
        LocalState(self.root).update(cloud_dir=str(cloud))
        dirs = [self.data, self.folder("views/sub"), self.folder(".git"), self.root, self.desktop,
                cloud, self.root / "转向", self.root / "不存在", "G:\\inbox"]
        moves = [self.move(dst_dir=str(directory)) for directory in dirs]
        moves.extend([self.move(outside), self.move(expected_size=1), self.move(expected_mtime_ns=0),
                      self.move(src_path=str(self.desktop / ".." / outside.name)), self.move(sha256="0" * 64)])
        result = self.apply(*moves)
        self.assertEqual(result["failed"], len(moves), result)
        self.assertEqual(self.file.read_bytes(), b"original")
        self.assertTrue(outside.exists())
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(len(inbox_history(self.root)["items"]), len(moves))

    def test_cross_volume_sha256_fsync_and_reverse_undo(self):
        second = self.desktop / "文件.txt"
        second.write_bytes(b"another")
        attempts = []

        def exdev(src, dst):
            attempts.append(src.name)
            raise OSError(errno.EXDEV, "不同卷")

        with patch("os.fsync", wraps=os.fsync) as flush:
            result = self.apply(self.move(), self.move(second), move_op=exdev)
            self.assertEqual(result["moved"], 2, result)
            self.assertFalse(self.file.exists())
            self.assertEqual((self.target / self.file.name).read_bytes(), b"original")
            log, = [r for r in inbox_history(self.root)["items"] if r["seq"] == 1]
            self.assertEqual(log["sha256"], hashlib.sha256(b"original").hexdigest())
            self.assertEqual(self.undo(result["batch_id"], move_op=exdev)["undone"], 2)
            self.assertGreaterEqual(flush.call_count, 4)
        self.assertEqual(attempts, [self.file.name, second.name, second.name, self.file.name])
        self.assertEqual(self.file.read_bytes(), b"original")
        self.assertEqual(second.read_bytes(), b"another")
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(set(self.desktop.iterdir()), {self.file, second})

    def test_cross_volume_bad_copy_and_delete_rollback(self):
        def exdev(src, dst):
            raise OSError(errno.EXDEV, "不同卷")

        with patch("shutil.copyfileobj", lambda src, out, **kwargs: out.write(b"modified")):
            bad = self.apply(self.move(), move_op=exdev)
        self.assertIn("sha256", bad["items"][0]["error"].lower())
        self.assertEqual(list(self.target.iterdir()), [])
        delete = inbox._delete_handle
        published = self.target / self.file.name

        def fail_source(stream):
            if os.path.samestat(os.fstat(stream.fileno()), self.file.stat()):
                self.assertTrue(published.exists())
                raise PermissionError("禁止删除源")
            delete(stream)

        with patch.object(inbox, "_delete_handle", fail_source):
            failure = self.apply(self.move(), move_op=exdev)
        self.assertEqual(failure["failed"], 1, failure)
        self.assertIn("禁止删除源", inbox_history(self.root)["items"][0]["error"])
        self.assertEqual(self.file.read_bytes(), b"original")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_exclusive_windows_handle_does_not_abort_batch(self):
        move = self.move()
        second = self.desktop / "继续.txt"
        second.write_bytes(b"ok")
        handle = _winapi.CreateFile(str(self.file), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            locked, = [i for i in self.scan()["items"] if Path(i["src_path"]) == self.file]
            self.assertTrue(locked["occupied"], locked)
            result = self.apply(move, self.move(second))
            self.assertEqual((result["failed"], result["moved"]), (1, 1), result)
            self.assertIn("占用", result["items"][0]["error"])
        finally:
            _winapi.CloseHandle(handle)
        self.assertEqual(self.file.read_bytes(), b"original")
        destination = self.target / second.name
        self.assertEqual(list(self.target.iterdir()), [destination])
        handle = _winapi.CreateFile(str(destination), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            self.assertEqual(self.undo(result["batch_id"])["failed"], 1)
        finally:
            _winapi.CloseHandle(handle)
        self.assertEqual(self.undo(result["batch_id"])["undone"], 1)
        self.assertEqual(second.read_bytes(), b"ok")

    def test_cross_volume_rollback_pins_copy_and_never_unlinks_by_name(self):
        def exdev(src, dst):
            raise OSError(errno.EXDEV, "不同卷")

        delete = inbox._delete_handle
        dest = self.target / self.file.name
        attempts = []

        def replace_when_deleting(stream):
            attempts.append(os.fstat(stream.fileno()).st_ino)
            with self.assertRaises(PermissionError):
                dest.rename(self.target / "已被移走.pdf")
            if len(attempts) == 1:
                raise PermissionError("删除源失败")
            self.assertEqual(dest.stat().st_ino, attempts[-1])
            delete(stream)

        with patch.object(inbox, "_delete_handle", replace_when_deleting), \
                patch.object(Path, "unlink", side_effect=AssertionError("禁止按路径删除")):
            result = self.apply(self.move(), move_op=exdev)
        self.assertEqual(len(set(attempts)), 2)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.file.read_bytes(), b"original")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_undo_rejects_replaced_directory(self):
        batch = self.apply(self.move())["batch_id"]
        original = self.target.rename(self.root / "原收藏")
        self.junction(self.target, original)
        self.assertEqual(self.undo(batch)["failed"], 1)
        self.assertFalse(self.file.exists())
        self.assertEqual((original / self.file.name).read_bytes(), b"original")


class CliTests(IsolatedCase):
    def cli(self, *args, error=False):
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, *args, "--json"],
                                env=environment(self.root), cwd=self.root, capture_output=True,
                                encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 2 if error else 0, result.stderr)
        return json.loads(result.stderr if error else result.stdout)

    def test_bad_source_never_creates_catalog(self):
        for args in (("remove-source", "missing"), ("scan", "--source-id", "missing")):
            with self.subTest(args=args):
                error = self.cli("catalog", *args, error=True)
                self.assertEqual(error["error"]["code"], "INVALID_ARGUMENT")
                self.assertFalse(self.data.exists())

    def test_catalog_and_inbox_subprocess(self):
        desktop, office = self.folder("模拟桌面"), self.folder("办公")
        file = desktop / "接力.pdf"
        file.write_bytes(b"cli")
        self.assertEqual(self.cli("catalog", "sources")["sources"], [])
        self.assertEqual(self.cli("catalog", "search", "接力")["items"], [])
        self.assertEqual(self.cli("inbox", "history")["items"], [])
        item, = self.cli("inbox", "scan", "--desktop-dir", desktop)["items"]
        self.assertFalse(self.data.exists())
        source = self.cli("catalog", "add-source", "office_folder", "--path", office, "--label", "办公资料")
        self.assertEqual(self.cli("catalog", "sources")["sources"], [source])
        move = dict(src_path=item["src_path"], expected_mtime_ns=item["mtime_ns"], expected_size=item["file_size"],
                    sha256=item["sha256"], confirmed=True, dst_dir=str(office))
        batch = apply_inbox_moves(self.root, [move], desktop_dir=desktop)["batch_id"]
        self.assertEqual(self.cli("catalog", "scan", "--source-id", source["id"], "--rebuild")["indexed"], 1)
        hit, = self.cli("catalog", "search", "接力", "--type", "office_folder", "--limit", "1")["items"]
        self.assertEqual(Path(hit["path"]), office / file.name)
        self.assertEqual(self.cli("inbox", "history", "--limit", "1")["items"][0]["batch_id"], batch)
        self.assertEqual(self.cli("inbox", "undo", batch, "--desktop-dir", desktop)["undone"], 1)
        self.assertEqual(file.read_bytes(), b"cli")
        self.assertEqual(self.cli("catalog", "scan")["removed"], 1)
        self.cli("catalog", "remove-source", source["id"])
        self.assertEqual(self.cli("catalog", "sources")["sources"], [])
        bad = self.cli("catalog", "add-source", "zotero", "--api-url", "http://external:8080/api", error=True)
        self.assertEqual(bad["error"]["code"], "INVALID_ARGUMENT")
        self.assertFalse((self.data / "hub.sqlite3").exists())
        self.assertFalse((self.data / "write.lock").exists())
