"""压力档立绘、通用双帧节拍和 Windows 离屏合成。"""
import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from addons.pet.animation_spec import effective_contract, shared_spec
from addons.pet.desktop.art import PackArt, ab_pose, choose_pose
from addons.pet.packs import discover_packs
from tests.common import isolated


def art_cases(root):
    packs = discover_packs(root)
    for key in ("gemini", "gpt", "claude", "deepseek"):
        yield key, PackArt(root, packs[key]), False
    # 复用真实位图，只向渲染器提供旧版 L2 基础姿势。
    pack = packs["gemini"]
    base = shared_spec()["tiers"]["L2"]["base"]
    poses = {pose: pack["crosspet"]["poses"][pose] for pose in base}
    yield "legacy", PackArt(root, dict(pack, crosspet={"poses": poses})), True


class WorkloadArtTests(unittest.TestCase):
    def test_ab_half_cycles_and_unpaired_poses(self):
        for pose, hz in (("writing", 1.8), ("sprint_sweat", 5.2), ("hectic", 3.8),
                         ("relief", 1.1), ("custom", 2.0)):
            with self.subTest(pose=pose):
                second = pose + "-2"
                clips = effective_contract({pose, second})["animations"]
                frames = [ab_pose(pose, clips, t / hz) for t in (.1, .49, .51, .99, 1.01)]
                self.assertEqual(frames, [pose, pose, second, second, pose])
                for keys in ({pose}, {second}):
                    self.assertEqual(ab_pose(pose, effective_contract(keys)["animations"], .75 / hz), pose)

    def test_builtin_pose_selection_and_second_frame_recovery(self):
        root = Path(self.enterContext(isolated()))
        card = dict(state="working", last_activity={"tool_name": "write_file"})
        for key, art, legacy in art_cases(root):
            paired = not legacy
            self.assertEqual(len(art.poses), 38 if paired else 31)
            for request, fallback in (("", "writing"), ("sprint_sweat", "running"),
                                      ("hectic", "running"), ("relief", "sleeping")):
                with self.subTest(pack=key, request=request):
                    pose = choose_pose(card, request, art.poses)
                    self.assertEqual(pose, request if paired and request else fallback)
                    self.assertEqual((pose + "-2") in art.poses, paired)
                    if paired:
                        choices = art.layer_choices(pose + "-2", "working", 0, animation=pose)
                        self.assertEqual(next(choices)[0][0].stem, pose + "-2")
                        self.assertEqual(next(choices)[0][0].stem, pose)

    @unittest.skipUnless(os.name == "nt", "GDI+ 合成需要 Windows")
    def test_hand_drawn_frames_and_legacy_sweat_and_badges(self):
        from addons.pet.desktop.win32_graphics import Graphics

        root = Path(self.enterContext(isolated()))
        canvas = Graphics()
        self.addCleanup(canvas.close)
        self.enterContext(patch.object(canvas, "_update", return_value=1))
        mini = self.enterContext(patch.object(canvas, "_mini", wraps=canvas._mini))
        get_pixel = canvas.gdi.GetPixel
        get_pixel.argtypes, get_pixel.restype = [wt.HDC, ct.c_int, ct.c_int], wt.DWORD

        for key, art, legacy in art_cases(root):
            for request in ("sprint_sweat", "hectic", "relief", "dizzy", "tired"):
                base = choose_pose({"state": "working"}, request, art.poses)
                for pose in (base, base + "-2") if base + "-2" in art.poses else (base,):
                    with self.subTest(pack=key, pose=pose, request=request):
                        choices = art.layer_choices(pose, "working", 0, animation=base)
                        layers = next(choices)
                        self.assertEqual(layers[0][0].stem, pose)
                        def draw(pressure):
                            canvas.present(None, 0, 0, 224, 250, layers=layers, alternates=choices,
                                           pressure_pose=pressure, pose=pose, logical_pose=base,
                                           phase=.2, bob=0, platform=key,
                                           title="", state="working", line="", quota=None, bubble=False)
                            px, py = canvas.padding
                            return [get_pixel(canvas.dc, px+x, py+y)
                                    for y in range(64, 200, 2) for x in range(40, 184, 2)]

                        choices = tuple(choices)
                        before, after = draw(""), draw(request)
                        boundary = 18 * 72  # 逻辑坐标 y=100 上方为任务徽章，下方为角色和汗滴。
                        self.assertTrue(any(before[boundary:]))
                        self.assertEqual(before[:boundary] != after[:boundary], legacy and request == "hectic")
                        self.assertEqual(before[boundary:] != after[boundary:],
                                         legacy and request in ("sprint_sweat", "hectic"))
        mini.assert_not_called()
