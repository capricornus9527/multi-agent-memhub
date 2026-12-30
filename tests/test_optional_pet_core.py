"""桌宠组件缺席时的核心入口与旧版本保护。"""
from contextlib import redirect_stderr
from dataclasses import replace
from io import StringIO
import json
from subprocess import list2cmdline
import sys
from unittest.mock import patch

from memhub import cli, config, updates, web
from tests.test_desktop_updater import sample
from tests.test_interfaces import request
from tests.test_web_and_platforms import WebCase


class OptionalPetCoreTests(WebCase):
    def without_pet(self):
        # 用隔离程序目录模拟无组件安装，禁止命中开发仓库已经加载的桌宠模块。
        self.enterContext(patch.dict(sys.modules, {"addons.pet." + key: None for key in (
            "cli", "daemon", "desktop.manager", "protocol", "provider_runner", "web_api")}))
        self.enterContext(patch.object(config, "ROOT", self.hub.runtime.install_root))

    def test_component_route_is_authenticated_and_rejects_builtin_mutations(self):
        self.start()
        target = "/api/pet/component"
        self.assertEqual(request(self.server.url, target=target)[0], 403)
        self.assertEqual(self.api(target)["mode"], "builtin")
        body = json.dumps(dict(action="uninstall", confirm=True)).encode()
        self.assertEqual(request(self.server.url, target=target, method="POST", headers=self.auth, body=body)[0], 403)
        self.assertEqual(self.api(target, {"action": "uninstall"}, status=400)["code"], "INVALID_ARGUMENT")
        for action in ("check", "uninstall", "install_online", "install_local"):
            params = dict(path="dummy.zip") if action == "install_local" else {}
            error = self.api(target, dict(action=action, confirm=True, **params), status=409)
            self.assertEqual(error["code"], "PET_BUILTIN")
        self.assertFalse((self.root / "data/pet").exists())

    def test_cli_reports_missing_pet_before_accessing_user_root(self):
        self.without_pet()
        with redirect_stderr(StringIO()) as errors:
            status = cli.main(["--root", str(self.root), "pet", "status", "--json"])
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(errors.getvalue())["error"]["code"], "NOT_FOUND")
        self.assertFalse((self.root / "data/pet").exists())

    def test_missing_pet_has_authenticated_status_and_no_side_effects(self):
        self.start()
        self.assertIs(self.api("/api/overview")["pet_installed"], True)
        self.without_pet()
        self.assertIs(self.api("/api/overview")["pet_installed"], False)
        self.assertEqual(request(self.server.url, target="/api/pet")[0], 403)
        self.assertEqual(self.api("/api/pet"), self.api("/api/pet/component"))
        self.assertFalse(self.api("/api/pet")["enabled"])
        for path, body in (("/api/pet/providers", None), ("/api/pet/stage.js", None),
                           ("/api/pet", {"action": "enable"})):
            error = self.api(path, body, status=404)
            self.assertIn("未安装", error["message"])
        web._autostart(self.server, self.root)
        self.assertFalse(getattr(self.server, "pet_start_error", None))
        self.assertFalse((self.root / "data/pet").exists())

    def test_installed_but_broken_is_not_reported_as_absent(self):
        self.start()
        self.without_pet()
        entry = config.ROOT / "addons/pet/cli.py"
        entry.parent.mkdir(parents=True)
        entry.touch()
        version = entry.with_name("version.py")
        for contents in (None, "VERSION = (", 'VERSION = "v1.0.0"', 'raise RuntimeError()'):
            if contents is not None:
                version.write_text(contents)
            info = self.api("/api/pet")
            self.assertEqual((info["state"], info["mode"], info["core_compatible"]), ("broken", "builtin", False))
        version.write_bytes((config.ENTRY.parent / "addons/pet/version.py").read_bytes())
        with patch("memhub.config.PET_API_VERSION", 2):
            info = self.api("/api/pet/component")
            self.assertEqual((info["state"], info["core_compatible"]), ("incompatible", False))
            self.assertFalse(info["installed"])
        self.assertTrue(self.api("/api/pet/component")["core_compatible"])

    def test_online_noop_retains_restart_and_start_error(self):
        from tests.test_pet_lifecycle import package
        import zipfile

        self.start()
        home = self.hub.runtime.install_root
        core = home / "versions/v1.4.4"
        sample(core, core.name, b"fixture")
        slot = home / "components/pet"
        with zipfile.ZipFile(package(self.root.parent / "pet.zip", "v1.0.1")) as bundle:
            bundle.extractall(slot / "versions/v1.0.1")
        (slot / "active.json").write_text('{"active":"v1.0.1"}')
        with patch.object(config, "ROOT", core), patch.dict(sys.modules, {"addons.pet": None}):
            for latest in ("v1.0.1", "v1.0.0"):
                self.server.pet_restart = True
                self.server.pet_start_error = "启动失败"
                release = dict(version=latest, latest_incompatible=None)
                with patch.object(updates, "pet_release", return_value=release):
                    info = self.api("/api/pet/component", dict(action="install_online", confirm=True))
                self.assertTrue(info["restart_required"])
                self.assertEqual(self.server.pet_start_error, "启动失败")
            info = self.api("/api/pet/component", dict(action="uninstall", confirm=True))
            self.assertFalse(info["restart_required"])
            self.assertIsNone(self.server.pet_start_error)

    def test_corrupt_slot_keeps_web_available_and_reports_error(self):
        self.start()
        core = self.hub.runtime.install_root / "versions/v1.4.5"
        sample(core, core.name, b"fixture")
        slot = self.hub.runtime.install_root / "components/pet"
        slot.mkdir(parents=True)
        (slot / "active.json").write_text('{"active":"../escape"}')
        with patch.object(config, "ROOT", core):
            overview = self.api("/api/overview")
            self.assertFalse(overview["pet_installed"])
            self.assertEqual(overview["pet_component"]["state"], "broken")
            self.assertEqual(self.api("/api/pet")["state"], "broken")
            self.assertEqual(self.api("/api/pet/providers", status=409)["code"], "PET_BROKEN")
            with redirect_stderr(StringIO()) as errors:
                self.assertEqual(cli.main(["--root", str(self.root), "pet", "status", "--json"]), 2)
            self.assertEqual(json.loads(errors.getvalue())["error"]["code"], "PET_BROKEN")
        self.assertFalse((self.root / "data/pet").exists())

    def test_cleanup_protects_running_versions_without_restarting_or_retrying_pet(self):
        home = self.hub.runtime.install_root
        active = home / "versions/v1.2.2"
        old = home / "versions/v1.2.1"
        idle = home / "versions/v1.2.0"
        for folder in (active, old, idle):
            sample(folder, folder.name, b"fixture")
        (home / "active.json").write_text(json.dumps(dict(active=active.name, previous=None)), "utf-8")
        sentinel = home / "components/pet/versions/v1.0.0/keep"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"keep")
        exe, script = old / "runtime/python.exe", old / "hub.py"
        rows = [dict(pid=i, image=str(exe), command=list2cmdline([exe, script, *args]), birth="1000")
                for i, args in enumerate((["mcp"], ["pet", "desktop", "run"]), 1)]
        paths = replace(self.hub.runtime, install_root=active)
        self.without_pet()
        with patch.object(updates, "_process_rows", return_value=rows):
            result = updates.cleanup_versions(paths)
        self.assertEqual(result["busy_sources"], ["mcp", "pet"])
        self.assertTrue(old.is_dir())
        self.assertEqual(sentinel.read_bytes(), b"keep")
        self.assertEqual(result["removed"], [idle.name])
        self.assertFalse(result["pet_restarted"] or result["retry_pet"])
        self.assertFalse((self.root / "data/pet").exists())

    def test_split_core_ignores_stray_cli(self):
        self.start()
        home = self.hub.runtime.install_root
        core = home / "versions/v1.4.4"
        sample(core, core.name, b"fixture")
        entry = core / "addons/pet/cli.py"
        entry.parent.mkdir(parents=True)
        entry.write_text("raise AssertionError()")
        (core / "MANIFEST.json").write_text('{"component":"core"}')
        with patch.object(config, "ROOT", core):
            self.assertEqual(self.api("/api/pet")["state"], "absent")
            self.assertEqual(self.api("/api/pet/component", dict(action="uninstall", confirm=True))["state"], "absent")

    def test_failed_recovery_is_visible_without_regranting_sampling(self):
        from tests.test_pet_lifecycle import package
        import zipfile

        self.start()
        home = self.hub.runtime.install_root
        core = home / "versions/v1.4.4"
        sample(core, core.name, b"fixture")
        slot = home / "components/pet"
        with zipfile.ZipFile(package(self.root.parent / "pet.zip")) as bundle:
            bundle.extractall(slot / "versions/v1.4.4")
        (slot / "active.json").write_text('{"active":"v1.4.4"}')
        marker = self.root / "data/pet/enabled"
        marker.parent.mkdir(parents=True)
        marker.touch()
        prefs = marker.with_name("config.json")
        prefs.write_text('{"permissions":{"sample":false}}')

        def stopped(paths, folder, snapshot):
            snapshot["daemon"] = True  # 停止后采样授权已撤销，禁止重启。

        with (patch.object(config, "ROOT", core), patch("memhub.pet_process.stop", side_effect=stopped),
              patch.dict(sys.modules, {"addons.pet": None})):
            self.assertFalse(self.api("/api/pet/component")["restart_required"])
            with (slot / "active.json").open("rb"):
                error = self.api("/api/pet/component", dict(action="uninstall", confirm=True), status=503)
            self.assertIn("未能全部恢复", error["message"])
            status = self.api("/api/pet/component")
            self.assertTrue(status["restart_required"])
            self.assertIn("手动启动", status["warnings"][0])
            self.assertFalse(json.loads(prefs.read_bytes())["permissions"]["sample"])
