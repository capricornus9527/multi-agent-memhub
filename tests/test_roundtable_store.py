"""真实项目内隔离根，含中文、空格、#、%。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import _winapi
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from memhub.cloud import Cloud
from memhub.config import PYTHON
from memhub.db import Database, file_lock
from memhub.models import HubError
from memhub.roundtable import store, web_api
from memhub.roundtable.engine import RoundtableEngine
from memhub.roundtable.protocol import WORK_WARNING, build_context_snapshot, parse_gate_reply
from memhub.roundtable.store import EngineLease, RoundtableStore
from memhub.service import Service
from tests.common import FLAGS, environment, isolated


def web_revision(task):
    return dict(expected_epoch=task["generation_epoch"], expected_attempt=task["attempt_no"],
                expected_rev=task["prompt_rev"])


def confirmed_paste(target, mid, *, raw_text, request_id):
    """单席无回执也要预览后确认，确认必须使用预览时的任务修订。"""
    params = dict(raw_text=raw_text, request_id=request_id)
    candidate, = target.ingest_web_reply(mid, **params)["candidates"]
    return target.ingest_web_reply(mid, **params, forced_task_id=candidate["task_id"],
                                   forced_receipt=candidate["receipt"])


def use_mcp_seats(store, *ids):
    for seat in store.list_seats():
        if seat["seat_id"] in ids:
            store.upsert_seat(dict(seat, adapter_type="mcp_agent", config_json="{}"))


def use_legacy_schema(db, version):
    # 令实际字段与旧版匹配。仅回退 user_version 会留下 v6 门禁设置，必须拒绝重建。
    for column in ("enable_round_gate", "gate_questions_json", "dismissed_questions_json"):
        db.execute(f"ALTER TABLE rt_meeting DROP COLUMN {column}")
    if version < 5:
        db.execute("ALTER TABLE rt_meeting DROP COLUMN workspace_path")
    if version < 3:
        db.execute("DROP TABLE rt_prefs")
    if version == 1:
        db.execute("ALTER TABLE rt_task DROP COLUMN prompt_rev")
    db.execute(f"PRAGMA user_version={version}")


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.rt = RoundtableStore(self.root)
        self.rt.ensure_ready()
        # 纯圆桌存储测试没有主库。非空材料必须来自可复核的真实快照。
        self.args = dict(title="小组", topic="讨论", scope="demo", seat_ids=["codex", "web_gemini"],
                         effort="balanced", max_rounds=3, request_id="创建")

    def test_isolated_schema_seats_and_snapshot(self):
        self.assertFalse((self.root / "data/hub.sqlite3").exists())
        with self.rt.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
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
        self.rt.upsert_seat(dict(seat_id="custom", display_name="搭档", adapter_type="mcp_agent"))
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

    def test_retired_nickname_in_saved_preferences_does_not_block_meetings(self):
        prefs = self.rt.save_appearance(dict(seat_names={"codex": "小龙"}))["appearance"]
        old = dict(prefs, seat_names=dict(prefs["seat_names"], retired="旧昵称"))
        with self.rt._write() as db:
            db.execute("UPDATE rt_prefs SET value_json=? WHERE key='appearance'", (json.dumps(old),))
        self.assertEqual(self.rt.get_appearance(), prefs)
        self.rt.create_meeting(**self.args)
        with self.assertRaises(HubError):
            self.rt.save_appearance(old)

    def test_retired_avatars_fall_back_only_on_read(self):
        prefs = self.rt.save_appearance(dict(host_name="饲养员", seat_names={"codex": "小龙"},
                                             seat_skins={"claude": "claude_saint"}))["appearance"]
        for style, avatar, expected_style, expected_avatar in (
                ("minimal", "host_minimal", "storybook", "host_raiden"),
                ("minimal", "host_cyrene", "storybook", "host_cyrene"),
                ("sticker", "host_minimal", "sticker", "host_raiden")):
            with self.subTest(style=style, avatar=avatar):
                old = dict(prefs, avatar_style=style, host_avatar=avatar)
                with self.rt._write() as db:
                    db.execute("UPDATE rt_prefs SET value_json=? WHERE key='appearance'", (json.dumps(old),))
                self.assertEqual(self.rt.get_appearance(),
                                 dict(prefs, avatar_style=expected_style, host_avatar=expected_avatar))
                with self.assertRaises(HubError):
                    self.rt.save_appearance(old)
                with self.rt.read() as db:
                    row = db.execute("SELECT value_json FROM rt_prefs WHERE key='appearance'").fetchone()
                    self.assertEqual(json.loads(row[0]), old)

    def test_cold_and_persisted_automatic_seats(self):
        cold = RoundtableStore(self.root / "cold")
        defaults = cold.list_seats()
        self.assertFalse(cold.directory.exists())
        self.assertEqual(defaults, [dict(s, updated_at=None) for s in self.rt.list_seats()])
        self.assertEqual([(s["seat_id"], s["adapter_type"]) for s in defaults if s["is_default_selected"]],
                         [("antigravity", "agy_cli"), ("codex", "codex_cli")])
        claude = next(s for s in defaults if s["seat_id"] == "claude")
        self.assertEqual(claude["adapter_type"], "agy_cli")
        self.assertEqual(json.loads(claude["config_json"]), {"models": {
            "fast": "claude-sonnet-5-5-low", "balanced": "claude-sonnet-5-5-high", "deep": "claude-opus-5-5-medium"}})

    def test_v5_circular_history_and_transaction_boundaries(self):
        # 空库中按旧约束建三张业务表，保留 v5 不变的席位、偏好与幂等表。
        with self.rt._write() as db:
            db.executescript("""
                DROP TABLE rt_message;
                DROP TABLE rt_task;
                DROP TABLE rt_meeting;
                CREATE TABLE rt_meeting(
                    meeting_id TEXT PRIMARY KEY, title TEXT NOT NULL, topic TEXT NOT NULL, scope TEXT,
                    effort TEXT NOT NULL CHECK(effort IN ('fast','balanced','deep')),
                    max_rounds INTEGER NOT NULL CHECK(max_rounds BETWEEN 2 AND 8),
                    current_round INTEGER NOT NULL CHECK(current_round BETWEEN 1 AND max_rounds),
                    status TEXT NOT NULL CHECK(status IN ('active','paused','finalized','archived')),
                    pause_reason TEXT CHECK(pause_reason IN ('manual','consensus','max_rounds','ready_to_finalize')),
                    state_version INTEGER NOT NULL DEFAULT 1, generation_epoch INTEGER NOT NULL DEFAULT 0,
                    last_interject_msg_id INTEGER NOT NULL DEFAULT 0, participants_snapshot_json TEXT NOT NULL,
                    context_snapshot TEXT NOT NULL, source_change_seq INTEGER NOT NULL, final_summary TEXT,
                    finalize_plan_json TEXT, linked_memory_ids_json TEXT, export_path TEXT, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, finalized_at TEXT, workspace_path TEXT,
                    CHECK((status='paused')=(pause_reason IS NOT NULL))) STRICT;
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
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(meeting_id,round_no,seat_id,kind)) STRICT;
                CREATE INDEX rt_pending ON rt_task(status,kind,created_at);
                CREATE TABLE rt_message(
                    msg_id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_id TEXT NOT NULL REFERENCES rt_meeting,
                    task_id TEXT UNIQUE REFERENCES rt_task, round_no INTEGER NOT NULL, seat_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL, target_seat_id TEXT, target_label TEXT, summary TEXT NOT NULL,
                    full_text TEXT NOT NULL, consensus INTEGER CHECK(consensus IN (0,1)), dissent_note TEXT,
                    msg_type TEXT NOT NULL CHECK(msg_type IN ('speech','host_interject','system','error','review')),
                    created_at TEXT NOT NULL) STRICT;
                CREATE INDEX rt_history ON rt_message(meeting_id,msg_id);
                UPDATE rt_seat SET adapter_type='web_relay' WHERE seat_id='web_chatgpt';
                INSERT INTO rt_meeting(meeting_id,title,topic,effort,max_rounds,current_round,status,
                    participants_snapshot_json,context_snapshot,source_change_seq,created_at,updated_at)
                VALUES('old','旧','议题','deep',4,2,'active',
                    '[{"seat_id":"codex","display_name":"Codex","adapter_type":"codex_cli"},
                      {"seat_id":"claude","display_name":"Claude","adapter_type":"mcp_agent"}]',
                    '',0,'a','b');
                INSERT INTO rt_task(rowid,task_id,meeting_id,round_no,seat_id,kind,generation_epoch,status,
                    prompt_text,created_at,updated_at) VALUES
                    (8,'Tz','old',2,'codex','auto_turn',0,'completed','原包','a','a'),
                    (15,'Ta','old',2,'claude','mcp_turn',0,'waiting_external','泄漏内容','a','a');
                INSERT INTO rt_message(msg_id,meeting_id,task_id,round_no,seat_id,sender_name,summary,full_text,
                    msg_type,created_at) VALUES(45,'old','Tz',2,'codex','Codex','泄漏内容','泄漏内容','speech','a');
                UPDATE rt_task SET result_msg_id=45 WHERE task_id='Tz';
                UPDATE sqlite_sequence SET seq=87 WHERE name='rt_message';
                PRAGMA user_version=5;
            """)
        self.assertNotIn("泄漏内容", json.dumps(self.rt.read_detail("old", for_task_id="Ta"), ensure_ascii=False))
        with self.rt.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(db.execute("SELECT prompt_text FROM rt_task WHERE task_id='Ta'").fetchone()[0], "泄漏内容")
        trace = []
        connect = sqlite3.connect

        def observe(path, **opts):
            db = connect(path, **opts)
            db.set_trace_callback(lambda sql: trace.append((sql.replace(" ", "").lower(), db.in_transaction)))
            return db

        with patch("sqlite3.connect", observe), self.rt._write() as db:
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        steps = iter(trace)
        for sql, inside in (("pragmauser_version", False), ("pragmaforeign_keys=off", False),
                            ("pragmaforeign_keys", False), ("beginimmediate", False),
                            ("pragmaforeign_key_check", True), ("pragmauser_version=6", True), ("commit", True),
                            ("pragmaforeign_keys=on", False), ("pragmaforeign_keys", False), ("beginimmediate", False)):
            self.assertIn((sql, inside), steps, trace)
        with self.rt.read() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertTrue(all(t["strict"] for t in db.execute("PRAGMA table_list") if t["name"].startswith("rt_")))
            indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
            self.assertTrue({"rt_pending", "rt_history"} <= indexes)
            self.assertEqual([tuple(r) for r in db.execute("SELECT rowid,task_id,result_msg_id FROM rt_task ORDER BY rowid")],
                             [(8, "Tz", 45), (15, "Ta", None)])
            self.assertNotIn("泄漏内容", db.execute("SELECT prompt_text FROM rt_task WHERE task_id='Ta'").fetchone()[0])
            self.assertEqual(db.execute("SELECT adapter_type FROM rt_seat WHERE seat_id='web_chatgpt'").fetchone()[0],
                             "mcp_agent")
        self.assertEqual(self.rt.append_host_interject("old", text="补充", request_id="note")["msg_id"], 88)
        self.assertFalse((self.root / "data/hub.sqlite3").exists())

    def test_invalid_v5_history_rolls_back_rebuild(self):
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        with self.rt._write() as db:
            use_legacy_schema(db, 5)
        # 仅在隔离库构造外键损坏，确认独立迁移事务不会提交半成品。
        with file_lock(self.rt.lock):
            db = sqlite3.connect(self.rt.path, autocommit=True)
            try:
                db.execute("PRAGMA wal_autocheckpoint=0")
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE rt_task SET result_msg_id=99 WHERE seat_id='codex'")
                db.execute("COMMIT")
            finally:
                db.close()
        with self.assertRaisesRegex(HubError, "外键"):
            self.rt.append_host_interject(mid, text="不得落库", request_id="broken")
        with self.rt.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name LIKE '%_v6'").fetchall())
            self.assertEqual(db.execute("SELECT count(*) FROM rt_message").fetchone()[0], 0)
            self.assertEqual(len(db.execute("PRAGMA foreign_key_check").fetchall()), 1)

    def test_v4_migrates_on_write_and_default_workspace_is_off(self):
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        before = self.rt.read_detail(mid)
        with self.rt._write() as db:
            use_legacy_schema(db, 4)
        legacy = RoundtableStore(self.root)
        self.assertEqual(legacy.read_detail(mid), before)
        with legacy.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
        legacy.ensure_ready()
        self.assertEqual(legacy.read_detail(mid), before)
        self.assertIsNone(legacy.get_meeting(mid)["workspace_path"])
        self.assertEqual(legacy.create_meeting(**self.args)["meeting_id"], mid)
        with legacy.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)

    def test_workspace_checked_before_normalizing_and_saved_separately(self):
        folder = self.root / "Demo 源码"
        folder.mkdir()
        (folder / "sub").mkdir()
        link = self.root / "跳转"
        _winapi.CreateJunction(str(folder), str(link))
        self.addCleanup(link.rmdir)
        self.assertTrue(link.is_junction())
        for path in (42, False, " ", ".", "Demo 源码", str(self.rt.path), str(folder / "missing"),
                     str(self.root), str(self.rt.directory),
                     str(folder) + "\n", str(folder) + "\t", str(folder) + "\0", str(link),
                     str(link / "sub"), str(link / ".." / folder.name)):
            with self.subTest(path=path):
                with self.assertRaises(HubError) as err:
                    self.rt.create_meeting(**self.args, workspace_path=path)
                self.assertEqual(err.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.rt.list_meetings(), [])
        args = dict(self.args, workspace_path=str(folder / "sub" / ".."), scope=None)
        # 测试外部来源一律不接受 ..。在合成正式安装中保留旧版安全归一化与重放覆盖。
        with self.assertRaises(HubError):
            self.rt.create_meeting(**args)
        with patch("memhub.config.ROOT", self.rt.runtime.install_root), patch.dict(os.environ):
            os.environ.pop("MEMHUB_TEST_HOST")
            self.rt = RoundtableStore(self.root / "用户乙")
        with self.assertRaises(HubError):
            self.rt.create_meeting(**dict(args, workspace_path=str(link / ".." / folder.name)))
        mid = self.rt.create_meeting(**args)["meeting_id"]
        m = self.rt.get_meeting(mid)
        self.assertIsNone(m["scope"])
        self.assertEqual(m["workspace_path"], os.path.normcase(str(folder)))
        with self.assertRaises(HubError) as err:
            self.rt.create_meeting(**dict(args, workspace_path=str(folder / "sub")))
        self.assertEqual(err.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_v3_upgrades_only_old_defaults_and_preserves_snapshots(self):
        defaults = self.rt.list_seats()
        use_mcp_seats(self.rt, "antigravity", "claude")
        prefs = self.rt.save_appearance(dict(seat_names={"claude": "小橙"}))["appearance"]
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["antigravity", "claude"]))["meeting_id"]
        before = self.rt.read_detail(mid)
        with self.rt._write() as db:
            use_legacy_schema(db, 3)
        self.assertEqual(self.rt.get_appearance(), prefs)
        self.assertEqual(self.rt.read_detail(mid), before)
        with self.rt.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
        self.rt.ensure_ready()
        with self.rt.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
        self.assertEqual(self.rt.read_detail(mid), before)
        for old, new in zip(defaults, self.rt.list_seats()):
            self.assertEqual((new["adapter_type"], new["config_json"]), (old["adapter_type"], old["config_json"]))
        self.assertEqual(self.rt.list_seats()[2]["display_name"], "小橙")
        use_mcp_seats(self.rt, "claude")
        self.rt.ensure_ready()
        self.assertEqual(self.rt.list_seats()[2]["adapter_type"], "mcp_agent")

    def test_v3_custom_channels_and_configs_survive(self):
        self.rt.upsert_seat(dict(seat_id="antigravity", adapter_type="mcp_agent", display_name="窗口",
                                 config={"timeout_s": 60}))
        self.rt.upsert_seat(dict(seat_id="claude", adapter_type="codex_cli", display_name="另配"))
        before = self.rt.list_seats()
        with self.rt._write() as db:
            use_legacy_schema(db, 3)
        self.rt.ensure_ready()
        self.assertEqual(self.rt.list_seats(), before)

    def test_review_channel_uses_current_seat_and_retry_while_turn_uses_snapshot(self):
        workspace = self.root / "review"
        workspace.mkdir()
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["claude"], workspace_path=str(workspace)))["meeting_id"]
        config = {"model": "custom-model", "models": {"deep": "custom-deep"}, "timeout_s": 30}
        seat = dict(seat_id="claude", display_name="小橙", adapter_type="agy_cli", config=config)
        self.rt.upsert_seat(seat)
        for invalid in (dict(seat, adapter_type="codex_cli"), dict(seat, config={"models": {"x": "bad"}})):
            with self.assertRaises(HubError):
                self.rt.upsert_seat(invalid)
        review = self.rt.request_claude_review(mid, request_id="ask")
        claimed = self.rt.claim_next_pending_auto_task()
        self.assertEqual(json.loads(claimed["seat"]["config_json"]), config)
        self.assertIn("只读查阅", claimed["prompt_text"])
        self.rt.fail_task(review["task_id"], generation_epoch=0, attempt_no=1, error_text="失败")
        use_mcp_seats(self.rt, "claude")
        self.rt.retry_task(review["task_id"], request_id="retry")
        self.assertIsNone(self.rt.claim_next_pending_auto_task())
        view = self.rt.read_detail(mid, for_task_id=review["task_id"])
        self.assertIn("不要使用工具", view["turn_prompt"])
        self.assertNotIn(os.path.normcase(str(workspace)), view["turn_prompt"])
        self.assertNotIn("workspace_path", view["meeting"])
        current = next(t for t in view["active_tasks"] if t["task_id"] == review["task_id"])
        self.rt.submit_mcp_reply(review["task_id"], generation_epoch=0, raw_text="冷审意见", request_id="post",
                                 attempt_no=current["attempt_no"], prompt_rev=current["prompt_rev"])
        self.rt.resume_meeting(mid, request_id="resume")
        turn = self.rt.claim_next_pending_auto_task()
        self.assertEqual((turn["kind"], turn["seat"]["adapter_type"]), ("auto_turn", "agy_cli"))
        self.assertIn("只读查阅", turn["prompt_text"])
        self.assertIn("claude-sonnet-5-5-high", turn["seat"]["config_json"])

    def test_v2_appearance_read_is_cold_and_migration_preserves_history(self):
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.append_host_interject(mid, text="旧库记录", request_id="host")
        before = self.rt.read_detail(mid)
        with self.rt._write() as db:
            use_legacy_schema(db, 2)
        other = RoundtableStore(self.root)

        def files():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in other.directory.iterdir()}

        cold = files()
        self.assertEqual(other.get_appearance()["host_name"], "群主")
        self.assertEqual(files(), cold)
        self.assertEqual(other.read_detail(mid), before)
        other.ensure_ready()
        with other.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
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
        prompt = self.rt.web_prompt(web["task_id"], **web_revision(web))
        self.rt.mark_copied(web["task_id"], request_id="copy", **web_revision(web))
        self.assertIn("哈基咪（席位 ID: web_gemini）", prompt)
        self.assertIn('"host_name":"饲养员"', prompt)
        self.assertIn('"codex":"防御龙"', prompt)
        self.rt.save_appearance(dict(seat_names={"codex": "小龙"}))
        confirmed_paste(self.rt, mid, raw_text="TARGET: @防御龙\nSUMMARY: 赞同", request_id="web")
        host, reply = self.rt.read_detail(mid)["messages"]
        self.assertEqual((host["sender_name"], reply["sender_name"]), ("饲养员", "哈基咪"))
        self.assertEqual((reply["target_seat_id"], reply["target_label"]), ("codex", "@防御龙"))

    def test_cloud_whitelist(self):
        hub = Service(self.root)
        cloud = Cloud(hub)
        cloud.config(self.root / "cloud")
        before = hub.db.path.read_bytes()
        mid = self.rt.create_meeting(**dict(self.args, topic="仅本机-XYZ"))["meeting_id"]
        self.rt.touch_mcp_heartbeat(mid)
        self.assertTrue((self.root / "data/rt_mcp_hb" / (mid + ".json")).is_file())
        self.assertEqual(before, hub.db.path.read_bytes())
        sid = cloud.push()["snapshot_id"]
        with zipfile.ZipFile(self.root / "cloud/snapshots" / (sid + ".zip")) as archive:
            self.assertFalse(any("roundtable" in name or "rt_mcp_hb" in name for name in archive.namelist()))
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
        a, b = (EngineLease(self.rt.runtime) for _ in range(2))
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

    def test_swapped_data_directory_must_not_receive_writes_or_lease(self):
        lease = EngineLease(self.rt.runtime)
        self.addCleanup(lease.release)
        target = self.root / "独立用户"
        target.mkdir()
        directory = self.rt.directory
        directory.rename(self.root / "原数据")
        _winapi.CreateJunction(str(target), str(directory))
        self.addCleanup(directory.rmdir)
        with self.assertRaises(HubError):
            self.rt.create_meeting(**self.args)
        with self.assertRaises(HubError):
            lease.try_acquire()
        self.assertEqual(list(target.iterdir()), [])

    def test_old_web_receipts_rejected_even_with_forced_attribution(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_gemini"], enable_round_gate=False))["meeting_id"]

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
        self.assertEqual(self.rt.web_prompt(tid, **web_revision(refreshed)), refreshed["prompt_text"])
        copied = self.rt.mark_copied(tid, request_id="copy", **web_revision(refreshed))
        self.assertNotIn("prompt_text", copied)
        for receipt in (old, retried, tid):
            with self.assertRaises(HubError):
                send(receipt, forced_task_id=tid)
        self.assertEqual(len(self.rt.read_detail(mid)["messages"]), 1)
        self.assertEqual(send(latest, forced_task_id=tid)["current_round"], 2)
        with self.assertRaises(HubError):
            self.rt.ingest_web_reply(mid, raw_text="无头", forced_task_id=tid, request_id="next")

    def server(self):
        return SimpleNamespace(roundtable=RoundtableEngine(Service(self.root, initialize=False), self.rt))

    def tasks(self, mid):
        return {t["seat_id"]: t for t in self.rt.poll_meeting(mid)["active_tasks"]}

    def complete_auto(self, text="自动意见", agree=False):
        task = self.rt.claim_next_pending_auto_task()
        self.assertEqual(task["kind"], "auto_turn")
        return self.rt.complete_task_with_message(task["task_id"], generation_epoch=task["generation_epoch"],
            attempt_no=task["attempt_no"], reply=dict(summary=text, full_text=text, consensus=agree))

    def post(self, task, text):
        return self.rt.submit_mcp_reply(task["task_id"], generation_epoch=task["generation_epoch"],
                                        attempt_no=task["attempt_no"], prompt_rev=task["prompt_rev"],
                                        raw_text=text, request_id="post-" + task["task_id"])

    def test_interjection_invalidates_window_receipt(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt"]))["meeting_id"]
        task, = self.rt.read_detail(mid)["active_tasks"]
        self.rt.append_host_interject(mid, text="更新题意", request_id="new")
        changed, = self.rt.read_detail(mid)["active_tasks"]
        self.assertGreater(changed["prompt_rev"], task["prompt_rev"])
        with self.assertRaisesRegex(HubError, "修订"):
            self.post(task, "旧回复")
        with self.assertRaises(HubError):
            self.rt.submit_mcp_reply(task["task_id"], generation_epoch=0, raw_text="未重读", request_id="old")
        self.post(changed, "新回复")
        self.assertNotIn("旧回复", str(self.rt.read_detail(mid)))

    def test_seat_mode_only_changes_future_snapshots(self):
        opts = dict(self.args, seat_ids=["web_chatgpt"])
        first = self.rt.create_meeting(**opts)["meeting_id"]
        self.assertEqual(self.tasks(first)["web_chatgpt"]["kind"], "mcp_turn")
        server = self.server()
        for sid, mode in (("claude", "web_relay"), ("web_chatgpt", "agy_cli")):
            with self.assertRaises(HubError):
                self.rt.set_seat_mode(sid, mode)
        body = dict(seat_id="web_chatgpt", adapter_type="web_relay")
        web_api.write(server, "rt_seat_mode", None, body)
        second = self.rt.create_meeting(**dict(opts, request_id="new"))["meeting_id"]
        self.rt.set_seat_mode("web_chatgpt", "mcp_agent")
        for mid, mode in ((first, "mcp_agent"), (second, "web_relay")):
            seat, = json.loads(self.rt.get_meeting(mid)["participants_snapshot_json"])
            self.assertEqual(seat["adapter_type"], mode)
        self.assertEqual(self.tasks(second)["web_chatgpt"]["kind"], "web_relay")

    def second_round(self, multi=False):
        seats = ["web_gemini", "web_chatgpt", "codex"]
        if multi:
            use_mcp_seats(self.rt, "claude")
            seats.append("claude")
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=seats, enable_round_gate=False))["meeting_id"]
        self.complete_auto("首轮独立发言")
        for t in self.tasks(mid).values():
            if t["kind"] == "mcp_turn":
                self.assertNotIn("首轮独立发言", json.dumps(
                    self.rt.read_detail(mid, for_task_id=t["task_id"]), ensure_ascii=False))
                self.post(t, "首轮窗口")
        confirmed_paste(self.rt, mid, raw_text="首轮网页", request_id="web1")
        self.assertEqual(self.rt.get_meeting(mid)["current_round"], 2)
        return mid

    def test_old_prompt_redacted_at_delivery_without_changing_task_receipt(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt", "web_gemini"]))["meeting_id"]
        # 旧版在组装时未脱敏，模拟数据库中尚未交付的两份缓存。
        with self.rt._write() as db:
            db.execute("UPDATE rt_task SET prompt_text=replace(prompt_text,?,?) WHERE meeting_id=?",
                       ("讨论", r"D:\\private-place\\old.txt", mid))
        web = self.tasks(mid)["web_gemini"]
        work = self.tasks(mid)["web_chatgpt"]
        prompt = self.rt.web_prompt(web["task_id"], **web_revision(web))
        self.assertEqual(prompt, web["prompt_text"])
        self.assertIn("TASK: " + web["task_id"] + "#0.1.1", prompt)
        self.assertNotIn("private-place", prompt)
        self.assertNotIn("private-place", self.rt.read_detail(mid, for_task_id=work["task_id"])["turn_prompt"])
        self.rt.mark_copied(web["task_id"], request_id="copied", **web_revision(web))
        with self.rt.read() as db:
            self.assertTrue(all("private-place" in r[0] for r in db.execute("SELECT prompt_text FROM rt_task")))

    def test_old_mcp_warning_filtered_only_on_read(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt"]))["meeting_id"]
        tid = self.tasks(mid)["web_chatgpt"]["task_id"]
        view = dict(for_task_id=tid, for_seat_id="web_chatgpt", readonly=True)
        prompt = self.rt.read_detail(mid, **view)["turn_prompt"]
        self.assertNotIn(WORK_WARNING, prompt)
        old = "for_task_id=" + tid + "\r\n" + WORK_WARNING + "\r\nfor_seat_id=web_chatgpt\n" + prompt
        with self.rt._write() as db:
            db.execute("UPDATE rt_task SET prompt_text=? WHERE task_id=?", (old, tid))
        self.assertEqual(self.rt.read_detail(mid, **view)["turn_prompt"], old.replace(WORK_WARNING + "\r\n", ""))
        with self.rt.read() as db:
            self.assertEqual(db.execute("SELECT prompt_text FROM rt_task WHERE task_id=?", (tid,)).fetchone()[0], old)

    def test_parallel_visibility_recent_and_pages(self):
        mid = self.second_round()
        tasks = self.tasks(mid)
        self.assertEqual(set(tasks), {"codex", "web_chatgpt", "web_gemini"})
        web = tasks["web_gemini"]
        self.assertIn("首轮独立发言", web["prompt_text"])
        self.assertEqual((web["prompt_rev"], web["stale"]), (1, 0))
        work = tasks["web_chatgpt"]
        self.complete_auto("本轮不可泄漏")
        self.assertEqual(self.tasks(mid)["web_gemini"], web)
        for view in (dict(for_task_id=work["task_id"]), dict(for_seat_id="web_chatgpt")):
            page = self.rt.read_detail(mid, limit=2, **view)
            self.assertNotIn("本轮不可泄漏", json.dumps(page, ensure_ascii=False))
            self.assertTrue(page["has_more"])
            self.assertEqual(page["messages"][0]["full_text"], "首轮独立发言")
            tail = self.rt.read_detail(mid, limit=1, after_msg_id=page["next_after_msg_id"], **view)
            self.assertFalse(tail["has_more"])
            self.assertEqual(tail["messages"][0]["full_text"], "首轮网页")
        self.rt.append_host_interject(mid, text="保留这条", request_id="host2")
        page = self.rt.read_detail(mid, for_task_id=work["task_id"], include_full=True)
        self.assertIn("保留这条", page["turn_prompt"])
        self.assertEqual(page["messages"][-1]["full_text"], "保留这条")
        self.assertNotIn("本轮不可泄漏", json.dumps(page, ensure_ascii=False))
        refreshed = self.tasks(mid)["web_gemini"]
        self.assertEqual((refreshed["prompt_rev"], refreshed["stale"]), (2, 1))
        self.assertIn("保留这条", refreshed["prompt_text"])
        self.rt.mark_copied(web["task_id"], request_id="copy", **web_revision(refreshed))
        copied = self.tasks(mid)["web_gemini"]
        self.post(self.tasks(mid)["web_chatgpt"], "本轮窗口")
        self.assertEqual(self.tasks(mid)["web_gemini"], copied)
        self.assertNotIn("本轮不可泄漏", copied["prompt_text"])
        self.assertNotIn("本轮窗口", copied["prompt_text"])
        self.assertNotIn("本轮不可泄漏", json.dumps(
            self.rt.read_detail(mid, for_seat_id="web_chatgpt"), ensure_ascii=False))

    def test_v5_auto_still_pending_adds_missing_mcp_without_waiting_for_reply(self):
        mid = self.second_round()
        with self.rt._write() as db:
            db.execute("DELETE FROM rt_task WHERE round_no=2 AND kind IN ('mcp_turn','web_relay')")
            use_legacy_schema(db, 5)
        self.assertEqual(set(self.tasks(mid)), {"codex"})
        self.rt.ensure_ready()
        self.assertEqual(set(self.tasks(mid)), {"codex", "web_chatgpt", "web_gemini"})
        self.assertIn("首轮网页", self.tasks(mid)["web_gemini"]["prompt_text"])
        self.assertEqual(self.tasks(mid)["web_chatgpt"]["kind"], "mcp_turn")

    def test_v5_parallel_web_slot_is_reissued_with_private_history(self):
        mid = self.second_round()
        self.complete_auto("自动席")
        self.rt.upsert_seat(dict(seat_id="web_chatgpt", adapter_type="web_relay", display_name="自定义",
                                 config={"timeout_s": 90}))
        with self.rt._write() as db:
            db.execute("""UPDATE rt_task SET task_id='Told',prompt_text='TASK: Told#0.1.1'
                WHERE meeting_id=? AND round_no=2 AND kind='web_relay'""", (mid,))
            use_legacy_schema(db, 5)
        self.assertEqual(self.tasks(mid)["web_gemini"]["prompt_text"], "")
        self.rt.ensure_ready()
        seat = next(s for s in self.rt.list_seats() if s["seat_id"] == "web_chatgpt")
        self.assertEqual((seat["adapter_type"], json.loads(seat["config_json"])), ("web_relay", {"timeout_s": 90}))
        web = self.tasks(mid)["web_gemini"]
        self.assertIn("首轮网页", web["prompt_text"])
        self.assertNotIn("自动席", web["prompt_text"])
        self.post(self.tasks(mid)["web_chatgpt"], "窗口意见")
        self.assertEqual(self.tasks(mid)["web_gemini"], web)
        self.assertEqual((web["prompt_rev"], web["stale"]), (2, 1))
        self.rt.mark_copied("Told", request_id="copy", **web_revision(web))
        with self.assertRaises(HubError):
            self.rt.ingest_web_reply(mid, raw_text="TASK: Told#0.1.1\n旧回包", request_id="stale")

    def test_retry_after_cancel_keeps_web_parallel(self):
        mid = self.second_round(multi=True)
        self.complete_auto()
        tasks = self.tasks(mid)
        web = tasks["web_chatgpt"]["task_id"]
        self.rt.fallback_web(web, request_id="fallback", expected_state_version=self.rt.state_version(mid))
        self.rt.cancel_meeting(mid, request_id="cancel")
        self.rt.retry_task(web, request_id="web-retry")
        self.rt.retry_task(tasks["claude"]["task_id"], request_id="work-retry")
        self.rt.resume_meeting(mid, request_id="resume")
        retried = self.tasks(mid)["web_chatgpt"]
        self.assertIn("首轮网页", retried["prompt_text"])
        self.post(self.tasks(mid)["claude"], "重试后回复")
        self.assertEqual(self.tasks(mid)["web_chatgpt"], retried)

    def test_fallback_is_parallel_and_rejects_late_post(self):
        mid = self.second_round(multi=True)
        tasks = self.tasks(mid)
        tid = tasks["web_chatgpt"]["task_id"]
        server = self.server()

        def fallback(**params):
            return web_api.write(server, "rt_task_action", tid,
                                 dict(action="fallback_web", request_id="fallback", **params))

        old = self.rt.state_version(mid)
        self.rt.append_host_interject(mid, text="补充", request_id="host1")
        with self.assertRaises(HubError):
            fallback()
        with self.assertRaises(HubError) as err:
            fallback(expected_state_version=old)
        self.assertEqual(err.exception.code, "VERSION_CONFLICT")
        version = self.rt.state_version(mid)
        result = fallback(expected_state_version=version)
        self.assertEqual(result, fallback(expected_state_version=version))
        web = self.tasks(mid)["web_chatgpt"]
        self.assertEqual((web["task_id"], web["kind"], web["attempt_no"], web["prompt_rev"], web["stale"]),
                         (tid, "web_relay", 2, 3, 0))  # 插话与转网页各推进一次提示修订。
        self.rt.append_host_interject(mid, text="再补充", request_id="host2")
        self.assertIn("首轮网页", web["prompt_text"])
        self.rt.mark_copied(tid, request_id="early", **web_revision(self.tasks(mid)["web_chatgpt"]))
        copied = self.tasks(mid)["web_chatgpt"]
        self.complete_auto("自动已到")
        with self.assertRaises(HubError) as err:
            self.post(tasks["web_chatgpt"], "迟到")
        self.assertEqual(err.exception.code, "INVALID_STATE")
        self.post(self.tasks(mid)["claude"], "窗口已到")
        ready = self.tasks(mid)
        self.assertEqual(set(ready), {"web_chatgpt", "web_gemini"})
        self.assertEqual(ready["web_chatgpt"], copied)
        for t in ready.values():
            self.assertIn("再补充", t["prompt_text"])
            for text in ("自动已到", "窗口已到"):
                self.assertNotIn(text, t["prompt_text"])

    def test_fallback_during_pause_only_prepares_the_current_package(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt"]))["meeting_id"]
        version = self.rt.pause_meeting(mid, request_id="pause")["state_version"]
        tid = self.tasks(mid)["web_chatgpt"]["task_id"]
        result = self.rt.fallback_web(tid, request_id="switch", expected_state_version=version)
        self.assertEqual(result["pause_reason"], "manual")
        self.assertIn(tid + "#0.2.2", self.tasks(mid)["web_chatgpt"]["prompt_text"])

    def test_first_round_fallback_and_conditional_copy(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt", "codex"]))["meeting_id"]
        tid = self.tasks(mid)["web_chatgpt"]["task_id"]
        self.rt.fallback_web(tid, request_id="switch", expected_state_version=1)
        self.assertIn(tid + "#0.2.2", self.tasks(mid)["web_chatgpt"]["prompt_text"])
        self.rt.append_host_interject(mid, text="变更", request_id="note")
        token = dict(expected_epoch=0, expected_attempt=2, expected_rev=3)
        for key in token:
            with self.assertRaises(HubError):
                self.rt.mark_copied(tid, request_id="copy", **{**token, key: token[key] - 1})
            self.assertEqual(self.tasks(mid)["web_chatgpt"]["stale"], 1)
        self.rt.mark_copied(tid, request_id="copy", **token)
        self.rt.pause_meeting(mid, request_id="pause")
        with self.assertRaises(HubError):
            self.rt.ingest_web_reply(mid, raw_text="迟到", request_id="clip", require_active=True)
        self.assertEqual(self.tasks(mid)["web_chatgpt"]["stale"], 0)

    def test_cross_process_heartbeat_and_poll_without_sqlite_writes(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt", "codex"]))["meeting_id"]
        task = self.tasks(mid)["web_chatgpt"]
        server = self.server()
        path = self.root / "data/rt_mcp_hb" / (mid + ".json")

        def health():
            poll = web_api.get(server, "rt_poll", dict(meeting_id=mid, state_version=str(self.rt.state_version(mid))))
            self.assertNotIn("active_tasks", poll)
            return poll["mcp_health"]

        self.assertIsNone(health())
        self.complete_auto()
        self.assertEqual(health()["message"], "ChatGPT Work 暂未连线")
        self.assertFalse(path.exists())
        version = self.rt.state_version(mid)
        with file_lock(self.rt.lock, timeout=0):
            subprocess.run([str(PYTHON), *FLAGS, "-c",
                "from memhub.roundtable.store import RoundtableStore; import sys; "
                "from memhub.config import worker_root; "
                "RoundtableStore(worker_root(sys.argv[1])).read_detail(sys.argv[2], for_task_id=sys.argv[3])",
                str(self.root), mid, task["task_id"]], env=environment(self.root), check=True, timeout=10)
            claim = json.loads(path.read_text("utf-8"))
            self.assertEqual((claim["task_id"], claim["generation_epoch"], claim["attempt_no"]),
                             (task["task_id"], 0, 1))
            start = claim["claimed_at"]
            with patch.object(store, "time", return_value=start + 41):
                self.assertEqual(health()["status"], "offline")
                self.rt.touch_mcp_heartbeat(mid)
                self.assertEqual(health()["status"], "offline")
                self.rt.touch_mcp_heartbeat(mid, for_task_id=task["task_id"])
                self.assertEqual(health()["status"], "online")
            with patch.object(store, "time", return_value=start + 151):
                self.rt.read_detail(mid, for_task_id=task["task_id"])
                self.assertEqual(health()["message"], "ChatGPT Work 思考超时")
            changed = json.loads(path.read_text("utf-8"))
            self.assertEqual(changed["claimed_at"], start)
            self.assertEqual(changed["last_seen_at"], start + 151)
        self.assertEqual(self.rt.state_version(mid), version)
        with patch("os.replace", side_effect=PermissionError):
            self.rt.touch_mcp_heartbeat(mid)
        self.assertEqual(json.loads(path.read_text("utf-8")), changed)
        self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_migration_refreshes_pending_local_turn_and_review_only(self):
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.request_claude_review(mid, request_id="review")
        with self.rt._write() as db:
            db.execute("UPDATE rt_task SET prompt_text='旧提示词' WHERE status='pending'")
            use_legacy_schema(db, 5)
        self.rt.ensure_ready()
        with self.rt.read() as db:
            prompts = dict(db.execute("SELECT kind,prompt_text FROM rt_task WHERE status='pending'"))
        self.assertEqual(set(prompts), {"auto_turn", "claude_review"})
        for text in prompts.values():
            self.assertIn("仅限只读讨论与事实查证", text)

    def test_health_prioritizes_slow_second_seat_and_uses_snapshot_name(self):
        self.rt.upsert_seat(dict(seat_id="second", display_name="第二席", adapter_type="mcp_agent"))
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt", "second"]))["meeting_id"]
        other = self.tasks(mid)["second"]
        self.rt.upsert_seat(dict(seat_id="second", display_name="改名", adapter_type="mcp_agent"))
        with patch.object(store, "time", return_value=10):
            self.rt.read_detail(mid, for_task_id=other["task_id"])
        with patch.object(store, "time", return_value=161):
            for refresh in (False, True):
                if refresh:
                    self.rt.touch_mcp_heartbeat(mid)
                health = self.rt.poll_meeting(mid)["mcp_health"]
                self.assertEqual((health["task_id"], health["message"]), (other["task_id"], "第二席 思考超时"))

    def test_invalid_wait_view_never_renews_or_waits(self):
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        hub = Service(self.root, initialize=False)
        with patch.object(RoundtableEngine, "wait_for_update", side_effect=AssertionError("非法请求不应等待")):
            for view in (dict(for_seat_id="unknown"), dict(for_task_id=self.tasks(mid)["codex"]["task_id"]),
                         dict(for_task_id="missing")):
                with self.assertRaises(HubError):
                    web_api.invoke_mcp(hub, "roundtable_read", action="detail", meeting_id=mid, wait_s=1, **view)
        self.assertFalse((self.root / "data/rt_mcp_hb").exists())

    def test_wait_s_renewal_and_no_review_claim_or_unverified_path(self):
        use_mcp_seats(self.rt, "claude")
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt"]))["meeting_id"]
        folder = self.root / "data/rt_mcp_hb"
        for fake in ("../x", "f" * 32, mid + " ", mid.upper()):
            self.rt.touch_mcp_heartbeat(fake)
        review = self.rt.request_claude_review(mid, request_id="review")
        self.rt.read_detail(mid, for_task_id=review["task_id"])
        self.assertFalse(folder.exists())
        hub = Service(self.root, initialize=False)
        ticks = []

        def wait(engine, meeting_id, *, after_state_version, wait_s):
            hb = json.loads((folder / (mid + ".json")).read_text("utf-8"))
            ticks.append((wait_s, hb["last_seen_at"]))
            return engine.store.get_meeting(meeting_id)

        with (patch.object(RoundtableEngine, "wait_for_update", wait), file_lock(self.rt.lock, timeout=0),
              patch.object(store, "time", side_effect=[100, 105, 110])):
            web_api.invoke_mcp(hub, "roundtable_read", action="detail", meeting_id=mid,
                               wait_s=12, for_seat_id="web_chatgpt")
        self.assertEqual(ticks, [(5, 100), (5, 105), (2, 110)])
        heartbeat = json.loads((folder / (mid + ".json")).read_text("utf-8"))
        self.assertIn("last_seen_at", heartbeat)
        self.assertNotIn("claimed_at", heartbeat)

    def gated(self, **options):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt"], **options))["meeting_id"]
        self.post(self.tasks(mid)["web_chatgpt"], "SUMMARY: 统筹依据\nDISSENT: 预算\n<<<RT_BODY>>>\n仅正文")
        return mid

    def claim_gate(self):
        self.assertTrue(self.rt.scheduler_state()[1])
        gate = self.rt.claim_next_pending_auto_task()
        self.assertEqual((gate["kind"], gate["seat"]["seat_id"], gate["status"]),
                         ("round_gate", "antigravity", "running"))
        return gate

    def settle(self, gate, *questions):
        raw = "<<<RT_GATE>>>\nNEED_HOST: " + ("YES" if questions else "NO")
        reply = parse_gate_reply(raw + "".join("\nQ: " + q for q in questions))
        return self.rt.complete_gate(gate["task_id"], generation_epoch=gate["generation_epoch"],
                                     attempt_no=gate["attempt_no"], reply=reply)

    def test_web_and_mcp_creation_can_disable_gate(self):
        server = self.server()
        body = dict(title="讨论", topic="主题", seat_ids=["web_chatgpt"], enable_round_gate=False)
        first = web_api.write(server, "rt_create", None, dict(body, request_id="create-web"))
        other = web_api.invoke_mcp(server.roundtable.hub, "roundtable_act", action="create",
                                   **body, request_id="create-mcp")
        for state in (first, other):
            self.assertEqual(state["enable_round_gate"], 0)
            mid = state["meeting_id"]
            self.assertEqual(self.post(self.tasks(mid)["web_chatgpt"], "继续")["current_round"], 2)
        self.assertFalse((self.root / "data/hub.sqlite3").exists())

    def test_frozen_meeting_roles_and_manual_gate_takeover(self):
        server = self.server()
        hub = Service(self.root)
        hub.record("global", "preference", "说明", "先别给出判断", slot="user_card", sync=False)
        body = dict(title="讨论", topic="选方案", seat_ids=["web_chatgpt"], coordinator="claude",
                    include_context=False, expected_seat_modes={"web_chatgpt": "mcp_agent"})
        with self.assertRaises(HubError):
            web_api.write(server, "rt_create", None, dict(body, request_id="fake", initiator="codex"))
        created = web_api.invoke_mcp(hub, "roundtable_act", agent="codex", action="create", request_id="m", **body)
        mid = created["meeting_id"]
        m = RoundtableStore(self.root).get_meeting(mid)
        self.assertEqual((m["initiator"], m["coordinator"], m["gate_seat"]), ("codex", "claude", "codex"))
        self.assertEqual(m["context_snapshot"], "")
        self.post(self.tasks(mid)["web_chatgpt"], "先看证据")
        task = self.rt.claim_next_pending_auto_task()
        self.assertEqual((task["kind"], task["seat"]["adapter_type"]), ("round_gate", "codex_cli"))
        self.rt.fail_task(task["task_id"], generation_epoch=task["generation_epoch"], attempt_no=task["attempt_no"],
                          error_text="无法自动提问")
        answer = self.rt.answer_gate(mid, request_id="manual", expected_state_version=self.rt.state_version(mid),
                                     text="请逐项核对依据")
        self.assertEqual(answer["current_round"], 2)
        self.post(self.tasks(mid)["web_chatgpt"], "完成核对")
        self.rt.upsert_seat(dict(seat_id="codex", display_name="停用", adapter_type="codex_cli", enabled=False))
        self.assertIsNone(self.rt.claim_next_pending_auto_task())
        self.assertEqual(self.rt.get_meeting(mid)["pause_reason"], "gate_failed")
        manual = web_api.write(server, "rt_create", None, dict(body, request_id="w", gate_seat="manual"))
        self.assertEqual(manual["initiator"], "manual")
        state = self.post(self.tasks(manual["meeting_id"])["web_chatgpt"], "待核验")
        self.assertEqual(state["pause_reason"], "need_host")

    def test_skip_inflight_gate_needs_version_and_invalidates_attempt(self):
        server = self.server()
        mid = self.gated()
        t = self.claim_gate()
        for params in ({}, {"expected_state_version": None}, {"expected_state_version": 1}):
            with self.assertRaises(HubError):
                web_api.write(server, "rt_action", mid, dict(action="skip_gate", request_id="skip", **params))
        self.assertEqual(self.tasks(mid)["antigravity"]["status"], "running")
        result = self.rt.skip_gate(mid, request_id="skip", expected_state_version=self.rt.state_version(mid))
        self.assertEqual((result["current_round"], result["generation_epoch"]), (2, 1))
        self.assertEqual(self.settle(t, "作废")["status"], "discarded")
        self.assertEqual(set(self.tasks(mid)), {"web_chatgpt"})

    def test_gate_no_yes_and_limit_without_inviting_antigravity(self):
        folder = self.root / "workspace"
        folder.mkdir()
        hub = Service(self.root)
        hub.record("demo", "fact", "上下文", "共享", sync=False)
        text, seq = build_context_snapshot(hub, "demo")
        self.assertIn("共享", text)
        mid = self.gated(workspace_path=str(folder), context_snapshot=text, source_change_seq=seq)
        self.rt.upsert_seat(dict(seat_id="antigravity", adapter_type="agy_cli", display_name="统筹",
                                 config={"timeout_s": 12}))
        gate = self.claim_gate()
        # 本场提问席已冻结配置，随后更改的通道配置只能影响新会议。
        self.assertEqual(json.loads(gate["seat"]["config_json"]), {})
        self.assertEqual(json.loads(next(s for s in self.rt.list_seats()
                                          if s["seat_id"] == "antigravity")["config_json"]), {"timeout_s": 12})
        self.assertEqual(gate["meeting"]["effort"], "fast")
        self.assertIsNone(gate["meeting"].get("workspace_path"))
        for text in ("统筹依据", "预算", "<<<RT_GATE>>>"):
            self.assertIn(text, gate["prompt_text"])
        for text in ("仅正文", "共享", "workspace"):
            self.assertNotIn(text, gate["prompt_text"])
        self.assertEqual(self.settle(gate)["current_round"], 2)
        self.assertEqual(self.settle(gate, "迟到")["status"], "discarded")
        self.post(self.tasks(mid)["web_chatgpt"], "继续")
        yes = self.settle(self.claim_gate(), "选哪个", "预算呢")
        self.assertEqual((yes["pause_reason"], json.loads(yes["gate_questions_json"])),
                         ("need_host", ["选哪个", "预算呢"]))
        messages = self.rt.read_detail(mid)["messages"]
        self.assertEqual([msg["msg_type"] for msg in messages], ["speech", "speech", "gate_question"])
        self.assertIsNone(messages[-1]["consensus"])
        self.assertIn("预算呢", messages[-1]["full_text"])
        self.assertEqual(self.rt.cancel_meeting(mid, request_id="cancel")["pause_reason"], "need_host")
        note = self.rt.append_host_interject(mid, text="先备注", request_id="note")
        self.assertIsNone(note["gate_questions_json"])
        self.assertEqual(self.rt.get_meeting(mid)["gate_questions_json"], yes["gate_questions_json"])
        self.assertEqual(note["pause_reason"], "need_host")
        with self.assertRaises(HubError):
            self.rt.resume_meeting(mid, request_id="resume")
        server = self.server()
        body = dict(action="answer_gate", request_id="answer", text="选一", expected_state_version=note["state_version"])
        for args in (dict(body, text=" "), dict(body, expected_state_version=yes["state_version"])):
            with self.assertRaises(HubError):
                web_api.write(server, "rt_action", mid, args)
        self.assertEqual(self.rt.state_version(mid), note["state_version"])
        answer = web_api.write(server, "rt_action", mid, body)
        self.assertEqual(web_api.write(server, "rt_action", mid, body), answer)
        self.assertEqual((answer["current_round"], answer["gate_questions_json"]), (3, None))
        last = self.rt.read_detail(mid)["messages"][-1]
        self.assertEqual((last["msg_type"], last["full_text"], last["msg_id"]),
                         ("host_interject", "选一", answer["last_interject_msg_id"]))
        limit = self.post(self.tasks(mid)["web_chatgpt"], "继续")
        self.assertEqual(limit["pause_reason"], "max_rounds")
        self.assertFalse(self.tasks(mid))

    def test_empty_round_resume_and_add_rounds(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt"], max_rounds=2))["meeting_id"]
        for i in (1, 2):
            result = self.rt.skip_task(self.tasks(mid)["web_chatgpt"]["task_id"], request_id=f"skip{i}")
            self.assertEqual((result["pause_reason"], result["current_round"]), ("empty_round", i))
            self.assertFalse(self.tasks(mid))
            if i == 1:
                self.assertEqual(self.rt.resume_meeting(mid, request_id="resume")["current_round"], 2)
        with self.assertRaises(HubError):
            self.rt.resume_meeting(mid, request_id="no-room")
        self.assertEqual(self.rt.add_rounds(mid, request_id="more")["current_round"], 3)
        self.assertEqual(self.tasks(mid)["web_chatgpt"]["round_no"], 3)

    def test_interject_resets_votes_not_completion_and_consensus_short_circuits(self):
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.complete_auto(agree=True)
        self.rt.append_host_interject(mid, text="最近插话", request_id="note")
        self.rt.skip_task(self.tasks(mid)["web_gemini"]["task_id"], request_id="skip")
        gate = self.claim_gate()
        self.assertIn("最近插话", gate["prompt_text"])
        self.settle(gate)
        self.complete_auto(agree=True)
        result = confirmed_paste(self.rt, mid, raw_text="CONSENSUS: YES\nSUMMARY: 一致", request_id="ok")
        self.assertEqual(result["pause_reason"], "consensus")
        self.assertFalse(self.tasks(mid))

    def test_gate_failure_cancel_interrupt_and_retry(self):
        mid = self.gated()
        for n, action in enumerate(("cancel_pending", "cancel_running", "orphan", "interrupt", "failure"), 1):
            with self.subTest(action=action):
                t = self.tasks(mid)["antigravity"] if n == 1 else self.claim_gate()
                tid = t["task_id"]
                epoch = t["generation_epoch"]
                self.assertEqual(t["attempt_no"], n)
                if action.startswith("cancel"):
                    self.rt.cancel_meeting(mid, request_id=action)
                    status = "cancelled"
                elif action == "orphan":
                    self.assertEqual(self.rt.mark_orphaned_running_interrupted(), 1)
                    status = "interrupted"
                elif action == "interrupt":
                    self.rt.interrupt_attempt(tid, epoch, n)
                    status = "interrupted"
                else:
                    self.rt.fail_task(tid, generation_epoch=epoch, attempt_no=n, error_text="运行失败")
                    status = "failed"
                m = self.rt.poll_meeting(mid)
                self.assertEqual(m["pause_reason"], "gate_failed")
                self.assertEqual(m["active_tasks"][0]["status"], status)
                self.assertEqual(m["generation_epoch"], epoch + (action != "failure"))
                with self.assertRaises(HubError):
                    self.rt.resume_meeting(mid, request_id="resume")
                retried = self.rt.retry_task(tid, request_id=f"retry-{n}")
                self.assertEqual((retried["status"], retried["pause_reason"]), ("active", None))
                nxt = self.tasks(mid)["antigravity"]
                self.assertEqual((nxt["status"], nxt["generation_epoch"], nxt["attempt_no"]),
                                 ("pending", m["generation_epoch"], n + 1))
                self.assertEqual(self.settle(t, "旧代次")["status"], "discarded")
        self.assertEqual(self.settle(self.claim_gate())["current_round"], 2)

    def test_gate_interjection_manual_pause_and_late_results(self):
        for i, action in enumerate(("active", "manual", "manual_no", "manual_yes", "ready", "archive")):
            with self.subTest(action=action):
                mid = self.gated(request_id=f"m{i}")
                t = self.claim_gate()
                if action.startswith("manual"):
                    self.rt.pause_meeting(mid, request_id=f"pause{i}")
                if action == "ready":
                    result = self.rt.mark_ready_to_finalize(mid, request_id="ready")
                elif action == "archive":
                    result = self.rt.archive_meeting(mid, request_id="archive")
                elif action in ("manual_no", "manual_yes"):
                    result = self.settle(t, *(["有问题"] if action == "manual_yes" else []))
                else:
                    result = self.rt.append_host_interject(mid, text="群主新插话", request_id=f"note{i}")
                if action.startswith("manual"):
                    self.assertEqual((result["pause_reason"], result["current_round"]), ("manual", 1))
                    if action == "manual_yes":
                        self.assertEqual(json.loads(result["gate_questions_json"]), ["有问题"])
                        self.assertEqual(self.rt.read_detail(mid)["messages"][-1]["msg_type"], "gate_question")
                    result = self.rt.resume_meeting(mid, request_id=f"resume{i}")
                    if action == "manual_yes":
                        self.assertEqual((result["pause_reason"], result["current_round"]), ("need_host", 1))
                        result = self.rt.answer_gate(mid, expected_state_version=result["state_version"],
                                                     text="决定", request_id="decision")
                if action not in ("manual_no", "manual_yes"):
                    self.assertEqual(result["generation_epoch"], t["generation_epoch"] + 1)
                self.assertEqual(self.settle(t, "迟到")["status"], "discarded")
                if action in ("ready", "archive"):
                    self.assertIsNone(result["gate_questions_json"])
                    continue
                self.assertEqual(result["current_round"], 2)
                self.assertEqual(set(self.tasks(mid)), {"web_chatgpt"})
                if action in ("manual", "active"):
                    task = self.tasks(mid)["web_chatgpt"]
                    self.assertIn("群主新插话", self.rt.read_detail(mid, for_task_id=task["task_id"])["turn_prompt"])
                self.rt.mark_ready_to_finalize(mid, request_id=f"end{i}")

    def test_skip_gate_deduplicates_and_caps_questions_and_clears_on_close(self):
        mid = self.gated(max_rounds=8)
        server = self.server()
        for i in range(7):
            t = self.claim_gate()
            with self.assertRaises(HubError) as err:
                self.rt.skip_task(t["task_id"], request_id=f"skip{i}")
            self.assertEqual(err.exception.code, "INVALID_STATE")
            if i:
                self.assertIn("问题0", t["prompt_text"])
            state = self.settle(t, *(f"问题{j}" for j in range(i * 3, i * 3 + 3)))
            body = dict(action="skip_gate", request_id=f"pass{i}", expected_state_version=state["state_version"])
            new = web_api.write(server, "rt_action", mid, body)
            replay = web_api.write(server, "rt_action", mid, body)
            self.assertEqual(replay, new)
            self.assertEqual(new["dismissed_questions_json"], "[]")
            self.assertIsNone(new["gate_questions_json"])
            self.assertEqual(new["current_round"], i + 2)
            self.post(self.tasks(mid)["web_chatgpt"], "继续")
        self.assertEqual(json.loads(self.rt.get_meeting(mid)["dismissed_questions_json"]),
                         [f"问题{j}" for j in range(1, 21)])
        for i, close in enumerate((self.rt.mark_ready_to_finalize, self.rt.archive_meeting)):
            mid = self.gated(request_id=f"another{i}")
            self.settle(self.claim_gate(), "未答")
            self.assertIsNone(close(mid, request_id=f"close{i}")["gate_questions_json"])

    def test_gate_and_claude_are_mutually_exclusive_including_retries(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_chatgpt"]))["meeting_id"]
        review = self.rt.request_claude_review(mid, request_id="first")
        self.rt.cancel_meeting(mid, request_id="cancel")
        self.rt.retry_task(self.tasks(mid)["web_chatgpt"]["task_id"], request_id="retry-work")
        self.rt.resume_meeting(mid, request_id="resume")
        self.post(self.tasks(mid)["web_chatgpt"], "完成")
        with self.assertRaises(HubError):
            self.rt.retry_task(review["task_id"], request_id="review-retry")
        t = self.claim_gate()
        self.rt.fail_task(t["task_id"], generation_epoch=t["generation_epoch"], attempt_no=1, error_text="异常")
        self.rt.retry_task(review["task_id"], request_id="review-retry")
        with self.assertRaises(HubError):
            self.rt.retry_task(t["task_id"], request_id="retry-gate")
        with self.assertRaises(HubError):
            self.rt.skip_gate(mid, request_id="skip-gate", expected_state_version=self.rt.state_version(mid))
        self.rt.skip_task(review["task_id"], request_id="skip-review")
        self.rt.skip_gate(mid, request_id="skip-gate", expected_state_version=self.rt.state_version(mid))
        self.post(self.tasks(mid)["web_chatgpt"], "继续")
        with self.assertRaises(HubError):
            self.rt.request_claude_review(mid, request_id="ask")
        self.settle(self.claim_gate(), "问题", "问题")
        review = self.rt.request_claude_review(mid, request_id="ask")
        for method, extra in ((self.rt.answer_gate, dict(text="回答")), (self.rt.skip_gate, {})):
            with self.assertRaises(HubError):
                method(mid, request_id="blocked", expected_state_version=self.rt.state_version(mid), **extra)
        self.assertEqual(self.rt.claim_next_pending_auto_task()["task_id"], review["task_id"])
        state = self.rt.complete_task_with_message(review["task_id"], generation_epoch=review["generation_epoch"],
            attempt_no=1, reply=dict(summary="冷审", full_text="意见"))
        self.assertEqual((state["pause_reason"], state["current_round"]), ("need_host", 2))
        result = self.rt.skip_gate(mid, request_id="dismiss", expected_state_version=state["state_version"])
        self.assertEqual(json.loads(self.rt.get_meeting(mid)["dismissed_questions_json"]), ["问题"])
        self.assertEqual(result["current_round"], 3)

    def test_v1_waiting_web_prompt_migrates_once(self):
        mid = self.rt.create_meeting(**dict(self.args, seat_ids=["web_gemini"]))["meeting_id"]
        with self.rt._write() as db:
            use_legacy_schema(db, 1)
            db.execute("UPDATE rt_task SET prompt_text='TASK: '||task_id")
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

    def legacy_partial_plan(self):
        hub = Service(self.root)
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="finish")
        args = [dict(request_id=k, actor="旧主聊", scope="demo", kind="fact", title=k, body=k, force=True)
                for k in ("old-1", "old-2")]
        raw = json.dumps([dict(tool="memory_record", args=a) for a in args])
        # 原 v6 只有计划和会议修订，没有主库预留或 rt_prefs 认领记录。
        with self.rt._write() as db:
            db.execute("""UPDATE rt_meeting SET finalize_plan_json=?,state_version=state_version+1
                          WHERE meeting_id=?""", (raw, mid))
        first = hub.record(**args[0], sync=False)
        return hub, mid, first, args[1], dict(finalize_plan_json=raw, takeover=True,
                                             expected_state_version=self.rt.state_version(mid), request_id="take")

    def test_legacy_partial_plan_takes_over_only_unwritten_suffix(self):
        hub, mid, first, missing, options = self.legacy_partial_plan()
        grant = self.rt.save_finalize_plan(mid, **options)
        self.assertEqual(grant["completed"], {"old-1": first["mid"]})
        self.assertEqual(grant["pending"], ["old-2"])
        with self.assertRaises(HubError):
            hub.record(**missing)
        last = hub.record(**missing, finalize_token=grant["finalize_token"])
        self.rt.finalize_meeting(mid, final_summary="旧版补齐", linked_memory_ids=[first["mid"], last["mid"]],
                                 request_id="done", finalize_token=grant["finalize_token"])
        self.assertEqual(hub.verify()["versions"], 2)

    def test_legacy_uncertain_plan_stops_and_termination_blocks_late_write(self):
        hub, mid, first, missing, options = self.legacy_partial_plan()
        with hub.db.write() as db:
            db.execute("INSERT INTO hub_meta(key,text_val) VALUES('pending_pull','{}')")
        with self.assertRaises(HubError) as err:
            self.rt.save_finalize_plan(mid, **options)
        self.assertEqual(err.exception.code, "RECEIPT_UNVERIFIED")
        self.rt.archive_meeting(mid, expected_state_version=options["expected_state_version"], request_id="stop")
        with self.assertRaises(HubError):
            hub.record(**missing)
        self.assertEqual(hub.verify()["versions"], 1)
        self.assertEqual(hub.timeline(mid=first["mid"])["items"][0]["title"], "old-1")

    def test_terminated_plan_cannot_write_late_without_a_grant(self):
        hub = Service(self.root)
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="finish")
        args = dict(request_id="late", scope="demo", actor="执行者", kind="fact", title="旧计划", body="取消")
        plan = json.dumps([dict(tool="memory_record", args=args)])
        saved = self.rt.save_finalize_plan(mid, finalize_plan_json=plan, request_id="save")
        with self.assertRaises(HubError):
            hub.record(**args)
        self.rt.archive_meeting(mid, request_id="stop", expected_state_version=saved["state_version"])
        with self.assertRaises(HubError):
            hub.record(**args, finalize_token=saved["finalize_token"])
        self.assertEqual(hub.verify()["versions"], 0)
        # 其他普通写不应依赖圆桌执行资格或等待收尾锁。
        with ThreadPoolExecutor(max_workers=1) as pool:
            with file_lock(self.rt.directory / "finalize.lock"):
                result = pool.submit(hub.record, "global", "fact", "普通", "内容", request_id="independent", sync=False)
                self.assertEqual(result.result(timeout=3)["rev"], 1)

    def test_takeover_only_writes_missing_items_and_rejects_late_owner(self):
        hub = Service(self.root)
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="finish")
        items = [dict(tool="memory_record", args=dict(request_id=rid, scope="demo", actor="发起者",
                      kind="fact", title=rid, body=rid, force=True)) for rid in ("first", "second")]
        plan = json.dumps(items)
        old = self.rt.save_finalize_plan(mid, finalize_plan_json=plan, request_id="claim")
        self.assertNotIn("finalize_token", self.rt.save_finalize_plan(mid, finalize_plan_json=plan, request_id="claim"))

        def stop(point):
            if point == "committed":
                raise RuntimeError("未收到回执")

        with patch("memhub.models.fault_hook", stop), self.assertRaisesRegex(RuntimeError, "未收到回执"):
            hub.record(**items[0]["args"], finalize_token=old["finalize_token"])
        handover = dict(finalize_plan_json=plan, takeover=True, expected_state_version=old["state_version"])
        new = self.rt.save_finalize_plan(mid, request_id="take", **handover)
        self.assertEqual(new["pending"], ["second"])
        with self.assertRaises(HubError):
            self.rt.save_finalize_plan(mid, request_id="late", **handover)
        with self.assertRaises(HubError):
            hub.record(**items[1]["args"], finalize_token=old["finalize_token"])
        last = hub.record(**items[1]["args"], finalize_token=new["finalize_token"])
        linked = [new["completed"]["first"], last["mid"]]
        final = dict(final_summary="确认", linked_memory_ids=linked, request_id="confirm")
        with self.assertRaises(HubError):
            self.rt.finalize_meeting(mid, **final, finalize_token=old["finalize_token"])
        self.rt.finalize_meeting(mid, **final, finalize_token=new["finalize_token"])
        self.assertEqual(hub.verify()["versions"], 2)

    def test_failed_plan_commit_does_not_reserve_ordinary_request_forever(self):
        hub = Service(self.root)
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="finish")
        args = dict(request_id="ordinary", scope="demo", actor="执行者", kind="fact", title="草稿", body="内容")
        plan = json.dumps([dict(tool="memory_record", args=args)])
        with self.rt._write() as db:
            db.execute("""CREATE TRIGGER stop_save BEFORE INSERT ON rt_idempotency
                WHEN new.op='save_finalize_plan' BEGIN SELECT RAISE(ABORT,'未提交'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "未提交"):
            self.rt.save_finalize_plan(mid, finalize_plan_json=plan, request_id="failed")
        self.assertIsNone(self.rt.get_meeting(mid)["finalize_plan_json"])
        item = hub.record(**dict(args, body="独立普通请求"))
        self.assertEqual(hub.timeline(mid=item["mid"])["items"][0]["body"], "独立普通请求")

    def test_finalize_respects_context_withdrawal_before_and_after_write(self):
        hub = Service(self.root)
        sources = [hub.record("demo", "fact", name, name) for name in ("材料甲", "材料乙")]
        text, seq = build_context_snapshot(hub, "demo")
        mid = self.rt.create_meeting(**self.args, context_snapshot=text, source_change_seq=seq)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="finish")
        rows = [dict(request_id=name, scope="demo", actor="窗口", kind="fact", title=name, body=name)
                for name in ("第一项", "第二项")]
        plan = json.dumps([dict(tool="memory_record", args=row) for row in rows])
        draft = self.rt.save_finalize_plan(mid, finalize_plan_json=plan, request_id="save")
        hub.record(**rows[0], finalize_token=draft["finalize_token"])
        self.assertIn("第一项", hub.context_pack(scope="demo")["markdown"])
        hub.set_visibility(sources[1]["mid"], "private")
        self.assertNotIn("第一项", hub.context_pack(scope="demo")["markdown"])
        with self.assertRaisesRegex(HubError, "材料"):
            hub.record(**rows[1], finalize_token=draft["finalize_token"])

    def test_finalize_can_continue_after_its_own_context_edit(self):
        hub = Service(self.root)
        source = hub.record("demo", "fact", "背景", "原文")
        text, seq = build_context_snapshot(hub, "demo")
        mid = self.rt.create_meeting(**self.args, context_snapshot=text, source_change_seq=seq)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="ready")
        edit = dict(mid=source["mid"], expected_vuid=source["vuid"], actor="甲", request_id="edit", body="修正")
        note = dict(scope="demo", kind="decision", slot="选择", title="结论", body="采纳", actor="乙", request_id="new")
        plan = json.dumps([dict(tool="memory_supersede", args=edit), dict(tool="memory_record", args=note)])
        first = self.rt.save_finalize_plan(mid, finalize_plan_json=plan, request_id="save")
        hub.supersede(**edit, finalize_token=first["finalize_token"])
        next_owner = self.rt.save_finalize_plan(mid, finalize_plan_json=plan, request_id="take", takeover=True,
                                                expected_state_version=first["state_version"])
        token = next_owner["finalize_token"]
        result = hub.record(**note, finalize_token=token)
        self.rt.finalize_meeting(mid, request_id="done", final_summary="完成", finalize_token=token,
                                 linked_memory_ids=[source["mid"], result["mid"]])
        self.assertEqual(hub.verify()["versions"], 3)
        hub.set_visibility(source["mid"], "private")
        self.assertNotIn("采纳", hub.context_pack(scope="demo")["markdown"])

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
        draft = self.rt.save_finalize_plan(mid, finalize_plan_json=plan, request_id="save")
        args["finalize_token"] = draft["finalize_token"]
        with self.assertRaises(HubError):
            self.rt.finalize_meeting(mid, **args)
        real = hub.record(**json.loads(plan)[0]["args"], sync=False, finalize_token=draft["finalize_token"])
        with self.assertRaises(HubError):
            self.rt.finalize_meeting(mid, **args)
        args["linked_memory_ids"] = [real["mid"]]
        with self.assertRaises(HubError):
            self.rt.save_finalize_plan(mid, finalize_plan_json="[]", request_id="replace",
                                       expected_state_version=draft["state_version"], finalize_token=draft["finalize_token"])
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
        grant = {}

        def save(items, rid):
            result = self.rt.save_finalize_plan(mid, finalize_plan_json=json.dumps(items), request_id=rid, **grant)
            grant.update(expected_state_version=result["state_version"], finalize_token=result["finalize_token"])

        save([first], "save")
        saved = hub.record(**first["args"], sync=False, finalize_token=grant["finalize_token"])
        edit = dict(tool="memory_supersede", args=dict(mid=saved["mid"], actor="b", request_id="edit",
                                                       expected_vid=999, body="定稿"))
        save([first, edit], "extend")
        with self.assertRaises(HubError):
            hub.supersede(**edit["args"], sync=False, finalize_token=grant["finalize_token"])
        edit["args"]["expected_vid"] = saved["vid"]
        with self.assertRaises(HubError):
            save([dict(first, args=dict(first["args"], body="改写")), edit], "repair")
        save([first, edit], "repair")
        # 已预留的请求不能再用改参写入冒充计划执行。独立操作仍可更改目标版本。
        with self.assertRaises(HubError) as err:
            hub.supersede(**dict(edit["args"], body="另一请求"), sync=False, finalize_token=grant["finalize_token"])
        self.assertEqual(err.exception.code, "IDEMPOTENCY_CONFLICT")
        hub.supersede(**dict(edit["args"], request_id="independent", body="另一请求"), sync=False)
        final = dict(final_summary="确认", linked_memory_ids=[saved["mid"]], request_id="done")
        with self.assertRaises(HubError):
            self.rt.finalize_meeting(mid, **final, **grant)
        edit["args"].update(request_id="edit-new", expected_vid=saved["vid"] + 1)
        save([first, edit], "new")
        hub.supersede(**edit["args"], sync=False, finalize_token=grant["finalize_token"])
        self.assertEqual(self.rt.finalize_meeting(mid, **final, **grant)["status"], "finalized")

    def test_plan_changed_between_receipt_read_and_finalize(self):
        hub = Service(self.root)
        mid = self.rt.create_meeting(**self.args)["meeting_id"]
        self.rt.mark_ready_to_finalize(mid, request_id="ready")
        args = dict(request_id="first", actor="a", scope="demo", kind="fact", title="定案", body="内容")
        plan = [dict(tool="memory_record", args=args)]
        draft = self.rt.save_finalize_plan(mid, finalize_plan_json=json.dumps(plan), request_id="save")
        saved = hub.record(**args, sync=False, finalize_token=draft["finalize_token"])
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
                self.rt.save_finalize_plan(mid, finalize_plan_json=json.dumps(plan), request_id="append",
                                           expected_state_version=draft["state_version"], finalize_token=draft["finalize_token"])

        with patch.object(Database, "read", concurrent_read), self.assertRaises(HubError) as caught:
            self.rt.finalize_meeting(mid, final_summary="完成", linked_memory_ids=[saved["mid"]],
                                     request_id="finish", finalize_token=draft["finalize_token"])
        self.assertEqual(caught.exception.code, "VERSION_CONFLICT")
        self.assertEqual(self.rt.get_meeting(mid)["pause_reason"], "ready_to_finalize")
