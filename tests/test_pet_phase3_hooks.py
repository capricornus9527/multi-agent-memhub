"""通过顶层 CLI 验证可粘贴的 Hook 模板和实际事件文件。"""
import json
from pathlib import Path
import subprocess
import unittest

from addons.pet.collectors import collect_snapshot
from addons.pet.hooks import render_hooks
from addons.pet.protocol import pet_dir, set_enabled, update_config
from tests.common import ENTRY, FLAGS, PYTHON, environment, isolated


class Phase3HookTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.base = [str(PYTHON), *FLAGS, str(ENTRY), "--root", str(self.root), "--isolated", "pet"]
        self.env = environment(self.root)
        set_enabled(self.root, True)
        update_config(self.root, {"permissions": {"sample": True, "sessions": True,
                                                  "session_sources": ["antigravity", "qoder_cn"]}})
        self.events = pet_dir(self.root) / "events"

    def invoke(self, argv, payload=None):
        return subprocess.run(argv, cwd=self.root, env=self.env, capture_output=True, check=True, timeout=10,
                              input=json.dumps(payload).encode("utf-8") if payload is not None else b"")

    def emit(self, argv, **payload):
        before = set(self.events.iterdir())
        result = self.invoke(argv, payload)
        self.assertEqual((result.stdout.splitlines(), result.stderr), ([b"{}"], b""))
        path, = set(self.events.iterdir()) - before
        return json.loads(path.read_bytes())

    def test_qoder_cli_template_request_tool_switch_and_end_reason(self):
        config = json.loads(self.invoke([*self.base, "hooks", "qoder_cn", "--json"]).stdout)
        self.assertEqual(set(config), {"hooks"})
        hooks = config["hooks"]
        self.assertEqual(set(hooks), {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
                                      "PostModelSwitch", "QueryEnd", "SessionEnd"})
        def send(name, **payload):
            group, = hooks[name]
            handler, = group["hooks"]
            self.assertEqual(handler["type"], "command")
            argv = [handler["command"], *handler["args"]]
            self.assertEqual(argv[:len(self.base) + 3], [*self.base, "emit", "--platform", "qoder_cn"])
            self.assertEqual(argv[-2:], ["--stdin-hook", "--quiet"])
            return self.emit(argv, hook_event_name=name, session_id="s", **payload)
        start = send("UserPromptSubmit", model="deepseek-v4-pro", request_set_id="r", prompt="PRIVATE BODY")
        self.assertEqual((start["state"], start["model"], start["run_id"]), ("working", "deepseek-v4-pro", "r"))
        tool = send("PostToolUse", model="deepseek-v4-pro", turn_id="r", tool_name="Read", status="completed",
                    tool_input={"secret": "PRIVATE BODY"}, tool_response="PRIVATE BODY")
        self.assertEqual((tool["state"], tool["tool_heartbeat"], tool["session_id"], tool["run_id"]),
                         ("working", True, "s", "r"))
        switched = send("PostModelSwitch", from_model="deepseek-v4-pro", model="deepseek-v4-pro",
                        to_model="claude-sonnet")
        self.assertEqual((switched["state"], switched["model_selected"], switched["from_model"], switched["model"]),
                         ("idle", True, "deepseek-v4-pro", "claude-sonnet"))
        for reason, state in (("end_turn", "done"), ("error", "error"), ("abort", "idle")):
            end = send("QueryEnd", reason=reason, request_set_id="r", model="deepseek-v4-pro")
            self.assertEqual((end["state"], end["run_id"], end["run_finished"]), (state, "r", True))
        for path in self.events.iterdir():
            self.assertNotIn(b"PRIVATE BODY", path.read_bytes())

    def test_agy_sequence_is_metadata_and_auto_skips_both_platforms(self):
        argv = [*self.base, "emit", "--platform", "antigravity", "--state", "working", "--stdin-hook", "--quiet"]
        fields = dict(hookEventName="PreInvocation", conversationId="c", modelName="AUTO", invocationNum=0)
        event = self.emit(argv, **fields)
        self.assertNotIn("run_id", event)
        self.assertEqual((event["session_id"], event["model"], event["invocation_num"]), ("c", "AUTO", 0))
        qoder = render_hooks(self.root)["qoder_cn"]["hooks"]["PostModelSwitch"][0]["hooks"][0]
        self.emit([qoder["command"], *qoder["args"]], hook_event_name="PostModelSwitch", session_id="s",
                  from_model="claude-opus", to_model="auto")
        def sample():
            return collect_snapshot(self.root, process_probe=tuple, sessions_dir=False)["characters"]
        self.assertEqual(sample(), [])
        for n in (0, 1):
            self.emit(argv, **dict(fields, modelName="gemini-pro", invocationNum=n))
        pet, = sample()
        self.assertEqual((pet["id"], pet["active_task_count"]), ("gemini", 1))
        self.assertNotIn("invocation_num", self.emit(argv, **dict(fields, invocationNum=True)))

    def test_cli_examples_and_hooks_help(self):
        lines = self.invoke([*self.base, "hooks", "cli"]).stdout.decode("utf-8").splitlines()
        for platform in ("workbuddy", "qoder_cn"):
            self.assertTrue(any(all(token in line for token in (platform, "deepseek-v4-pro", "--run-id",
                                                                "--model", "--session-id")) for line in lines))
        self.assertTrue(any(all(token in line for token in ("provider", "test", "qoder_cn")) for line in lines))
        help_text = self.invoke([*self.base, "hooks", "--help"]).stdout.decode("utf-8")
        for field in ("modelName", "conversationId", "invocationNum", "auto"):
            self.assertIn(field, help_text)

    def test_qoder_payload_status_only_and_unlabelled_tool_completion(self):
        argv = [*self.base, "emit", "--platform", "qoder_cn", "--state", "working", "--stdin-hook", "--quiet"]
        fields = dict(session_id="s", turn_id="turn", model="claude-sonnet")
        terminal = self.emit(argv, status="failed", **fields)
        self.assertEqual((terminal["state"], terminal["run_id"]), ("error", "turn"))
        tool = self.emit(argv, status="completed", tool_name="Read", **fields)
        self.assertEqual(tool["state"], "working")
