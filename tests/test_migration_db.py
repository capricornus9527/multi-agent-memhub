"""隔离旧根与暂存区的三库迁移。"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import unittest

from memhub.catalog import Catalog
from memhub.config import runtime
from memhub.db import Database, _setup, _transaction, file_lock
from memhub.inbox import apply_inbox_moves, inbox_history, undo_inbox_batch
from memhub.migration_db import copy_databases, inspect_databases
from memhub.models import HubError, now
from memhub.roundtable.store import RoundtableStore
from memhub.search import index_version
from memhub.service import Service
from tests.common import isolated
from tests.test_v4_migration import legacy_database


# 历史 41e21d0 的圆桌 v2 DDL，避免从现有表伪造旧版本时遗留新版字段。
_ROUND_V2 = """
CREATE TABLE rt_meeting(
    meeting_id TEXT PRIMARY KEY, title TEXT NOT NULL, topic TEXT NOT NULL, scope TEXT,
    effort TEXT NOT NULL CHECK(effort IN ('fast','balanced','deep')),
    max_rounds INTEGER NOT NULL CHECK(max_rounds BETWEEN 2 AND 8),
    current_round INTEGER NOT NULL CHECK(current_round BETWEEN 1 AND max_rounds),
    status TEXT NOT NULL CHECK(status IN ('active','paused','finalized','archived')),
    pause_reason TEXT CHECK(pause_reason IN ('manual','consensus','max_rounds','ready_to_finalize')),
    state_version INTEGER NOT NULL DEFAULT 1, generation_epoch INTEGER NOT NULL DEFAULT 0,
    last_interject_msg_id INTEGER NOT NULL DEFAULT 0,
    participants_snapshot_json TEXT NOT NULL, context_snapshot TEXT NOT NULL, source_change_seq INTEGER NOT NULL,
    final_summary TEXT, finalize_plan_json TEXT, linked_memory_ids_json TEXT, export_path TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finalized_at TEXT,
    CHECK((status='paused')=(pause_reason IS NOT NULL))
) STRICT;
CREATE TABLE rt_seat(
    seat_id TEXT PRIMARY KEY, adapter_type TEXT NOT NULL, display_name TEXT NOT NULL,
    avatar_key TEXT NOT NULL, accent_color TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    is_default_selected INTEGER NOT NULL CHECK(is_default_selected IN (0,1)), config_json TEXT NOT NULL,
    sort_order INTEGER NOT NULL, updated_at TEXT NOT NULL
) STRICT;
CREATE TABLE rt_task(
    task_id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL REFERENCES rt_meeting, round_no INTEGER NOT NULL,
    seat_id TEXT NOT NULL REFERENCES rt_seat,
    kind TEXT NOT NULL CHECK(kind IN ('auto_turn','web_relay','mcp_turn','claude_review','finalize')),
    attempt_no INTEGER NOT NULL DEFAULT 1, generation_epoch INTEGER NOT NULL,
    prompt_rev INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL CHECK(status IN ('pending','running','waiting_external','completed','failed',
                                          'skipped','cancel_requested','cancelled','interrupted')),
    stale INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0,1)), prompt_text TEXT NOT NULL DEFAULT '',
    error_text TEXT, result_msg_id INTEGER REFERENCES rt_message, started_at TEXT, finished_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(meeting_id,round_no,seat_id,kind)
) STRICT;
CREATE INDEX rt_pending ON rt_task(status,kind,created_at);
CREATE TABLE rt_message(
    msg_id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_id TEXT NOT NULL REFERENCES rt_meeting,
    task_id TEXT UNIQUE REFERENCES rt_task, round_no INTEGER NOT NULL, seat_id TEXT NOT NULL,
    sender_name TEXT NOT NULL, target_seat_id TEXT, target_label TEXT, summary TEXT NOT NULL, full_text TEXT NOT NULL,
    consensus INTEGER CHECK(consensus IN (0,1)), dissent_note TEXT,
    msg_type TEXT NOT NULL CHECK(msg_type IN ('speech','host_interject','system','error','review')),
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX rt_history ON rt_message(meeting_id,msg_id);
CREATE TABLE rt_idempotency(
    request_id TEXT PRIMARY KEY, op TEXT NOT NULL, args_hash TEXT NOT NULL,
    response_json TEXT NOT NULL, created_at TEXT NOT NULL
) STRICT;
"""


def old_roundtable(root):
    rt = RoundtableStore(root)
    args = dict(title="旧会议", topic="未结束", seat_ids=["codex"])
    digest = sha256(json.dumps([[], args], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with file_lock(rt.lock), closing(sqlite3.connect(rt.path, autocommit=True)) as conn:
        _setup(conn)
        with _transaction(conn):
            conn.executescript(_ROUND_V2)
            conn.execute("PRAGMA user_version=2")
            conn.execute("""INSERT INTO rt_meeting(meeting_id,title,topic,effort,max_rounds,current_round,status,
                pause_reason,participants_snapshot_json,context_snapshot,source_change_seq,finalize_plan_json,
                created_at,updated_at) VALUES('old','旧会议','未结束','balanced',5,1,'paused','ready_to_finalize',
                '[{"seat_id":"codex","adapter_type":"codex_cli","display_name":"Codex"}]','旧快照',10,'[]','a','b')""")
            conn.executemany("INSERT INTO rt_seat VALUES (?,?,?,?,'#444444',1,1,'{}',1,'a')",
                             [(k, t, k, k) for k, t in (("codex", "codex_cli"), ("web_chatgpt", "web_relay"))])
            conn.execute("""INSERT INTO rt_task(rowid,task_id,meeting_id,round_no,seat_id,kind,generation_epoch,status,
                prompt_text,created_at,updated_at) VALUES(7,'T1','old',1,'codex','auto_turn',0,'completed','原包','a','b')""")
            conn.execute("""INSERT INTO rt_message(msg_id,meeting_id,task_id,round_no,seat_id,sender_name,summary,
                full_text,msg_type,created_at) VALUES(45,'old','T1',1,'codex','Codex','摘要','保留原始记录','speech','a')""")
            conn.execute("UPDATE rt_task SET result_msg_id=45 WHERE task_id='T1'")
            conn.execute("UPDATE sqlite_sequence SET seq=87 WHERE name='rt_message'")
            conn.execute("""INSERT INTO rt_idempotency VALUES('create','create_meeting',?,
                            '{"meeting_id":"old","status":"active"}','a')""", (digest,))
    return dict(args, request_id="create")


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes()) if p.is_file() else None
            for p in root.rglob("*")}


class DatabaseMigrationTests(unittest.TestCase):
    def setUp(self):
        box = Path(self.enterContext(isolated()))
        self.source = box / "旧根 # %"
        self.stage = runtime(box / "暂存")

    def test_readonly_report_and_copy_with_only_main_database(self):
        hub = Service(self.source)
        saved = hub.record("global", "fact", "不进报告", "私密正文", request_id="个人回执",
                           visibility="private", sync=False)
        before = snapshot(self.source)
        report = inspect_databases(self.source)
        self.assertEqual(set(report), {"hub.sqlite3"})
        main = report["hub.sqlite3"]
        self.assertEqual(main["version"], 5)
        self.assertEqual(main["counts"]["request_log"], 1)
        self.assertEqual(main["counts"]["md_outbox"], 1)
        for value in ("不进报告", "私密正文", "个人回执", saved["mid"]):
            self.assertNotIn(value, json.dumps(report, ensure_ascii=False))
        self.assertEqual(snapshot(self.source), before)
        self.assertEqual(copy_databases(self.source, self.stage, report), report)
        self.assertEqual(snapshot(self.source), before)
        target = Service(self.stage, initialize=False)
        self.assertEqual(target.recall(scope="global")["items"][0]["mid"], saved["mid"])
        self.assertEqual(list(target.db.directory.glob("*.sqlite3")), [target.db.path])
        self.assertFalse((self.stage.user_root / "views").exists())

    def test_three_databases_preserve_interrupted_undo_plan_and_request(self):
        hub = Service(self.source)
        rt = RoundtableStore(self.source)
        meeting = rt.create_meeting(title="未完成", topic="讨论", seat_ids=["web_gemini"],
                                    request_id="create")["meeting_id"]
        rt.mark_ready_to_finalize(meeting, request_id="ready")
        args = dict(request_id="write", actor="助手", scope="global", kind="fact", title="标题", body="内容")
        plan = json.dumps([dict(tool="memory_record", args=args)])
        draft = rt.save_finalize_plan(meeting, finalize_plan_json=plan, request_id="save")
        saved = hub.record(**args, sync=False, finalize_token=draft["finalize_token"])
        # 真实移动仅在测试样例内执行，注入中断保留已登记的撤销意图。
        desktop, folder = (self.source.parent / n for n in ("模拟桌面", "归位"))
        desktop.mkdir()
        folder.mkdir()
        file = desktop / "合成文件.pdf"
        file.write_bytes(b"test")
        move = dict(src_path=str(file), dst_dir=str(folder), expected_size=4,
                    expected_mtime_ns=file.stat().st_mtime_ns, confirmed=True)
        result = apply_inbox_moves(self.source, [move], desktop_dir=desktop)
        self.assertEqual(result["moved"], 1)

        def interrupt(*_):
            raise Interrupted()

        class Interrupted(Exception):
            pass

        with self.assertRaises(Interrupted):
            undo_inbox_batch(self.source, result["batch_id"], desktop_dir=desktop, move_op=interrupt)
        history = inbox_history(self.source)
        before = snapshot(self.source)
        expected = inspect_databases(self.source)
        self.assertEqual(expected["catalog.sqlite3"]["counts"]["undoing"], 1)
        self.assertEqual(expected["roundtable.sqlite3"]["counts"]["unfinished_plans"], 1)
        self.assertEqual(copy_databases(self.source, self.stage, expected), expected)
        self.assertEqual(snapshot(self.source), before)
        self.assertEqual(inbox_history(self.stage), history)
        self.assertFalse(file.exists())
        self.assertEqual((folder / file.name).read_bytes(), b"test")
        self.assertEqual(RoundtableStore(self.stage).get_meeting(meeting)["finalize_plan_json"], plan)
        self.assertFalse((self.stage.user_root / "data/roundtable_engine.lock").exists())
        self.assertEqual(Service(self.stage, initialize=False).record(**args, sync=False), saved)

    def test_upgrade_only_the_staged_copies(self):
        db = Database(self.source)
        with legacy_database(db, version=1) as conn:
            stamp, mid = now(), "a" * 32
            conn.execute("INSERT INTO memory VALUES(?, '项目','decision','方案',?)", (mid, stamp))
            conn.execute("""INSERT INTO version VALUES(7,?,1,NULL,'标题','内容','[]',0.5,'我','',?,NULL)""",
                         (mid, stamp))
            index_version(conn, conn.execute("SELECT * FROM current_version").fetchone())
            conn.execute("INSERT INTO md_intent VALUES(?,7,'old','new',?)", (mid, "f" * 32))
            conn.execute("INSERT INTO md_conflict VALUES(1,?,7,7,'hash','改动','冲突',?,NULL,NULL)", (mid, stamp))
        (db.directory / "hub.sqlite3.v3.bak").write_bytes(b"do not overwrite")
        args = old_roundtable(self.source)
        with Catalog(self.source).write() as conn:
            conn.execute("DROP TABLE inbox_batch")
            conn.execute("ALTER TABLE inbox_move_log DROP COLUMN intent_id")
            conn.execute("""INSERT INTO inbox_move_log(batch_id,seq,src_path,dst_path,status,created_at)
                            VALUES ('old',1,'s','d','skipped',?)""", (stamp,))
        before = snapshot(self.source)
        original = inspect_databases(self.source)
        self.assertEqual(original["hub.sqlite3"]["version"], 1)
        self.assertEqual(original["roundtable.sqlite3"]["version"], 2)
        upgraded = copy_databases(self.source, self.stage, original)
        self.assertEqual(snapshot(self.source), before)
        self.assertEqual(upgraded["hub.sqlite3"]["version"], 5)
        self.assertEqual(upgraded["hub.sqlite3"]["counts"]["md_intent"], 1)
        self.assertEqual(upgraded["hub.sqlite3"]["counts"]["md_conflict"], 1)
        self.assertEqual(upgraded["roundtable.sqlite3"]["version"], 6)
        self.assertEqual(upgraded["catalog.sqlite3"]["counts"]["batches"], 1)
        self.assertFalse((self.stage.user_root / "data/hub.sqlite3.v3.bak").exists())
        restored = RoundtableStore(self.stage)
        self.assertEqual(restored.create_meeting(**args)["meeting_id"], "old")
        self.assertEqual(restored.get_meeting("old")["finalize_plan_json"], "[]")
        with restored.read() as conn:
            self.assertEqual(conn.execute("SELECT full_text FROM rt_message WHERE msg_id=45").fetchone()[0],
                             "保留原始记录")
            self.assertEqual(conn.execute("SELECT result_msg_id FROM rt_task WHERE rowid=7").fetchone()[0], 45)
            self.assertEqual(conn.execute("SELECT seq FROM sqlite_sequence WHERE name='rt_message'").fetchone()[0], 87)
        self.assertEqual(Service(self.stage, initialize=False).recall(scope="项目")["items"][0]["mid"], mid)

    def test_corrupt_or_missing_structure_never_initializes(self):
        with self.assertRaises(HubError):
            inspect_databases(self.source)
        self.assertFalse(self.source.exists())
        hub = Service(self.source)
        with hub.db.write() as conn:
            conn.execute("DROP TRIGGER change_seq_memory_update")
        before = snapshot(self.source)
        with self.assertRaises(HubError):
            inspect_databases(self.source)
        self.assertEqual(snapshot(self.source), before)

    def test_independent_catalog_never_creates_a_missing_main_database(self):
        Catalog(self.source).initialize()
        with self.assertRaises(HubError):
            inspect_databases(self.source)
        report = inspect_databases(self.source, allow_missing_main=True)
        self.assertEqual(set(report), {"catalog.sqlite3"})
        self.assertEqual(copy_databases(self.source, self.stage, report, allow_missing_main=True), report)
        self.assertFalse((self.stage.user_root / "data/hub.sqlite3").exists())
        (self.source / "data/hub.sqlite3-wal").touch()
        with self.assertRaisesRegex(HubError, "边车"):
            inspect_databases(self.source, allow_missing_main=True)

    def test_wrong_old_version_must_not_rebuild_private_memory_as_shareable(self):
        hub = Service(self.source)
        hub.record("global", "fact", "隐私", "不能重置", visibility="private", sync=False)
        with hub.db.write() as conn:
            conn.execute("PRAGMA user_version=3")
        before = snapshot(self.source)
        with self.assertRaises(HubError):
            inspect_databases(self.source)
        self.assertEqual(snapshot(self.source), before)

    def test_mislabeled_roundtable_must_not_discard_gate_choices(self):
        Service(self.source)
        rt = RoundtableStore(self.source)
        rt.create_meeting(title="议题", topic="测试", seat_ids=["codex"], enable_round_gate=False, request_id="create")
        with rt._write() as conn:
            conn.execute("""UPDATE rt_meeting SET gate_questions_json='["待确认"]',
                            dismissed_questions_json='["已忽略"]'""")
            conn.execute("PRAGMA user_version=5")
        before = snapshot(self.source)
        with self.assertRaisesRegex(HubError, "rt_meeting"):
            inspect_databases(self.source)
        with self.assertRaisesRegex(HubError, "rt_meeting"):
            rt.ensure_ready()
        self.assertFalse(self.stage.user_root.exists())
        self.assertEqual(snapshot(self.source), before)

    def test_unknown_roundtable_column_stops_before_rebuild(self):
        Service(self.source)
        old_roundtable(self.source)
        rt = RoundtableStore(self.source)
        with file_lock(rt.lock), closing(sqlite3.connect(rt.path, autocommit=True)) as conn:
            _setup(conn)
            with _transaction(conn):
                conn.execute("ALTER TABLE rt_message ADD COLUMN personal_note TEXT")
                conn.execute("UPDATE rt_message SET personal_note='旧版手工扩展'")
        with self.assertRaisesRegex(HubError, "rt_message"):
            inspect_databases(self.source)

    def test_rebuild_rejects_changed_receipt_even_when_counts_match(self):
        Service(self.source)
        old_roundtable(self.source)
        rt = RoundtableStore(self.source)
        with file_lock(rt.lock), closing(sqlite3.connect(rt.path, autocommit=True)) as conn:
            _setup(conn)
            with _transaction(conn):
                conn.execute("""CREATE TRIGGER change_receipt AFTER UPDATE ON rt_seat
                                BEGIN UPDATE rt_idempotency SET response_json='{}'; END""")
        original = inspect_databases(self.source)
        before = snapshot(self.source)
        with self.assertRaisesRegex(HubError, "rt_idempotency"):
            copy_databases(self.source, self.stage, original)
        self.assertEqual(snapshot(self.source), before)

    def test_slot_index_must_still_protect_active_slots(self):
        hub = Service(self.source)
        with hub.db.write() as conn:
            conn.execute("DROP INDEX memory_active_slot")
            conn.execute("CREATE INDEX memory_active_slot ON memory(scope,kind,slot)")
        with self.assertRaisesRegex(HubError, "槽位"):
            inspect_databases(self.source)

    def test_inverted_partial_index_cannot_protect_active_slots(self):
        hub = Service(self.source)
        with hub.db.write() as conn:
            conn.execute("DROP INDEX memory_active_slot")
            conn.execute("""CREATE UNIQUE INDEX memory_active_slot ON memory(scope,kind,slot)
                            WHERE archived_at IS NOT NULL""")
        with self.assertRaisesRegex(HubError, "槽位"):
            inspect_databases(self.source)

    def test_full_text_mismatch_cannot_pass_staged_verification(self):
        hub = Service(self.source)
        hub.record("global", "fact", "检索", "正文", sync=False)
        with hub.db.write() as conn:
            conn.execute("DELETE FROM fts_tri")
        before = snapshot(self.source)
        with self.assertRaises(HubError):
            copy_databases(self.source, self.stage, inspect_databases(self.source))
        self.assertEqual(before, snapshot(self.source))

    def test_unidentified_or_damaged_optional_database_blocks_whole_copy(self):
        Service(self.source)
        report = inspect_databases(self.source)
        other = self.source / "data/catalog.sqlite3"
        other.write_bytes(b"not a sqlite database")
        before = snapshot(self.source)
        with self.assertRaises(HubError):
            copy_databases(self.source, self.stage, report)
        self.assertEqual(before, snapshot(self.source))
        self.assertFalse(self.stage.user_root.exists())

    def test_newer_database_or_unfinished_cloud_operation_is_not_copied(self):
        hub = Service(self.source)
        for key in ("pending_push", "pending_pull"):
            with hub.db.write() as conn:
                conn.execute("INSERT INTO hub_meta(key,text_val) VALUES(?,?)", (key, "待恢复"))
            before = snapshot(self.source)
            with self.assertRaisesRegex(HubError, "云盘"):
                inspect_databases(self.source)
            self.assertEqual(snapshot(self.source), before)
            with hub.db.write() as conn:
                conn.execute("DELETE FROM hub_meta WHERE key=?", (key,))
        with Catalog(self.source).write() as conn:
            conn.execute("PRAGMA user_version=99")
        with self.assertRaisesRegex(HubError, "版本"):
            inspect_databases(self.source)

    def test_pending_wal_is_never_silently_ignored(self):
        hub = Service(self.source)
        with file_lock(hub.db.lock), hub.db._writer() as conn:
            with _transaction(conn):
                conn.execute("INSERT INTO hub_meta(key,text_val) VALUES('test','committed')")
            wal = hub.db.directory / "hub.sqlite3-wal"
            self.assertGreater(wal.stat().st_size, 0)
            with self.assertRaisesRegex(HubError, "WAL") as caught:
                inspect_databases(self.source)
            self.assertEqual(caught.exception.code, "DB_BUSY")
        self.assertIn("hub.sqlite3", inspect_databases(self.source))

    def test_same_counts_changed_content_or_schema_blocks_switch(self):
        hub = Service(self.source)
        hub.record("global", "fact", "标题", "正文", request_id="first", sync=False)
        original = inspect_databases(self.source)
        with hub.db.write() as conn:
            conn.execute("UPDATE request_log SET created_at='changed'")
        updated = inspect_databases(self.source)
        self.assertEqual(original["hub.sqlite3"]["counts"], updated["hub.sqlite3"]["counts"])
        self.assertNotEqual(original["hub.sqlite3"]["sha256"], updated["hub.sqlite3"]["sha256"])
        with self.assertRaises(HubError) as caught:
            copy_databases(self.source, self.stage, original)
        self.assertEqual(caught.exception.code, "MIGRATION_CHANGED")
        self.assertFalse(self.stage.user_root.exists())
        with hub.db.write() as conn:
            conn.execute("CREATE INDEX extra ON request_log(created_at)")
        with self.assertRaises(HubError):
            copy_databases(self.source, self.stage, updated)

    def test_nonempty_stage_is_never_overwritten(self):
        Service(self.source)
        Service(self.stage).record("global", "fact", "暂存", "应保留", sync=False)
        before = snapshot(self.stage.user_root)
        with self.assertRaises(HubError):
            copy_databases(self.source, self.stage, inspect_databases(self.source))
        self.assertEqual(snapshot(self.stage.user_root), before)
