"""隔离采样进程的回滚与管理台启动联动，浮窗入口使用替身。"""
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import patch

from addons.pet import daemon, protocol
from addons.pet.desktop import manager
from memhub import cli, web
from memhub.service import Service
from tests.common import isolated


class DesktopRollbackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        protocol.set_enabled(self.root, True)
        protocol.update_config(self.root, {"permissions": {"sample": True}})
        self.addCleanup(daemon.stop_daemon, self.root)

    def test_failed_window_stops_only_the_sampler_it_started(self):
        launch = daemon._launch

        def observe(*args):
            child = launch(*args)
            self.addCleanup(child.wait, timeout=10)
            self.addCleanup(daemon.stop_daemon, self.root)
            return child

        self.enterContext(patch.object(daemon, "_launch", side_effect=observe))
        with patch.object(manager, "_start_desktop", side_effect=RuntimeError("首帧失败")):
            with self.assertRaisesRegex(RuntimeError, "首帧失败"):
                manager.start_desktop(self.root)
            self.assertFalse(daemon.daemon_status(self.root)["running"])
            previous = daemon.start_daemon(self.root)
            with self.assertRaisesRegex(RuntimeError, "首帧失败"):
                manager.start_desktop(self.root)
            self.assertEqual(daemon.daemon_status(self.root), previous)

    def test_disable_closes_activity_before_waiting_for_process(self):
        with patch.object(daemon, "_stop_daemon", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                daemon.switch_pet(self.root, False)
        self.assertFalse(protocol.is_enabled(self.root))


class PetAutostartTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.native = self.enterContext(patch.object(manager, "_start_desktop", return_value={"running": True}))
        self.running = {"running": True, "pid": 41, "phase": "running"}
        self.stopped = {"running": False, "pid": None, "phase": "stopped"}
        self.status = self.enterContext(patch.object(manager, "daemon_status", return_value=self.stopped))
        self.start = self.enterContext(patch.object(manager, "_start_daemon", return_value=self.running))

    def test_enabled_desktop_only_starts_missing_sampler(self):
        protocol.set_enabled(self.root, True)
        manager.start_desktop(self.root)
        self.start.assert_not_called()
        protocol.update_config(self.root, {"permissions": {"sample": True}})
        self.assertEqual(manager.start_desktop(self.root)["daemon"], self.running)
        self.status.return_value = self.running
        self.assertEqual(manager.start_desktop(self.root)["daemon"], self.running)
        self.start.assert_called_once_with(self.root)
        self.assertEqual(self.native.call_count, 3)

    def test_sampler_failure_still_opens_desktop(self):
        protocol.set_enabled(self.root, True)
        protocol.update_config(self.root, {"permissions": {"sample": True}})
        self.start.side_effect = OSError("采样器不可用")
        result = manager.start_desktop(self.root)
        self.native.assert_called_once_with(self.root)
        self.assertTrue(result["running"])
        self.assertEqual(result["daemon"], {**self.stopped, "error": "采样器不可用"})

    def open_console(self, *flags):
        finished = Event()
        autostart = web._start_pet_desktop
        serve = web.serve

        def observed(root):
            try:
                autostart(root)
            finally:
                finished.set()

        with (
            patch("memhub.service.Service") as service,
            patch.object(web, "make_server") as make,
            patch.object(web.launcher, "open_window") as opener,
            patch.object(web, "serve", side_effect=lambda *args, **opts: serve(*args, opener=opener, **opts)),
            patch("sys.stdout", None),
            patch.object(web, "_start_pet_desktop", side_effect=observed) as launch,
        ):
            service.return_value.root = self.root
            args = vars(cli.parser().parse_args(["--root", str(self.root), "--isolated", "web", *flags]))
            args.pop("json")
            cli.dispatch(**args)
            make.return_value.__enter__.return_value.serve_forever.assert_called_once()
            if "--app" in flags:
                opener.assert_called_once()
            if "--no-pet" in flags or not protocol.is_enabled(self.root) or not protocol.permission(self.root, "background"):
                launch.assert_not_called()
            else:
                self.assertTrue(finished.wait(2))

    def test_web_and_app_start_enabled_pet_and_tolerate_desktop_failure(self):
        Service(self.root)
        protocol.set_enabled(self.root, True)
        self.open_console()
        self.native.assert_not_called()
        protocol.update_config(self.root, {"permissions": {"sample": True, "background": True}})
        self.open_console()
        self.native.side_effect = RuntimeError("桌面不可用")
        self.status.return_value = self.running
        self.open_console("--app")
        self.start.assert_called_once_with(self.root)
        self.assertEqual(self.native.call_count, 2)

    def test_disabled_and_explicit_opt_out(self):
        self.open_console("--app")
        self.assertEqual(list(self.root.iterdir()), [])
        Service(self.root)
        protocol.set_enabled(self.root, True)
        protocol.update_config(self.root, {"permissions": {"sample": True, "background": True}})
        self.open_console("--no-pet")
        self.native.assert_not_called()
        self.start.assert_not_called()
        self.status.assert_not_called()
