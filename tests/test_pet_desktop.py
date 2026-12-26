"""原生桌宠的协议、像素、真实窗口与独立进程验收。所有写操作使用项目内隔离根。"""
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import http.client
import json
import os
from pathlib import Path
import random
import struct
import subprocess
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

from addons.pet import protocol
from addons.pet.daemon import _birth
from addons.pet.desktop import manager, wic_loader
from addons.pet.desktop.art import PackArt, choose_pose
from addons.pet.desktop.layout import clamp_position, edge_pose, seat_positions, window_size
from addons.pet.desktop.physics import Motion, collide
from addons.pet.packs import discover_packs
from memhub.models import HubError
from tests.common import ENTRY, FLAGS, PYTHON, isolated
from tests.pet_desktop_graphics_cases import DesktopGraphicsTests
from tests.pet_native_desktop import require_hidden_desktop
from tests.test_pet_integration import pet_environment
from tests.test_web_and_platforms import WebCase


def rgba_png(width, height, pixels):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\0" + pixels[i:i + width*4] for i in range(0, len(pixels), width*4))
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def desktop_cli(root, *args):
    result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", root, "--isolated", "pet", "desktop", *args],
                            env=pet_environment(root), capture_output=True, encoding="utf-8", timeout=25)
    if result.returncode:
        raise AssertionError(f"desktop {args} 返回 {result.returncode}：{result.stderr}")
    return json.loads(result.stdout)


