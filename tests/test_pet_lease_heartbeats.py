"""以固定时钟重放 Hook、缓存探针和进程退出。"""
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from addons.pet.collectors import collect_snapshot
from addons.pet.protocol import append_event, pet_dir, set_enabled, update_config
from addons.pet.provider_runner import Provider
from tests.common import FLAGS, PYTHON, ROOT, environment, isolated


NOW = 1_600_000_000


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        set_enabled(self.root, True)
        update_config(self.root, {"permissions": {"sample": True}})
        os.utime(pet_dir(self.root) / "enabled", (NOW - 1,) * 2)

    def emit(self, t, model="deepseek-v4-pro", run="a", state="working", **fields):
        self.assertTrue(append_event(self.root, platform="qoder_cn", model=model, state=state,
                                     session_id="s", run_id=run, ttl_sec=10, created_at=NOW + t, **fields))

    def sample(self, t, names=("qoder-cn", "workbuddy")):
        snap = collect_snapshot(self.root, now=NOW + t, sessions_dir=False, process_probe=lambda: names)
        return {p["id"]: p for p in snap["characters"]}

    @unittest.skipUnless(os.name == "nt", "Windows 进程快照")
    def test_failed_toolhelp_snapshot_does_not_release_live_lease(self):
        import ctypes
        from addons.pet.desktop import win32_api

        update_config(self.root, {"idle_hide_sec": 30})
        self.emit(0)
        self.sample(1)
        failed = lambda *_: ctypes.c_void_p(-1).value
        with patch.object(win32_api, "_toolhelp", return_value=(None, failed, None, None, None)):
            snapshot = collect_snapshot(self.root, now=NOW + 40, sessions_dir=False,
                                        process_probe=win32_api.process_names)
        self.assertTrue(snapshot["characters"][0]["visible"])

    def test_exit_releases_lease_without_erasing_bound_heartbeat(self):
        self.emit(0)
        self.emit(120, model="", run="", tool_heartbeat=True)
        self.assertEqual(self.sample(121)["deepseek"]["active_task_count"], 1)
        for t in (122, 301, 303, 419, 420):
            pet = self.sample(t, ())["deepseek"]
            self.assertEqual(pet["active_task_count"], 0)
            self.assertEqual(pet["last_active_at"], NOW + 120)
            self.assertEqual(pet["visible"], t < 420)

    def test_multiplatform_heartbeats_exit_and_repeated_cached_result(self):
        update_config(self.root, {"permissions": {"sessions": True, "session_sources": ["workbuddy"]}})
        provider = Provider("workbuddy", "WorkBuddy", status_cmd=("fixture",))
        run = dict(session_id="s", run_id="a", model="deepseek-v4-pro", state="working",
                   updated_at=NOW, tool="")
        report = dict(ok=True, runs=[run], updated_at=NOW)
        self.enterContext(patch("addons.pet.collectors.load_providers", return_value={"workbuddy": provider}))
        self.enterContext(patch("addons.pet.collectors.probe_provider", return_value=report))
        self.emit(0)
        self.assertEqual(self.sample(31)["deepseek"]["active_task_count"], 2)
        self.emit(130, tool_heartbeat=True)
        run["updated_at"] = NOW + 145
        pet = self.sample(200)["deepseek"]
        self.assertEqual((pet["state"], pet["active_task_count"]), ("working", 2))
        pet = self.sample(201, ("workbuddy",))["deepseek"]
        self.assertEqual((pet["active_task_count"], pet["primary_platform"]), (1, "workbuddy"))
        report["updated_at"] = NOW + 324
        self.assertEqual(self.sample(324)["deepseek"]["active_task_count"], 1)
        self.assertEqual(self.sample(325)["deepseek"]["active_task_count"], 0)

    def test_select_without_turn_does_not_end_other_runs_or_create_work(self):
        self.emit(0, model="gemini-3")
        self.emit(1, model="claude-opus", run="b")
        self.emit(2, model="claude-opus", run="", state="idle", model_selected=True, from_model="gemini-3")
        pets = self.sample(3)
        self.assertEqual((pets["gemini"]["active_task_count"], pets["claude"]["active_task_count"]), (1, 1))
        self.emit(4, model="gpt-5", run="", state="idle", model_selected=True, from_model="gemini-3")
        self.assertEqual(self.sample(5)["gpt"]["active_task_count"], 0)

    def test_precise_model_switch_preserves_original_heartbeat_or_releases_to_auto(self):
        self.emit(0)
        self.emit(100, state="idle", model="claude-sonnet", from_model="deepseek-v4-pro", model_selected=True)
        pets = self.sample(101)
        self.assertEqual((pets["deepseek"]["active_task_count"], pets["claude"]["active_task_count"]), (0, 1))
        run, = pets["claude"]["sources"][0]["runs"]
        self.assertEqual((run["session_id"], run["run_id"], run["last_active_at"]), ("s", "a", NOW))
        self.assertEqual(self.sample(180)["claude"]["active_task_count"], 0)
        self.emit(181, model="claude-sonnet")
        self.emit(182, model="auto", state="idle", from_model="claude-sonnet", model_selected=True)
        pets = self.sample(183)
        self.assertEqual(set(pets), {"deepseek", "claude"})
        self.assertEqual(pets["claude"]["active_task_count"], 0)

    def test_unscoped_tool_heartbeat_keeps_unique_run_and_unmodeled_end_is_exact(self):
        self.emit(0)
        self.emit(100, run="", tool_heartbeat=True)
        pet = self.sample(170)["deepseek"]
        self.assertEqual([r["run_id"] for r in pet["sources"][0]["runs"]], ["a"])
        self.emit(220, run="", tool_heartbeat=True)
        self.sample(230)
        pet = self.sample(240)["deepseek"]
        self.assertEqual([r["run_id"] for r in pet["sources"][0]["runs"]], ["a"])
        self.emit(241, run="b")
        self.emit(242, run="", tool_heartbeat=True)
        self.emit(243, run="a", state="done", model="", run_finished=True)
        pet = self.sample(244)["deepseek"]
        self.assertEqual([r["run_id"] for r in pet["sources"][0]["runs"]], ["b"])
        self.assertEqual(pet["sources"][0]["runs"][0]["last_active_at"], NOW + 241)

    def test_an_unbound_tool_does_not_revive_a_long_lived_completed_event_after_cleanup(self):
        append_event(self.root, platform="qoder_cn", model="gpt-5", state="working", session_id="s",
                     run_id="a", ttl_sec=900, created_at=NOW)
        self.emit(1, model="gpt-5", state="done")
        self.emit(10, model="gpt-5", run="other", state="done")
        self.emit(20, model="", run="", tool_heartbeat=True)
        self.assertEqual(self.sample(182)["gpt"]["active_task_count"], 0)
        self.assertEqual(self.sample(183)["gpt"]["active_task_count"], 0)

    def test_fresh_process_replays_only_needed_evidence_for_long_unscoped_tool_sequence(self):
        self.emit(0)
        for t in range(60, 721, 60):
            self.emit(t, run="", model="" if t % 120 else "deepseek-v4-pro", tool_heartbeat=True)
            self.sample(t)
        def cold_sample(t):
            script = ("from addons.pet.collectors import collect_snapshot; import json,sys; "
                      "print(json.dumps(collect_snapshot(sys.argv[1], now=int(sys.argv[2]), "
                      "sessions_dir=False, process_probe=tuple)['characters']))")
            raw = subprocess.run([PYTHON, *FLAGS, "-c", script, self.root, str(NOW + t)], cwd=ROOT,
                                 env=environment(self.root), capture_output=True, check=True, timeout=10)
            return json.loads(raw.stdout)[0]
        pet = cold_sample(730)
        run, = pet["sources"][0]["runs"]
        self.assertEqual((run["run_id"], run["last_active_at"]), ("a", NOW + 720))
        self.assertLess(len(list((pet_dir(self.root) / "events").glob("*.json"))), 13)
        self.emit(731, run="a", model="", state="done", run_finished=True)
        self.sample(732)
        self.assertEqual(cold_sample(733)["active_task_count"], 0)
        self.sample(1010)
        pet = cold_sample(1011)
        self.assertEqual((pet["active_task_count"], pet["last_active_at"], pet["visible"]), (0, NOW + 731, True))
        self.assertFalse(cold_sample(1031)["visible"])
