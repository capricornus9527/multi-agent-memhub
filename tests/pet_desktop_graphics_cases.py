"""桌面角色包与 GDI+ 合成验收。使用合成 PNG 内容，独立于系统 WebP 扩展。"""
import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from addons.pet import protocol
from addons.pet.desktop.art import PackArt, choose_pose, mini_frame
from addons.pet.desktop.wic_loader import load_mini_sheet
from addons.pet.packs import discover_packs
from tests.common import isolated
from tests.pet_crosspet_pack_cases import WEBP


class DesktopGraphicsTests(unittest.TestCase):
    def test_walk_pose_clock_numeric_order_and_legacy_fallback(self):
        root = Path(self.enterContext(isolated()))
        directory = protocol.custom_packs_dir(root) / "codex"
        directory.mkdir(parents=True)

        (directory / "character.json").write_text("{}", "utf-8")
        for key in ("walk-10", "idle", "walk-3", "walk-1", "walk-2", "walk-4", "walk-2a", "walk-fast"):
            (directory / (key + ".webp")).write_bytes(WEBP)
        art = PackArt(root, discover_packs(root)["codex"])
        expected = ("walk-1", "walk-2", "walk-3", "walk-4", "walk-10")
        self.assertEqual(art.walk_poses, expected)
        for index, key in enumerate(expected * 2):
            elapsed = index / 6.5
            self.assertEqual(art.walk_pose(elapsed), key)
            self.assertEqual(art.walk_pose(elapsed + .14), key)
            path = next(art.layer_choices(key, "idle", elapsed))[0][0]
            self.assertEqual(path, directory / (key + ".webp"))
        for keys, fallback in ((("idle",), "idle"), (("running", "idle"), "running"),
                               (("walk-1", "idle"), "idle")):
            art = PackArt(root, {"crosspet": {"poses": {key: key + ".webp" for key in keys}}})
            self.assertEqual(art.walk_pose(1), fallback)

    @unittest.skipUnless(os.name == "nt", "WIC 和 GDI+ 需要 Windows")
    def test_flip_mirrors_body_pixels_and_preserves_bubble_and_particles(self):
        from addons.pet.desktop import win32_graphics
        from tests.test_pet_desktop import rgba_png

        root = Path(self.enterContext(isolated()))
        body = root / "非对称.png"
        row = bytes((255, 32, 16, 255)) * 120 + bytes((64, 80, 255, 255)) * 456
        body.write_bytes(rgba_png(576, 576, row * 576))
        canvas = win32_graphics.Graphics()
        self.addCleanup(canvas.close)
        self.enterContext(patch.object(canvas, "_update", return_value=1))
        load = self.enterContext(patch.object(win32_graphics, "load_bitmap", wraps=win32_graphics.load_bitmap))
        get_pixel = canvas.gdi.GetPixel
        get_pixel.argtypes, get_pixel.restype = [wt.HDC, ct.c_int, ct.c_int], wt.DWORD

        def draw(flip, effect):
            canvas.present(None, 0, 0, 224, 250, layers=[(body, (0, 0, 1, 1))],
                           bob=0, title="Codex", state="idle", line="向左走", quota=None, bubble=True,
                           pose="walk-1", platform="codex", phase=.4, flip_x=flip, **{effect: True})
            px, py = canvas.padding
            # 采样列 x 与 223-x 围绕画布中轴 112 对称，避开双色交界处的双三次滤波带。
            body_row = [get_pixel(canvas.dc, px+x, py+170) for x in (48, 57, 85, 138, 166, 175)]
            top = [get_pixel(canvas.dc, px+x, py+y) for y in range(0, 100, 2) for x in range(4, 220, 2)]
            return body_row, top

        for effect in ("steam", "hearts"):
            with self.subTest(effect=effect):
                original, overlay = draw(False, effect)
                flipped, flipped_overlay = draw(True, effect)
                self.assertNotEqual(original, flipped)
                self.assertEqual(flipped, original[::-1])
                self.assertGreater(len(set(overlay)), 10)  # 包含抗锯齿字形像素。
                self.assertEqual(overlay, flipped_overlay)
                load.assert_called_with(body, 288, 288)
                get_mode = canvas.gp.GdipGetInterpolationMode
                get_mode.argtypes, get_mode.restype = [ct.c_void_p, ct.POINTER(ct.c_int)], ct.c_int
                mode = ct.c_int()
                self.assertEqual(get_mode(canvas.graphics, ct.byref(mode)), 0)
                self.assertEqual(mode.value, 7)  # HighQualityBicubic

    @unittest.skipUnless(os.name == "nt", "WIC 和 GDI+ 需要 Windows")
    def test_supersampled_body_device_bounds_and_detail(self):
        from addons.pet.desktop import win32_graphics
        from tests.test_pet_desktop import rgba_png

        root = Path(self.enterContext(isolated()))
        body = root / "细线.png"
        # 白色立绘中心留一条透明细线。预乘白色的红通道也等于覆盖率。
        white, clear = b"\xff" * 4, bytes(4)
        row = white * 272 + clear * 16 + white * 272
        body.write_bytes(rgba_png(560, 640, row * 640))
        canvas = win32_graphics.Graphics()
        self.addCleanup(canvas.close)
        load = self.enterContext(patch.object(win32_graphics, "load_bitmap", wraps=win32_graphics.load_bitmap))
        self.enterContext(patch.object(canvas, "_update", return_value=1))
        get_pixel = canvas.gdi.GetPixel
        get_pixel.argtypes, get_pixel.restype = [wt.HDC, ct.c_int, ct.c_int], wt.DWORD
        draw = self.enterContext(patch.object(canvas.gp, "GdipDrawImageRect", wraps=canvas.gp.GdipDrawImageRect))
        for width, height in ((224, 250), (280, 312), (336, 375), (448, 500)):
            with self.subTest(size=(width, height)):
                sx, sy = width / 224, height / 250
                canvas.present(None, 0, 0, width, height, layers=[(body, (0, 0, 1, 1))], bob=.4,
                               title="", state="idle", line="", quota=None, bubble=False, pose="idle", platform="")
                for name, expected in (("GdipGetInterpolationMode", 7), ("GdipGetPixelOffsetMode", 4),
                                       ("GdipGetCompositingQuality", 2)):
                    get_mode = getattr(canvas.gp, name)
                    get_mode.argtypes, get_mode.restype = [ct.c_void_p, ct.POINTER(ct.c_int)], ct.c_int
                    mode = ct.c_int()
                    self.assertEqual(get_mode(canvas.graphics, ct.byref(mode)), 0)
                    self.assertEqual(mode.value, expected, name)
                load.assert_called_with(body, round(288*sx), round(288*sy))
                x, y, w, h = draw.call_args.args[2:]
                self.assertAlmostEqual(x*sx, round(x*sx))
                self.assertAlmostEqual(y*sy, round(y*sy))
                self.assertAlmostEqual(w, 126, delta=.5)
                self.assertAlmostEqual(h, 144)
                px, py = canvas.padding
                cx, cy = px + round(112*sx), py + round(173*sy)
                left, top = px + round(49*sx), py + round(101.4*sy)
                right, bottom = left + round(126*sx), top + round(144*sy)
                for dx, dy, expected in ((left-2, cy, 0), (right+2, cy, 0), (cx, cy, 0),
                                         (left+2, cy, 255), (right-3, cy, 255), (cx-7, cy, 255),
                                         (cx-7, top-2, 0), (cx-7, bottom+2, 0),
                                         (cx-7, top+2, 255), (cx-7, bottom-3, 255)):
                    self.assertAlmostEqual(get_pixel(canvas.dc, dx, dy) & 255, expected, delta=8)

    def test_mini_semantics_and_missing_pose_fallbacks(self):
        cases = (("idle", "idle", [0]), ("idle", "pat", [1]), ("offline", "idle", [2]),
                 ("working", "running", [3, 4, 5]), ("idle", "edge_right_peek", [6]),
                 ("working", "reading", [7]), ("idle", "dizzy", [8]),
                 ("working", "thinking", [9, 10]), ("working", "writing", [11]),
                 ("working", "delegating", [12, 13, 14]), ("waiting_input", "idle", [15]),
                 ("done", "proud", [16]), ("working", "searching", [17, 18, 19]))
        for state, pose, expected in cases:
            with self.subTest(state=state, pose=pose):
                frames = {mini_frame(state, pose, tick / 16) for tick in range(24)}
                self.assertEqual(sorted(frames), expected)
        for pose in ("puffed", "redhot", "oops", "surprised"):
            self.assertEqual(mini_frame("done", pose, 0), 8)
        for pose in ("coaxed", "coaxed-2", "forgiven"):
            self.assertEqual(mini_frame("working", pose, 0), 16)
        self.assertEqual(mini_frame("idle", "pat", 0, startled=True), 8)
        card = {"state": "done"}
        self.assertEqual(choose_pose(card, "edge_right", {"idle", "happy"}), "idle")
        self.assertEqual(choose_pose(card, "surprised", {"idle", "oops"}), "oops")
        self.assertEqual(choose_pose(card, "coaxed-2", {"idle", "happy", "forgiven"}), "forgiven")

    @unittest.skipUnless(os.name == "nt", "分层窗口需要 Windows")
    def test_native_sheet_crop_transform_particles_and_handle_lifetime(self):
        from tests.pet_native_desktop import require_hidden_desktop
        require_hidden_desktop()
        from addons.pet.desktop.win32_api import WindowAPI
        from addons.pet.desktop.win32_graphics import Graphics
        from tests.test_pet_desktop import rgba_png

        root = Path(self.enterContext(isolated()))
        directory = protocol.custom_packs_dir(root) / "codex"
        directory.mkdir(parents=True)
        sheet = directory / "mini.webp"
        poses = {"mini": "../bad.png", "edge_left": "missing.webp", "idle": "idle.png"}
        art = PackArt(root, dict(source="custom", id="codex", crosspet={"poses": poses}))
        self.assertNotIn("mini", art.poses)
        body = directory / "idle.png"
        body.write_bytes(rgba_png(576, 576, bytes((60, 80, 100, 255)) * (576 * 576)))
        self.assertEqual(next(art.layer_choices("edge_left", "done", 0))[0][0], body)
        sheet.write_bytes(body.read_bytes())
        self.assertEqual(art.mini_path, sheet)
        self.assertIsNone(load_mini_sheet(sheet))
        self.assertIsNone(load_mini_sheet(body))
        row = b"".join(bytes((i*10, 44, 200, 255)) * 136 for i in range(20))
        sheet.write_bytes(rgba_png(2720, 148, row * 148))
        stamp = sheet.stat()
        os.utime(sheet, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        self.assertEqual(load_mini_sheet(sheet).width, 2720)

        native = WindowAPI(lambda *args: native.default(*args))
        self.addCleanup(native.close)
        hwnd = native.create("桌宠绘制验收")
        self.addCleanup(native.destroy, hwnd)
        canvas = Graphics()
        self.addCleanup(canvas.close)
        get_pixel = canvas.gdi.GetPixel
        get_pixel.argtypes, get_pixel.restype = [wt.HDC, ct.c_int, ct.c_int], wt.DWORD
        count = native.user.GetGuiResources
        count.argtypes, count.restype = [wt.HANDLE, wt.DWORD], wt.DWORD
        process = wt.HANDLE(-1)
        options = dict(layers=[(body, (0, 0, 1, 1))], title="Codex", state="idle", line="",
                       quota=None, bubble=False, pose="redhot", platform="codex", bob=0)

        def draw(scale=1, **changes):
            canvas.present(hwnd, 0, 0, 224*scale, 250*scale, **(options | changes))

        def pixel(x, y, scale=1):
            px, py = canvas.padding
            return get_pixel(canvas.dc, px + x*scale, py + y*scale)

        draw()
        self.assertEqual(pixel(-5, 202), 0)
        self.assertEqual(pixel(112, 70), 0)
        for frame in range(20):
            scale = 1 + frame % 2
            left = frame % 2 == 1
            draw(scale, tilt_deg=28, scale_x=.94, scale_y=1.06, steam=True, phase=frame/12,
                 mini_path=sheet, mini_index=frame, mini_left=left)
            self.assertEqual(pixel(25 if left else 200, 220, scale), frame*10 | 44 << 8 | 200 << 16)
            self.assertNotEqual(pixel(-5, 202, scale), 0)
            if not left:
                self.assertEqual(pixel(211, 192, scale), 0)
                self.assertNotEqual(pixel(211, 194, scale), 0)
        draw(steam=True, phase=.4)
        steam = [pixel(x, y) for y in range(59, 98, 2) for x in range(72, 146, 2)]
        draw(steam=True, phase=.7)
        self.assertNotEqual(steam, [pixel(x, y) for y in range(59, 98, 2) for x in range(72, 146, 2)])
        draw(hearts=True, bubble=True, line="哄好啦", mini_path=sheet)
        self.assertTrue(any(pixel(x, y) for y in range(67, 97, 2) for x in range(58, 168, 2)))
        for x, side, outside, inside, far_end in (
                (-112, "left", -8, 8, 209), (388, "right", 232, 216, 14)):
            canvas.present(hwnd, x, 0, 224, 250, **(options | dict(
                work_area=(0, 0, 500, 500), dock_side=side, bubble=True, line="探头")))
            self.assertEqual(pixel(outside, 170), 0)
            self.assertNotEqual(pixel(inside, 170), 0)
            self.assertNotEqual(pixel(far_end, 54), 0)
        before = count(process, 0)
        for frame in range(24):
            draw(1 + frame % 2, mini_path=sheet, mini_index=frame % 20, scale_x=1.14, scale_y=.86,
                 tilt_deg=-28, hearts=True, bubble=True, line="哄好啦", phase=frame/12)
        self.assertLessEqual(count(process, 0), before + 1)
