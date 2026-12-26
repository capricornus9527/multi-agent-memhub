"""以确定时钟验证并发波次、跨平台台词和桌面绘制。"""
import os
from pathlib import Path
import unittest
from unittest.mock import Mock

from addons.pet.collectors import collect_snapshot
from addons.pet.desktop.art import PackArt
from addons.pet.desktop.win32_pet import Actor, Win32LayeredRenderer
from addons.pet.packs import discover_packs
from addons.pet.protocol import append_event, custom_packs_dir, set_enabled, update_config
from addons.pet.workload import WorkloadTracker
from tests.common import isolated
from tests.pet_workload_art_cases import WorkloadArtTests
from tests.pet_workload_web_cases import WorkloadWebTests


class WorkloadTests(unittest.TestCase):
    def test_r06_r07_declared_frames_drive_native_refresh_and_decode_recovery(self):
        from addons.pet.desktop.wic_loader import load_bitmap
        from tests.test_pet_desktop import rgba_png

        root = Path(self.enterContext(isolated()))
        directory = custom_packs_dir(root) / "codex"
        directory.mkdir(parents=True)
        frames = ["rest", "tilt", "bow"]
        poses = {key: key + ".png" for key in frames}
        (directory / poses["rest"]).write_bytes(rgba_png(1, 1, bytes([200, 20, 10, 255])))
        (directory / poses["tilt"]).write_bytes(b"broken PNG")
        (directory / poses["bow"]).write_bytes(b"broken PNG")
        crosspet = dict(poses=poses, action_map={}, fallbacks={}, animations={
            "idle": dict(type="loop", frames=frames, fps=4),
            "pat": dict(type="oneshot", frames=frames, frame_ms=[100, 200, 300]),
            "still": dict(type="static", frames=["rest"]),
        })
        art = PackArt(root, dict(crosspet=crosspet, source="custom", id="codex"))
        actor = Actor("codex", 1, card=dict(name="Codex", state="idle"), art=art,
                      shown=True, next_blink=1000, next_break=1000)
        ui = Win32LayeredRenderer.__new__(Win32LayeredRenderer)
        ui.config, ui.graphics, ui.frames = {"desktop_mini_helper": False}, Mock(), 0

        def paint(now):
            ui._paint(actor, now, False)
            return ui.graphics.present.call_args.kwargs

        for elapsed, frame in [(0, "rest"), (.25, "tilt"), (.50, "bow"), (.75, "rest")]:
            result = paint(42 + elapsed)
            self.assertEqual(result["pose"], frame)
            self.assertTrue(actor.animated)
            if frame != "rest":
                path = result["layers"][0][0]
                base = next(result["alternates"])[0][0]
                self.assertEqual((path.stem, base.stem), (frame, "rest"))
                if os.name == "nt":
                    self.assertFalse(load_bitmap(path, 16, 16))
                    self.assertTrue(load_bitmap(base, 16, 16))
        actor.pose, actor.until = "pat", 100
        for elapsed, frame, moving in [(0, "rest", True), (.125, "tilt", True),
                                       (.375, "bow", False), (2, "bow", False)]:
            self.assertEqual(paint(60 + elapsed)["pose"], frame)
            self.assertEqual(actor.animated, moving)
        actor.pose = "still"
        self.assertEqual(paint(65)["pose"], "rest")
        self.assertFalse(actor.animated)

    def test_wave_and_exact_boundaries(self):
        tracker = WorkloadTracker()
        for now, count, level, pose in [
            (0, 1, 1, ""), (1, 2, 2, "sprint_sweat"), (2, 3, 3, "hectic"),
            (3, 4, 4, "dizzy"), (6.5, 7, 4, "tired"), (10, 4, 4, "dizzy"),
            (11, 0, 5, "relief"), (16.499, 0, 5, "relief"), (16.5, 0, 0, "")]:
            frame = tracker.update(count, (), now)
            self.assertEqual((frame.level, frame.pose), (level, pose))
            if now in (2, 3, 11):
                self.assertIn(str(count or 7), frame.line)
            elif now != 1:
                self.assertFalse(frame.line)
        self.assertTrue(tracker.settled)
        self.assertEqual(tracker.peak_tasks, 0)

    def test_peak_survives_decrease_but_not_interrupted_relief(self):
        tracker = WorkloadTracker()
        tracker.update(3, (), 0)
        self.assertEqual(tracker.update(1, (), 1).peak_tasks, 3)
        self.assertIn("3", tracker.update(0, (), 2).line)
        self.assertEqual(tracker.update(1, (), 3).peak_tasks, 1)
        self.assertEqual(tracker.update(0, (), 4).level, 0)
        self.assertFalse(tracker.settled)
        self.assertEqual(tracker.update(2, (), 5).peak_tasks, 2)
        self.assertEqual(tracker.update(0, (), 6).pose, "relief")
        self.assertEqual(tracker.update(3, (), 7).pose, "hectic")

    def test_real_labels_cooldown_and_independent_actors(self):
        tracker = WorkloadTracker()
        pair = ["WorkBuddy", "Qoder CN"]
        first = tracker.update(2, ["WorkBuddy", " WorkBuddy ", "", None], 0)
        self.assertNotIn("分身", first.line)
        line = tracker.update(2, pair, 1).line
        for name in pair:
            self.assertIn(name, line)
        self.assertFalse(tracker.update(2, pair[::-1], 45.99).line)
        self.assertTrue(tracker.update(2, pair, 46).line)
        self.assertTrue(tracker.update(3, pair, 47).line)
        self.assertFalse(tracker.update(2, pair, 48).line)
        self.assertEqual(WorkloadTracker().update(2, pair, 48).line, line)
        self.assertTrue(tracker.update(2, ["WorkBuddy", "Codex"], 49).line)

    def test_active_run_drives_tool_even_after_other_run_finished(self):
        root = Path(self.enterContext(isolated()))
        set_enabled(root, True)
        update_config(root, {"permissions": {"sample": True}})
        for stamp, run, tool, state in [(1, "a", "write_file", "working"),
                                        (2, "b", "search", "working"), (3, "b", "search", "done")]:
            append_event(root, platform="workbuddy", model="gemini-3-pro", session_id="s",
                         run_id=run, tool_name=tool, state=state, created_at=stamp)
        card, = collect_snapshot(root, process_probe=lambda: ("workbuddy",), sessions_dir=False,
                                 quota_probe=False, now=4)["characters"]
        self.assertEqual(card["active_task_count"], 1)
        self.assertEqual(card["last_activity"]["tool_name"], "write_file")

    def test_paint_frames_interactions_and_no_helper(self):
        root = Path(self.enterContext(isolated()))
        art = PackArt(root, discover_packs(root)["gemini"])
        card = dict(name="Gemini", state="working", last_activity=dict(tool_name="write_file"),
                    sources=[dict(label=name, active_tasks=1) for name in ("WorkBuddy", "Qoder CN")])
        actor = Actor("gemini", 1, card=card, art=art, shown=True, next_blink=100, next_break=100)
        ui = Win32LayeredRenderer.__new__(Win32LayeredRenderer)
        ui.config, ui.graphics, ui.frames = {"desktop_mini_helper": False}, Mock(), 0

        def paint(now, count):
            card.update(active_task_count=count, state="working" if count else "done")
            ui._paint(actor, now, False)
            result = ui.graphics.present.call_args.kwargs
            self.assertIsNone(result["mini_path"])
            return result

        self.assertEqual(paint(0, 1)["pose"], "writing")
        self.assertEqual(paint(.3, 1)["pose"], "writing-2")
        sprint = paint(1, 2)
        self.assertIn("Qoder CN", sprint["line"])
        self.assertEqual(sprint["pose"], "sprint_sweat")
        self.assertEqual(paint(1.11, 2)["pose"], "sprint_sweat-2")
        self.assertNotEqual(paint(1.11, 2)["bob"], 0)
        paint(2, 3)
        self.assertNotEqual(paint(2.1, 3)["tilt_deg"], 0)
        actor.pose, actor.until = "pat", 4
        pat = paint(3, 4)
        self.assertEqual((pat["pose"], pat["tilt_deg"], pat["pressure_pose"]), ("pat", 0, ""))
        self.assertEqual(paint(4, 4)["pose"], "dizzy")
        self.assertEqual(paint(6.5, 4)["pose"], "tired")
        self.assertEqual(paint(7, 0)["pose"], "relief")
        self.assertEqual(paint(12.5, 0)["pose"], "idle")
        paint(13, 1)
        self.assertEqual(paint(14, 0)["pose"], "proud")