def window_styles(pid):
    desktop = require_hidden_desktop()
    user = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumDesktopWindows.argtypes = [wintypes.HANDLE, callback, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    styles = []

    @callback
    def visit(hwnd, unused):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(hwnd):
            name = ctypes.create_unicode_buffer(256)
            user.GetClassNameW(hwnd, name, len(name))
            if name.value.startswith("MemHubDesktopPet."):
                styles.append(user.GetWindowLongW(hwnd, -20))
        return True

    # 无顶层窗口的独立桌面返回 FALSE 且 LastError=0，待命状态应得到空列表。
    ctypes.set_last_error(0)
    if not user.EnumDesktopWindows(desktop, visit, 0) and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    return styles


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))

    def test_layout_dpi_edges_saved_and_negative_monitors(self):
        area = (-1920, -100, 0, 900)
        self.assertEqual(window_size(1.0, 144, area), (336, 375))
        ids = [f"pet{i}" for i in range(32)]
        size = window_size(2.0, 192, area, len(ids))
        positions = seat_positions(ids, area, size)
        w, h = size
        for i, (x, y) in enumerate(positions.values()):
            self.assertEqual((x, y), clamp_position(x, y, area, size))
            for u, v in list(positions.values())[:i]:
                self.assertTrue(abs(x-u) >= w or abs(y-v) >= h)
        self.assertEqual(positions["pet0"], (-w, 900-h))
        self.assertLess(positions["pet1"][0], positions["pet0"][0])
        saved = seat_positions(["pet"], area, size, saved={"pet": {"x": -4000, "y": 10000}})
        self.assertEqual(saved["pet"], (-1920, 900-h))
        self.assertEqual(edge_pose(-1920, area, w), "edge_left_peek")
        self.assertEqual(edge_pose(-w, area, w), "edge_right_peek")
        self.assertIsNone(edge_pose(-1000, area, w))

    def test_cold_status_and_preference_validation_zero_write(self):
        cold = self.root / "尚未启用"
        self.assertFalse(desktop_cli(cold, "status")["running"])
        self.assertFalse(manager.stop_desktop(cold)["running"])
        self.assertEqual(manager.reset_desktop_positions(cold)["desktop_positions"], {})
        for value in (True, 0.59, 2.01, float("nan"), 1):
            with self.subTest(scale=value), self.assertRaises(HubError):
                protocol.update_config(cold, {"desktop_scale": value})
        for positions in ([], {"../a": {"x": 1, "y": 1}}, {"a": {"x": True, "y": 0}},
                          {"a": {"x": 131073, "y": 0}}, {"a": {"x": 1}},
                          {f"p{i}": {"x": 0, "y": 0} for i in range(65)}):
            with self.subTest(positions=positions), self.assertRaises(HubError):
                protocol.update_config(cold, {"desktop_positions": positions})
        self.assertFalse(cold.exists())
        protocol.set_enabled(self.root, True)
        for scale in (0.6, 2.0):
            self.assertEqual(protocol.update_config(self.root, {"desktop_scale": scale})["desktop_scale"], scale)
        for i in range(2):
            protocol.update_config(self.root, {"desktop_positions": {f"p{i}": {"x": -i, "y": 5}}})
        self.assertEqual(len(protocol.read_config_readonly(self.root)["desktop_positions"]), 2)
        self.assertEqual(manager.reset_desktop_positions(self.root)["desktop_positions"], {})

    def test_bubble_draws_only_valid_unexpired_quota(self):
        from addons.pet.desktop.win32_graphics import Graphics

        for platform, quota, labels, fills in (
            ("codex", None, [], []),
            ("codex", {"primary": {"used_percent": 101}, "secondary": {"used_percent": 70, "resets_at": 1}}, [], []),
            ("codex", {"primary": {"used_percent": 0, "window_minutes": 300},
                       "secondary": {"used_percent": 94, "window_minutes": 10080}},
             ["5小时剩余 100%", "本周剩余 6%"], [(0xff408d79, 100), (0xffc7534d, 6)]),
            ("antigravity", {"primary": {"used_percent": 81.5, "window_minutes": 300},
                             "secondary": {"used_percent": 100, "window_minutes": 10080}},
             ["Gemini 5小时剩余 18.5%", "Gemini 本周剩余 0%"], [(0xffcc852d, 18.5)]),
            ("antigravity", {"secondary": {"used_percent": 35, "window_minutes": 10080}},
             ["Gemini 本周剩余 65%"], [(0xff408d79, 65)]),
        ):
            with self.subTest(platform=platform, quota=quota):
                canvas = Mock()
                Graphics._bubble(canvas, "自定义名字", "working", "还在写", quota, platform)
                self.assertEqual([c.args[0] for c in canvas._text.call_args_list if c.args[1] == "quota"], labels)
                bars = [c.args for c in canvas._rounded.call_args_list[2:]]
                tracks = [args for args in bars if args[0] == 0xffdfdce3]
                self.assertEqual(len(tracks), len(labels))
                colored = [(args[0], args[3]) for args in bars if args[0] != 0xffdfdce3]
                self.assertEqual(colored, [(color, tracks[0][3] * remaining / 100) for color, remaining in fills])

    def test_crosspet_state_tool_dialogue_and_bitmap_fallback(self):
        poses = {s: s + ".png" for s in
                 ("idle", "idle-blink", "thinking", "writing", "asking", "happy", "oops",
                  "edge_left_peek", "celebrate_solo")}
        poses["writing"] = "writing.webp"
        for state, tool, override, expected in (
            ("idle", "", None, "idle"), ("idle", "", "idle-blink", "idle-blink"),
            ("working", "apply_patch", None, "writing"), ("working", "", None, "thinking"),
            ("waiting_input", "", None, "asking"), ("done", "", None, "happy"),
            ("error", "", None, "oops"), ("idle", "", "pat", "happy"),
            ("working", "", "edge_left_peek", "edge_left_peek"),
            ("done", "", "celebrate_solo", "celebrate_solo"),
        ):
            card = {"state": state, "last_activity": {"tool_name": tool}}
            self.assertEqual(choose_pose(card, override, poses), expected)
        directory = protocol.custom_packs_dir(self.root) / "codex"
        directory.mkdir(parents=True)
        (directory / "writing.webp").write_bytes(b"damaged")
        (directory / "writing.png").write_bytes(rgba_png(1, 1, bytes((255, 0, 0, 255))))
        art = PackArt(self.root, {"source": "custom", "id": "codex", "crosspet": {"poses": poses}})
        paths = [layers[0][0] for layers in art.layer_choices("writing", "working", 0)]
        self.assertEqual(paths, [directory / "writing.webp", directory / "writing.png"])

    def test_vpet_current_frame_and_first_frame_fallback(self):
        directory = protocol.custom_packs_dir(self.root) / "studio" / "idle"
        directory.mkdir(parents=True)
        first, second = directory / "1.png", directory / "2.png"
        first.write_bytes(rgba_png(1, 1, bytes((255, 0, 0, 255))))
        second.write_bytes(b"damaged")
        art = PackArt(self.root, discover_packs(self.root)["studio"])
        for elapsed, expected in ((0, [first]), (.15, [second, first])):
            with self.subTest(elapsed=elapsed):
                paths = [layers[0][0] for layers in art.layer_choices("idle", "idle", elapsed)]
                self.assertEqual(paths, expected)

    def test_antigravity_tool_poses(self):
        tools = {
            "reading": ("read_file", "view_file", "list_dir", "find_by_name"),
            "writing": ("write_file", "edit_file", "replace_file_content", "patch"),
            "running": ("run_command", "command_status", "exec", "shell", "Bash"),
            "searching": ("search_web", "grep_search", "read_url_content", "browse"),
            "delegating": ("invoke_subagent", "codex_exec", "run_workflow", "spawn_agent", "delegate"),
            "drawing": ("generate_image", "image", "draw"),
        }
        for pose, names in tools.items():
            for name in names:
                with self.subTest(tool=name):
                    card = {"state": "working", "last_activity": {"tool_name": name}}
                    self.assertEqual(choose_pose(card, None, {*tools, "thinking"}), pose)

    def test_sampler_applies_current_bindings_to_fresh_daemon_snapshot(self):
        from addons.pet.desktop import win32_pet
        from addons.pet.provider_runner import sampling_revision

        protocol.set_enabled(self.root, True)
        protocol.update_config(self.root, {"permissions": {"sample": True, "sessions": True,
                                                           "session_sources": ["codex"]}})
        daemon = {"running": True, "pid": 123}
        self.enterContext(patch.object(win32_pet, "daemon_status", return_value=daemon))
        state = {"daemon": daemon, "sampling_revision": sampling_revision(self.root),
            "updated_at": time.time(), "packs": {
            key: {"id": key} for key in ("antigravity", "codex", "generic")},
            "platforms": [{"id": "codex", "pack_id": "codex"}]}
        path = protocol.pet_dir(self.root) / "state.json"
        protocol.atomic_write_json(path, state)
        raw = path.read_bytes()
        for binding, expected in (("antigravity", "antigravity"), ("", "codex")):
            protocol.update_config(self.root, {"pack_bindings": {"codex": binding}})
            _, snapshot = win32_pet._sample(self.root)
            self.assertEqual(snapshot["platforms"][0]["pack_id"], expected)
            self.assertEqual(path.read_bytes(), raw)
        protocol.update_config(self.root, {"permissions": {"session_sources": []}})
        with patch.object(win32_pet, "collect_snapshot", return_value={"fresh": True}) as fallback:
            self.assertEqual(win32_pet._sample(self.root)[1], {"fresh": True})
            self.assertIs(fallback.call_args.kwargs["process_probe"], tuple)

    @unittest.skipUnless(os.name == "nt", "WIC 需要 Windows")
    def test_wic_premultiplied_bgra_scaling_and_cache(self):
        path = self.root / "透明像素.png"
        rgba = bytes([128, 64, 32, 128, 1, 2, 3, 255, 255, 1, 5, 0, 255, 0, 0, 255])
        path.write_bytes(rgba_png(2, 2, rgba))
        self.addCleanup(wic_loader.load_bitmap.cache_clear)
        bitmap = wic_loader.load_bitmap(path, 2, 2)
        self.assertEqual((bitmap.width, bitmap.height), (2, 2))
        self.assertEqual(bitmap.pixels, bytes([16, 32, 64, 128, 3, 2, 1, 255, 0, 0, 0, 0, 0, 0, 255, 255]))
        hits = wic_loader.load_bitmap.cache_info().hits
        self.assertIs(wic_loader.load_bitmap(path, 2, 2), bitmap)
        self.assertEqual(wic_loader.load_bitmap.cache_info().hits, hits + 1)
        self.assertEqual(wic_loader.load_bitmap(path, 8, 4), bitmap)
        scaled = wic_loader.load_bitmap(path, 8, 1)
        self.assertEqual((scaled.width, scaled.height, len(scaled.pixels)), (1, 1, 4))
        previous = path.stat()
        path.write_bytes(b"corrupt")
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1000000000))
        self.assertIsNone(wic_loader.load_bitmap(path, 2, 2))
        self.assertIsNone(wic_loader.load_bitmap(self.root / "absent.jpg", 16, 16))
        self.assertIsNone(wic_loader.load_bitmap(path.with_suffix(".svg"), 16, 16))

    @unittest.skipUnless(os.name == "nt", "分层窗口需要 Windows")
    def test_process_dpi_unavailable_or_denied_keeps_thread_fallback(self):
        require_hidden_desktop()
        from addons.pet.desktop import win32_api

        bind = win32_api._bind
        for failure in (AttributeError, OSError, None):
            with self.subTest(failure=failure):
                process = Mock(return_value=0, side_effect=OSError() if failure is OSError else None)
                thread = Mock(return_value=-2)
                order = []

                def bind_dpi(dll, name, *signature):
                    if name == "SetProcessDpiAwarenessContext":
                        order.append("process")
                        if failure is AttributeError:
                            raise AttributeError(name)
                        return process
                    if name == "SetThreadDpiAwarenessContext":
                        order.append("thread")
                        return thread
                    return bind(dll, name, *signature)

                with patch.object(win32_api, "_bind", side_effect=bind_dpi):
                    native = win32_api.WindowAPI(lambda *args: 0)
                    native.close()
                self.assertEqual(order, ["process", "thread"])
                if failure is not AttributeError:
                    process.assert_called_once_with(-4)
                self.assertEqual([call.args for call in thread.call_args_list], [(-4,), (-2,)])

    @unittest.skipUnless(os.name == "nt", "分层窗口需要 Windows")
    def test_real_layered_window_duration_and_once(self):
        require_hidden_desktop()
        protocol.update_config(self.root, {"summon_mode": "always"})
        def files():
            return {p.relative_to(self.root): p.read_bytes()
                    for p in self.root.rglob("*") if p.is_file()}
        initial = files()
        for args in (("--duration-sec", "0.6"), ("--once",)):
            with self.subTest(args=args):
                stats = desktop_cli(self.root, "run", *args)
                self.assertEqual(stats["windows"], 2)
                self.assertGreaterEqual(stats["frames"], 2 if args == ("--once",) else 3)
                self.assertEqual(files(), initial)

    @unittest.skipUnless(os.name == "nt", "原生进程需要 Windows")
    def test_concurrent_cli_start_stop_and_instance_identity(self):
        require_hidden_desktop()
        protocol.update_config(self.root, {"summon_mode": "always"})
        self.addCleanup(manager.stop_desktop, self.root)
        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(lambda _: desktop_cli(self.root, "start"), range(3)))
        pid = results[0]["pid"]
        self.assertIsInstance(pid, int)
        self.assertEqual({r["pid"] for r in results}, {pid})
        styles = window_styles(pid)
        self.assertEqual(len(styles), 2)
        self.assertTrue(all(s & 0x80088 == 0x80088 for s in styles))
        self.assertFalse(protocol.is_enabled(self.root))
        path = protocol.pet_dir(self.root) / "desktop.pid"
        record = json.loads(path.read_bytes())
        other = self.root / "另一个实例根"
        protocol.pet_dir(other).mkdir(parents=True)
        protocol.atomic_write_json(protocol.pet_dir(other) / "desktop.pid", record)
        self.assertFalse(manager.stop_desktop(other)["running"])
        self.assertEqual(manager.desktop_status(self.root)["pid"], pid)
        started = time.monotonic()
        self.assertFalse(manager.stop_desktop(self.root)["running"])
        self.assertLess(time.monotonic() - started, 1)
        self.assertIsNone(_birth(pid))
        self.assertFalse(path.exists())
        # 复用一个仍活着的真实 PID 和创建时间；缺少实例事件时不能向它发停止请求。
        protocol.atomic_write_json(path, dict(record, pid=os.getpid(), birth=_birth(os.getpid())))
        self.assertFalse(manager.desktop_status(self.root)["running"])
        self.assertFalse(manager.stop_desktop(self.root)["running"])
        self.assertFalse(path.exists())


