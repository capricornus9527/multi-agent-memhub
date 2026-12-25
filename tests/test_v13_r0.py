"""V1.3 R0 四项确定性修复与调优回归测试。"""
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from memhub import model_catalog, platforms, prompts, steward
from memhub.coordination import save_state
from memhub.models import HubError
from memhub.roundtable import adapters
from tests.common import HubCase, isolated


class R0AdaptersTests(unittest.TestCase):
    def test_workbuddy_probe_timeout_and_dsh_prefers_desktop_over_path(self):
        with isolated() as root:
            root = Path(root)
            local = root / "local"
            dsh = local / "Programs/DeepSeek Harness"
            wrapper = dsh / adapters.DshCliAdapter._wrapper
            wrapper.parent.mkdir(parents=True)
            wrapper.touch()
            npm_dsh = root / "npm/dsh.CMD"
            npm_dsh.parent.mkdir(parents=True)
            npm_dsh.touch()

            from memhub.config import Runtime
            paths = Runtime(root.parent / "program", root)
            wb = adapters.get_adapter("workbuddy_cli", paths, {})
            self.assertGreaterEqual(wb.probe_timeout_s, 20)

            dsh_adapter = adapters.get_adapter("dsh_cli", paths, {})
            with patch.dict(os.environ, {"LOCALAPPDATA": str(local)}), \
                    patch.object(adapters, "_uninstall_locations", return_value=()), \
                    patch.object(adapters.shutil, "which", return_value=str(npm_dsh)):
                self.assertEqual(dsh_adapter.discover_binary(), str(wrapper))

    def test_dsh_probe_accepts_hanging_help_when_required_flags_present(self):
        with isolated() as root:
            root = Path(root)
            binary = root / "fake_dsh.cmd"
            binary.write_text("@echo off\r\n", encoding="utf-8")
            with patch.dict(os.environ, DSH_CLI_BIN=str(binary), DSH_HOME=str(root)):
                adapter = adapters.get_adapter("dsh_cli", root, {})
                adapter._probes.clear()
                with patch.object(adapters, "_execute",
                                  return_value=(None, "--permission-mode --approval-policy", "")) as run:
                    info = adapter.probe_capabilities(str(binary), refresh=True)
                    self.assertTrue(info["ok"])
                    self.assertTrue(run.call_args.kwargs.get("allow_timeout"))
                adapter._probes.clear()
                with patch.object(adapters, "_execute", return_value=(None, "incomplete help", "")):
                    with self.assertRaises(HubError) as ctx:
                        adapter.probe_capabilities(str(binary), refresh=True)
                    self.assertEqual(ctx.exception.code, "TIMEOUT")


