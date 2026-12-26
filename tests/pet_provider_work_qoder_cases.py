"""WorkBuddy JSONL 与 Qoder CN SQLite 的只读离线样本。"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import unittest
from unittest.mock import patch

from addons.pet.providers import qoder_cn_cli, workbuddy_cli
from addons.pet.protocol import update_config
from tests.common import FLAGS, PYTHON, ROOT, environment, isolated
from tests.pet_provider_codex_agy_cases import grant_sampling, normal_paths


class WorkBuddyQoderProviderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        grant_sampling(self.root, sources=["qoder_cn", "workbuddy"])
        self.enterContext(patch.dict(os.environ, MEMHUB_TEST_ROOT=str(self.root)))
        self.now = int(time.time())

    def cli(self, script, mode):
        path = ROOT / "addons" / "pet" / "providers" / (script + ".py")
        result = subprocess.run([PYTHON, *FLAGS, path, "--mode", mode, "--data-dir", self.root],
                                cwd=self.root, env=environment(self.root), capture_output=True,
                                timeout=5, check=True)
        self.assertEqual(result.stderr, b"")
        return json.loads(result.stdout)

    def test_workbuddy_usage_window_credit_and_request_states(self):
        folder = self.root / "projects" / "project"
        folder.mkdir(parents=True)
        stamp = (self.now - 20) * 1000
        rows = [
            dict(type="function_call", sessionId="s1", name="Read", arguments="PRIVATE",
                 timestamp=stamp, providerData=dict(conversationRequestId="r1", requestModelId="fast-model",
                     model="deepseek-v4", rawUsage=dict(credit=0.25, quota=dict(
                         model="deepseek-v4", percent=38, reset_at=str(self.now + 600), shared_models=[])))),
            dict(type="message", role="assistant", status="completed", sessionId="s1", content="PRIVATE",
                 timestamp=stamp+1000, providerData=dict(conversationRequestId="r1")),
            dict(type="function_call_result", status="completed", sessionId="s2",
                 timestamp=stamp+2000, providerData=dict(conversationRequestId="r2", requestModelName="glm-5")),
            dict(type="reasoning", sessionId="s3", conversationRequestId="r3", requestModelId="auto",
                 timestamp=stamp+3000),
        ]
        path = folder / "s1.jsonl"
        raw = "\n".join(json.dumps(row) for row in rows).encode()
        path.write_bytes(raw)
        usage = self.cli("workbuddy_cli", "quota")
        self.assertTrue(usage["ok"])
        quota, credit = usage["items"]
        self.assertEqual((quota["remaining_percent"], quota["resets_at"]), (62, self.now + 600))
        self.assertEqual(credit, {"label": "最近一次模型调用用量", "text": "0.25 积分"})
        status = self.cli("workbuddy_cli", "status")
        self.assertTrue(status["ok"])
        self.assertEqual([(r["session_id"], r["run_id"], r["model"], r["state"]) for r in status["runs"]],
                         [("s3", "r3", "auto", "working"), ("s2", "r2", "glm-5", "working"),
                          ("s1", "r1", "deepseek-v4", "done")])
        self.assertNotIn("PRIVATE", json.dumps(status))
        self.assertEqual(path.read_bytes(), raw)
        with patch("addons.pet.providers.workbuddy_cli.time.time", return_value=self.now + 1000):
            expired = workbuddy_cli.probe("quota", self.root)
            self.assertEqual(expired["items"], [credit])

    def test_qoder_reads_projection_only_and_reports_turn_credits(self):
        folder = self.root / "AppData"
        folder.mkdir()
        path = folder / "main.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE chat_sessions(session_id,model,deleted_at);
                CREATE TABLE chat_session_messages(session_id,turn_id,status,updated_at,
                                                   role,sequence,turn_credits,payload_json);
                CREATE TABLE chat_session_active_turns(session_id,turn_id,observed_at);
                INSERT INTO chat_sessions VALUES('a','qwen-plus',NULL),('b','gpt-5',1);
            """)
            for session, turn, credits in (("a","r1",3.5), ("b","private",99)):
                db.execute("INSERT INTO chat_session_messages VALUES(?,?,?,?,?,?,?,?)",
                           (session, turn, "completed", self.now * 1000, "assistant", 1, credits, "PRIVATE"))
            db.execute("INSERT INTO chat_session_active_turns VALUES(?,?,?)", ("a","r2", self.now))
            db.commit()
        before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir()}
        status = self.cli("qoder_cn_cli", "status")
        self.assertEqual({r["run_id"]: (r["model"], r["state"]) for r in status["runs"]},
                         {"r1": ("qwen-plus", "done"), "r2": ("qwen-plus", "working")})
        self.assertNotIn("PRIVATE", json.dumps(status))
        quota = self.cli("qoder_cn_cli", "quota")
        self.assertEqual(quota["items"], [dict(label="最近回合已用积分", text="3.5 积分")])
        self.assertEqual({p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir()}, before)

    def test_qoder_auto_directory_and_explicit_isolation(self):
        source = self.root / "自定义 数据"
        env = dict(QODER_DATA_DIR=str(source), LOCALAPPDATA=str(self.root / "local"),
                   APPDATA=str(self.root / "roaming"), USERPROFILE=str(self.root), HOME=str(self.root))
        candidates = [source, self.root / ".qoder", self.root / "local/Qoder", self.root / "roaming/Qoder"]
        if os.name == "nt":
            candidates.append(self.root / "legacy")
        broken = self.root / ".qoder-cn/AppData/main.sqlite"
        broken.parent.mkdir(parents=True)
        broken.write_bytes(b"not a database")
        with (patch.dict(os.environ, env), patch.object(qoder_cn_cli, "_LEGACY_DIR", candidates[-1], create=True)):
            for index, folder in enumerate(candidates):
                path = folder / "AppData/main.sqlite"
                path.parent.mkdir(parents=True)
                with closing(sqlite3.connect(path)) as db:
                    db.executescript("""
                        CREATE TABLE chat_sessions(session_id,model,deleted_at);
                        CREATE TABLE chat_session_messages(session_id,turn_id,status,updated_at,role,sequence);
                        INSERT INTO chat_sessions VALUES('s','gpt-5',NULL);
                    """)
                    db.execute("INSERT INTO chat_session_messages VALUES('s',?,'completed',?,'assistant',1)",
                               (str(index), self.now))
                    db.commit()
            self.assertFalse(qoder_cn_cli.probe("status", self.root / "missing")["ok"])
            chosen = qoder_cn_cli.probe("status", candidates[2])
            self.assertEqual(chosen["runs"][0]["run_id"], "2")
            paths = normal_paths(self.root)
            for index, folder in enumerate(candidates):
                result = qoder_cn_cli.probe("status", None, root=paths)
                self.assertEqual(result["runs"][0]["run_id"], str(index))
                (folder / "AppData/main.sqlite").unlink()
            self.assertFalse(qoder_cn_cli.probe("status", None, root=paths)["ok"])

    def test_qoder_isolated_root_skips_external_paths_and_cli(self):
        env = {"MEMHUB_PET_QODER_ISOLATED": str(self.root), "QODER_DATA_DIR": str(self.root / "outside")}
        with (patch.dict(os.environ, env), patch.object(qoder_cn_cli, "_native_quota", return_value=[]) as cli,
              patch.object(qoder_cn_cli, "_plain_file", return_value=False) as check):
            self.assertFalse(qoder_cn_cli.run(["--mode", "quota", "--cli"])["ok"])
            cli.assert_not_called()
            check.assert_called_once_with(self.root / "AppData/main.sqlite")

    def test_qoder_custom_directory_cli_opt_in(self):
        args = ["--mode", "quota", "--data-dir", str(self.root)]
        with patch.object(qoder_cn_cli, "_native_quota", return_value=[{"label": "余额", "text": "7"}]) as cli, \
                patch.object(qoder_cn_cli, "_directories", return_value=()):
            self.assertFalse(qoder_cn_cli.run(args)["ok"])
            self.assertFalse(qoder_cn_cli.run([*args, "--no-cli"])["ok"])
            self.assertFalse(qoder_cn_cli.run([*args, "--cli"])["ok"])
            self.assertFalse(qoder_cn_cli.probe("quota", None, root=normal_paths(self.root), allow_cli=True)["ok"])
            cli.assert_not_called()
            # 只有正常模式且调用方显式允许时才可用原生接口；仍使用内存替身。
            update_config(self.root, {"permissions": {"network": True}})
            self.assertTrue(qoder_cn_cli.probe("quota", None, root=normal_paths(self.root), allow_cli=True)["ok"])
            cli.assert_called_once()

    def test_missing_sources_and_optional_sdk_quota_fallback(self):
        for script in ("workbuddy_cli", "qoder_cn_cli"):
            for mode in ("status", "quota"):
                report = self.cli(script, mode)
                self.assertFalse(report["ok"])
                self.assertTrue(report["reason"])
        with (patch.object(qoder_cn_cli, "_native_cli", return_value="qoderclicn.exe"),
              patch.object(qoder_cn_cli, "_cli_usage", return_value=dict(userQuota=dict(
                  remaining=150, total=200))) as usage):
            update_config(self.root, {"permissions": {"network": True}})
            report = qoder_cn_cli.probe("quota", None, root=normal_paths(self.root), allow_cli=True)
            usage.assert_called_once()
            self.assertEqual(report["items"][0]["remaining_percent"], 75)
            self.assertEqual(report["items"][0]["text"], "150 积分")
            self.assertFalse(qoder_cn_cli.probe("quota", self.root)["ok"])
            usage.assert_called_once()

    def test_native_quota_uses_only_two_control_frames_and_an_isolated_home(self):
        provider = """
import json, sys
for expected in ("initialize", "get_usage_info"):
    frame = json.loads(sys.stdin.readline())
    assert frame["type"] == "control_request" and frame["request"]["subtype"] == expected
    data = {"usage":{"userQuota":{"remaining":7}}} if expected == "get_usage_info" else {}
    print(json.dumps({"type":"control_response","response":{"request_id":frame["request_id"],
          "subtype":"success","response":data}}), flush=True)
"""
        real_popen = subprocess.Popen
        def child(argv, **kwargs):
            self.assertIn("--no-session-persistence", argv)
            self.assertEqual(kwargs["env"]["QODER_LOG_DIR"], str(self.root))
            self.assertEqual(kwargs["env"]["QODER_CONFIG_DIR"], str(self.root))
            if os.name == "nt":
                self.assertEqual(kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
            return real_popen([PYTHON, *FLAGS, "-c", provider], **kwargs)
        with patch.object(qoder_cn_cli.subprocess, "Popen", side_effect=child):
            usage = qoder_cn_cli._cli_usage("qoderclicn", str(self.root))
        self.assertEqual(usage, {"userQuota":{"remaining":7}})

    def test_sdk_embedded_native_binary_is_discovered_without_importing_sdk(self):
        folder = self.root / "npm/node_modules/@qoder-ai/qodercn-agent-sdk/dist/_bundled"
        folder.mkdir(parents=True)
        binary = folder / ("qoderclicn.exe" if os.name == "nt" else "qoderclicn")
        binary.touch()
        with (patch.dict(os.environ, {"APPDATA": str(self.root), "QODERCLI_PATH": ""}),
              patch.object(qoder_cn_cli.importlib.util, "find_spec", return_value=None),
              patch.object(qoder_cn_cli.shutil, "which", return_value=None)):
            self.assertEqual(qoder_cn_cli._native_cli(), str(binary))
