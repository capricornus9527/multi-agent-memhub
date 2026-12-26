"""经公共 CLI 和快照入口验证配置式探针、额度池及回合聚合。"""
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from unittest.mock import patch

from addons.pet.collectors import collect_snapshot
from addons.pet.providers.codex_cli import _status_runs
from addons.pet.protocol import append_event, pet_dir, update_config
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, environment, isolated
from tests.pet_codex_metadata_cases import CodexMetadataTests
from tests.pet_codex_rollout_cases import CodexRolloutRecoveryTests
from tests.pet_provider_codex_agy_cases import CodexAgyProviderTests, grant_sampling
from tests.pet_provider_work_qoder_cases import WorkBuddyQoderProviderTests


class ProviderIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows 进程枚举")
    def test_status_during_slow_process_listing(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from addons.pet.collectors import _local_processes

        folder = self.root / "sessions"
        folder.mkdir()
        for index in range(9):
            (folder / f"rollout-{index}.jsonl").write_text("{}\n", encoding="utf-8")
        ready, release = Event(), Event()
        def slow_listing(*args, **kwargs):
            ready.set()
            release.wait(4)
            return subprocess.CompletedProcess(args, 0, stdout='"codex.exe"')

        run = subprocess.run
        with (patch("subprocess.run", slow_listing),
              patch("addons.pet.desktop.win32_api.process_names", return_value=["codex.exe"]),
              ThreadPoolExecutor(1) as pool):
            future = pool.submit(collect_snapshot, self.root, process_probe=_local_processes, sessions_dir=False)
            future.add_done_callback(lambda _: ready.set())
            try:
                self.assertTrue(ready.wait(3))
                result = run([PYTHON, *FLAGS, ROOT / "addons/pet/providers/codex_cli.py", "--mode", "status",
                              "--root", self.root, "--isolated", "--sessions-dir", folder],
                             env=environment(self.root), capture_output=True, timeout=6)
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
            finally:
                release.set()
            self.assertEqual(next(p["state"] for p in future.result()["platforms"] if p["id"] == "codex"), "idle")

    def test_status_gap_preserves_original_hide_deadline(self):
        from addons.pet.desktop.manager import desktop_cast
        from addons.pet.protocol import read_config_readonly

        self.register("codex")
        run = dict(model="gpt-5", state="working", session_id="s", run_id="one", tool="", updated_at=self.now)
        report = dict(ok=True, platform="codex", updated_at=self.now, scope_id="a" * 64, runs=[run])
        failure = dict(ok=False, platform="codex", reason="暂不可读")
        def sample(t, status):
            self.write_reports(status=status, quota=failure)
            return collect_snapshot(self.root, process_probe=tuple, sessions_dir=False, now=self.now + t,
                                    provider_force=True)
        config = read_config_readonly(self.root)
        empty = dict(ok=True, platform="codex", updated_at=self.now, runs=[])
        for t, status in [(0, report), (2, failure), (4, empty), (299, failure)]:
            snapshot = sample(t, status)
            self.assertEqual([p["id"] for p in desktop_cast(config, snapshot)], ["gpt"], t)
            self.assertEqual(snapshot["characters"][0]["active_task_count"], int(t < 180))
        hidden = sample(300, failure)
        self.assertEqual(desktop_cast(config, hidden), [])
        self.assertEqual(hidden["characters"][0]["last_active_at"], self.now)
        self.assertEqual(sample(301, dict(report, scope_id="b" * 64, runs=[]))["characters"], [])

    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.now = int(time.time())
        grant_sampling(self.root, sources=["codex", "antigravity", "studio_cli"])
        os.utime(pet_dir(self.root) / "enabled", (self.now - 60,) * 2)
        self.registry = self.root / "probes.json"
        update_config(self.root, {"providers_file": "probes.json"})
        # 实际子进程按平台/模式/池从隔离目录返回对应的样本。
        script = self.root / "offline provider.py"
        script.write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "source, mode, pool = sys.argv[1:]\n"
            "print(json.dumps(json.loads(Path(source).read_text('utf-8'))[mode + pool]))\n",
            encoding="utf-8")
        self.base = ["{python}", *FLAGS, "{root}/offline provider.py"]

    def register(self, key, pools=None):
        base = self.base + ["{root}/sample.json"]
        rule = dict(label="测试来源", quota_cmd=base + ["quota", "{pool}"])
        if pools:
            rule["quota_pools"] = pools
        else:
            rule["status_cmd"] = base + ["status", "{pool}"]
        self.registry.write_text(json.dumps({"providers": {key: rule}}), encoding="utf-8")

    def write_reports(self, **reports):
        (self.root / "sample.json").write_text(json.dumps(reports), encoding="utf-8")

    def command(self, *args):
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, "pet", *args, "--json"],
                                cwd=ROOT, env=environment(self.root), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_codex_reconciles_one_lease_per_thread_and_turn(self):
        event = dict(id="e", session_id="s", run_id="live", model=None, state="working",
                     tool="", created_at=self.now-20)
        events = [event, dict(event, run_id="finished", model="gpt-6.3-astra", state="done"),
                  dict(event, run_id="automatic", model="auto")]
        stored = dict(session_id="s", run_id="live", model="gpt-6.2-astra", state="working",
                      tool="", updated_at=self.now-2)
        past = dict(stored, run_id="past", model="", model_unobserved=True, state="done")
        runs = _status_runs(events, [stored, dict(stored, run_id="finished"),
                                     dict(stored, run_id="automatic"), past],
                            {("s", "past"): "gpt-old"})
        self.assertEqual(len(runs), 4)
        by_id = {r["run_id"]: (r["model"], r["state"], r["updated_at"]) for r in runs}
        self.assertEqual(by_id["live"], ("gpt-6.2-astra", "working", self.now-2))
        self.assertEqual(by_id["finished"], ("gpt-6.3-astra", "done", self.now-20))
        self.assertEqual(by_id["automatic"][0], "auto")
        self.assertEqual(by_id["past"][0], "gpt-old")
        self.register("codex")
        self.write_reports(status=dict(platform="codex", ok=True, updated_at=self.now, runs=runs),
                           quota=dict(platform="codex", pool="", ok=False, reason="无额度"))
        card, = collect_snapshot(self.root, process_probe=tuple, sessions_dir=False,
                                 now=self.now, provider_force=True)["characters"]
        self.assertEqual((card["id"], card["name"], card["active_task_count"], card["visible"]),
                         ("gpt", "GPT 龙娘", 1, True))

    def test_custom_cli_list_test_and_snapshot(self):
        platform = "studio_cli"
        self.register(platform)
        run = dict(model="DeepSeek-R1", state="working", session_id="s", run_id="one",
                   tool="build", updated_at=self.now - 5)
        status = dict(ok=True, platform=platform, updated_at=self.now,
                      runs=[run, dict(run, run_id="two"), dict(run, model="auto", run_id="ignored")])
        quota = dict(ok=True, platform=platform, pool="", updated_at=self.now,
                     items=[dict(label="积分余额", text="31 积分")])
        self.write_reports(status=status, quota=quota)
        listed = self.command("provider", "list")["providers"]
        self.assertEqual({p["id"] for p in listed}, {"codex", "antigravity", "workbuddy", "qoder_cn", platform})
        result = self.command("provider", "test", platform, "--mode", "status")
        self.assertEqual(result["runs"], status["runs"])
        self.assertEqual(self.command("provider", "test", platform)["items"], quota["items"])
        pet, = self.command("status")["characters"]
        self.assertEqual((pet["id"], pet["active_task_count"], pet["primary_platform"]), ("deepseek", 2, platform))
        source, = pet["sources"]
        self.assertEqual((source["label"], source["quota"]), ("测试来源", {"items": quota["items"]}))
        status["runs"][0] = dict(run, state="done", updated_at=self.now)
        self.write_reports(status=status, quota=quota)
        pet, = collect_snapshot(self.root, process_probe=tuple, sessions_dir=False, now=self.now,
                                provider_force=True)["characters"]
        self.assertEqual((pet["state"], pet["active_task_count"]), ("working", 1))
        self.assertEqual([r["run_id"] for r in pet["sources"][0]["runs"]], ["two"])

    def test_quota_pools_follow_model_family_without_cross_pool_fallback(self):
        self.register("antigravity", pools=["gemini", "claude"])
        reports = {}
        for pool, left in (("gemini", 20), ("claude", 70)):
            reports["quota" + pool] = dict(platform="antigravity", pool=pool, ok=True, updated_at=self.now,
                                          items=[dict(label=pool, remaining_percent=left)])
        self.write_reports(**reports)
        for model in ("claude-sonnet-4", "gemini-3", "gpt-5"):
            append_event(self.root, platform="antigravity", state="working", model=model,
                         run_id=model, created_at=self.now)
        def sample():
            snap = collect_snapshot(self.root, process_probe=tuple, sessions_dir=False, now=self.now,
                                    provider_force=True)
            return {p["id"]: p["sources"][0]["quota"] for p in snap["characters"]}
        quotas = sample()
        self.assertEqual(quotas["gemini"]["primary"]["used_percent"], 80)
        self.assertEqual(quotas["claude"]["primary"]["used_percent"], 30)
        self.assertIsNone(quotas["gpt"])
        reports["quotaclaude"].update(ok=False, items=[], reason="已退出账号")
        self.write_reports(**reports)
        self.assertIsNone(sample()["claude"])

    def test_explicit_cockpit_dir_does_not_start_other_host_probes(self):
        with (patch("addons.pet.collectors.load_providers", side_effect=AssertionError("意外启动宿主探针")),
              patch("addons.pet.collectors._codex_telemetry", side_effect=AssertionError("意外读取宿主会话"))):
            snap = collect_snapshot(self.root, cockpit_dir=self.root / "empty", process_probe=tuple)
        self.assertFalse(snap["characters"])

    def test_snapshot_includes_a_run_observed_during_synchronous_sampling(self):
        self.register("studio_cli")
        def probe(root, provider, mode, pool=None, *, force):
            if mode == "status":
                run = dict(updated_at=time.time(), model="gpt-5", state="working",
                           session_id="s", run_id="r", tool="")
                return dict(ok=True, platform=provider.id, updated_at=run["updated_at"], runs=[run])
        with patch("addons.pet.collectors.probe_provider", side_effect=probe):
            snapshot = collect_snapshot(self.root, sessions_dir=False, process_probe=tuple, provider_force=True)
        pet, = snapshot["characters"]
        self.assertEqual(pet["active_task_count"], 1)
        self.assertLessEqual(pet["last_active_at"], snapshot["updated_at"])

    def test_provider_account_switch_isolates_leases_and_waiting_input(self):
        self.register("codex")
        run = dict(model="gpt-5", state="working", session_id="s", run_id="one",
                   awaiting_input=True, tool="", updated_at=self.now - 5)
        blank = dict(ok=False, platform="codex", pool="", reason="无额度")
        report = dict(ok=True, platform="codex", updated_at=self.now, scope_id="a" * 64, runs=[run],
                      platform_activity=dict(state="waiting_input", updated_at=self.now - 5))
        self.write_reports(status=report, quota=blank)
        def sample():
            return collect_snapshot(self.root, process_probe=tuple, sessions_dir=False, now=self.now,
                                    provider_force=True)
        snapshot = sample()
        self.assertEqual(snapshot["characters"][0]["state"], "waiting_input")
        self.assertEqual(next(p["state"] for p in snapshot["platforms"] if p["id"] == "codex"), "waiting_input")
        self.write_reports(status=dict(report, runs=[], scope_id="b" * 64), quota=blank)
        self.assertEqual(sample()["characters"], [])
