"""通过桌面 CLI 和 Win32 窗口枚举验证待命、退场与再次召唤。"""
import os
from pathlib import Path
import time
import unittest
from unittest.mock import Mock

from addons.pet import protocol
from addons.pet.collectors import collect_snapshot
from addons.pet.daemon import daemon_status, stop_daemon
from addons.pet.desktop import manager, win32_pet
from tests.common import isolated
from tests.pet_source_bubble_cases import SourceBubbleTests
from tests.pet_win32_summon_cases import NativeSummonTests
from tests.test_pet_desktop import desktop_cli, window_styles


class DesktopLeaseTests(unittest.TestCase):
    def test_always_selected_offline_family(self):
        config = dict(enabled=True, summon_mode="always", stage_cast=["gemini"], hidden_platforms=[])
        snapshot = dict(characters=[], packs={"gemini": {}, "generic": {}})
        card, = manager.desktop_cast(config, snapshot)
        self.assertEqual((card["name"], card["state"], card["pack_id"]), ("Gemini 娘", "offline", "gemini"))

    def test_always_selected_family_receives_source_interactions_and_own_count(self):
        ui = Mock(root=Path(self.enterContext(isolated())), actors={}, handles={}, hidden=set(), peak=0,
                  config=dict(enabled=True, summon_mode="always", stage_cast=["claude", "gemini"],
                              hidden_platforms=[], pack_bindings={}))
        ui.should_stop.return_value = False
        ui.native.create.side_effect = [1, 2]
        snapshot = dict(platforms=[dict(id="claude", name="Claude", state="working")], characters=[
            dict(id="claude", name="Claude 娘", state="working", pack_id="generic", active_task_count=2,
                 sources=[dict(platform="workbuddy", active_tasks=2)]),
            dict(id="gemini", name="Gemini 娘", state="working", pack_id="gemini", active_task_count=1,
                 sources=[dict(platform="claude", active_tasks=1)])])
        renderer = win32_pet.Win32LayeredRenderer
        renderer.consume_snapshot(ui, snapshot)
        self.assertEqual(ui.actors["claude"].card["active_task_count"], 2)
        self.assertIs(renderer._source_actor(ui, "workbuddy"), ui.actors["claude"])
        self.assertIs(renderer._source_actor(ui, "claude"), ui.actors["gemini"])

    def test_concurrent_leases_and_idle_visibility_at_five_minute_boundary(self):
        root = Path(self.enterContext(isolated()))
        protocol.set_enabled(root, True)
        protocol.update_config(root, {"permissions": {"sample": True}})
        start = time.time()

        def cast(after):
            snapshot = collect_snapshot(root, now=start + after, sessions_dir=False, quota_probe=False,
                                        process_probe=lambda: ("workbuddy", "qoder-cn"))
            return manager.desktop_cast(protocol.read_config_readonly(root), snapshot)

        for state, at in (("working", 0), ("done", 10)):
            for platform, run in (("workbuddy", "a"), ("workbuddy", "b"), ("qoder_cn", "c")):
                self.assertTrue(protocol.append_event(root, platform=platform, state=state,
                                                      model="deepseek-v4-pro", session_id="s",
                                                      run_id=run, created_at=start + at))
            card, = cast(at)
            self.assertEqual((card["id"], card["active_task_count"]),
                             ("deepseek", 3 if state == "working" else 0))
        self.assertEqual([card["id"] for card in cast(309)], ["deepseek"])
        self.assertEqual(cast(310), [])
        protocol.update_config(root, {"idle_hide_sec": 0})
        self.assertEqual([card["id"] for card in cast(86400)], ["deepseek"])


@unittest.skipUnless(os.name == "nt", "原生桌面进程需要 Windows")
class SummonProcessTests(unittest.TestCase):
    def setUp(self):
        from tests.pet_native_desktop import require_hidden_desktop
        require_hidden_desktop()

    def test_readonly_foreground_standby_can_exit(self):
        root = Path(self.enterContext(isolated()))
        for args in (("--once",), ("--duration-sec", "0.3")):
            with self.subTest(args=args):
                self.assertEqual(desktop_cli(root, "run", *args)["windows"], 0)
                self.assertEqual(list(root.iterdir()), [])

    def test_same_process_summons_retires_and_resummons_one_model(self):
        root = Path(self.enterContext(isolated()))
        self.addCleanup(stop_daemon, root)
        self.addCleanup(manager.stop_desktop, root)
        protocol.set_enabled(root, True)
        protocol.update_config(root, {"permissions": {"sample": True, "sessions": True,
                                                      "session_sources": ["workbuddy", "qoder_cn"]}})
        status = desktop_cli(root, "start")
        pid = status["pid"]
        sampler = status["daemon"]
        self.assertEqual((sampler["running"], sampler["phase"]), (True, "running"), sampler.get("error"))
        self.assertEqual(desktop_cli(root, "start")["daemon"]["pid"], sampler["pid"])

        def expect_cast(ids):
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                state = manager.desktop_status(root)
                windows = window_styles(pid)
                if (state["visible_count"] == len(windows) == len(ids)
                        and [card["id"] for card in state["characters"]] == ids):
                    break
                time.sleep(.05)
            else:
                self.fail(f"期待 {ids}，收到 {state}，实际窗口数 {len(windows)}")
            self.assertEqual((state["running"], state["pid"], state["standby"]),
                             (True, pid, not ids))
            self.assertTrue(all(s & 0x80088 == 0x80088 for s in windows))

        def emit(platform, run, state):
            self.assertTrue(protocol.append_event(root, platform=platform, state=state,
                                                  model="deepseek-v4-pro", session_id="s", run_id=run))

        expect_cast([])
        self.assertTrue(desktop_cli(root, "status", "--json")["standby"])
        emit("workbuddy", "one", "working")
        expect_cast(["deepseek"])
        emit("qoder_cn", "two", "working")
        emit("workbuddy", "one", "done")
        emit("qoder_cn", "two", "done")
        protocol.update_config(root, {"idle_hide_sec": 1})
        expect_cast([])
        emit("qoder_cn", "three", "working")
        expect_cast(["deepseek"])
        status = desktop_cli(root, "stop")
        self.assertFalse(status["running"])
        self.assertEqual((status["characters"], status["visible_count"]), ([], 0))
        self.assertEqual(daemon_status(root), sampler)