class DesktopInteractionTests(unittest.TestCase):
    def setUp(self):
        from queue import Queue
        from addons.pet.desktop import win32_pet

        root = Path(self.enterContext(isolated()))
        protocol.set_enabled(root, True)
        self.config = protocol.update_config(root, {"summon_mode": "always", "desktop_positions": {
            "codex": {"x": 200, "y": 200}, "antigravity": {"x": 520, "y": 200}}})
        self.clock = self.enterContext(patch.object(win32_pet.time, "monotonic", return_value=100.))
        self.native = self.enterContext(patch.object(win32_pet, "WindowAPI")).return_value
        self.native.primary.return_value = self.native.display.return_value = ((0, 0, 1600, 900), 96)
        self.native.create.side_effect = (101, 102)
        self.native.cursor.return_value = None
        self.enterContext(patch("addons.pet.desktop.win32_graphics.Graphics"))
        io = self.enterContext(patch.object(win32_pet, "_Background")).return_value
        io.results = Queue()
        self.ui = win32_pet.Win32LayeredRenderer(root, lambda: False)
        self.addCleanup(self.ui.close)
        self.snapshot = {"platforms": [dict(id=key, name=key, state="idle", quota=None)
                                      for key in ("codex", "antigravity")]}
        self.ui.consume_snapshot(self.snapshot)
        self.actor = self.ui.actors["codex"]
        self.neighbor = self.ui.actors["antigravity"]

    def mouse(self, message, x, at):
        self.clock.return_value = at
        self.native.mouse_point.return_value = wintypes.POINT(x, 365)
        self.ui._message(self.actor.hwnd, message, 0, 0)

    def tick(self, at):
        self.clock.return_value = at
        self.ui.tick(at)

    def test_rebinding_repaints_same_window_with_selected_pack(self):
        self.snapshot["packs"] = {key: {"id": key} for key in ("codex", "antigravity", "generic")}
        self.snapshot["platforms"][0]["pack_id"] = "codex"
        self.ui.consume_snapshot(self.snapshot)
        original_art = self.actor.art
        self.ui._paint(self.actor, 100., False)
        self.snapshot["platforms"][0]["pack_id"] = "antigravity"
        self.ui.consume_snapshot(self.snapshot)
        self.assertIs(self.ui.actors["codex"], self.actor)
        self.assertIsNot(self.actor.art, original_art)
        self.assertEqual(self.actor.art.pack["id"], "antigravity")
        self.assertIsNone(self.actor.last_paint)
        self.ui._paint(self.actor, 100., False)
        paint = self.ui.graphics.present.call_args.kwargs
        self.assertEqual((paint["title"], paint["platform"]), ("codex", "antigravity"))
        self.assertEqual(self.native.create.call_count, 2)

    def test_throw_keeps_moving_through_snapshot_and_menu_updates(self):
        self.mouse(0x0201, 300, 100.)  # 左键按下、移动、松开
        self.assertTrue(self.actor.motion.dragging)
        self.native.capture.assert_called_once_with(self.actor.hwnd)
        self.assertGreater(self.ui.graphics.present.call_args.kwargs["scale_y"], 1.)
        self.mouse(0x0200, 350, 100.04)
        self.mouse(0x0202, 370, 100.06)
        self.native.release.assert_called_once()
        self.assertTrue(self.actor.motion.flying)
        release_x = self.actor.motion.x
        self.tick(100.08)
        first_x = self.actor.motion.x
        self.assertGreater(first_x, release_x)
        # 写队列还未提交时，采样线程交回了拖动前读到的位置。
        self.ui.io.results.put(("snapshot", (100., self.config.copy(), self.snapshot)))
        self.tick(100.10)
        self.assertTrue(self.actor.motion.flying)
        self.assertGreater(self.actor.motion.x, first_x)
        self.native.popup.return_value = 9
        self.mouse(0x0205, 370, 100.11)
        self.assertFalse(self.ui.config["desktop_mini_helper"])
        self.assertEqual(self.ui.io.submit.call_args.args[-1], {"desktop_mini_helper": False})
        self.native.popup.return_value = 10
        self.mouse(0x0205, 370, 100.12)
        self.assertEqual(self.native.popup.call_args.args[-3:], (False, True, True))
        self.assertEqual(self.ui.io.submit.call_args.args[-1], {"desktop_physics": False})
        self.ui.io.results.put(("snapshot", (100.10, self.config.copy(), self.snapshot)))
        self.tick(100.13)
        self.assertFalse(self.ui.config["desktop_mini_helper"])
        self.assertFalse(self.actor.motion.flying)

    def drag_into_neighbor(self):
        self.mouse(0x0201, 300, 100.01)
        self.mouse(0x0200, 520, 100.08)
        self.tick(100.08)

    def test_menu_scale_175(self):
        self.native.popup.return_value = 11
        self.mouse(0x0205, 300, 100.)
        self.assertEqual(self.ui.io.submit.call_args.args[-1], {"desktop_scale": 1.75})
        self.assertEqual(self.actor.size, (392, 437))

    def test_stroll_paint_uses_walk_clock_and_stops_on_body_hover(self):
        self.enterContext(patch("addons.pet.desktop.physics.random.uniform", random.Random(42).uniform))
        self.actor.art = PackArt(self.ui.root, {"crosspet": {
            "poses": {p: p + ".webp" for p in ("idle", "walk-1", "walk-2")}}})
        self.actor.motion.facing_left = True
        self.tick(100.)
        self.tick(107.)

        def paint():
            calls = self.ui.graphics.present.call_args_list
            return next(c.kwargs for c in reversed(calls) if c.args[0] == self.actor.hwnd)

        self.assertEqual((paint()["pose"], paint()["flip_x"]), ("walk-1", True))
        self.native.point_window.return_value = self.actor.hwnd
        self.native.cursor.return_value = wintypes.POINT(300, 275)  # 气泡，仍可行走
        self.tick(107.16)
        self.assertEqual(paint()["pose"], "walk-2")
        x = self.actor.motion.x
        self.native.cursor.return_value = wintypes.POINT(300, 365)
        self.tick(107.18)
        self.assertFalse(self.actor.motion.walking)
        self.assertEqual(self.actor.motion.x, x)
        self.assertEqual((paint()["pose"], paint()["flip_x"], paint()["bubble"]), ("idle", False, True))
        self.native.cursor.return_value = None
        self.tick(107.2)
        self.tick(114.2)
        self.assertTrue(self.actor.motion.walking)
        self.native.popup.return_value = 12
        self.mouse(0x0205, 300, 114.21)
        self.assertFalse(self.actor.motion.walking or self.neighbor.motion.walking)
        self.assertTrue(self.native.popup.call_args.args[-1])
        self.assertEqual(self.ui.io.submit.call_args.args[-1], {"desktop_stroll": False})
        self.ui.io.results.put(("snapshot", (114., self.config.copy(), self.snapshot)))
        self.tick(122.)
        self.assertFalse(self.ui.config["desktop_stroll"])
        self.assertFalse(self.actor.motion.walking)

    def test_drag_collision_impulses_reach_neighbor_through_scene_tick(self):
        before = self.neighbor.motion.x
        self.drag_into_neighbor()
        self.assertTrue(self.actor.motion.dragging)
        self.assertGreater(self.neighbor.motion.x, before)
        self.assertGreater(self.neighbor.motion.vx, 0.)
        self.assertTrue(self.neighbor.motion.flying)
        self.assertTrue(self.actor.motion.line)
        self.assertTrue(self.neighbor.motion.line)

    def test_physics_off_allows_dragging_through_neighbor(self):
        self.native.popup.return_value = 10
        self.mouse(0x0205, 300, 100.)
        before = self.neighbor.motion.x
        self.drag_into_neighbor()
        self.mouse(0x0200, 850, 100.15)
        self.tick(100.15)
        self.assertGreater(self.actor.motion.x, before)
        self.assertEqual(self.neighbor.motion.x, before)
        self.assertFalse(self.neighbor.motion.flying)
        self.mouse(0x0202, 850, 100.16)
        self.assertFalse(self.actor.motion.flying)

    def test_local_pat_receipt_cannot_forgive_twice(self):
        self.mouse(0x0201, 300, 100.)
        for i in range(1, 12):
            x, now = 300 + (40 if i % 2 else -40), 100. + i*.05
            self.mouse(0x0200, x, now)
            if self.actor.motion.stage >= 2:
                break
        self.mouse(0x0202, x, now+.2)
        self.assertEqual(self.actor.motion.pose, "sulk")
        self.mouse(0x0201, x, now+.25)
        self.mouse(0x0202, x, now+.27)
        self.assertEqual(self.actor.motion.pose, "coaxed")
        event = dict(id="local", script="petted", platform="codex", created_at=time.time(), ttl_sec=12)
        self.ui._interactions([event])
        self.ui.io.results.put(("patted", "local"))
        self.tick(now+.3)
        self.ui._interactions([event])
        self.assertEqual(self.actor.motion.pose, "coaxed")
        self.ui._interactions([dict(event, id="web")])
        self.assertEqual(self.actor.motion.pose, "coaxed-2")
        self.assertTrue(self.actor.motion.hearts)


