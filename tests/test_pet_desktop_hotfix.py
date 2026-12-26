"""真实采样器发布状态后，用 Win32 消息检验零窗待命和再次召唤。"""
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import time
import unittest
from unittest.mock import patch

from addons.pet import daemon, protocol
from addons.pet.desktop import manager, win32_pet
from tests.common import ENTRY, FLAGS, PYTHON, isolated
from tests.test_pet_desktop import window_styles
from tests.test_pet_integration import pet_environment


@unittest.skipUnless(os.name == "nt", "需要真实 Win32 窗口")
class DaemonDesktopWakeTests(unittest.TestCase):
    def test_standby_consumes_daemon_snapshot_and_new_run_reopens_hidden_family(self):
        from tests.pet_native_desktop import require_hidden_desktop
        require_hidden_desktop()
        root = Path(self.enterContext(isolated()))
        self.enterContext(patch.dict(os.environ, pet_environment(root)))
        protocol.set_enabled(root, True)
        config = protocol.update_config(root, {"poll_interval_sec": .5, "permissions": {
            "sample": True, "sessions": True, "session_sources": ["antigravity", "codex"]}})
        del config["summon_mode"]  # 现场使用升级前的配置，读取时应用按需默认值。
        directory = protocol.pet_dir(root)
        protocol.atomic_write_json(directory / "config.json", config)
        def wait_for(probe):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if probe():
                    return
                time.sleep(.03)
            self.fail(f"等待桌面与采样器同步超时：{manager.desktop_status(root)}")

        self.enterContext(subprocess.Popen([PYTHON, *FLAGS, ENTRY, "--root", root, "--isolated", "pet", "daemon", "run"],
                                           cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW))
        self.addCleanup(daemon.stop_daemon, root)
        wait_for(lambda: protocol.read_state_readonly(root).get("daemon", {}).get("phase") == "running")
        fallback = self.enterContext(patch.object(win32_pet, "collect_snapshot",
                                                  side_effect=AssertionError("应消费 daemon 快照")))
        self.enterContext(patch.object(win32_pet.WindowAPI, "popup", return_value=7))
        windows = []
        create = win32_pet.WindowAPI.create

        def track_window(native, title):
            hwnd = create(native, title)
            windows.append(hwnd)
            return hwnd

        self.enterContext(patch.object(win32_pet.WindowAPI, "create", track_window))
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        def expect(*ids):
            def matches():
                status = manager.desktop_status(root)
                return (status["phase"] == "running" and status["standby"] == (not ids)
                        and {c["id"] for c in status["characters"]} == set(ids)
                        and len(window_styles(os.getpid())) == status["visible_count"] == len(ids))
            wait_for(matches)

        def emit(platform, model, run):
            self.assertTrue(protocol.append_event(root, platform=platform, state="working", model=model,
                                                  session_id="s1", run_id=run))

        with ThreadPoolExecutor(1) as ui:
            desktop = ui.submit(manager.run_desktop, root, duration_sec=35)
            try:
                expect()
                emit("antigravity", "gemini-pro", "r1")
                expect("gemini")
                hwnd, = windows
                self.assertTrue(user.PostMessageW(hwnd, 0x0205, 0, 0))  # WM_RBUTTONUP → 隐藏这只
                expect()
                # 同一任务的心跳保持手动隐藏，另一来源正常热召。
                emit("antigravity", "gemini-pro", "r1")
                emit("codex", "gpt-6.2", "g1")
                expect("gpt")
                emit("antigravity", "gemini-pro", "r2")
                expect("gpt", "gemini")
                fallback.assert_not_called()
            finally:
                # UI 线程与测试共用 PID，通过该实例的停止事件收回窗口。
                record = manager._record(root)
                if record.get("pid") == os.getpid():
                    with manager._event(root, record) as handle:
                        if handle:
                            manager._kernel().SetEvent(handle)
                desktop.result(timeout=6)