class R0StewardAndPlatformsTests(HubCase):
    def test_quota_limit_messages_are_split_with_counts_and_defaults_tuned(self):
        groups = steward.groups(self.hub)
        self.assertEqual(groups["models"]["L2"]["max_chars"], 100000)
        self.assertEqual(groups["models"]["L2"]["daily_calls"], 12)
        self.assertEqual(groups["models"]["L2"]["daily_chars"], 800000)

        # 自定义值不被新默认值覆盖
        steward.configure_groups(self.hub, models={"L2": dict(
            enabled=True, platform="workbuddy", model="", max_chars=20, daily_calls=1, daily_chars=30)})
        self.assertEqual(steward.groups(self.hub)["models"]["L2"]["max_chars"], 20)

        class FakeRunner:
            platform = "workbuddy"

            def check_execution(self, refresh=False):
                return None

            def health(self):
                return dict(quota_state="quota_unexposed", idle_minutes=999)

            class adapter:
                @staticmethod
                def run_turn(**kwargs):
                    return adapters.AdapterResult(raw_text="ok")

        runner = FakeRunner()
        with patch("memhub.steward._executor", return_value=runner), \
                patch("memhub.steward._health", return_value=("quota_unexposed", "ok", "")):
            with self.assertRaises(HubError) as err1:
                steward.complete(self.hub, "x" * 25, manual=True, level="L2")
            self.assertEqual(err1.exception.code, "INPUT_TOO_LARGE")
            self.assertIn("超过单次字符上限", err1.exception.message)
            self.assertIn("25 / 20", err1.exception.message)

            # 第一次调用成功（占 1 次、15 字符）
            self.assertEqual(steward.complete(self.hub, "a" * 15, manual=True, level="L2"), "ok")
            # 第二次触发 24h 调用次数上限
            with self.assertRaises(HubError) as err2:
                steward.complete(self.hub, "b" * 5, manual=True, level="L2")
            self.assertIn("24 小时调用次数上限", err2.exception.message)
            self.assertIn("1 / 1", err2.exception.message)

            # 放宽调用次数，收紧 24h 累计字符上限
            steward.configure_groups(self.hub, models={"L2": dict(daily_calls=5, daily_chars=20)})
            with self.assertRaises(HubError) as err3:
                steward.complete(self.hub, "c" * 10, manual=True, level="L2")
            self.assertIn("24 小时累计字符上限", err3.exception.message)
            self.assertIn("25 / 20", err3.exception.message)

    def test_probe_platform_preserves_sanitized_reason(self):
        class BrokenAdapter:
            def check_execution(self, refresh=False):
                raise HubError("TIMEOUT", "CLI 执行超时 C:\\secret\\path")

        with patch("memhub.platforms._isolated", return_value=False), \
                patch("memhub.roundtable.adapters.get_adapter", return_value=BrokenAdapter()):
            result = self.hub.probe_platform("workbuddy", refresh=True)
            self.assertEqual(result["cli"]["status"], "failed")
            self.assertEqual(result["cli"]["code"], "TIMEOUT")
            self.assertIn("超时", result["cli"]["reason"])
            self.assertNotIn("secret", result["cli"]["reason"])

    def test_dsh_excluded_from_live_brief_sync_and_legacy_config_safe(self):
        groups = steward.groups(self.hub)
        self.assertNotIn("dsh", groups["builtin"]["live_brief_sync"]["supported_hosts"])
        self.assertIn("codex", groups["builtin"]["live_brief_sync"]["supported_hosts"])

        dsh_dir = self.root.parent / "dsh-root"
        dsh_dir.mkdir()
        prompts.set_host_root(self.hub.runtime, "dsh", str(dsh_dir))
        snapshot = steward.groups(self.hub)["builtin"]["live_brief_sync"]["host_roots_snapshot"]
        with self.assertRaises(HubError) as err:
            steward.configure_groups(self.hub, builtin={"live_brief_sync": {
                "enabled": True, "hosts": ["dsh"], "tier": "standard", "host_roots_snapshot": snapshot}})
        self.assertEqual(err.exception.code, "INVALID_ARGUMENT")
        self.assertIn("dsh", err.exception.message)

        # 兼容旧配置中残留的 dsh，读回自动过滤且后台 tick 不报错
        path = steward._group_path(self.hub)
        path.parent.mkdir(parents=True, exist_ok=True)
        save_state(path, {"builtin": {"live_brief_sync": {"enabled": True, "hosts": ["dsh"], "tier": "standard"}}})
        self.assertEqual(steward.builtin_config(self.hub)["live_brief_sync"]["hosts"], [])
        report = self.hub.steward_tick(cancel_event=threading.Event())
        self.assertEqual(report["live_brief_sync"], {})

    def test_codex_quota_retries_once_with_8s_timeout(self):
        attempts = []

        class FakeClient:
            def __init__(self, timeout):
                self.timeout = timeout

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def rate_limits(self):
                attempts.append(self.timeout)
                if len(attempts) == 1:
                    raise HubError("TIMEOUT", "查询超时（RPC 超时）")
                return {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 20, "windowDurationMins": 300}}}

        with patch("memhub.history_sources.default_profile", return_value=self.root), \
                patch("memhub.history_sources.open_source",
                      side_effect=lambda *a, **kw: FakeClient(kw.get("timeout"))):
            result = model_catalog.codex_quota(self.hub, self.root / "codex.exe")
        self.assertEqual(attempts, [8, 8])
        self.assertEqual(result["remaining"], 80)


if __name__ == "__main__":
    unittest.main()
