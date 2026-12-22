"""M3 跨入口验收。指定模块运行时也收齐三个领域的隔离测试。"""
from types import SimpleNamespace
from unittest.mock import patch

from memhub import mcp_server, prompts, steward, web
from memhub.models import HubError
from memhub.service import Service
from tests.common import HubCase
from tests.test_mcp import PipePeer


def load_tests(loader, tests, pattern):
    if pattern is None:
        for area in ("rules", "patrols", "models"):
            tests.addTests(loader.loadTestsFromName("tests.test_m3_" + area))
    return tests


class StewardIntegration(HubCase):
    def post(self, action, **fields):
        return web._write(SimpleNamespace(hub=self.hub), "steward", None,
                          dict(action=action, confirm=True, **fields))

    def host(self):
        folder = self.root.parent / "codex"
        folder.mkdir()
        prompts.set_host_root(self.root, "codex", str(folder))
        path = folder / "AGENTS.md"
        path.write_text("<!-- MEMOBRIDGE:SHARED:START -->\n原文\n<!-- MEMOBRIDGE:SHARED:END -->\n"
                        "<!-- MEMOBRIDGE:L0:START -->\n<!-- MEMOBRIDGE:L0:END -->\n"
                        "## 宿主专属\n保留", encoding="utf-8")
        return path

    def test_stdio_and_local_confirmation(self):
        path = self.host()
        original = path.read_bytes()
        peer = PipePeer(self, "steward")
        tools = peer.initialize()
        readonly = mcp_server._tools("codex", readonly=True)
        for name in ("patrol_upsert_task", "rule_propose_or_apply"):
            self.assertNotIn(name, readonly)
            self.assertFalse(tools[name]["additionalProperties"])
        fields = dict(name="检查", action="readonly_alert", prompt="发现异常才提醒")
        peer.rejected(3, "patrol_upsert_task", dict(fields, command="whoami"))
        task = peer.call(4, "patrol_upsert_task", **fields)["task"]
        key = task["task_id"]
        with self.assertRaises(HubError):
            self.post("patrol_configure", task_id=key, changes=dict(prompt="替换"))
        self.post("patrol_configure", task_id=key, changes=dict(interval_minutes=5))
        self.assertEqual(self.post("patrol_list")["tasks"][-1]["prompt"], fields["prompt"])
        self.post("patrol_delete", task_id=key)
        self.assertNotIn(key, [t["task_id"] for t in self.hub.patrol_manage("list")["tasks"]])
        op = peer.call(5, "rule_propose_or_apply", host_id="codex", change="redline",
                       content="禁止外发", reason="保护私密信息")
        self.assertEqual(op["status"], "proposed")
        self.assertEqual(path.read_bytes(), original)
        self.post("rule_confirm", op_id=op["op_id"])
        self.assertIn("禁止外发", path.read_text("utf-8"))
        self.assertEqual(self.post("rule_journal")["items"][0]["op_id"], op["op_id"])
        self.post("rule_undo", op_id=op["op_id"])
        self.assertEqual(path.read_bytes(), original)

    def test_builtin_switches_and_tier(self):
        path = self.host()
        status = steward.run(self.hub, "status")
        self.assertTrue(status["builtin"]["timeline"]["enabled"])
        self.assertEqual(status["builtin"]["timeline"]["cost"], 0)
        self.post("configure_groups", builtin=dict(timeline=dict(enabled=False),
                  live_brief_sync=dict(enabled=True, hosts=["codex"], tier="rich")))
        with patch.object(self.hub.archive, "refresh") as refresh:
            self.hub.refresh_timeline()
            self.post("idle")
            refresh.assert_not_called()
        self.assertIn("memory_brief", path.read_text("utf-8"))
        self.assertEqual(self.hub.brief(_agent="codex")["tier"], "rich")
        self.assertEqual(self.hub.brief(_agent="antigravity")["tier"], "standard")
        self.assertEqual(self.hub.brief(_agent="codex", tier="compact")["tier"], "compact")

    def test_readonly_service(self):
        hub = Service(self.root, initialize=False)
        with self.assertRaises(HubError):
            hub.patrol_manage("delete", task_id="title_default")
        with self.assertRaises(HubError):
            hub.rule_propose_or_apply(host_id="codex", content="x", reason="x")
