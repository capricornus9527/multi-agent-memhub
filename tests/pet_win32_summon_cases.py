"""Windows 分层窗与菜单的按需召唤集成验证。"""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from addons.pet import protocol
from addons.pet.desktop import win32_pet
from tests.common import isolated


def character(key, *, visible=True, sources=()):
    return dict(id=key, name=key, state="working", visible=visible, sources=list(sources))


@unittest.skipUnless(os.name == "nt", "需要 Windows 原生分层窗")
class NativeSummonTests(unittest.TestCase):
    def setUp(self):
        from tests.pet_native_desktop import require_hidden_desktop
        require_hidden_desktop()
        self.root = Path(self.enterContext(isolated()))

    def renderer(self):
        protocol.set_enabled(self.root, True)
        protocol.update_config(self.root, {"permissions": {"sample": True}})
        # 独立喂入确定的角色快照，保留真实菜单、绘制及落盘队列。
        self.enterContext(patch.object(win32_pet._Background, "_sample_loop", lambda io: None))
        ui = win32_pet.Win32LayeredRenderer(self.root, lambda: False)
        self.addCleanup(ui.close)
        return ui

    def test_empty_desktop_ready_until_stop(self):
        config = protocol.read_config_readonly(self.root)
        self.enterContext(patch.object(win32_pet, "_sample", return_value=(config, {"characters": []})))
        create = self.enterContext(patch.object(win32_pet.WindowAPI, "create",
                                                side_effect=AssertionError("冷启动不应创建占位窗")))
        visibility = []
        ready = []
        result = win32_pet.run_windows(
            self.root, on_visibility=visibility.append, on_ready=lambda: ready.append(time.monotonic()),
            should_stop=lambda: bool(ready and time.monotonic() >= ready[0]+.12))
        create.assert_not_called()
        self.assertEqual(visibility, [[]])
        self.assertEqual(result, {"windows": 0, "frames": 0})
        self.assertGreaterEqual(time.monotonic() - ready[0], .12)

    def test_shared_character_reuses_window_then_releases_and_resummons(self):
        ui = self.renderer()
        is_window = ctypes.WinDLL("user32").IsWindow
        is_window.argtypes, is_window.restype = [wintypes.HWND], wintypes.BOOL
        work = dict(platform="workbuddy", label="WorkBuddy", state="working", active_tasks=2,
                    quota={"items": [{"label": "剩余", "remaining_percent": 62}]})
        qoder = dict(platform="qoder_cn", label="Qoder CN", state="working", active_tasks=1,
                     quota={"items": [{"label": "最近用量", "text": "0.06 积分"}]})
        ui.consume_snapshot({"characters": [character("deepseek", sources=[work])]})
        first = ui.actors["deepseek"]
        ui._paint(first, time.monotonic(), True)
        self.assertTrue(is_window(first.hwnd))
        ui.consume_snapshot({"characters": [character("deepseek", sources=[work, qoder])]})
        self.assertIs(ui.actors["deepseek"], first)
        ui._paint(first, time.monotonic(), True)
        ui.consume_snapshot({"characters": [character("deepseek", visible=False)]})
        self.assertFalse(is_window(first.hwnd))
        self.assertEqual(ui.handles, {})
        self.assertIsNone(ui.graphics.size)
        self.assertFalse(ui.closing)
        ui.consume_snapshot({"characters": [character("deepseek", sources=[qoder])]})
        second = ui.actors["deepseek"]
        ui._paint(second, time.monotonic(), True)
        self.assertIsNot(first, second)
        self.assertTrue(is_window(second.hwnd))
        self.assertEqual(ui.peak, 1)

    def test_idle_deadline_and_session_residency_from_real_snapshots(self):
        ui = self.renderer()
        stamp = time.time()
        event = dict(platform="workbuddy", model="deepseek-v4-pro", session_id="a", run_id="1")
        protocol.append_event(self.root, state="working", created_at=stamp, **event)
        protocol.append_event(self.root, state="done", created_at=stamp+1, **event)

        def sample(offset):
            ui.consume_snapshot(win32_pet.collect_snapshot(self.root, process_probe=tuple, sessions_dir=False,
                                                           quota_probe=False, now=stamp+offset))

        sample(300)
        self.assertIn("deepseek", ui.actors)
        sample(301)
        self.assertEqual(ui.handles, {})
        ui.config = protocol.update_config(self.root, {"idle_hide_sec": 0})
        protocol.append_event(self.root, state="working", created_at=stamp+302, **event)
        sample(302)
        resident = ui.actors["deepseek"]
        protocol.append_event(self.root, state="done", created_at=stamp+303, **event)
        sample(5000)
        self.assertIs(ui.actors["deepseek"], resident)

    def test_new_character_avoids_saved_seat(self):
        ui = self.renderer()
        area, dpi = ui.native.primary()
        size = win32_pet.window_size(ui.config["desktop_scale"], dpi, area, 2)
        first = {"x": area[2]-size[0], "y": area[3]-size[1]}
        ui.config["desktop_positions"] = {"gpt": first}
        ui.consume_snapshot({"characters": [character("deepseek"), character("gpt")]})
        gpt, deepseek = ui.actors["gpt"], ui.actors["deepseek"]
        self.assertEqual((gpt.motion.x, gpt.motion.y), (first["x"], first["y"]))
        self.assertTrue(deepseek.motion.x + deepseek.size[0] <= gpt.motion.x
                        or deepseek.motion.y + deepseek.size[1] <= gpt.motion.y)

    def test_new_character_fits_between_two_saved_positions(self):
        # 两个已保存的窗口之间有 231px，足以容纳 224px 的角色。
        placed = [(0, 0, 224, 250), (455, 0, 224, 250)]
        x, y = win32_pet._free_seat((0, 0, 680, 250), (224, 250), placed)
        self.assertEqual(y, 0)
        self.assertGreaterEqual(x, 224)
        self.assertLessEqual(x + 224, 455)

    def test_dialogue_uses_model_cast_and_pet_receipt_uses_primary_platform(self):
        ui = self.renderer()
        source = dict(platform="workbuddy", label="WorkBuddy", last_active_at=time.time(), active_tasks=1)
        card = dict(character("deepseek", sources=[source]), primary_platform="workbuddy")
        ui.consume_snapshot({"characters": [card]})
        actor = ui.actors["deepseek"]
        self.assertIs(ui._source_actor("workbuddy"), actor)
        ui._menu(actor, 1)
        kind, reply = ui.io.results.get(timeout=3)
        self.assertEqual(kind, "dialogue")
        self.assertEqual({line["platform"] for line in reply["timeline"]}, {"deepseek"})
        ui._pat(actor, time.monotonic())
        kind, receipt = ui.io.results.get(timeout=3)
        self.assertEqual(kind, "patted")
        acknowledged = protocol.read_acknowledgements(self.root)
        self.assertEqual(set(acknowledged), {"workbuddy"})
        self.assertEqual(acknowledged["workbuddy"]["id"], receipt)

    def test_context_menu_persists_both_summon_preferences(self):
        ui = self.renderer()
        ui.consume_snapshot({"characters": [character("deepseek")]})
        hwnd = ui.actors["deepseek"].hwnd
        choices = self.enterContext(patch.object(ui.native, "_track", side_effect=[13, 14, 13, 14]))
        for command, key, expected in ((13, "summon_mode", "always"), (14, "idle_hide_sec", 0),
                                       (13, "summon_mode", "on_demand"), (14, "idle_hide_sec", 300)):
            with self.subTest(command=command, expected=expected):
                ui._message(hwnd, 0x0205, 0, 0)
                kind, result = ui.io.results.get(timeout=3)
                self.assertEqual(kind, "saved", str(result))
                self.assertEqual(protocol.read_config_readonly(self.root)[key], expected)
        self.assertEqual(choices.call_count, 4)
