"""Codex、Antigravity 独立 CLI 的隔离数据源和标准输出。"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import unittest
from unittest.mock import patch

from addons.pet.providers import codex_cli
from addons.pet.protocol import set_enabled, update_config
from memhub.config import runtime
from tests.common import FLAGS, PYTHON, ROOT, environment, isolated


def grant_sampling(root, *, background=False, sources=("codex",)):
    set_enabled(root, True)
    update_config(root, {"permissions": {"sample": True, "sessions": True, "background": background,
                                         "session_sources": list(sources)}})


def normal_paths(root):
    """仅供已替换外部探针的测试模拟正常双根。"""
    program = runtime(root).install_root
    with patch("memhub.config.ROOT", program), patch.dict(os.environ):
        os.environ.pop("MEMHUB_TEST_HOST")
        os.environ.pop("MEMHUB_TEST_ROOT", None)
        return runtime(root)


class CodexAgyProviderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        grant_sampling(self.root)
        self.now = int(time.time())
        self.codex_home = self.root / "code profile"
        self.sessions = self.codex_home / "sessions"
        self.sessions.mkdir(parents=True)

    def run_cli(self, script, *args):
        cmd = [PYTHON, *FLAGS, ROOT / "addons" / "pet" / "providers" / script, *args]
        result = subprocess.run(cmd, cwd=self.root, env=dict(environment(self.root),
                                CODEX_HOME=str(self.codex_home), HOME=str(self.root), USERPROFILE=str(self.root)),
                                capture_output=True, check=True, timeout=6)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertNotIn(b"SECRET_FIXTURE", result.stdout)
        return json.loads(result.stdout)

    def seed_codex(self):
        turn = dict(turn_id="turn-1")
        header = {"type": "session_meta", "payload": {"id": "s1", "creator_account_id": "SECRET_FIXTURE"}}
        def row(kind, offset, data):
            return {"type": kind, "timestamp": self.now + offset, "payload": data}
        window = {"used_percent": 38, "window_minutes": 300, "resets_at": self.now + 18}
        rows = [header, row("event_msg", -30, dict(type="task_started", **turn)),
                row("turn_context", -29, dict(model="gpt-5", **turn)),
                row("event_msg", -27, dict(type="exec_command_begin", arguments="SECRET_FIXTURE", **turn)),
                row("event_msg", -15, dict(type="token_count", rate_limits={"primary": window})),
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "invalid-time"}}]
        path = self.sessions / "rollout-one.jsonl"
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        return path

    def test_codex_home_status_tool_and_quota_have_only_projected_fields(self):
        path = self.seed_codex()
        before = path.read_bytes()
        result = self.run_cli("codex_cli.py", "--mode", "status")
        run, = result["runs"]
        self.assertEqual(run, dict(session_id="s1", run_id="turn-1", model="gpt-5", state="working",
                                   updated_at=self.now-27, tool="exec_command"))
        quota = self.run_cli("codex_cli.py", "--mode", "quota", "--no-live", "--sessions-dir", str(self.sessions))
        self.assertTrue(quota["ok"])
        self.assertEqual((quota["updated_at"], quota["pool"], quota["platform"]), (self.now-15, "", "codex"))
        item, = quota["items"]
        self.assertEqual((item["remaining_percent"], item["window_minutes"], item["resets_at"]),
                         (62, 300, self.now + 18))
        self.assertEqual(path.read_bytes(), before)

    def test_codex_live_fallback_and_isolated_directory_do_not_mix_accounts(self):
        self.seed_codex()
        live = {"secondary": {"used_percent": 96, "window_minutes": 10080}}
        with patch.dict(os.environ, CODEX_HOME=str(self.codex_home)), patch.object(
                codex_cli, "_system_quota", side_effect=[live, {}]) as rpc:
            paths = normal_paths(self.root)
            report = codex_cli.probe("quota", live=True, now=self.now, root=paths)
            self.assertEqual(report["items"][0]["remaining_percent"], 4)
            report = codex_cli.probe("quota", live=True, now=self.now, root=paths)
            self.assertEqual(report["items"][0]["remaining_percent"], 62)
            self.assertFalse(codex_cli.probe("quota", sessions_dir=self.root/"absent", root=self.root,
                                             live=True, now=self.now)["ok"])
            self.assertEqual(rpc.call_count, 2)

    def test_codex_model_observation_and_waiting_platform_activity(self):
        payloads = [
            dict(type="task_started", turn_id="known", model="gpt-5"),
            dict(type="request_user_input", turn_id="known"),
            dict(type="task_complete", turn_id="empty", model=""),
            dict(type="task_complete", turn_id="auto", model="auto"),
            dict(type="task_complete", turn_id="saw-later"),
            dict(type="task_started", turn_id="saw-later", model="gpt-5"),
            dict(type="request_user_input", turn_id="unobserved"),
        ]
        rows = [dict(type="session_meta", payload={"id": "s1"})]
        rows.extend(dict(type="event_msg", timestamp=self.now-20+i, payload=p) for i, p in enumerate(payloads))
        (self.sessions / "rollout-wait.jsonl").write_text("\n".join(map(json.dumps, rows)), "utf-8")
        report = self.run_cli("codex_cli.py", "--mode", "status")
        self.assertEqual(report["platform_activity"], dict(state="waiting_input", updated_at=self.now-14))
        for run in report["runs"]:
            self.assertEqual(run.get("awaiting_input"), True if run["run_id"] in ("known", "unobserved") else None)
            self.assertEqual(run.get("model_unobserved"), True if run["run_id"] == "unobserved" else None)
            if run.get("awaiting_input"):
                self.assertEqual(run["state"], "working")

    def test_agy_current_account_gemini_and_third_party_wal(self):
        folder = self.root / "Cockpit #%"
        folder.mkdir()
        with closing(sqlite3.connect(folder / "antigravity_accounts.sqlite")) as accounts:
            accounts.execute("CREATE TABLE account_index_state(singleton, state)")
            accounts.execute("CREATE TABLE summaries(source, account_id, created_at)")
            accounts.execute("INSERT INTO summaries VALUES (0, 'secret', 123)")
            accounts.execute("INSERT INTO account_index_state VALUES (1, ?)",
                             (json.dumps({"current_id": "secret", "source": 0}),))
            accounts.commit()
        path = folder / "platform-quota-history-v1.sqlite"
        with closing(sqlite3.connect(path)) as history:
            history.execute("PRAGMA journal_mode=WAL")
            history.execute("CREATE TABLE quota_observations(platform,account_id,account_created_at,"
                            "metric,observed_at,remaining,reset_at)")
            observed = 1000 * (self.now - 60)
            resets = (self.now + 60) * 1000
            def add(metric, remaining, account="secret", created=123):
                history.execute("INSERT INTO quota_observations VALUES ('antigravity',?,?,?,?,?,?)",
                                (account, created, metric, observed, remaining, resets))
            add("gemini-5h", 62)
            add("gemini-weekly", 30)
            add("3p-5h", 10)
            add("3p-weekly", 6)
            add("claude-opus-5-high", 99)
            add("3p-5h", 85, account="other")
            add("3p-weekly", 86, created=122)
            history.commit()
            for pool, expected in (("gemini", [62, 30]), ("claude", [10, 6])):
                report = self.run_cli("agy_cli.py", "--mode", "quota", "--pool", pool, "--cockpit-dir", str(folder))
                self.assertEqual((report["ok"], report["pool"], report["platform"], report["updated_at"]),
                                 (True, pool, "antigravity", observed/1000))
                self.assertEqual([w["remaining_percent"] for w in report["items"]], expected)
                self.assertEqual([w["window_minutes"] for w in report["items"]], [300, 10080])
                self.assertTrue(all(w["resets_at"] == resets // 1000 for w in report["items"]))
        before = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
        self.assertTrue(self.run_cli("agy_cli.py", "--mode", "quota", "--cockpit-dir", str(folder))["ok"])
        self.assertEqual(before, {p.name: p.stat().st_mtime_ns for p in folder.iterdir()})
        missing = folder / "missing"
        report = self.run_cli("agy_cli.py", "--mode", "quota", "--pool", "claude", "--cockpit-dir", str(missing))
        self.assertEqual((report["ok"], report["items"]), (False, []))
        self.assertTrue(report["reason"])
        self.assertFalse(missing.exists())
