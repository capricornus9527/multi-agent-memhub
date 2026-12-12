import concurrent.futures
import sqlite3
from pathlib import Path
from unittest.mock import patch

from memhub.db import file_lock
from memhub.models import HubError, now
from memhub.service import Service
from tests.common import HubCase


class StorageTests(HubCase):
    def test_v2_in_place_upgrade_keeps_pending_version(self):
        # 在临时库还原上版结构，保留一条未导出的真实版本，验证就地升级和重复启动。
        old = Service(self.root / "v2", initialize=False)
        old.db.directory.mkdir(parents=True)
        ddl = Path(__file__).parents[1].joinpath("memhub/schema.sql").read_text(encoding="utf-8")
        with old.db.write() as conn:
            conn.executescript(ddl)
            conn.execute("ALTER TABLE md_intent DROP COLUMN resolution")
            conn.execute("ALTER TABLE md_intent DROP COLUMN conflict_id")
            conn.execute("ALTER TABLE md_outbox DROP COLUMN failures")
            conn.execute("PRAGMA user_version=2")
            conn.execute("INSERT INTO memory VALUES(?, '旧库', 'fact', NULL, ?)", ("a" * 32, now()))
            conn.execute("""INSERT INTO version(mid,rev,title,body,tags_json,importance,actor,reason,created_at)
                            VALUES(?,1,'旧标题','待导出','[]',0.5,'user','',?)""", ("a" * 32, now()))
            conn.execute("INSERT INTO md_outbox VALUES(?,1)", ("a" * 32,))
        hub = Service(old.root)
        hub.db.initialize()
        with hub.db.write() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(tuple(conn.execute("SELECT vid,failures FROM md_outbox").fetchone()), (1, 0))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "blank scope or slot"):
                conn.execute("UPDATE memory SET scope=?", ("\u2003",))
        self.assertEqual(hub.sync(limit=1)["pending"], 0)
        self.assertEqual(hub.timeline(scope="旧库")["items"][0]["body"], "待导出")

    def test_sql_rejects_all_python_whitespace(self):
        whitespace = [chr(i) for i in range(0x3100) if chr(i).isspace()]
        with self.hub.db.write() as conn:
            for field in ("scope", "slot"):
                for i, blank in enumerate(whitespace):
                    args = dict(scope="项目", slot="存储", mid=f"{field}-{i}")
                    args[field] = " " + blank + "\t"
                    with self.subTest(field=field, char=ascii(blank)), self.assertRaises(sqlite3.IntegrityError):
                        conn.execute("INSERT INTO memory VALUES(:mid,:scope,'fact',:slot,'time')", args)

    def test_verify_checks_both_index_contents(self):
        self.hub.record("项目", "fact", "HTTPServer2", "中文正文", sync=False)
        for table, column in (("fts_terms", "terms"), ("fts_terms", "singles"),
                              ("fts_terms", "identifiers"), ("fts_tri", "raw")):
            with self.subTest(table=table, column=column):
                with self.hub.db.write() as conn:
                    conn.execute(f"UPDATE {table} SET {column}='corrupt' WHERE rowid=1")
                report = self.hub.verify()
                self.assertFalse(report["ok"])
                self.assertEqual(report["index_differences"][table], 0)
                self.assertEqual(report["index_content_differences"][table], 1)
                self.hub.rebuild_index()
                self.assertTrue(self.hub.verify()["ok"])

    def test_connection_lifetime_and_read_only_uri(self):
        db = self.hub.db
        uri = db.path.as_uri()
        self.assertIn("%23%25", uri)
        self.assertTrue(uri.isascii())
        with db.write() as c:
            self.assertIs(c.autocommit, True)
            self.assertTrue(c.in_transaction)
            for key, value in dict(journal_mode="wal", synchronous=2, recursive_triggers=1,
                                   foreign_keys=1, busy_timeout=3000, wal_autocheckpoint=0).items():
                self.assertEqual(c.execute("PRAGMA " + key).fetchone()[0], value)
            with self.assertRaises(HubError) as held, file_lock(db.lock, timeout=.01):
                self.fail("写连接未独占文件锁")
            self.assertEqual(held.exception.code, "LOCK_TIMEOUT")
        with self.assertRaises(sqlite3.ProgrammingError):
            c.execute("SELECT 1")
        with db.read() as ro:
            self.assertEqual(ro.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(ro.execute("SELECT count(*) FROM memory").fetchone()[0], 0)
            with self.assertRaises(sqlite3.OperationalError):
                ro.execute("DELETE FROM memory")

    def test_raw_sql_version_chain(self):
        first = self.hub.record("项目", "fact", "根节点", "根", sync=False)
        other = self.hub.record("项目", "fact", "其他链", "另一条", sync=False)
        mid, parent = first["mid"], first["vid"]
        second = self.hub.supersede(mid, parent, body="下一版", sync=False)
        insert = """INSERT INTO version(vid,mid,rev,supersedes,title,body,tags_json,importance,
                                         actor,reason,created_at)
                    VALUES(?,?,?,?, '测试', '正文', '[]', ?, 'test', '', ?)"""
        with self.hub.db.write() as conn:
            for label, rev, prev, importance in [
                ("自引用", 3, 99, .5), ("跨链", 2, other["vid"], .5),
                ("跳版", 4, second["vid"], .5), ("重复父版", 2, parent, .5),
                ("父版缺失", 3, 9999, .5), ("非首版无父", 3, None, .5),
                ("首版有父", 1, second["vid"], .5), ("非正版本", 0, None, .5),
                ("权重过高", 3, second["vid"], 1.1), ("权重过低", 3, second["vid"], -.1)
            ]:
                with self.subTest(case=label), self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(insert, (99, mid, rev, prev, importance, now()))
            for sql in ["UPDATE version SET body='篡改' WHERE vid=3", "DELETE FROM version WHERE vid=3",
                        "INSERT OR REPLACE INTO version SELECT * FROM version WHERE vid=3"]:
                with self.subTest(sql=sql), self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                    conn.execute(sql)
        self.assertTrue(self.hub.verify()["ok"])
        self.assertEqual([x["body"] for x in self.hub.timeline(mid=mid)["items"]], ["下一版", "根"])

    def test_application_and_schema_both_reject_bad_slots(self):
        for kind in ("decision", "preference", "handoff", "bad"):
            for slot in (None, "", " \t　"):
                with self.subTest(kind=kind, slot=slot):
                    with self.assertRaises(HubError):
                        self.hub.record("项目", kind, "a", "", slot=slot, sync=False)
                    with self.hub.db.write() as conn, self.assertRaises(sqlite3.IntegrityError):
                        conn.execute("INSERT INTO memory VALUES(?,?,?,?,?)",
                                     ("1" * 32, "项目", kind, slot, now()))
        for kind in ("fact", "pitfall"):
            for _ in range(2):
                self.hub.record("项目", kind, "相同标题", "", sync=False)
        self.assertEqual(self.hub.verify()["memories"], 4)

    def test_validation_and_partial_update(self):
        for options in (dict(tags=["a,b"]), dict(tags=["a\nb"]), dict(tags=["a" * 65]),
                        dict(tags=[""] * 33), dict(tags="abc"), dict(importance=float("nan")),
                        dict(expires_at="无效"), dict(expires_at="2026-12-01"),
                        dict(actor=" "), dict(importance=True)):
            with self.subTest(options=options), self.assertRaises(HubError):
                self.hub.record("项目", "fact", "a", "", sync=False, **options)
        for title, body in [("", "a"), ("x\ny", "a"), ("a", "<!-- MEMHUB:END -->")]:
            with self.assertRaises(HubError):
                self.hub.record("项目", "fact", title, body)
        a = self.hub.handoff("项目", " 部署_Ａ 2 ", "A", "1\r\n2", importance=1,
                             tags=[" 重试 ", "重试", "恢复"], expires_at="2099-01-02T03:00:00+08:00")
        b = self.hub.handoff("项目", "部署-a-2", "B", "下一步", expected_vid=a["vid"])
        self.assertEqual(a["mid"], b["mid"])
        latest, old = self.hub.timeline(mid=a["mid"])["items"]
        self.assertEqual(latest["slot"], "task:部署-a-2")
        self.assertEqual(latest["expires_at"], "2099-01-01T19:00:00.000000Z")
        self.assertEqual(latest["tags"], ["重试", "恢复"])
        self.assertEqual(latest["importance"], 1.)
        self.assertEqual(old["body"], "1\n2")
        self.hub.supersede(b["mid"], b["vid"], tags=[], expires_at="")
        latest = self.hub.timeline(scope="项目", kind="handoff")["items"][0]
        self.assertIsNone(latest["expires_at"])
        self.assertEqual(latest["tags"], [])
        self.assertEqual(self.hub.verify()["versions"], 3)

    def test_commit_decides_success_and_idempotency_precedes_cas(self):
        a = self.hub.record("甲", "decision", "方案", "原文", slot="auth")
        args = dict(mid=a["mid"], expected_vid=a["vid"], body="新版", request_id="r")
        with patch("memhub.search.index_version", side_effect=RuntimeError("索引失败")):
            with self.assertRaisesRegex(RuntimeError, "索引失败"):
                self.hub.supersede(**args)
        self.assertEqual(self.hub.verify()["versions"], 1)
        self.assertEqual(self.hub.recall("甲", "原文")["items"][0]["vid"], a["vid"])
        with self.assertLogs(level="ERROR"), patch.object(self.hub, "sync", side_effect=OSError()):
            added = self.hub.supersede(**args)
        self.assertEqual(added["sync_status"], "pending")
        self.assertEqual(self.hub.recall("甲", "新版")["items"][0]["vid"], added["vid"])
        self.assertEqual(self.hub.sync(check=True)["pending"], 1)
        self.assertEqual(self.hub.sync()["pending"], 0)
        self.assertEqual(added, self.hub.supersede(**args))
        with self.assertRaises(HubError) as e:
            self.hub.supersede(**args, reason="不同")
        self.assertEqual(e.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.hub.verify()["versions"], 2)

    def test_parallel_threads_and_repair_index(self):
        def record(i):
            return self.hub.record("进程内", "fact", str(i), "并发", sync=False)["vid"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(set(pool.map(record, range(40))), set(range(1, 41)))
        with self.hub.db.write() as conn:
            conn.execute("DELETE FROM fts_terms WHERE rowid=1")
            conn.execute("INSERT INTO fts_tri(rowid,raw) VALUES(999,'错误索引')")
        report = self.hub.verify()
        self.assertFalse(report["ok"])
        self.assertEqual(report["index_differences"], {"fts_terms": 1, "fts_tri": 1})
        self.assertEqual(self.hub.rebuild_index()["indexed"], 40)
        self.assertTrue(self.hub.verify()["ok"])

    def test_project_path_handles_windows_extended_prefix(self):
        from memhub.config import ROOT, project_path
        inside = Path("\\\\?\\" + str(self.root / "data" / "hub.sqlite3-wal"))
        with patch.object(Path, "resolve", return_value=inside):
            self.assertEqual(project_path(self.root / "data" / "hub.sqlite3-wal"),
                             self.root / "data" / "hub.sqlite3-wal")
        outside = Path("\\\\?\\" + str(ROOT.parent / "outside.sqlite3"))
        with patch.object(Path, "resolve", return_value=outside), self.assertRaises(HubError):
            project_path(ROOT.parent / "outside.sqlite3")
