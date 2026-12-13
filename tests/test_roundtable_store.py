"""真实项目内隔离根，含中文、空格、#、%。"""
from contextlib import contextmanager
import json
import re
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
import zipfile

from memhub.cloud import Cloud
from memhub.db import Database, file_lock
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
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA wal_autocheckpoint").fetchone()[0], 0)
            tables = [r for r in db.execute("PRAGMA table_list") if r["name"].startswith("rt_")]
            self.assertCountEqual([t["name"] for t in tables],
                                  ["rt_seat", "rt_task", "rt_meeting", "rt_message", "rt_idempotency", "rt_prefs"])
            self.assertTrue(all(t["strict"] for t in tables))
        self.assertCountEqual([s["seat_id"] for s in self.rt.list_seats()],
                              ["codex", "antigravity", "claude", "web_chatgpt", "web_gemini"])
        self.assertEqual([s["display_name"] for s in self.rt.list_seats()],
                         ["Antigravity", "Codex", "Claude", "ChatGPT", "Gemini"])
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

    def test_v2_appearance_read_is_cold_and_migration_preserves_history(self):
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.append_host_interject(mid, text="旧库记录", request_id="host")
        before = self.rt.read_detail(mid)
        with self.rt._write() as db:
            db.execute("DROP TABLE rt_prefs")
            db.execute("PRAGMA user_version=2")
        other = RoundtableStore(self.root)

        def files():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in other.directory.iterdir()}

        cold = files()
        self.assertEqual(other.get_appearance()["host_name"], "群主")
        self.assertEqual(files(), cold)
        self.assertEqual(other.read_detail(mid), before)
        other.ensure_ready()
        with other.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM rt_prefs").fetchone()[0], 0)
        self.assertEqual(other.read_detail(mid), before)
        self.assertEqual(other.create_meeting(**self.args)["meeting_id"], mid)

    def test_prefs_and_seats_commit_together_and_wal_is_visible(self):
        defaults = self.rt.get_appearance()
        with self.rt.read() as reader:
            saved = self.rt.save_appearance(dict(seat_names={"codex": "防御龙"}, host_name="饲养员",
                                                 seat_skins={"claude": "claude_saint"}))
            self.assertEqual(reader.execute("SELECT count(*) FROM rt_prefs").fetchone()[0], 0)
            self.assertEqual(RoundtableStore(self.root).get_appearance(), saved["appearance"])
        self.assertEqual(saved["seats"], self.rt.list_seats())
        self.assertEqual(saved["seats"][2]["avatar_key"], "claude_saint")
        with self.rt._write() as db:
            db.execute("""CREATE TRIGGER reject_change BEFORE UPDATE ON rt_seat WHEN NEW.seat_id='claude'
                          BEGIN SELECT RAISE(ABORT,'rollback'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.rt.save_appearance(defaults)
        self.assertEqual(self.rt.get_appearance(), saved["appearance"])
        self.assertEqual(self.rt.list_seats(), saved["seats"])

    def test_appearance_snapshot_host_prompt_and_web_target(self):
        self.rt.save_appearance(dict(host_name=" 饲养员 ", seat_names={"codex": "防御龙", "web_gemini": "哈基咪"}))
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        guests = json.loads(self.rt.get_meeting(mid)["participants_snapshot_json"])
        self.assertEqual([s["display_name"] for s in guests], ["防御龙", "哈基咪"])
        self.rt.append_host_interject(mid, text="先看成本", request_id="host")
        web = next(t for t in self.rt.poll_meeting(mid)["active_tasks"] if t["kind"] == "web_relay")
        prompt = self.rt.mark_copied(web["task_id"], request_id="copy")["prompt_text"]
        self.assertIn("哈基咪（席位 ID: web_gemini）", prompt)
        self.assertIn('"host_name":"饲养员"', prompt)
        self.assertIn('"codex":"防御龙"', prompt)
        self.rt.save_appearance(dict(seat_names={"codex": "小龙"}))
        self.rt.ingest_web_reply(mid, raw_text="TARGET: @防御龙\nSUMMARY: 赞同", request_id="web")
        host, reply = self.rt.read_detail(mid)["messages"]
        self.assertEqual((host["sender_name"], reply["sender_name"]), ("饲养员", "哈基咪"))
        self.assertEqual((reply["target_seat_id"], reply["target_label"]), ("codex", "@防御龙"))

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

    def test_old_web_receipts_rejected_even_with_forced_attribution(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_gemini"]))["meeting_id"]

        def current():
            task, = self.rt.poll_meeting(mid)["active_tasks"]
            return task, re.search(r"(?m)^TASK: (.+)$", task["prompt_text"])[1]

        def send(code, key="paste", **options):
            return self.rt.ingest_web_reply(mid, request_id=key, **options,
                raw_text=f"TASK: {code}\nCONSENSUS: YES\n<<<RT_BODY>>>\n赞成")

        task, old = current()
        tid = task["task_id"]
        self.rt.cancel_meeting(mid, request_id="cancel")
        self.rt.retry_task(tid, request_id="retry")
        self.rt.resume_meeting(mid, request_id="resume")
        with self.assertRaises(HubError) as caught:
            send(old, forced_seat_id="web_gemini")
        self.assertEqual(caught.exception.code, "INVALID_STATE")
        _, retried = current()
        self.assertNotEqual(old, retried)
        self.rt.append_host_interject(mid, text="补充", request_id="host")
        refreshed, latest = current()
        self.assertNotEqual(retried, latest)
        with self.assertRaises(HubError) as caught:
            send(latest)
        self.assertEqual(caught.exception.code, "INVALID_STATE")
        copied = self.rt.mark_copied(tid, request_id="copy")
        self.assertEqual(copied["prompt_text"], refreshed["prompt_text"])
        for receipt in (old, retried, tid):
            with self.assertRaises(HubError):
                send(receipt, forced_task_id=tid)
        self.assertEqual(len(self.rt.read_detail(mid)["messages"]), 1)
        self.assertEqual(send(latest, forced_task_id=tid)["current_round"], 2)
        with self.assertRaises(HubError):
            self.rt.ingest_web_reply(mid, raw_text="无头", forced_task_id=tid, request_id="next")

    def test_v1_waiting_web_prompt_migrates_once(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_gemini"]))["meeting_id"]
        with self.rt._write() as db:
            db.execute("DROP TABLE rt_prefs")
            db.execute("ALTER TABLE rt_task DROP COLUMN prompt_rev")
            db.execute("UPDATE rt_task SET prompt_text='TASK: '||task_id")
            db.execute("PRAGMA user_version=1")
        other = RoundtableStore(self.root)
        # 纯 MCP 可能先读取遗留会话。只读请求不得执行迁移。
        self.assertEqual(other.read_detail(mid)["active_tasks"][0]["stale"], 1)
        with other.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        other.ensure_ready()
        state = other.poll_meeting(mid)
        self.assertEqual(other.get_appearance()["avatar_style"], "storybook")
        task, = state["active_tasks"]
        self.assertEqual((task["stale"], task["prompt_rev"]), (1, 1))
        self.assertIn("TASK: " + task["task_id"] + "#0.1.1", task["prompt_text"])
        other.ensure_ready()
        self.assertEqual(other.state_version(mid), state["state_version"])

    def test_sentinel_and_lossless_pages(self):
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        with self.assertRaisesRegex(HubError, "发件提示词"):
            self.rt.append_host_interject(mid, text="引用\n<<<RT_PROMPT>>>", request_id="wrong")
        for i, body in enumerate(("短", "长" * 131071 + "尾")):
            self.rt.append_host_interject(mid, text=body, request_id=f"msg{i}")
        for full in (False, True):
            first = self.rt.read_detail(mid, max_chars=10, include_full=full)
            self.assertTrue(first["has_more"])
            self.assertEqual([m["full_text"] for m in first["messages"]], ["短"])
            cursor = first["next_after_msg_id"]
            small = self.rt.read_detail(mid, after_msg_id=cursor, max_chars=10, include_full=full)
            self.assertEqual((small["messages"], small["next_after_msg_id"], small["has_more"]), ([], cursor, True))
            page = self.rt.read_detail(mid, after_msg_id=cursor, max_chars=131072, include_full=full)
            self.assertEqual(page["messages"][0]["full_text"], "长" * 131071 + "尾")
            self.assertFalse(page["has_more"])

    def test_finalize_plan_is_frozen_and_recoverable(self):
        hub = Service(self.root)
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
            self.rt.finalize_meeting(mid, **args)
        real = hub.record(**json.loads(plan)[0]["args"], sync=False)
        with self.assertRaises(HubError):
            self.rt.finalize_meeting(mid, **args)
        args["linked_memory_ids"] = [real["mid"]]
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

    def test_repair_only_unexecuted_plan_items_and_require_matching_receipt(self):
        hub = Service(self.root)
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="ready")
        first = dict(tool="memory_record", args=dict(scope="demo", actor="a", request_id="record", kind="fact",
                                                     title="方案", body="初稿", pinned=True, visibility="private"))
        def save(items, rid):
            return self.rt.save_finalize_plan(mid, finalize_plan_json=json.dumps(items), request_id=rid)

        save([first], "save")
        saved = hub.record(**first["args"], sync=False)
        edit = dict(tool="memory_supersede", args=dict(mid=saved["mid"], actor="b", request_id="edit",
                                                       expected_vid=999, body="定稿"))
        save([first, edit], "extend")
        with self.assertRaises(HubError):
            hub.supersede(**edit["args"], sync=False)
        edit["args"]["expected_vid"] = saved["vid"]
        with self.assertRaises(HubError):
            save([dict(first, args=dict(first["args"], body="改写")), edit], "repair")
        save([first, edit], "repair")
        hub.supersede(**dict(edit["args"], body="另一请求"), sync=False)
        final = dict(final_summary="确认", linked_memory_ids=[saved["mid"]], request_id="done")
        with self.assertRaises(HubError):
            self.rt.finalize_meeting(mid, **final)
        edit["args"].update(request_id="edit-new", expected_vid=saved["vid"] + 1)
        save([first, edit], "new")
        hub.supersede(**edit["args"], sync=False)
        self.assertEqual(self.rt.finalize_meeting(mid, **final)["status"], "finalized")

    def test_plan_changed_between_receipt_read_and_finalize(self):
        hub = Service(self.root)
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="ready")
        args = dict(request_id="first", actor="a", scope="demo", kind="fact", title="定案", body="内容")
        plan = [dict(tool="memory_record", args=args)]
        self.rt.save_finalize_plan(mid, finalize_plan_json=json.dumps(plan), request_id="save")
        saved = hub.record(**args, sync=False)
        original = Database.read
        changed = False

        @contextmanager
        def concurrent_read(database):
            nonlocal changed
            with original(database) as db:
                yield db
            if not changed:
                changed = True
                plan.append(dict(tool="memory_record", args=dict(args, request_id="next", title="新条目")))
                self.rt.save_finalize_plan(mid, finalize_plan_json=json.dumps(plan), request_id="append")

        with patch.object(Database, "read", concurrent_read), self.assertRaises(HubError) as caught:
            self.rt.finalize_meeting(mid, final_summary="完成", linked_memory_ids=[saved["mid"]], request_id="finish")
        self.assertEqual(caught.exception.code, "VERSION_CONFLICT")
        self.assertEqual(self.rt.get_meeting(mid)["pause_reason"], "ready_to_finalize")
