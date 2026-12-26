"""经顶层命令验证不同宿主的 Hook 元数据及落盘边界。"""
import json
from pathlib import Path
import subprocess
import unittest

from addons.pet.protocol import pet_dir, set_enabled, update_config
from tests.common import ENTRY, FLAGS, PYTHON, environment, isolated


class PetHookMetadataTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        set_enabled(self.root, True)
        update_config(self.root, {"permissions": {"sample": True, "sessions": True,
                                                  "session_sources": ["qoder_cn"]}})
        self.events = pet_dir(self.root) / "events"

    def emit(self, *args, payload=None):
        before = set(self.events.glob("*.json"))
        flags = ["--stdin-hook"] if payload is not None else ["--json"]
        result = subprocess.run(
            [PYTHON, *FLAGS, ENTRY, "--root", self.root, "--isolated", "pet", "emit", "--platform",
             "qoder-cn", "--state", "done", *flags, *args],
            input=json.dumps(payload).encode() if payload is not None else b"",
            cwd=self.root, env=environment(self.root), timeout=10, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(json.loads(result.stdout), {} if payload is not None else {"written": True})
        return [json.loads(path.read_bytes()) for path in set(self.events.glob("*.json")) - before]

    def test_explicit_flags_and_hook_overrides(self):
        identity = {"model": "DeepSeek-V3", "session_id": "s-cli", "run_id": "r-cli"}
        flags = ("--model", identity["model"], "--session-id", "s-cli", "--run-id", "r-cli")
        direct, = self.emit(*flags)
        self.assertEqual({k: direct[k] for k in identity}, identity)
        payload = {"modelName": "auto", "conversationId": "s-hook", "turnId": "r-hook",
                   "toolName": "Read"}
        combined, = self.emit(*flags, payload=payload)
        self.assertEqual({k: combined[k] for k in identity}, identity)
        self.assertEqual(combined["tool_name"], "Read")
        partial, = self.emit("--tool", "Write", "--model", "AUTO", payload=payload)
        self.assertEqual((partial["tool_name"], partial["model"], partial["session_id"], partial["run_id"]),
                         ("Write", "AUTO", "s-hook", "r-hook"))

    def test_top_level_aliases_and_nested_fields(self):
        private = "private-transcript-sentinel-42"
        nested = {"model": private, "conversationId": private, "turnId": private}
        body = {"messages": [nested], "toolCall": {"args": nested},
                "tool_input": nested, "output": nested}
        for model, session, run in (
            ("modelName", "conversationId", "turnId"),
            ("model", "sessionId", "invocationId"),
            ("model_id", "session_id", "turn_id"),
            ("model", "session_id", "requestId"),
            ("model", "session_id", "run_id"),
        ):
            with self.subTest(model=model, session=session, run=run):
                event, = self.emit(payload={**body, model: "auto", session: "s1", run: "r1"})
                self.assertEqual((event["model"], event["session_id"], event["run_id"]), ("auto", "s1", "r1"))
        event, = self.emit(payload=body)
        self.assertTrue({"model", "session_id", "run_id", "tool_name"}.isdisjoint(event))
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(private.encode(), path.read_bytes(), path)

    def test_size_limit_and_invalid_run_never_release_a_session(self):
        hook = {"modelName": "claude-sonnet", "conversationId": "s1", "turnId": "r1"}
        event, = self.emit(payload={**hook, "output": "x" * (64 * 1024)})
        self.assertTrue({"model", "session_id", "run_id"}.isdisjoint(event))
        for bad in ("bad\nrun", {"arguments": "text"}):
            with self.subTest(bad=bad):
                self.assertEqual(self.emit(payload={**hook, "turnId": bad}), [])
