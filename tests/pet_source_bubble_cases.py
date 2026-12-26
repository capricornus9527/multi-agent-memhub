"""模型角色气泡的来源、额度与原生离屏画布验收。"""
import ctypes as ct
from ctypes import wintypes as wt
import os
import unittest
from unittest.mock import Mock, patch

from addons.pet.desktop.win32_graphics import Graphics, _bubble_layout


class SourceBubbleTests(unittest.TestCase):
    def setUp(self):
        self.sources = [
            dict(platform="workbuddy", label="WorkBuddy", active_tasks=2, quota=dict(items=[
                dict(label="本周", remaining_percent=62),
                dict(label="今日", remaining_percent=25),
                dict(label="过期", remaining_percent=99, resets_at=1)])),
            dict(platform="qoder_cn", label="Qoder CN", active_tasks=1, quota=dict(items=[
                dict(label="余额", text="剩余 1,240 积分"),
                dict(label="窗口", remaining_percent=10),
                dict(label="每日", remaining_percent=0)])),
        ]

    def test_grouped_tasks_balances_and_bar_thresholds(self):
        canvas = Mock()
        Graphics._bubble(canvas, "DeepSeek 娘", "working", sources=self.sources)
        calls = [c.args for c in canvas._text.call_args_list]
        self.assertEqual([row[0] for row in calls], [
            "DeepSeek 娘", "工作中", "WorkBuddy · 2 个任务", "本周剩余 62%", "今日剩余 25%",
            "Qoder CN · 1 个任务", "余额 剩余 1,240 积分", "窗口剩余 10%", "每日剩余 0%", "正在处理 3 个任务……"])
        bounds = canvas._rounded.call_args_list[1].args
        tracks = [c.args for c in canvas._rounded.call_args_list if c.args[0] == 0xffdfdce3]
        self.assertEqual(len(tracks), 4)
        self.assertEqual([c.args[0] for c in canvas._rounded.call_args_list[2:] if c.args[0] != 0xffdfdce3],
                         [0xff408d79, 0xffcc852d, 0xffc7534d])
        for row, following in zip(calls[2:], calls[3:]):
            self.assertLessEqual(row[4]+row[6], following[4])
        for row in calls:
            self.assertLessEqual(row[3]+row[5], bounds[3])
            self.assertLessEqual(row[4]+row[6], bounds[4])
        self.assertEqual([row[0] for row in calls if any(
            row[4] <= track[2] < row[4]+row[6] for track in tracks)],
            ["本周剩余 62%", "今日剩余 25%", "窗口剩余 10%", "每日剩余 0%"])

    def test_one_source_lists_all_quota_items_once_and_truncates_long_copy(self):
        source = dict(platform="antigravity", label="Antigravity", active_tasks=1,
                      quota=dict(primary=dict(used_percent=3), items=[
                          dict(label="Gemini 5小时", remaining_percent=97),
                          dict(label="Gemini 本周", remaining_percent=63),
                          dict(label="很长的窗口名称" * 20, remaining_percent=80)]))
        canvas = Mock()
        Graphics._bubble(canvas, "Gemini 娘", "working", line="台词" * 80, sources=[source])
        lines = [c.args[0] for c in canvas._text.call_args_list]
        self.assertEqual(lines[4:7], ["Antigravity · 1 个任务", "Gemini 5小时剩余 97%", "Gemini 本周剩余 63%"])
        self.assertTrue(lines[3].endswith("…"))
        self.assertTrue(lines[-1].endswith("…剩余 80%"))

    def test_small_work_area_retains_source_and_all_windows_across_pages(self):
        sources = [dict(label="Codex", active_tasks=1, quota=dict(items=[
            dict(label=f"窗口{i}", remaining_percent=i) for i in range(9)]))]
        labels = set()
        for page in range(9):
            with patch("addons.pet.desktop.win32_graphics.time.monotonic", return_value=page * 5):
                layout = _bubble_layout("", None, "", sources, 270, 120)
            self.assertLessEqual(layout.height, 120)
            self.assertEqual(layout.rows[0][1], "Codex · 1 个任务")
            labels.update(label for kind, label, _ in layout.rows if kind == "quota")
        self.assertEqual(labels, {f"窗口{i}" for i in range(9)})

    def test_legacy_cockpit_pools_and_credit_item_with_both_measures(self):
        source = dict(platform="antigravity", label="Antigravity", active_tasks=1, quota=dict(
            primary=dict(used_percent=5, window_minutes=300)))
        for family, label in [("claude", "Claude 5小时剩余 95%"), ("gemini", "Gemini 5小时剩余 95%")]:
            canvas = Mock()
            Graphics._bubble(canvas, family, "working", platform=family, sources=[source])
            self.assertEqual(canvas._text.call_args.args[0], label)
        canvas = Mock()
        qoder = dict(platform="qoder_cn", label="Qoder CN", active_tasks=1, quota=dict(items=[
            dict(label="套餐剩余积分", remaining_percent=50, text="500 积分")]))
        Graphics._bubble(canvas, "DeepSeek 娘", "working", sources=[qoder])
        self.assertEqual([c.args[0] for c in canvas._text.call_args_list[-2:]], ["套餐剩余积分 50%", "500 积分"])

    @unittest.skipUnless(os.name == "nt", "需要 GDI+")
    def test_large_native_bubble_fits_screen_without_moving_sprite(self):
        canvas = Graphics()
        self.addCleanup(canvas.close)
        update = self.enterContext(patch.object(canvas, "_update", return_value=1))
        frame = dict(bubble=True, line="", layers=[], title="DeepSeek 娘", state="working",
                     quota=None, pose="idle", platform="deepseek", bob=0, work_area=(0, 0, 800, 600))
        for x, y in [(0, 0), (576, 350)]:
            with patch.object(canvas, "_base_transform", wraps=canvas._base_transform) as transform:
                canvas.present(None, x, y, 224, 250, **frame, sources=self.sources)
            dest = ct.cast(update.call_args.args[2], ct.POINTER(wt.POINT)).contents
            actor_x, actor_y = transform.call_args_list[0].args[0]
            bx, by = transform.call_args_list[-1].args[0]
            self.assertEqual((actor_x+dest.x, actor_y+dest.y), (x, y))
            layout = _bubble_layout("", None, "", self.sources, 270, 592)
            w, h = layout.width, layout.height+8
            self.assertGreaterEqual(min(bx+dest.x, by+dest.y), 0)
            self.assertLessEqual(bx+dest.x+w, 800)
            self.assertLessEqual(by+dest.y+h, 600)
            self.assertLessEqual(bx+w, canvas.surface_size[0])
            self.assertLessEqual(by+h, canvas.surface_size[1])
        canvas.release_surface()
        self.assertIsNone(canvas.size)
        canvas.present(None, 100, 100, 224, 250, **frame)
        self.assertEqual(canvas.size, (224, 250))
