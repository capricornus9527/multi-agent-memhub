"""Codex 分页回合数据库样本。源文件和 WAL 均位于项目内的隔离根。"""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import unittest
from unittest.mock import patch

from addons.pet.providers import codex_cli
from addons.pet.providers._codex_metadata import read_codex_runs
from tests.common import FLAGS, PYTHON, ROOT, environment, isolated
from tests.pet_provider_codex_agy_cases import grant_sampling


class CodexMetadataTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(isolated()))
        grant_sampling(self.home)
        self.now = int(time.time())
        self.state = sqlite3.connect(self.home / "state_5.sqlite")
        self.history = sqlite3.connect(self.home / "thread_history_1.sqlite")
        self.addCleanup(self.state.close)
        self.addCleanup(self.history.close)
        for db in (self.state, self.history):
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
        self.state.execute("""CREATE TABLE threads(
            id TEXT PRIMARY KEY, model TEXT, creator_account_id TEXT, creator_user_id TEXT, archived INTEGER)""")
        self.history.execute("""CREATE TABLE thread_turns(
            thread_id TEXT,turn_id TEXT,rollout_ordinal INTEGER,status TEXT,started_at INTEGER,
            completed_at INTEGER)""")
        self.history.execute("""CREATE TABLE thread_items(
            thread_id TEXT,turn_id TEXT,created_at_ms INTEGER,started_at_ms INTEGER,
            completed_at_ms INTEGER,item_json TEXT)""")
        self.state.executemany("INSERT INTO threads VALUES(?,?,?,?,0)", [
            ("session", "gpt-6.3-astra", "account", "user"),
            ("foreign", "gpt-6.2-astra", "other", "person")])
        self.history.executemany("INSERT INTO thread_turns VALUES(?,?,?,?,?,?)", [
            ("session", "prior", 0, "interrupted", self.now-90, self.now-85),
            ("session", "current", 2, "inProgress", self.now-60, None),
            ("foreign", "other", 0, "completed", self.now-80, self.now-75)])
        self.beat = (self.now-3)*1000 + 321
        self.history.execute("INSERT INTO thread_items VALUES('session','current',?,NULL,NULL,?)",
                             (self.beat, 'PRIVATE-CONTENT'))
        self.state.commit()
        self.history.commit()

    def signature(self):
        return {p.name: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
                for p in self.home.iterdir() if p.is_file()}

    def test_reads_live_wal_without_touching_sidecars_or_conversation(self):
        # 活跃写库在本测试进程中；另起只读解释器以实际覆盖 Windows 的跨进程 SHM 打开。
        before = self.signature()
        self.assertIn("thread_history_1.sqlite-wal", before)
        code = ("import json,sys; from addons.pet.providers._codex_metadata import read_codex_runs; "
                "print(json.dumps(read_codex_runs(sys.argv[1],float(sys.argv[2]))))")
        probe = subprocess.run([PYTHON, *FLAGS, "-c", code, self.home, str(self.now)], cwd=ROOT, env=environment(self.home),
                               capture_output=True, text=True, check=True, timeout=10)
        runs, scope = json.loads(probe.stdout)
        self.assertEqual(scope, ["account", "user"])
        self.assertEqual([r["run_id"] for r in runs], ["current", "prior"])
        self.assertEqual((runs[0]["state"], runs[0]["model"], runs[0]["updated_at"]),
                         ("working", "gpt-6.3-astra", self.beat / 1000))
        self.assertEqual((runs[1]["state"], runs[1]["model_unobserved"], runs[1]["model"]),
                         ("idle", True, ""))
        self.assertNotIn("PRIVATE", probe.stdout)
        self.assertEqual(self.signature(), before)

    def test_checkpointed_files_stay_closed_and_owner_boundaries_hold(self):
        self.state.close()
        self.history.close()
        before = self.signature()
        self.assertEqual(set(before), {"state_5.sqlite", "thread_history_1.sqlite"})
        runs, scope = read_codex_runs(self.home, self.now, owner=("other", "person"))
        self.assertEqual(scope, ("other", "person"))
        self.assertEqual([(r["run_id"], r["state"], r["model"]) for r in runs],
                         [("other", "done", "gpt-6.2-astra")])
        self.assertEqual(read_codex_runs(self.home, self.now, owner=(None, None)), ([], None))
        self.assertEqual(read_codex_runs(self.home, self.now+86500), ([], None))
        self.assertEqual(self.signature(), before)

    def test_codex_cli_uses_db_only_home_and_honours_explicit_sessions_directory(self):
        env = dict(environment(self.home), CODEX_HOME=str(self.home), HOME=str(self.home),
                   USERPROFILE=str(self.home))
        cli = [PYTHON, *FLAGS, ROOT / "addons/pet/providers/codex_cli.py", "--mode", "status"]

        def invoke(*args):
            result = subprocess.run([*cli, *args], cwd=ROOT, env=env, capture_output=True,
                                    text=True, check=True, timeout=10)
            return json.loads(result.stdout)

        self.assertFalse((self.home / "sessions").exists())
        reply = invoke()
        self.assertTrue(reply["ok"])
        current, = [run for run in reply["runs"] if run["state"] == "working"]
        self.assertEqual((current["session_id"], current["run_id"], current["model"], current["updated_at"]),
                         ("session", "current", "gpt-6.3-astra", self.beat / 1000))
        self.assertEqual(reply["platform_activity"], {"state": "working", "updated_at": self.beat / 1000})
        isolated_sessions = self.home / "explicit_sessions"
        isolated_sessions.mkdir()
        separate = invoke("--sessions-dir", isolated_sessions)
        self.assertFalse(separate["ok"])
        self.assertEqual(separate["runs"], [])

    def test_incomplete_wal_never_falls_back_to_stale_base_or_creates_shm(self):
        self.state.close()
        self.history.close()
        (self.home / "thread_history_1.sqlite-wal").write_bytes(b"unavailable")
        before = self.signature()
        self.assertEqual(read_codex_runs(self.home, self.now), ([], None))
        self.assertEqual(self.signature(), before)

    def test_history_finds_exact_model_outside_eight_selected_rollouts(self):
        folder = self.home / "sessions"
        folder.mkdir()
        for i in range(9):
            session = "session" if i == 0 else f"other-{i}"
            rows = [dict(type="session_meta", payload=dict(id=session, creator_account_id="account",
                                                          creator_user_id="user")),
                    dict(type="turn_context", payload=dict(turn_id="prior", model="gpt-older"))]
            path = folder / f"rollout-2026-12-14-{session}.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            os.utime(path, (self.now-120+i,) * 2)
        with patch.dict(os.environ, CODEX_HOME=str(self.home)):
            runs = codex_cli.probe("status", now=self.now, root=self.home)["runs"]
        prior, = [r for r in runs if r["session_id"] == "session" and r["run_id"] == "prior"]
        self.assertEqual((prior["model"], prior["state"], prior["updated_at"]),
                         ("gpt-older", "idle", self.now-85))
