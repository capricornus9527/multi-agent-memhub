"""真实项目内隔离根，含中文、空格、#、%。"""
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
import zipfile

from memhub.cloud import Cloud
from memhub.db import file_lock
from memhub.models import HubError
from memhub.roundtable import store
from memhub.roundtable.store import EngineLease, RoundtableStore
from memhub.service import Service
from tests.common import isolated


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.rt = RoundtableStore(self.root)
        self.rt.ensure_ready()
        self.args = dict(title="小组", topic="讨论", scope="demo", seat_ids=["codex", "web_gemini"],
                         effort="balanced", max_rounds=3, context_snapshot="共享", source_change_seq=15,
                         request_id="创建")

    def test_isolated_schema_seats_and_snapshot(self):
        self.assertFalse((self.root / "data/hub.sqlite3").exists())
        with self.rt.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA wal_autocheckpoint").fetchone()[0], 0)
            tables = [r for r in db.execute("PRAGMA table_list") if r["name"].startswith("rt_")]
            self.assertEqual(len(tables), 5)
            self.assertTrue(all(t["strict"] for t in tables))
        self.assertCountEqual([s["seat_id"] for s in self.rt.list_seats()],
                              ["codex", "antigravity", "claude", "web_chatgpt", "web_gemini"])
        self.rt.upsert_seat(dict(seat_id="workbuddy", display_name="搭档", adapter_type="mcp_agent"))
        self.rt.ensure_ready()
        self.assertEqual(len(self.rt.list_seats()), 6)
        m = self.rt.create_meeting(**self.args)
        self.rt.upsert_seat(dict(seat_id="codex", display_name="新名", adapter_type="codex_cli"))
        self.assertNotIn("新名", self.rt.get_meeting(m["meeting_id"])["participants_snapshot_json"])
        self.assertEqual(self.rt.create_meeting(**self.args), m)
        with self.assertRaises(HubError) as e:
            self.rt.create_meeting(**dict(self.args, topic="不同"))
        self.assertEqual(e.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(len(self.rt.list_meetings()), 1)
        self.assertFalse((self.root / "data/hub.sqlite3").exists())

    def test_cloud_whitelist(self):
        hub = Service(self.root)
        cloud = Cloud(hub)
        cloud.config(self.root / "cloud")
        before = hub.db.path.read_bytes()
        self.rt.create_meeting(**dict(self.args, topic="仅本机-XYZ"))
        self.assertEqual(before, hub.db.path.read_bytes())
        sid = cloud.push()["snapshot_id"]
        with zipfile.ZipFile(self.root / "cloud/snapshots" / (sid + ".zip")) as archive:
            self.assertFalse(any("roundtable" in name for name in archive.namelist()))
            self.assertNotIn("仅本机-XYZ".encode(), archive.read("snapshot.sqlite3"))

    def test_ro_uri_checkpoint_under_writer_lock(self):
        events = []
        connect = sqlite3.connect

        def observed(path, **options):
            db = connect(path, **options)
            if options.get("uri"):
                self.assertEqual(path, self.rt.path.as_uri() + "?mode=ro")
                events.append("ro")
            else:
                with self.assertRaises(HubError):
                    with file_lock(self.rt.lock, timeout=0):
                        self.fail("写连接缺少互斥")
                db.set_trace_callback(events.append)
            return db

        with patch.object(store, "WAL_LIMIT", 1), patch("sqlite3.connect", observed):
            self.rt.create_meeting(**self.args)
            self.rt.list_meetings()
        self.assertIn("ro", events)
        self.assertLess(events.index("BEGIN IMMEDIATE"), events.index("COMMIT"))
        self.assertLess(events.index("COMMIT"), events.index("PRAGMA wal_checkpoint(PASSIVE)"))

    def test_lease_recovery_and_retry(self):
        a, b = (EngineLease(self.root / "data/roundtable_engine.lock") for _ in range(2))
        self.addCleanup(a.release)
        self.addCleanup(b.release)
        self.assertTrue(a.try_acquire())
        self.assertFalse(b.try_acquire())
        self.assertTrue(b.online())
        a.release()
        self.assertFalse(b.online())
        self.assertTrue(b.try_acquire())
        self.assertTrue(b.is_leader)
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        task = self.rt.claim_next_pending_auto_task()
        self.assertEqual(self.rt.mark_orphaned_running_interrupted(), 1)
        self.assertEqual(self.rt.mark_orphaned_running_interrupted(), 0)
        tasks = self.rt.read_detail(mid)["active_tasks"]
        self.assertCountEqual([t["status"] for t in tasks], ["interrupted", "waiting_external"])
        self.rt.cancel_meeting(mid, request_id="cancel")
        self.rt.retry_task(task["task_id"], request_id="retry")
        retry = next(t for t in self.rt.read_detail(mid)["active_tasks"] if t["seat_id"] == "codex")
        self.assertEqual((retry["task_id"], retry["generation_epoch"], retry["attempt_no"], retry["status"]),
                         (task["task_id"], task["generation_epoch"] + 1, 2, "pending"))

    def test_finalize_plan_is_frozen_and_recoverable(self):
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="finish")
        plan = json.dumps([dict(tool="memory_record", args=dict(request_id=mid + "-1", scope="demo", actor="窗口",
                                                                kind="fact", title="结论", body="原参"))])
        args = dict(final_summary="通过", linked_memory_ids=["a" * 32], request_id="final")
        with self.assertRaises(HubError):
            self.rt.finalize_meeting(mid, **args)
        no_actor = json.loads(plan)
        no_actor[0]["args"].pop("actor")
        for bad in ("{}", "[{}]", '[{"tool":"x","args":{}}]', '[{"tool":"memory_record","args":{}}]',
                    json.dumps(no_actor)):
            with self.assertRaises(HubError):
                self.rt.save_finalize_plan(mid, finalize_plan_json=bad, request_id="save")
        self.rt.save_finalize_plan(mid, finalize_plan_json=plan, request_id="save")
        with self.assertRaises(HubError):
            self.rt.save_finalize_plan(mid, finalize_plan_json="[]", request_id="replace")
        reopened = RoundtableStore(self.root)
        self.assertEqual(reopened.get_meeting(mid)["finalize_plan_json"], plan)
        result = reopened.finalize_meeting(mid, **args)
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(self.rt.read_detail(mid)["active_tasks"], [])
        self.assertEqual(self.rt.finalize_meeting(mid, **args), result)
        with self.assertRaises(HubError):
            self.rt.append_host_interject(mid, text="迟到", request_id="late")
