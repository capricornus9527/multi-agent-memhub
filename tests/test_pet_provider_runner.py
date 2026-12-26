"""隔离根中的真实 CLI 子进程、可插拔配置、后台缓存与窗口映射。"""
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch
import threading

from addons.pet import provider_runner as runner
from addons.pet.protocol import update_config
from tests.common import isolated
from tests.pet_provider_codex_agy_cases import grant_sampling


class ProviderRunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.registry = self.root / "data/pet/providers.json"
        grant_sampling(self.root, sources=["fixture", "fake", *(f"p{i}" for i in range(12))])

    def provider(self, code, **options):
        cmd = ["{python}", "-B", "-u", "-X", "utf8", "-c", code, "{root}", "{pool}", "{repo}"]
        settings = dict(quota_cmd=cmd, **options)
        self.registry.write_text(json.dumps({"providers": {"fixture": settings}}), encoding="utf-8")
        return runner.load_providers(self.root)["fixture"]

    def test_catalog_reports_bad_entries_without_exposing_commands(self):
        self.registry.write_text(json.dumps({"providers": {
            "qoder_cn": {"probe_cmd": ["private-marker"]}, "codex": {"timeout_sec": -2},
            "other": {"status_cmd": ["private-marker"]}}}), encoding="utf-8")
        result = runner.provider_catalog(self.root)
        self.assertNotIn("private-marker", json.dumps(result))
        self.assertIn("status_cmd", str(result.get("errors")))
        self.assertIn("qoder_cn", str(result["errors"]))
        self.assertIn("codex", str(result["errors"]))
        self.assertEqual({p["id"] for p in result["providers"]}, {"other", "antigravity", "workbuddy"})
        self.registry.write_text("{", encoding="utf-8")
        result = runner.provider_catalog(self.root)
        self.assertEqual(result["providers"], [])
        self.assertTrue(result["errors"])

    def test_registry_overrides_and_isolation(self):
        from tests.pet_provider_codex_agy_cases import normal_paths

        normal = runner.load_providers(normal_paths(self.root))
        self.assertIn("--no-cli", normal["qoder_cn"].quota_cmd)
        defaults = runner.load_providers(self.root)
        self.assertEqual(set(defaults), {"codex", "antigravity", "workbuddy", "qoder_cn"})
        self.assertIn("--no-live", defaults["codex"].quota_cmd)
        self.assertIn("--no-cli", defaults["qoder_cn"].quota_cmd)
        self.assertEqual(defaults["antigravity"].quota_pools, ("gemini", "claude"))
        custom = self.root / "settings.json"
        custom.write_text(json.dumps({"providers": {"codex": {"label": "Local"},
                         "invalid": {"quota_cmd": "shell command"}, "more": {"status_cmd": ["tool"]}}}))
        providers = runner.load_providers(self.root, {"providers_file": "settings.json"})
        self.assertEqual(providers["codex"].label, "Local")
        self.assertEqual(providers["codex"].quota_cmd, defaults["codex"].quota_cmd)
        self.assertEqual(providers["more"].status_cmd, ("tool",))
        self.assertNotIn("invalid", providers)
        self.assertEqual(runner.load_providers(self.root, {"providers_file": "../other.json"}), {})
        cmd = ["{python}", "-B", "-u", "-X", "utf8", "{repo}/addons/pet/providers/qoder_cn_cli.py",
               "--mode", "status", "--no-cli"]
        self.registry.write_text(json.dumps({"qoder_cn": {"status_cmd": cmd}}))
        for paths in (normal_paths(self.root), runner.runtime(self.root)):
            self.assertEqual(runner.load_providers(paths)["qoder_cn"].status_cmd, (*cmd, *paths.arguments()))
        self.registry.write_text(json.dumps({"qoder_cn": {"status_cmd": cmd + ["--root", str(self.root / "wrong")]}}))
        self.assertNotIn("qoder_cn", runner.load_providers(self.root))

    def test_placeholder_literals_quota_projection_and_expiry(self):
        code = (
            "import json, sys, os; from pathlib import Path; "
            "assert sys.argv[1] == os.environ['HOME']; assert Path(sys.argv[3]).is_dir(); "
            "assert Path(os.environ['MEMHUB_PET_QODER_ISOLATED']) == Path(sys.argv[1])/'data/pet/qoder_cn'; "
            "print(json.dumps({'ok':True,'platform':'fixture','pool':sys.argv[2],'updated_at':10,"
            "'items':[{'label':'Week','remaining_percent':61,'window':'secondary','resets_at':100},"
            "{'label':'Balance','text':'42 credits','private':'must-vanish'}]}))"
        )
        provider = self.provider(code, quota_pools=["claude"])
        result = runner.probe_provider(self.root, provider, pool="claude", force=True)
        self.assertEqual(result["pool"], "claude")
        self.assertNotIn("private", repr(result))
        view = runner.quota_view(result, now=20)
        self.assertNotIn("primary", view)
        self.assertEqual(view["secondary"], {"used_percent": 39, "resets_at": 100})
        self.assertEqual(runner.quota_view(result, now=101), {"items": [{"label": "Balance", "text": "42 credits"}]})
        self.assertIsNone(runner.probe_provider(self.root, provider, pool="invalid", force=True))

    def test_bad_stdout_timeout_and_output_limit(self):
        for code in ("print('not-json')", "print('[]')", "print('x' * (300 * 1024))",
                     "import time; time.sleep(5)"):
            with self.subTest(code=code):
                provider = self.provider(code, timeout_sec=0.3)
                start = time.monotonic()
                self.assertIsNone(runner.probe_provider(self.root, provider, force=True))
                self.assertLess(time.monotonic() - start, 1.5)

    def test_revocation_during_capture_invalidates_cache_even_after_regrant(self):
        provider = self.provider("raise AssertionError")
        sample = dict(ok=True, platform="fixture", items=[dict(label="额度", text="旧结果")], updated_at=1)

        def revoke(*args, **kwargs):
            update_config(self.root, {"permissions": {"session_sources": []}})
            update_config(self.root, {"permissions": {"session_sources": ["fixture"]}})
            return sample

        with patch.object(runner, "_capture", side_effect=revoke):
            self.assertIsNone(runner.probe_provider(self.root, provider, force=True))
        with patch.object(runner, "_capture", return_value=None):
            self.assertIsNone(runner.probe_provider(self.root, provider, force=True))

    def test_background_result_and_previous_good_value_on_bad_refresh(self):
        code = (
            "import time, pathlib; "
            "p=pathlib.Path('next.json'); print(p.read_text()); time.sleep(0.1)"
        )
        output = self.root / "next.json"
        output.write_text(json.dumps(dict(ok=True, platform="fixture", updated_at=1, pool="",
                                         items=[dict(label="balance", text="12")])))
        provider = self.provider(code)
        self.assertIsNone(runner.probe_provider(self.root, provider))
        deadline = time.monotonic() + 3
        result = None
        while result is None and time.monotonic() < deadline:
            time.sleep(0.02)
            result = runner.probe_provider(self.root, provider)
        self.assertEqual(result["items"][0]["text"], "12")
        output.write_text("malformed")
        with patch.object(runner, "_capture", side_effect=AssertionError("TTL 内重复刷新")):
            self.assertEqual(runner.probe_provider(self.root, provider), result)
        self.assertEqual(runner.probe_provider(self.root, provider, force=True), result)
        output.write_text(json.dumps(dict(ok=False, platform="fixture", reason="未登录")))
        self.assertFalse(runner.probe_provider(self.root, provider, force=True)["ok"])

    @unittest.skipUnless(os.name == "nt", "Windows 批处理语义")
    def test_batch_command_never_starts(self):
        batch = self.root / "unsafe.cmd"
        batch.write_text("@echo started > invoked.txt")
        provider = runner.Provider("fake", "Fake", quota_cmd=(str(batch),))
        self.assertIsNone(runner.probe_provider(self.root, provider, force=True))
        self.assertFalse((self.root / "invoked.txt").exists())

    def test_status_metadata_whitelist_and_invalid_lease_ids(self):
        provider = runner.Provider("toy", "Toy")
        run = dict(session_id="s", run_id="r", model="gpt-5", state="working", updated_at=1,
                   tool="Read", transcript="must-vanish")
        result = runner._normalize(dict(ok=True, platform="toy", updated_at=1, runs=[
            run, dict(run, run_id="line\nfeed"), dict(run, state="unknown")]), provider, "status", "")
        clean, = result["runs"]
        self.assertEqual(set(clean), {"session_id", "run_id", "state", "updated_at", "tool", "model"})
        self.assertNotIn("must-vanish", repr(result))
        self.assertIsNone(runner._normalize(dict(ok=True, platform="wrong", updated_at=1, runs=[]),
                                            provider, "status", ""))

    def test_codex_missing_context_and_waiting_extensions_stay_precise(self):
        base = dict(state="working", session_id="s", run_id="r", updated_at=10,
                    awaiting_input=True, model_unobserved=True)
        report = dict(ok=True, platform="codex", updated_at=10,
                      platform_activity=dict(state="waiting_input", updated_at=10, private="redacted"),
                      runs=[dict(base, model=model) for model in ("auto", "bad\nmodel", "")])
        result = runner._normalize(report, runner.Provider("codex", "Codex"), "status", "")
        self.assertEqual(result["platform_activity"], dict(state="waiting_input", updated_at=10))
        self.assertEqual([r.get("model_unobserved") for r in result["runs"]], [None, None, True])
        self.assertTrue(all(r["awaiting_input"] for r in result["runs"]))

    def test_all_queued_platforms_get_a_turn_without_polling_again(self):
        gate = threading.Event()
        sampled = set()
        lock = threading.Lock()
        def capture(argv, root, timeout, *, revision):
            gate.wait(2)
            platform = argv[0]
            with lock:
                sampled.add(platform)
            return dict(ok=True, platform=platform, runs=[], updated_at=1)

        with patch.object(runner, "_capture", side_effect=capture):
            for index in range(12):
                key = f"p{index}"
                provider = runner.Provider(key, key, status_cmd=(key,))
                self.assertIsNone(runner.probe_provider(self.root, provider, "status"))
            gate.set()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with lock:
                    if len(sampled) == 12:
                        break
                time.sleep(.01)
            self.assertEqual(sampled, {f"p{i}" for i in range(12)})