@unittest.skipUnless(os.name == "nt", "原生桌面 API 需要 Windows")
class DesktopWebTests(WebCase):
    def setUp(self):
        require_hidden_desktop()
        super().setUp()
        self.enterContext(patch.dict(os.environ, pet_environment(self.root)))

    def test_last_management_client_can_exit_with_pet_still_running(self):
        protocol.update_config(self.root, {"summon_mode": "always"})
        self.start(auto_exit=True, idle_grace=0.1, startup_timeout=10)
        self.addCleanup(manager.stop_desktop, self.root)
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/lifecycle", headers=self.auth)
        with connection.getresponse() as stream:
            self.assertEqual(stream.status, 200)
            self.assertTrue(stream.readline().startswith(b": connected"))
            active = self.api("/api/pet", {"action": "desktop_start"})["desktop"]
            self.assertEqual(self.server.active_clients, 1)
        connection.close()
        self.thread.join(4)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(desktop_cli(self.root, "status")["pid"], active["pid"])
        self.assertEqual(len(window_styles(active["pid"])), 2)

    def test_web_cold_reads_independent_start_reset_and_stop(self):
        self.start()
        directory = protocol.pet_dir(self.root)
        desktop = self.api("/api/pet")["desktop"]
        self.assertEqual((desktop["backend"], desktop["running"], desktop["scale"]), ("win32_layered", False, 1))
        self.assertIn("available", desktop["pyside6"])
        self.api("/api/pet", {"action": "desktop_reset_positions"})
        self.api("/api/pet", {"action": "desktop_start", "pid": 1}, status=400)
        self.assertFalse(directory.exists())
        self.addCleanup(manager.stop_desktop, self.root)
        active = self.api("/api/pet", {"action": "desktop_start"})["desktop"]
        self.assertTrue(active["running"])
        self.assertEqual(active, self.api("/api/pet")["desktop"])
        self.assertFalse(protocol.is_enabled(self.root))
        self.api("/api/pet", {"action": "config", "config": {"desktop_scale": 1.25,
                      "desktop_positions": {"codex": {"x": 7, "y": 9}}}})
        self.assertEqual(self.api("/api/pet")["desktop"]["scale"], 1.25)
        reset = self.api("/api/pet", {"action": "desktop_reset_positions"})
        self.assertEqual(reset["config"]["desktop_positions"], {})
        self.assertFalse(self.api("/api/pet", {"action": "desktop_stop"})["desktop"]["running"])
        self.assertFalse((directory / "desktop.pid").exists())


