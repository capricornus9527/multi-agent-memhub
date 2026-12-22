"""M3 跨入口验收。指定模块运行时也收齐三个领域的隔离测试。"""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from memhub import mcp_server, platforms, prompts, steward, web
from memhub.coordination import save_state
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
        snapshot = status["builtin"]["live_brief_sync"]["host_roots_snapshot"]
        self.post("configure_groups", builtin=dict(timeline=dict(enabled=False),
                  live_brief_sync=dict(enabled=True, hosts=["codex"], tier="rich",
                                       host_roots_snapshot=snapshot)))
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

    def test_legacy_policy_model_enable_requires_execution_check(self):
        self.post("configure", host="codex", scopes=["global"], policy={})
        runner = Mock()
        runner.check_execution.side_effect = OSError("unsupported")
        with patch("memhub.steward._executor", return_value=runner):
            with self.assertRaisesRegex(HubError, "无头 CLI 核验失败") as failure:
                self.post("policy", policy={"models": True})
            self.assertEqual(failure.exception.code, "CLI_ERROR")
            self.assertFalse(any(route["enabled"] for route in steward.groups(self.hub)["models"].values()))
            runner.check_execution.side_effect = None
            self.post("policy", policy={"models": True})
        self.assertEqual(runner.check_execution.call_count, 3)
        self.assertTrue(all(route["enabled"] for route in steward.groups(self.hub)["models"].values()))

    def test_stale_brief_settings_cannot_restore_revoked_hosts(self):
        original = self.host().parent
        replacement = original.with_name("codex-replacement")
        replacement.mkdir()

        def view():
            return web._steward_view(self.hub, {})["builtin"]["live_brief_sync"]

        def save(**changes):
            self.post("configure_groups", builtin={"live_brief_sync": changes})

        snapshot = {key: value for key, value in view().items() if key == "host_roots_snapshot"}
        save(enabled=True, hosts=["codex"], **snapshot)
        prompts.set_host_root(self.root, "codex", str(replacement), expected_path=str(original))
        self.assertEqual(view()["hosts"], [])
        for patch_fields in (snapshot, {}):
            with self.subTest(patch_fields=patch_fields):
                with self.assertRaisesRegex(HubError, "宿主目录已变更") as failure:
                    save(tier="rich", hosts=["codex"], **patch_fields)
                self.assertEqual(failure.exception.code, "VERSION_CONFLICT")
        save(tier="rich")
        self.assertEqual((view()["tier"], view()["hosts"]), ("rich", []))
        # 换回原目录后，旧页面仍需要重新确认。
        prompts.set_host_root(self.root, "codex", str(original), expected_path=str(replacement))
        with self.assertRaisesRegex(HubError, "宿主目录已变更"):
            save(hosts=["codex"], **snapshot)
        with self.assertRaisesRegex(HubError, "宿主目录已变更"):
            save(hosts=["antigravity"], host_roots_snapshot=view()["host_roots_snapshot"])
        save(hosts=["codex"], host_roots_snapshot=view()["host_roots_snapshot"])
        self.assertEqual(view()["hosts"], ["codex"])

    def test_model_groups_are_canonical_after_legacy_fallback(self):
        path = self.root / "data/steward.json"
        for key, name in (("workbuddy", "WorkBuddy"), ("dsh", "DSH")):
            platforms.save_platform(dict(id=key, name=name), root=self.root)
        self.post("configure", host="codex", scopes=["global"], policy={})
        legacy = json.loads(path.read_text("utf-8"))
        legacy["policy"].update(models=True, light_model="legacy-lite", strong_model="legacy-strong")
        save_state(path, legacy)
        self.assertEqual(web._steward_view(self.hub, {})["models"]["L2"]["model"], "legacy-lite")
        self.post("configure_groups", models={"L2": dict(platform="workbuddy", model="custom",
                                                         enabled=False, daily_calls=3)})
        self.post("configure", host="codex", scopes=["global", "项目"], policy=dict(
            interval_hours=8, models=True, light_model="stale-client", strong_model="legacy-strong"))
        data = web._steward_view(self.hub, {})
        self.assertEqual(data["host"], "codex")
        self.assertEqual(set(h["id"] for h in data["hosts"] if h["models"]),
                         {"codex", "antigravity", "workbuddy", "dsh"})
        self.assertEqual(data["policy"]["interval_hours"], 8)
        self.assertEqual((data["models"]["L2"]["platform"], data["models"]["L2"]["model"],
                          data["models"]["L2"]["enabled"], data["models"]["L2"]["daily_calls"]),
                         ("workbuddy", "custom", False, 3))
        self.assertEqual(data["models"]["L3"]["model"], "legacy-strong")
        stored = json.loads(path.read_text("utf-8"))
        self.assertFalse({"models", "light_model", "strong_model"} & stored["policy"].keys())
        self.post("disable", host="codex")
        status = web._steward_view(self.hub, {})
        self.assertEqual(status["scopes"], ["global", "项目"])
        self.assertTrue(status["models"]["L3"]["enabled"])
