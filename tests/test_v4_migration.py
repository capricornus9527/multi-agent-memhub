"""v4 建库、跨版重建与本机服务契约。所有文件都位于 HubCase 的隔离根。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import sqlite3
import subprocess
from unittest.mock import patch
import uuid

from memhub import cli, models
from memhub.db import SCHEMA_VERSION, Database, file_lock
from memhub.local_state import LocalState
from memhub.models import HubError, now
from memhub.search import index_version
from memhub.service import Service
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment


@contextmanager
def legacy_database(db, version=3):
    """按旧表结构创建真实 SQLite 库。请求、FTS 和 Markdown 表沿用未变的 DDL。"""
    db.directory.mkdir(parents=True)
    schema = (ROOT / "memhub/schema.sql").read_text(encoding="utf-8").split("-- v6 changes")[0]
    shared = schema[schema.index("CREATE TABLE IF NOT EXISTS request_log"):]
    spaces = ",".join(str(i) for i in range(0x3001) if chr(i).isspace())
    with file_lock(db.lock), db._writer() as conn:
        conn.executescript(f"""
            BEGIN IMMEDIATE;
            CREATE TABLE memory(
                mid TEXT PRIMARY KEY NOT NULL,
                scope TEXT NOT NULL CHECK(length(trim(scope,char({spaces})))>0),
                kind TEXT NOT NULL CHECK(kind IN ('decision','pitfall','fact','preference','handoff')),
                slot TEXT CHECK(slot IS NULL OR length(trim(slot,char({spaces})))>0),
                created_at TEXT NOT NULL, UNIQUE(scope,kind,slot),
                CHECK(kind IN ('fact','pitfall') OR slot IS NOT NULL)
            ) STRICT;
            CREATE TABLE version(
                vid INTEGER PRIMARY KEY, mid TEXT NOT NULL REFERENCES memory(mid),
                rev INTEGER NOT NULL CHECK(rev>=1), supersedes INTEGER UNIQUE REFERENCES version(vid),
                title TEXT NOT NULL, body TEXT NOT NULL,
                tags_json TEXT NOT NULL CHECK(json_valid(tags_json) AND json_type(tags_json)='array'),
                importance REAL NOT NULL CHECK(importance BETWEEN 0 AND 1),
                actor TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT,
                UNIQUE(mid,rev), CHECK((rev=1)=(supersedes IS NULL)),
                CHECK(supersedes IS NULL OR supersedes<>vid)
            ) STRICT;
            CREATE TRIGGER version_parent BEFORE INSERT ON version
            WHEN NEW.supersedes IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM version WHERE vid=NEW.supersedes AND mid=NEW.mid AND rev+1=NEW.rev
            ) BEGIN SELECT RAISE(ABORT,'invalid version parent'); END;
            CREATE TRIGGER version_immutable_update BEFORE UPDATE ON version
            BEGIN SELECT RAISE(ABORT,'immutable version'); END;
            CREATE TRIGGER version_immutable_delete BEFORE DELETE ON version
            BEGIN SELECT RAISE(ABORT,'immutable version'); END;
            CREATE VIEW current_version AS SELECT v.* FROM version v WHERE NOT EXISTS
                (SELECT 1 FROM version n WHERE n.supersedes=v.vid);
            {shared}
            PRAGMA user_version={version};
        """)
        if version < 3:
            conn.execute("ALTER TABLE md_intent DROP COLUMN resolution")
            conn.execute("ALTER TABLE md_intent DROP COLUMN conflict_id")
            conn.execute("ALTER TABLE md_outbox DROP COLUMN failures")
        if version == 1:
            conn.execute("ALTER TABLE md_state DROP COLUMN header_vid")
        yield conn
        conn.execute("COMMIT")


class MigrationTests(HubCase):
    def setUp(self):
        super().setUp()
        self.db = Database(self.root / "旧库")
        self.backup = self.db.directory / "hub.sqlite3.v3.bak"
        self.mid = "a" * 32
        with legacy_database(self.db) as conn:
            stamp = now()
            conn.execute("INSERT INTO memory VALUES(?, '项目','decision','方案',?)", (self.mid, stamp))
            for vid, rev, parent in [(7, 1, None), (19, 2, 7)]:
                conn.execute("""INSERT INTO version VALUES(?,?,?,?,'标题','正文','[]',0.5,'我','',?,NULL)""",
                             (vid, self.mid, rev, parent, stamp))
            index_version(conn, conn.execute("SELECT * FROM current_version").fetchone())
            conn.execute("INSERT INTO md_state VALUES(?,7,'hash',7)", (self.mid,))
            conn.execute("INSERT INTO md_outbox VALUES(?,19,2)", (self.mid,))
            conn.execute("""INSERT INTO md_conflict VALUES(3,?,7,19,'hash','手改','冲突',?,NULL,NULL)""",
                         (self.mid, stamp))
            conn.execute("INSERT INTO md_intent VALUES(?,19,'hash','new',?,3,'file')",
                         (self.mid, "f" * 32))
            self.md = self.md_rows(conn)

    @staticmethod
    def md_rows(conn):
        return {name: tuple(conn.execute(f"SELECT * FROM {name}").fetchone())
                for name in ("md_state", "md_outbox", "md_intent", "md_conflict")}

    def check_v3(self, path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, autocommit=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.execute("SELECT vid FROM current_version").fetchall(), [(19,)])
            self.assertNotIn("vuid", {r[1] for r in conn.execute("PRAGMA table_info(version)")})
            self.assertEqual(self.md_rows(conn), self.md)
            self.assertFalse(conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%_v4' "
                                          "OR name='hub_meta'").fetchall())

    def test_backup_rebuild_pragma_order_and_stable_ids(self):
        events = []
        connect = sqlite3.connect

        class Observed(sqlite3.Connection):
            def backup(self, target, **kwargs):
                events.append(("backup", self))
                return super().backup(target, **kwargs)

            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if sql.startswith("PRAGMA foreign_keys"):
                    events.append((sql, self, self.in_transaction, super().execute("PRAGMA foreign_keys").fetchone()[0]))
                elif sql.startswith(("DROP", "ALTER", "PRAGMA foreign_key_check", "PRAGMA integrity_check",
                                     "PRAGMA user_version=", "COMMIT")):
                    events.append((sql, self, self.in_transaction))
                return result

        with patch("memhub.db.sqlite3.connect", side_effect=lambda *a, **kw: connect(*a, **kw, factory=Observed)), \
                patch.object(self.db, "write", side_effect=AssertionError):
            self.db.initialize()
        source, = [e[1] for e in events if e[0] == "backup"]
        migration, = [e[1] for e in events if e[0] == "DROP VIEW current_version"]
        self.assertIsNot(source, migration)
        self.assertLess(events.index(("backup", source)), next(i for i, e in enumerate(events) if e[1] is migration))
        self.assertEqual([(sql, *rest) for sql, conn, *rest in events if conn is migration], [
            ("PRAGMA foreign_keys=ON", False, 1),
            ("PRAGMA foreign_keys = OFF", False, 0), ("PRAGMA foreign_keys", False, 0),
            ("DROP VIEW current_version", True), ("DROP TABLE version", True), ("DROP TABLE memory", True),
            ("ALTER TABLE memory_v4 RENAME TO memory", True), ("ALTER TABLE version_v4 RENAME TO version", True),
            ("DROP TABLE _vuid_map", True), ("PRAGMA foreign_key_check", True),
            ("PRAGMA integrity_check", True), (f"PRAGMA user_version={SCHEMA_VERSION}", True), ("COMMIT", False),
            ("PRAGMA foreign_keys = ON", False, 1), ("PRAGMA foreign_keys", False, 1),
            ("PRAGMA foreign_key_check", False)])
        self.check_v3(self.backup)
        with self.db.read() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(self.md_rows(conn), self.md)
            for name in self.md:
                targets = {r[2] for r in conn.execute(f"PRAGMA foreign_key_list({name})")}
                self.assertEqual(targets, {"memory", "version"} | ({"md_conflict"} if name == "md_intent" else set()))
            row = conn.execute("SELECT * FROM memory").fetchone()
            self.assertEqual((row["meta_device"], row["meta_updated_at"]), ("legacy", row["created_at"]))
            first, last = conn.execute("SELECT * FROM version ORDER BY vid")
            self.assertEqual((first["vid"], last["vid"], last["supersedes"]), (7, 19, 7))
            self.assertIsNone(first["parent_vuid"])
            self.assertEqual(last["parent_vuid"], first["vuid"])
            for row in (first, last):
                self.assertEqual(uuid.UUID(row["vuid"]).version, 4)
                self.assertEqual(row["origin_device"], "legacy")
        hub = Service(self.db.directory.parent)
        self.assertEqual(hub.recall("项目", "正文")["items"][0]["vuid"], last["vuid"])
        self.assertTrue(hub.verify()["ok"])

    def test_rebuild_failure_rolls_back(self):
        def fail(point):
            if point == "v4_rebuilt":
                raise RuntimeError("故障注入")

        with patch.object(models, "fault_hook", fail), self.assertRaisesRegex(RuntimeError, "故障注入"):
            self.db.initialize()
        self.check_v3(self.db.path)
        self.check_v3(self.backup)
        self.db.initialize()
        self.check_v3(self.backup)

    def test_fk_check_failure_rolls_back(self):
        from memhub.db import _check_fk

        def corrupt(conn):
            conn.execute("UPDATE md_outbox SET vid=999")
            _check_fk(conn)

        with patch("memhub.db._check_fk", corrupt), self.assertRaisesRegex(HubError, "外键检查"):
            self.db.initialize()
        self.check_v3(self.db.path)
        self.check_v3(self.backup)

    def test_v1_to_v3_to_v4(self):
        db = Database(self.root / "v1")
        with legacy_database(db, 1):
            pass
        db.initialize()
        with db.read() as conn:
            self.assertIn("header_vid", {r[1] for r in conn.execute("PRAGMA table_info(md_state)")})
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        path = db.directory / "hub.sqlite3.v3.bak"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_original_v3_sql_cannot_write_v4(self):
        self.db.initialize()
        with self.db.write() as conn:
            before = [tuple(r) for r in conn.execute("SELECT * FROM version ORDER BY vid")]
            # 老进程没有版本守卫，直接执行它的五列建记忆、无 vuid 的续写 SQL。
            with self.assertRaisesRegex(sqlite3.OperationalError, "columns"):
                conn.execute("INSERT INTO memory VALUES(?,?,?,?,?) ON CONFLICT(scope,kind,slot) DO NOTHING",
                             ("b" * 32, "旧进程", "fact", None, now()))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("""INSERT INTO version(mid,rev,supersedes,title,body,tags_json,importance,
                                actor,reason,created_at,expires_at)
                                VALUES(?,3,19,'旧标题','旧正文','[]',0.5,'user','',?,NULL)""", (self.mid, now()))
            self.assertEqual([tuple(r) for r in conn.execute("SELECT * FROM version ORDER BY vid")], before)
            self.assertEqual(conn.execute("SELECT count(*) FROM memory").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT int_val FROM hub_meta WHERE key='change_seq'").fetchone()[0], 0)
            self.assertFalse(conn.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_stale_writer_and_constraints(self):
        with self.assertRaises(HubError) as err, self.db.write():
            self.fail("旧库不能使用普通写入")
        self.assertEqual(err.exception.code, "SCHEMA_MISMATCH")
        self.db.initialize()
        with patch("memhub.db.SCHEMA_VERSION", 3), self.assertRaises(HubError) as err, self.db.write():
            self.fail("旧进程不能写新库")
        self.assertEqual(err.exception.code, "SCHEMA_MISMATCH")
        self.assertEqual(str(err.exception), "数据库架构已升级，请重启本客户端的忆桥 MCP 进程")
        with self.db.write() as conn:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
                conn.execute("UPDATE md_outbox SET vid=999")
            for parent in (None, str(uuid.uuid4())):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "invalid version parent"):
                    conn.execute("""INSERT INTO version(mid,rev,supersedes,title,body,tags_json,importance,
                        actor,reason,created_at,vuid,parent_vuid,origin_device)
                        VALUES(?,3,19,'a','b','[]',0.5,'user','',?,?,?,'test')""",
                        (self.mid, now(), str(uuid.uuid4()), parent))


class ServiceTests(HubCase):
    def test_change_seq_and_open_fingerprints(self):
        def seq(conn):
            value, kind = conn.execute("SELECT int_val,typeof(int_val) FROM hub_meta WHERE key='change_seq'").fetchone()
            self.assertEqual(kind, "integer")
            return value

        with self.hub.db.write() as conn:
            self.assertEqual(seq(conn), 0)
            conn.execute("INSERT INTO hub_meta(key,text_val) VALUES('pending_push','a')")
            conn.execute("UPDATE hub_meta SET text_val='b' WHERE key='pending_push'")
            conn.execute("DELETE FROM hub_meta WHERE key='pending_push'")
            self.assertEqual(seq(conn), 0)
            statements = [
                "INSERT INTO memory(mid,scope,kind,created_at,meta_updated_at,meta_device) "
                "VALUES('x','x','fact','t','t','device')",
                "UPDATE memory SET pinned=1",
                "DELETE FROM memory",
                "INSERT INTO scope_meta(scope,updated_at,updated_device) VALUES('x','t','device')",
                "UPDATE scope_meta SET display_name='名称'",
                "DELETE FROM scope_meta",
                "INSERT INTO sync_conflict VALUES(1,'fp','version_fork','k','{}','{}','t',NULL,NULL)",
                "UPDATE sync_conflict SET resolution='keep_remote',resolved_at='t'",
                "INSERT INTO sync_conflict VALUES(2,'fp','slot_collision','k','{}','{}','t',NULL,NULL)",
                "DELETE FROM sync_conflict WHERE id=1",
            ]
            for i, sql in enumerate(statements, 1):
                conn.execute(sql)
                self.assertEqual(seq(conn), i)
            for kind, resolution in (("version_fork", None), ("bad", None), ("slot_collision", "bad")):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("INSERT INTO sync_conflict VALUES(3,?,?,'x','{}','{}','t',NULL,?)",
                                 ("fp" if kind == "version_fork" else "other", kind, resolution))
            self.assertEqual(seq(conn), 10)
            # version 的 UPDATE / DELETE 正常被不可变触发器拦截，另查三种计数触发器齐全。
            self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' "
                                          "AND name LIKE 'change_seq_%'").fetchone()[0], 12)
        a = self.hub.record("项目", "fact", "标题", "正文")
        self.hub.supersede(a["mid"], a["vid"], body="新正文")
        self.assertEqual(self.hub.verify()["change_seq"], 13)

    def test_device_state_atomic_and_parallel(self):
        root = self.root / "设备"
        state = LocalState(root)
        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(lambda _: LocalState(root).read()["device_id"], range(12)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(uuid.UUID(ids[0]).version, 4)
        self.assertNotEqual(ids[0], self.hub.device_id)
        saved = state.update(path_to_scope={"D:/x": "甲"}, last_push={"time": now()})
        self.assertEqual(set(saved), {"device_id", "cloud_dir", "base_snapshot_id", "synced_change_seq",
                                      "synced_platforms_hash", "path_to_scope", "dir_hints", "last_push",
                                      "last_auto_push_at", "last_auto_skip_reason", "catalog_sources",
                                      "host_roots", "host_only_overrides", "project_prefs", "primary_workspace",
                                      "scan_roots", "ignored_dirs", "web_briefs", "binding_revisions", "binding_history"})
        self.assertEqual(saved["binding_history"]["D:/x"][0]["revision"], saved["binding_revisions"]["D:/x"])
        self.assertEqual(uuid.UUID(saved["binding_revisions"]["D:/x"]).version, 4)
        self.assertEqual(saved["primary_workspace"], {})
        self.assertEqual(saved["web_briefs"], {})
        with patch("memhub.local_state.os.replace", side_effect=OSError), self.assertRaises(OSError):
            state.update(cloud_dir="other")
        self.assertEqual(LocalState(root).read(), saved)
        self.assertFalse(list(state.path.parent.glob("*.tmp")))
        state.path.write_text("{}", encoding="utf-8")
        with self.assertRaises(HubError):
            state.read()
        self.assertEqual(state.path.read_text(encoding="utf-8"), "{}")

    def test_project_snapshot_legacy_validation_and_isolation(self):
        state = self.hub.local_state
        legacy = json.dumps({"device_id": self.hub.device_id})
        state.path.write_text(legacy, encoding="utf-8")
        snapshot = state.project_snapshot()
        self.assertEqual(snapshot["project_prefs"], {})
        self.assertEqual(snapshot["scan_roots"], ())
        self.assertEqual(snapshot["ignored_dirs"], ())
        self.assertEqual(state.path.read_text("utf-8"), legacy)
        pref = dict(archived_at=now(), pinned=True, origin_dir_name="原位置")
        for field, value in (("project_prefs", []), ("project_prefs", {"甲": {}}),
                             ("project_prefs", {"甲": dict(pref, pinned=1)}),
                             ("project_prefs", {"甲": dict(pref, archived_at=False)}),
                             ("project_prefs", {"甲": dict(pref, origin_dir_name=None)}),
                             ("project_prefs", {"甲": dict(pref, extra=True)}),
                             ("scan_roots", "x"), ("scan_roots", [None]), ("ignored_dirs", [3]),
                             ("ignored_dirs", ["relative"])):
            with self.subTest(field=field, value=value):
                with self.assertRaises(HubError) as caught:
                    state.update(**{field: value})
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
                raw = json.dumps(json.loads(legacy) | {field: value})
                state.path.write_text(raw, encoding="utf-8")
                with self.assertRaises(HubError) as caught:
                    state.project_snapshot()
                self.assertEqual(caught.exception.code, "INVALID_STATE")
                self.assertEqual(state.path.read_text("utf-8"), raw)
                state.path.write_text(legacy, encoding="utf-8")
        state.update(project_prefs={"孤项": pref})
        snapshot = state.project_snapshot()
        self.assertEqual(snapshot["archived_scopes"], {"孤项"})
        with self.assertRaises(TypeError):
            snapshot["project_prefs"]["孤项"]["pinned"] = False
        self.assertEqual(self.hub.meta()["scopes"], [])

    def test_archive_governance_and_cas(self):
        hub = self.hub
        hub.record("global", "decision", "全局", "规则", slot="使用")
        a = hub.record("项目", "decision", "原始", "规则", slot="使用")
        mid = a["mid"]
        with self.assertRaises(HubError) as err:
            hub.supersede(mid, a["vid"], expected_vuid=str(uuid.uuid4()), body="错链")
        self.assertEqual(err.exception.code, "VERSION_CONFLICT")
        b = hub.supersede(mid, a["vid"], expected_vuid=a["vuid"], title="最新")
        self.assertEqual(b["parent_vuid"], a["vuid"])
        self.assertEqual(uuid.UUID(b["vuid"]).version, 4)
        hub.set_pinned(mid, True)
        meta = hub.set_visibility(mid, "private")
        self.assertEqual(meta["meta_device"], Service(self.root).device_id)
        self.assertTrue(meta["meta_updated_at"])
        for item in (hub.recall("项目", "规则")["items"][0], hub.browse()["items"][0]):
            self.assertEqual(item["vuid"], b["vuid"])
            self.assertEqual(item["origin_device"], hub.device_id)
            self.assertEqual(item["parent_vuid"], a["vuid"])
            self.assertEqual((item["visibility"], item["pinned"], item["archived_at"]), ("private", 1, None))
        index = self.root / "views/INDEX.md"
        self.assertIn("置顶 · 私有 · 最新", index.read_text(encoding="utf-8"))
        hub.set_archived(mid, True)
        self.assertNotIn(mid, index.read_text(encoding="utf-8"))
        self.assertFalse(hub.browse(scope="项目")["items"])
        self.assertFalse(hub.recall("项目", "原始", include_superseded=True)["items"])
        self.assertEqual([r["title"] for r in hub.recall("项目", "规则", include_global=True)["items"]], ["全局"])
        archived, = hub.browse(scope="项目", query="最新", include_archived=True)["items"]
        self.assertTrue(archived["archived_at"])
        c = hub.record("项目", "decision", "新占用", "方案", slot="使用")
        with self.assertRaises(HubError) as err:
            hub.set_archived(mid, False)
        self.assertEqual(err.exception.code, "SLOT_CONFLICT")
        hub.set_archived(c["mid"], 1)
        hub.set_archived(mid, False)
        self.assertIn(mid, index.read_text(encoding="utf-8"))
        self.assertEqual(hub.recall("项目", "最新")["items"][0]["vid"], b["vid"])
        self.assertTrue(hub.verify()["ok"])
        for method, value in ((hub.set_archived, 2), (hub.set_pinned, "yes"), (hub.set_visibility, "public")):
            with self.assertRaises(HubError):
                method(mid, value)

    def test_handoff_and_markdown_versions(self):
        hub = self.hub
        a = hub.handoff("项目", "任务", "标题", "初稿", visibility="private", pinned=1)
        mid = a["mid"]
        with self.assertRaises(HubError) as err:
            hub.handoff("项目", "任务", "标题", "错链", expected_vid=a["vid"], expected_vuid="bad")
        self.assertEqual(err.exception.code, "INVALID_ARGUMENT")
        hub.handoff("项目", "任务", "标题", "续写", expected_vid=a["vid"], expected_vuid=a["vuid"])
        path, = (self.root / "views").glob(f"*/*/{mid}.md")
        path.write_bytes(path.read_bytes().replace("续写".encode(), b"human"))
        self.assertEqual(hub.sync()["imported"], 1)
        last = hub.timeline(mid=mid)["items"][0]
        path.write_bytes(path.read_bytes().replace(b"human", b"file"))
        hub.supersede(mid, last["vid"], body="db", sync=False)
        self.assertEqual(hub.sync()["conflicts"], 1)
        hub.resolve(hub.conflicts()["items"][0]["id"], "file")
        history = hub.timeline(mid=mid)["items"]
        self.assertEqual([r["body"] for r in history], ["file", "db", "human", "续写", "初稿"])
        parent = None
        for row in reversed(history):
            self.assertEqual(uuid.UUID(row["vuid"]).version, 4)
            self.assertEqual(row["parent_vuid"], parent)
            self.assertEqual(row["origin_device"], hub.device_id)
            self.assertEqual((row["visibility"], row["pinned"]), ("private", 1))
            parent = row["vuid"]
        hub.set_archived(mid, True)
        next_task = hub.handoff("项目", "任务", "标题", "重新交接")
        result = hub.handoff("项目", "任务", "标题", "完成", expected_vuid=next_task["vuid"])
        self.assertEqual(result["mid"], next_task["mid"])
        self.assertTrue(hub.verify()["ok"])

    def test_verify_invalid_state_and_chain(self):
        first = self.hub.record("项目", "fact", "标题", "正文", sync=False)
        self.hub.supersede(first["mid"], first["vid"], body="第二版", sync=False)
        for val in (None, -1):
            with self.hub.db.write() as conn:
                conn.execute("UPDATE hub_meta SET int_val=? WHERE key='change_seq'", (val,))
            self.assertFalse(self.hub.verify()["ok"])
        with self.hub.db.write() as conn:
            conn.execute("UPDATE hub_meta SET int_val=3 WHERE key='change_seq'")
            conn.execute("DROP TRIGGER version_immutable_update")
            conn.execute("UPDATE version SET parent_vuid='broken',vuid='bad' WHERE rev=2")
        report = self.hub.verify()
        self.assertFalse(report["ok"])
        self.assertEqual((report["invalid_parents"], report["invalid_vuids"]), (1, 1))

    def test_jsonl_cli_roundtrip_and_slot_collision(self):
        def run(root, *args):
            proc = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", root, "--json", *args], cwd=ROOT,
                                  env=environment(self.root), capture_output=True, encoding="utf-8", timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        path = self.root / "导出.jsonl"
        a = self.hub.record("旧", "decision", "方案", "第一版", slot="路由", visibility="private", pinned=True)
        b = self.hub.supersede(a["mid"], a["vid"], body="第二版")
        c = self.hub.record("旧", "fact", "中文标题", "多行\n正文", tags=["标记"])
        old = self.hub.record("旧", "fact", "已归档", "旧文")
        self.hub.set_archived(old["mid"], True)
        self.assertEqual(run(self.root, "export-jsonl", "--output", path)["exported"], 3)
        rows = [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[0]["vuid"], b["vuid"])
        self.assertEqual(rows[0]["visibility"], "private")
        target = Service(self.root / "目标")
        kept = target.record("旧", "decision", "保留", "本地", slot="路由")
        result = run(target.root, "import-jsonl", path)
        self.assertEqual((result["imported"], result["sync"]["pending"]), (3, 0))
        collision, = result["slot_conflicts"]
        self.assertEqual(collision["line"], 1)
        current, = target.browse(kinds=["decision"])["items"]
        self.assertEqual(current["mid"], kept["mid"])
        imported, = target.timeline(mid=collision["mid"])["items"]
        self.assertEqual((imported["body"], imported["pinned"], imported["visibility"]), ("第二版", 1, "private"))
        self.assertTrue(imported["archived_at"])
        self.assertNotEqual(imported["mid"], a["mid"])
        self.assertNotEqual(imported["vuid"], b["vuid"])
        self.assertEqual((imported["rev"], imported["parent_vuid"], imported["origin_device"]),
                         (1, None, target.device_id))
        # 另一根没有可核验的源版本，私有副本保留在管理视图，不进入现行依据。
        found, = target.browse(scope="旧", query="中文标题")["items"]
        self.assertNotEqual(found["mid"], c["mid"])
        self.assertEqual((found["body"], found["tags"], found["visibility"]), ("多行\n正文", ["标记"], "private"))
        self.assertEqual(target.recall("旧", "中文标题", tags=["标记"])["items"], [])
        self.assertIn(found["mid"], (target.root / "views/INDEX.md").read_text(encoding="utf-8"))
        self.assertEqual(target.browse()["total_matched"], 2)
        self.assertEqual(target.browse(include_archived=True)["total_matched"], 4)
        self.assertTrue(target.verify()["ok"])
        # 原件可核验时，仍按标题与标签召回新分配的导入项及原件。
        run(self.root, "import-jsonl", path)
        matches = self.hub.recall("旧", "中文标题", tags=["标记"])["items"]
        self.assertEqual(len(matches), 2)
        self.assertIn(c["mid"], {row["mid"] for row in matches})
        self.assertEqual(len({row["mid"] for row in matches}), 2)
        self.assertTrue(all(row["body"] == "多行\n正文" for row in matches))
        with path.open("ab") as stream:
            stream.write(b'{"bad":1}\n')
        with self.assertRaisesRegex(HubError, "第 4 行"):
            target.import_jsonl(path)
        self.assertEqual(target.verify()["memories"], 4)

    def test_docs_explain_first_upgrade_and_resident_guard(self):
        for filename in ("README.md", "docs/USAGE.md"):
            with self.subTest(filename=filename):
                text = (ROOT / filename).read_text("utf-8")
                self.assertRegex(text, r"首次从 v3 升到 v4 前.*关闭.*旧版 v3 MCP 进程")
                self.assertRegex(text, r"v4 (?:起|及以后).*常驻进程.*SCHEMA_MISMATCH")

    def test_doctor_minimums(self):
        for python, sqlite, expected in [((3, 12), (3, 45, 0), True), ((3, 13), (3, 48, 1), True),
                                         ((3, 11, 9), (3, 46, 0), False), ((3, 12), (3, 44, 9), False)]:
            with self.subTest(python=python, sqlite=sqlite), patch.object(cli.sys, "version_info", python), \
                    patch.object(sqlite3, "sqlite_version_info", sqlite):
                self.assertEqual(cli.doctor(self.hub)["ok"], expected)