class MotionTests(unittest.TestCase):
    area = (0, 0, 1000, 800)
    size = (224, 250)

    def test_stroll_alternates_timed_pause_and_constant_speed(self):
        self.enterContext(patch("addons.pet.desktop.physics.random.uniform", random.Random(42).uniform))
        pet = Motion(200, 100)
        transitions, speeds = [], []
        for frame in range(400):
            now = frame / 20
            walking, x = pet.walking, pet.x
            pet.tick(.05, now, self.area, self.size, "idle")
            self.assertEqual(pet.y, 100)
            if pet.walking != walking:
                transitions.append(now)
            if walking and pet.walking:
                speeds.append(abs(pet.x-x) / .05)
            if len(transitions) == 2:
                self.assertLess(max(speeds)-min(speeds), 1e-8)
                self.assertTrue(58 <= speeds[0] <= 72)
            if len(transitions) == 3:
                break
        start, end, restart = transitions
        self.assertTrue(3 <= start <= 7.05)
        self.assertTrue(2 <= end-start <= 5.05)
        self.assertTrue(3 <= restart-end <= 7.05)

    def test_stroll_turns_at_either_edge_and_yields_to_neighbors(self):
        self.enterContext(patch("addons.pet.desktop.physics.random.uniform", random.Random(42).uniform))
        for left, x, edge in ((True, -39, -40), (False, 815, 816)):
            pet = Motion(x, 200)
            pet.facing_left = left
            for now in (0., 7., 7.1):
                pet.tick(.1, now, self.area, self.size, "idle")
            self.assertTrue(pet.walking)
            self.assertEqual((pet.x, pet.facing_left, pet.dock_side), (edge, not left, None))
            pet.tick(.1, 7.2, self.area, self.size, "idle")
            self.assertGreater(abs(pet.x-edge), 5)
        for physics in (True, False):
            actors = [SimpleNamespace(motion=Motion(x, 200), size=self.size, area=self.area,
                                      card={"state": state}) for x, state in ((100, "idle"), (231, "working"))]
            for now in (0., 7., 7.1):
                manager.advance_scene(actors, .1, now, None, physics)
            pet, other = (a.motion for a in actors)
            self.assertEqual((pet.x, pet.walking, pet.facing_left), (100, False, True))
            self.assertEqual((other.x, other.flying, other.line), (231, False, ""))

    def test_stroll_interrupted_by_activity_input_interaction_and_docking(self):
        self.enterContext(patch("addons.pet.desktop.physics.random.uniform", random.Random(42).uniform))
        rest_pet = Motion(300, 200)
        for now in (0., 7., 7.1):
            rest_pet.tick(.1, now, self.area, self.size, "offline")
        self.assertTrue(rest_pet.walking)
        for cause in ("working", "waiting_input", "error", "dock", "drag", "flight", "pat", "sulk",
                      "disabled", "hover"):
            with self.subTest(cause=cause):
                pet = Motion(300, 200)
                for now in (0., 7., 7.1):
                    pet.tick(.1, now, self.area, self.size, "idle")
                self.assertTrue(pet.walking)
                if cause == "drag":
                    pet.begin((400, 345), 7.11)
                    self.assertFalse(pet.walking)
                elif cause == "dock":
                    pet.dock_side, pet.dock_mode = "left", "hidden"
                elif cause == "flight":
                    pet.flying = True
                elif cause == "pat":
                    pet.pat(7.11)
                    self.assertFalse(pet.walking)
                elif cause == "sulk":
                    pet._sulk_until = 30
                state = cause if cause in ("working", "waiting_input", "error") else "idle"
                pet.tick(.02, 7.12, self.area, self.size, state, hovered=cause == "hover",
                         stroll=cause != "disabled")
                self.assertFalse(pet.walking)

    def test_overlapping_restored_positions_separate_without_launching(self):
        for side in (None, "left"):
            a, b = Motion(200, 200), Motion(200, 200)
            if side:
                for pet in (a, b):
                    pet.dock_side, pet.dock_mode = side, "peek"
            collide(a, b, self.size, self.size, 1.)
            self.assertEqual(abs(b.y-a.y) if side else abs(b.x-a.x), 128.)
            self.assertFalse(a.flying or b.flying or a.line or b.line)

    def test_docking_peek_work_grace_and_drag_away_on_both_edges(self):
        for side, start, edge in (("left", 20, 0), ("right", 756, 1000)):
            with self.subTest(side=side):
                pet = Motion(start, 200)
                point = (start+112, 360)
                pet.begin(point, 0.)
                pet.release(point, .2, self.area, self.size)
                self.assertEqual(pet.dock_side, side)
                pet.tick(.02, .22, self.area, self.size, "idle")
                self.assertTrue(min(start, edge-112) < pet.x < max(start, edge-112))
                pet.tick(.8, 1.02, self.area, self.size, "idle")
                self.assertEqual((pet.x, pet.pose), (edge-112, f"edge_{side}"))
                near = (edge + (8 if side == "left" else -8), 370)
                pet.tick(.8, 1.82, self.area, self.size, "idle", near)
                self.assertEqual(pet.pose, f"edge_{side}_peek")
                visible = pet.x+184 if side == "left" else edge-pet.x-40
                self.assertAlmostEqual(visible, .8*144)
                pet.tick(.5, 2.32, self.area, self.size, "idle", (500, 100))
                self.assertEqual(pet.dock_mode, "peek")
                pet.tick(.12, 2.44, self.area, self.size, "idle", (500, 100))
                self.assertEqual(pet.dock_mode, "hidden")
                pet.tick(.8, 3.24, self.area, self.size, "waiting_input")
                self.assertEqual((pet.dock_mode, pet.pose, pet.x),
                                 ("out", "", 0 if side == "left" else 776))
                for now, state in ((4., "working"), (6., "done"), (15.99, "idle")):
                    pet.tick(.05, now, self.area, self.size, state)
                    self.assertEqual(pet.dock_mode, "out")
                pet.tick(.8, 16., self.area, self.size, "idle")
                self.assertEqual((pet.dock_mode, pet.x), ("hidden", edge-112))
                pet.begin(near, 17.)
                pet.move((500, near[1]), 17.1, self.area, self.size)
                self.assertIsNone(pet.dock_side)

    def shake(self, stop_stage):
        pet = Motion(300, 200)
        pet.begin((400, 330), 0.)
        poses = []
        for i in range(1, 30):
            now, point = i*.05, (400+40*(1 if i%2 else -1), 330)
            pet.move(point, now, self.area, self.size)
            if pet.stage and pet.pose not in poses:
                poses.append(pet.pose)
            if pet.stage == stop_stage:
                return pet, poses, now, point
        self.fail(f"摇晃未达到第 {stop_stage} 阶")

    def test_shake_ladder_decay_release_and_two_pats(self):
        pet, poses, now, point = self.shake(4)
        self.assertEqual(poses, ["dizzy", "annoyed", "puffed", "redhot"])
        energy = pet.energy
        pet.tick(.2, now+.2, self.area, self.size, "idle")
        self.assertLess(pet.energy, energy)
        pet.release(point, now+.21, self.area, self.size)
        self.assertEqual(pet.pose, "sulk")
        self.assertFalse(pet.flying)
        pet.pat(now+.3)
        self.assertEqual((pet.pose, pet.hearts), ("coaxed", False))
        pet.pat(now+.4)
        self.assertEqual((pet.pose, pet.hearts), ("coaxed-2", True))
        pet.tick(.05, now+4, self.area, self.size, "idle")
        self.assertEqual((pet.pose, pet.line), ("", ""))
        pet.pat(now+5)
        self.assertEqual((pet.pose, pet.hearts), ("pat", True))

    def test_short_dizzy_long_sulk_and_slow_reversals(self):
        for stage, expected, duration in ((1, "dizzy", 2.5), (2, "sulk", 35)):
            pet, _, now, point = self.shake(stage)
            pet.release(point, now, self.area, self.size, physics=False)
            pet.tick(.01, now+duration-.01, self.area, self.size, "idle")
            self.assertEqual(pet.pose, expected)
            pet.tick(.02, now+duration+.01, self.area, self.size, "idle")
            self.assertEqual(pet.pose, "")
        pet = Motion(400, 200)
        pet.begin((500, 310), 0.)
        for step in range(10):
            pet.move((500+15*(step%2), 310), .25*(step+1), self.area, self.size)
        self.assertEqual((pet.stage, pet.energy), (0, 0))

    def test_pat_while_held_and_capture_loss(self):
        pet, _, now, _ = self.shake(3)
        pet.pat(now)
        self.assertEqual(pet.pose, "coaxed")
        pet.pat(now+.05)
        self.assertEqual((pet.pose, pet.hearts), ("coaxed-2", True))
        pet, _, now, _ = self.shake(2)
        pet.cancel_drag(now+.01)
        self.assertEqual((pet.pose, pet.dragging, pet.vx, pet.vy), ("sulk", False, 0., 0.))

    def test_lift_pendulum_release_threshold_squash_and_gravity(self):
        pet = Motion(200, 100)
        pet.begin((300, 250), 0.)
        self.assertEqual((pet.pose, pet.scale_x, pet.scale_y), ("surprised", .94, 1.06))
        for i in range(1, 8):
            pet.move((300+22*i, 250-4*i), .02*i, self.area, self.size)
            pet.tick(.02, .02*i, self.area, self.size, "idle")
            self.assertLessEqual(abs(pet.tilt_deg), 28)
        self.assertLess(pet.tilt_deg, -10)
        pet.release((454, 222), .14, self.area, self.size)
        self.assertTrue(pet.flying)
        x, y, vy = pet.x, pet.y, pet.vy
        pet.tick(.05, .19, self.area, self.size, "idle")
        self.assertGreater(pet.x, x)
        self.assertLess(pet.y, y)
        self.assertGreater(pet.vy, vy)
        pet.tick(.2, .39, self.area, self.size, "idle")
        self.assertGreater(pet.vy, 0)
        pet.begin((650, 215), .4)
        pet.move((651, 215), .5, self.area, self.size)
        pet.release((651, 215), .51, self.area, self.size)
        self.assertEqual((pet.flying, pet.scale_x, pet.scale_y), (False, 1.14, .86))
        for i in range(10):
            pet.tick(.2, .71+i*.2, self.area, self.size, "idle")
        self.assertEqual((pet.tilt_deg, pet.scale_x, pet.scale_y), (0., 1., 1.))
        pet.begin((650, 215), 3.)
        pet.release((715, 215), 3.04, self.area, self.size, physics=False)
        self.assertFalse(pet.flying)
        pet.begin((715, 215), 4.)
        pet.release((805, 215), 4.01, self.area, self.size, moved=False)
        self.assertFalse(pet.flying)

    def test_all_four_rebounds_settle_and_natural_dock(self):
        for pos, vel, axis, sign in (((-39, 200), (-700, 0), "vx", 1),
                                     ((815, 200), (700, 0), "vx", -1),
                                     ((200, -100), (0, -700), "vy", 1),
                                     ((200, 554), (0, 700), "vy", -1)):
            with self.subTest(pos=pos):
                pet = Motion(*pos)
                pet.vx, pet.vy = vel
                pet.flying = True
                pet.tick(.01, 1., self.area, self.size, "idle")
                self.assertGreater(getattr(pet, axis)*sign, 300)
                self.assertLess(getattr(pet, axis)*sign, 350)
                self.assertEqual((pet.pose, pet.line), ("oops", "哎呀好痛！"))
                self.assertGreater(pet.scale_x, 1.1)
        pet = Motion(-40, 100)
        pet.flying, pet.vy = True, 100
        for i in range(600):
            pet.tick(1/120, i/120, self.area, self.size, "idle")
            if not pet.flying:
                break
        self.assertEqual((pet.flying, pet.y, pet.vx, pet.vy, pet.dock_side),
                         (False, 555, 0., 0., "left"))

    def test_pair_impulses_kinematic_drag_and_contact_cooldown(self):
        for held in (False, True):
            a, b = Motion(100, 200), Motion(220, 200)
            a.flying, a.dragging, a.vx = not held, held, 400.
            self.assertTrue(collide(a, b, self.size, self.size, 1.))
            self.assertAlmostEqual(b.x-a.x, 128.)
            self.assertAlmostEqual(b.vx-a.vx, .65*400)
            if held:
                self.assertEqual((a.x, a.vx), (100, 400.))
            else:
                self.assertAlmostEqual(a.vx+b.vx, 400.)
            self.assertTrue(b.flying)
            self.assertEqual((a.pose, b.pose), ("oops", "oops"))
            self.assertTrue(a.line and b.line)
            a.x, a.vx, b.vx = b.x-120, 400., 0.
            self.assertTrue(collide(a, b, self.size, self.size, 2.))
            self.assertEqual((a.pose, a.line), ("oops", ""))
            b.dock_side, b.dock_mode, b.dragging = "right", "hidden", False
            a.x = b.x-120
            self.assertFalse(collide(a, b, self.size, self.size, 3.))

    def test_shared_scene_sweeps_coalesced_drag_only_when_enabled(self):
        def actor(x):
            return SimpleNamespace(motion=Motion(x, 200), size=self.size,
                                   area=self.area, card={"state": "idle"})

        for enabled in (True, False):
            a, b = actor(100), actor(340)
            a.motion.begin((200, 325), 0.)
            origin = (a.motion.x, a.motion.y)
            a.motion.move((660, 325), .07, self.area, self.size)
            manager.advance_scene((a, b), .07, .07, None, enabled, held=a, origin=origin)
            self.assertEqual(a.motion.x, 560.)
            self.assertEqual(b.motion.flying, enabled)
            if enabled:
                self.assertGreater(b.motion.x, 340.)
                self.assertEqual(b.motion.pose, "oops")
            else:
                self.assertEqual((b.motion.x, b.motion.pose), (340., ""))
