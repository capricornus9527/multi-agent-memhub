"""真实 exe 集成验收。仅在项目内运行，安装器不创建任何系统入口。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch
import zipfile

from memhub.config import Runtime
from memhub.updates import cleanup_versions
from memhub.version import VERSION
from tests import host_environment
from tests.common import FLAGS, PYTHON, ROOT, HubCase
from tests.test_mcp import frame


def manifest(folder):
    doc = json.loads((folder / "MANIFEST.json").read_bytes())
    return doc["files"]


def sample(folder, version, window, *, runtime=b"fixture"):
    folder.mkdir(parents=True, exist_ok=True)
    files = {}
    for name, data in {"hub.py": b"# sample", "runtime/python.exe": runtime,
                       "MemoBridgeWindow.exe": window}.items():
        target = folder / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(data)
        files[name] = sha256(data).hexdigest()
    raw = json.dumps(dict(version=version, channel="stable", data_schema_min=5, data_schema_max=5,
                          requires_exclusive_upgrade=False, files=files)).encode()
    (folder / "MANIFEST.json").write_bytes(raw)
    return sha256(raw).hexdigest()


class WindowPreferenceTests(unittest.TestCase):
    def test_compiled_host_reads_current_close_behavior_and_tolerates_invalid_json(self):
        from tools.build_desktop import CORE, CSC, FORMS, WINDOW, compile_exe, extract_sdk

        sdk = ROOT / ".build/webview2/sdk.nupkg"
        if not CSC.is_file() or not sdk.is_file():
            self.skipTest("本机没有已缓存的 WebView2 SDK 或 C# 编译器")
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".test-window-prefs-")))
        env = host_environment(folder)
        extract_sdk(folder, sdk)
        compile_exe(folder, WINDOW, "Window.cs", "/r:" + CORE, "/r:" + FORMS)
        source = folder / "ReadPref.cs"
        source.write_text('''
using System;
using System.Reflection;
class ReadPref {
    static void Main(string[] args) {
        var type = Assembly.LoadFrom(args[0]).GetType("HubWindow", true);
        var method = type.GetMethod("ExitOnClose", BindingFlags.Static | BindingFlags.NonPublic);
        foreach (string root in args[1].Split('|'))
            Console.WriteLine(method.Invoke(null, new object[] {root}));
    }
}''', "utf-8")
        subprocess.run([CSC, "/nologo", source], cwd=folder, env=env, check=True, timeout=30)
        contents = (None, "{", '{"theme":"dark"}', '{"close_action":true}',
                    '{"close_action":"tray"}', '{"theme":"dark","close_action":"exit"}')
        roots = []
        for index, content in enumerate(contents):
            root = folder / str(index)
            (root / "data").mkdir(parents=True)
            if content is not None:
                (root / "data/ui_prefs.json").write_text(content, "utf-8")
            roots.append(str(root))
        result = subprocess.run([folder / "ReadPref.exe", folder / WINDOW, "|".join(roots)], cwd=folder,
                                env=env, capture_output=True, check=True, timeout=30)
        self.assertEqual(result.stdout.decode().splitlines(), ["False"] * 5 + ["True"])


class PetUpdateCleanupTests(HubCase):
    def setUp(self):
        super().setUp()
        from dataclasses import replace
        self.home = self.hub.runtime.install_root
        self.old = self.home / "versions" / "v1.2.1"
        self.active = self.home / "versions" / "v1.2.2"
        for folder in (self.old, self.active):
            sample(folder, folder.name, b"fixture")
        self.paths = replace(self.hub.runtime, install_root=self.active)
        self.pointer = self.home / "active.json"
        self.pointer.write_text(json.dumps(dict(active=self.active.name, previous=self.old.name)), "utf-8")

    def test_discovers_only_old_install_commands_with_matching_birth(self):
        from memhub.updates import _old_processes
        from subprocess import list2cmdline

        def row(pid, exe, script, *args):
            command = list2cmdline([str(exe), "-B", "-u", "-X", "utf8", str(script), *args])
            return dict(pid=pid, image=str(exe), command=command, birth="123450")

        exe = self.old / "runtime/python.exe"
        script = self.old / "hub.py"
        root = str(self.root)
        rows = [row(10, exe, script, "--root", root, "pet", "desktop", "run"),
                row(11, exe.with_name("pythonw.exe"), script, "pet", "daemon", "run"),
                row(12, exe, script, "mcp"),
                row(13, self.active / "runtime/python.exe", script, "pet", "desktop", "run"),
                row(14, self.home / "python.exe", script, "pet", "desktop", "run"),
                row(15, exe, script, "search", "pet", "desktop", "run"),
                row(16, exe, self.active / "hub.py", "pet", "daemon", "run"),
                row(17, exe, script, "pet", "desktop", "status"),
                row(18, exe, script, "pet", "daemon", "run")]
        with patch("memhub.updates._process_rows", return_value=rows), \
                patch("addons.pet.daemon._birth", side_effect=lambda pid: "123489" if pid == 18 else "123456"):
            matches = _old_processes(self.paths, [self.old])
        self.assertEqual([(p.kind, p.pid, p.root) for p in matches],
                         [("desktop", 10, self.root), ("daemon", 11, None), ("mcp", 12, None)])

    def test_restarts_only_when_old_desktop_exited_and_keeps_previous_version(self):
        from memhub.updates import _OldProcess
        daemon = _OldProcess(self.old.name, "daemon", 10, "21", self.root)
        desktop = _OldProcess(self.old.name, "desktop", 11, "22", self.root)
        for processes, restart in (([daemon], False), ([desktop, daemon], True)):
            with self.subTest(restart=restart), patch("memhub.updates._old_processes", return_value=processes), \
                    patch("memhub.updates._stop_old_pet", return_value=True) as stop, \
                    patch("addons.pet.desktop.manager.start_desktop") as start:
                result = cleanup_versions(self.paths)
                self.assertTrue(result["pet_detected"])
                self.assertEqual(result["pet_restarted"], restart)
                self.assertEqual(start.call_args_list, [call(self.paths)] if restart else [])
                self.assertEqual(stop.call_args_list, [call(self.paths, p) for p in ([daemon, desktop] if restart else [daemon])])
                self.assertEqual(result["removed"], [])
                self.assertTrue(self.old.is_dir())

    def test_cleanup_distinguishes_pet_mcp_and_both(self):
        from memhub.updates import _OldProcess
        pet = _OldProcess(self.old.name, "desktop", 20, "21", self.root)
        mcp = _OldProcess(self.old.name, "mcp", 30, "31", self.root)
        for processes, sources in (([pet], ["pet"]), ([mcp], ["mcp"]), ([mcp, pet], ["mcp", "pet"])):
            with self.subTest(sources=sources), patch("memhub.updates._old_processes", return_value=processes), \
                    patch("memhub.updates._stop_old_pet", return_value=False) as stop, \
                    patch("addons.pet.desktop.manager.start_desktop") as start:
                result = cleanup_versions(self.paths)
                self.assertEqual(result["busy_sources"], sources)
                self.assertTrue(result["busy"])
                self.assertEqual("MCP" in result["message"], "mcp" in sources)
                self.assertEqual("桌宠" in result["message"], "pet" in sources)
                self.assertEqual(stop.call_args_list, [call(self.paths, pet)] if pet in processes else [])
                start.assert_not_called()

    def test_stop_uses_verified_instance_and_leaves_other_profiles_alone(self):
        from memhub.updates import _OldProcess, _stop_old_pet
        daemon = _OldProcess(self.old.name, "daemon", 20, "21", self.root)
        other = daemon._replace(root=self.root.parent / "other")
        with patch("addons.pet.daemon._birth", side_effect=["21", "21", None]), \
                patch("addons.pet.daemon.stop_daemon") as stop:
            self.assertFalse(_stop_old_pet(self.paths, other))
            self.assertTrue(_stop_old_pet(self.paths, daemon))
        stop.assert_called_once_with(self.root, expected=(20, "21"))


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".test-m4-")))
        cls.env = host_environment(cls.temp)
        # 每轮都编译当前三个入口和 Setup，避免旧预演包使迁移保护测试假通过。
        import shutil
        cls.build = ROOT / (cls.temp.name + "-build")
        cls.addClassCleanup(shutil.rmtree, cls.build, True)
        subprocess.run([PYTHON, *FLAGS, "tools/build_desktop.py", "--output-dir", cls.build],
                       cwd=ROOT, env=cls.env, check=True, timeout=600)
        cls.package = cls.build / "MemoBridge-portable.zip"
        cls.env.pop("MEMHUB_TEST_HOST")
        # 受控窗口替身只负责发出就绪信号。切换、超时、摘要和回退均由真实更新器执行。
        fixture = cls.temp / "Fixture.cs"
        fixture.write_text(r'''
using System;
using System.Threading;
class Fixture {
    static int Main(string[] args) {
        if (args.Length == 1 && args[0] == "--hold") { Console.ReadLine(); return 0; }
        int health = Array.IndexOf(args, "--health");
        if (health < 0) return 0;
        if (AppDomain.CurrentDomain.BaseDirectory.Contains(@"versions\v1.2.0\")) return 3;
        string snapshot = Environment.GetEnvironmentVariable("TEST_HEALTH_POINTER");
        if (snapshot != null) System.IO.File.Copy("active.json", snapshot);
        string received = Environment.GetEnvironmentVariable("TEST_HEALTH_ARGS");
        if (received != null) System.IO.File.WriteAllLines(received, args);
        using (var ready = EventWaitHandle.OpenExisting(@"Local\MemoBridge-Ready-" + args[health + 1])) {
            ready.Set();
            Thread.Sleep(800);
        }
        return 0;
    }
}''', encoding="utf-8")
        csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        subprocess.run([csc, "/nologo", fixture], cwd=cls.temp, env=cls.env, check=True)
        cls.window = (cls.temp / "Fixture.exe").read_bytes()

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.temp)))
        self.home = self.base / "忆桥 50%"
        self.user = self.base / "user"
        self.env = dict(self.env, LOCALAPPDATA=str(self.base))
        self.versions = self.home / "versions"
        self.active = self.home / "active.json"

    def execute(self, *args, code=0):
        result = subprocess.run(args, env=self.env, cwd=self.base, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, code, result.stderr[-1200:])
        return result

    def test_real_switch_recheck_and_automatic_rollback(self):
        self.home.mkdir()
        with zipfile.ZipFile(self.package) as z:
            z.extract("MemoBridgeUpdater.exe", self.home)
        sample(self.versions / "v1.0.0", "v1.0.0", self.window)
        self.active.write_text('{"active":"v1.0.0","previous":null}')
        stage = self.home / "staging" / ("a" * 32) / "versions" / "v1.1.0"
        digest = sample(stage, "v1.1.0", self.window)
        def update(folder, digest, code):
            self.execute(self.home / "MemoBridgeUpdater.exe", "--quiet", "--stage", folder,
                         "--version", folder.name, "--digest", digest, code=code)
            return json.loads(self.active.read_bytes())
        (stage / "hub.py").write_bytes(b"changed")
        self.assertEqual(update(stage, digest, 1)["active"], "v1.0.0")
        sample(stage, "v1.1.0", self.window)
        expected = dict(active="v1.1.0", previous="v1.0.0")
        self.assertEqual(update(stage, digest, 0), expected)
        broken = stage.with_name("v1.2.0")
        digest = sample(broken, "v1.2.0", self.window)
        # 进程正常创建但在发出就绪事件前退出，不能把 CreateProcess 成功视为更新成功。
        self.assertEqual(update(broken, digest, 1), expected)
        self.assertTrue((self.versions / "v1.0.0").exists())
        self.assertTrue(broken.is_dir())

    def test_retry_after_interrupted_move_verifies_orphan_and_confirms_health(self):
        with zipfile.ZipFile(self.package) as z:
            z.extract("MemoBridgeUpdater.exe", self.home)
        sample(self.versions / "v1.0.0", "v1.0.0", self.window)
        self.active.write_text('{"active":"v1.0.0","previous":null}')
        stage = self.home / "staging" / ("c" * 32) / "versions" / "v1.1.0"
        target = self.versions / stage.name
        digest = sample(stage, stage.name, self.window)
        stage.rename(target)
        sample(stage, stage.name, self.window)  # 用户重试，重新下载相同的版本
        cmd = [self.home / "MemoBridgeUpdater.exe", "--quiet", "--stage", stage,
               "--version", stage.name, "--digest", digest]
        (target / "hub.py").write_bytes(b"tampered")
        self.execute(*cmd, code=1)
        self.assertEqual((target / "hub.py").read_bytes(), b"tampered")
        self.assertEqual(json.loads(self.active.read_bytes())["active"], "v1.0.0")
        (target / "hub.py").write_bytes(b"# sample")
        meta = target / "MANIFEST.json"
        raw = meta.read_bytes()
        meta.write_bytes(raw + b" ")
        self.execute(*cmd, code=1)
        self.assertTrue(stage.exists())
        meta.write_bytes(raw)
        snapshot = self.base / "health.json"
        self.env["TEST_HEALTH_POINTER"] = str(snapshot)
        self.execute(*cmd)
        pending = json.loads(snapshot.read_bytes())
        self.assertTrue(pending["pending_health"])
        self.assertEqual(pending["previous"], "v1.0.0")
        self.assertEqual(json.loads(self.active.read_bytes()), dict(active=stage.name, previous="v1.0.0"))
        self.assertFalse(stage.exists())

    def test_restart_forwards_custom_local_app_data_and_tray(self):
        from tools.build_desktop import compile_exe

        self.home.mkdir()
        compile_exe(self.home, "MemoBridgeUpdater.exe", "Updater.cs")
        sample(self.versions / "v1.0.0", "v1.0.0", self.window)
        self.active.write_text('{"active":"v1.0.0","previous":null}')
        stage = self.home / "staging" / ("d" * 32) / "versions" / "v1.1.0"
        digest = sample(stage, stage.name, self.window)
        received = self.base / "received.txt"
        self.env["TEST_HEALTH_ARGS"] = str(received)
        args = ["--root", str(self.base / "资料 根"), "--local-app-data", str(self.base / "自定义 应用数据"),
                "--tray", "--no-pet"]
        self.execute(self.home / "MemoBridgeUpdater.exe", "--quiet", "--stage", stage,
                     "--version", stage.name, "--digest", digest, *args)
        launched = received.read_text("utf-8").splitlines()
        self.assertEqual(launched[:-2], args)
        self.assertEqual(launched[-2], "--health")
        self.assertRegex(launched[-1], r"^[0-9a-f]{32}$")
        self.assertEqual(json.loads(self.active.read_bytes()), dict(active=stage.name, previous="v1.0.0"))

    def test_interrupted_health_check_rolls_back_only_after_update_lock_released(self):
        with zipfile.ZipFile(self.package) as z:
            z.extract("MemoBridgeMcp.exe", self.home)
        sample(self.versions / "v1.0.0", "v1.0.0", self.window)
        # 只有上一个稳定版的小型运行时替身能真正启动。
        sample(self.versions / "v1.1.0", "v1.1.0", self.window, runtime=self.window)
        sample(self.versions / "v1.2.0", "v1.2.0", self.window)
        pending = dict(active="v1.2.0", previous="v1.1.0", pending_health=True)
        self.active.write_text(json.dumps(pending))
        with (self.home / ".update.lock").open("wb"):
            self.execute(self.home / "MemoBridgeMcp.exe")
            self.assertEqual(json.loads(self.active.read_bytes()), pending)
        self.execute(self.home / "MemoBridgeMcp.exe")
        self.assertEqual(json.loads(self.active.read_bytes()), dict(active="v1.1.0", previous=None))

    def test_pending_health_blocks_cleanup(self):
        for version in ("v1.0.0", "v1.1.0", "v1.2.0"):
            sample(self.versions / version, version, self.window)
        self.active.write_text(json.dumps(dict(active="v1.2.0", previous="v1.1.0", pending_health=True)))
        self.assertFalse(cleanup_versions(Runtime(self.versions / "v1.2.0", self.user, self.base))["removed"])
        self.assertTrue((self.versions / "v1.0.0").exists())

    def test_exclusive_active_cannot_fall_back_or_be_replaced_by_setup(self):
        with zipfile.ZipFile(self.package) as z:
            z.extract("MemoBridgeMcp.exe", self.home)
        old = self.versions / "v0.8.0"
        new = self.versions / "v0.9.0"
        sample(old, old.name, self.window, runtime=self.window)
        sample(new, new.name, self.window)
        path = new / "MANIFEST.json"
        doc = json.loads(path.read_bytes())
        for fields in (dict(data_schema_min=6, data_schema_max=6, requires_exclusive_upgrade=True),
                       dict(schema_version=6), dict(archive_schema_version=2),
                       dict(exclusive_migration=True), dict(requires_exclusive_upgrade=True)):
            path.write_text(json.dumps(dict(doc, **fields)), "utf-8")
            for pending in (False, True):
                with self.subTest(fields=fields, pending=pending):
                    before = dict(active=new.name, previous=old.name, pending_health=pending)
                    self.active.write_text(json.dumps(before), "utf-8")
                    result = self.execute(self.home / "MemoBridgeMcp.exe", code=1)
                    self.assertEqual(result.stdout, b"")
                    self.assertIn(b"EXCLUSIVE_MIGRATION", result.stderr)
                    self.assertEqual(json.loads(self.active.read_bytes()), before)
        result = self.execute(self.build / "MemoBridge-Setup.exe", "--extract", self.home, code=1)
        self.assertIn(b"EXCLUSIVE_MIGRATION", result.stderr)
        self.assertEqual(json.loads(self.active.read_bytes()), before)
        self.assertFalse((self.versions / VERSION).exists())

    def test_migration_marker_blocks_switch_and_health_rollback(self):
        with zipfile.ZipFile(self.package) as z:
            for entry in ("MemoBridgeUpdater.exe", "MemoBridgeMcp.exe"):
                z.extract(entry, self.home)
        old = self.versions / "v1.0.0"
        live = self.versions / "v1.1.0"
        sample(old, old.name, self.window, runtime=self.window)
        sample(live, live.name, self.window)
        before = dict(active=live.name, previous=old.name, pending_health=True)
        self.active.write_text(json.dumps(before), "utf-8")
        marker = self.user / "data/installation.json"
        marker.parent.mkdir(parents=True)
        marker.write_text('{"exclusive_migration":true}', "utf-8")
        stage = self.home / "staging" / ("e" * 32) / "versions" / "v1.2.1"
        digest = sample(stage, stage.name, self.window)
        for command in ([self.home / "MemoBridgeMcp.exe"],
                        [self.home / "MemoBridgeUpdater.exe", "--quiet", "--stage", stage,
                         "--version", stage.name, "--digest", digest]):
            result = self.execute(*command, "--root", self.user, code=1)
            self.assertIn(b"EXCLUSIVE_MIGRATION", result.stderr)
            self.assertEqual(json.loads(self.active.read_bytes()), before)
            self.assertTrue(stage.exists())

    def test_root_options_protect_pending_recovery_in_mcp_and_setup(self):
        with zipfile.ZipFile(self.package) as z:
            z.extract("MemoBridgeMcp.exe", self.home)
        sample(self.versions / "v1.0.0", "v1.0.0", self.window, runtime=self.window)
        sample(self.versions / "v1.1.0", "v1.1.0", self.window)
        pending = dict(active="v1.1.0", previous="v1.0.0", pending_health=True)
        local = self.base / "自定义 应用数据"
        marker = local / "MemHub/data/installation.json"
        marker.parent.mkdir(parents=True)
        marker.write_text('{"exclusive_migration":true}', "utf-8")
        mcp = self.home / "MemoBridgeMcp.exe"
        setup = self.build / "MemoBridge-Setup.exe"
        for cmd in ([mcp], [setup, "--extract", self.home]):
            for args in ([f"--local-app-data={local}"], ["--local-app-data", local],
                         [f"--root={local / 'MemHub'}"], ["--root", local / "MemHub"]):
                with self.subTest(command=cmd[0].name, args=args):
                    self.active.write_text(json.dumps(pending))
                    result = self.execute(*cmd, *args, code=1)
                    self.assertIn(b"EXCLUSIVE_MIGRATION", result.stderr)
                    self.assertEqual(json.loads(self.active.read_bytes()), pending)
        # Setup 无法推断之前由哪个自定义根发起健康检查，不能擅自恢复。
        result = self.execute(setup, f"--extract={self.home}", code=1)
        self.assertIn(b"DATA_ROOT_REQUIRED", result.stderr)
        self.assertEqual(json.loads(self.active.read_bytes()), pending)
        self.execute(mcp, "--local-app-data", code=1)
        self.assertEqual(json.loads(self.active.read_bytes()), pending)
        options = [f"--root={self.user}", f"--local-app-data={local}"]
        key = sha256(os.path.normcase(str(self.user)).encode()).hexdigest()
        for parent in (self.user.parent, local):
            mark = parent / "MemHub-Control" / (key + ".json")
            mark.parent.mkdir(exist_ok=True)
            mark.write_text('{"schema_version":6}', "utf-8")
            self.assertIn(b"EXCLUSIVE_MIGRATION", self.execute(mcp, *options, code=1).stderr)
            self.assertEqual(json.loads(self.active.read_bytes()), pending)
            mark.unlink()
        pending["pending_root"] = key
        self.active.write_text(json.dumps(pending))
        self.assertIn(b"DATA_ROOT_REQUIRED", self.execute(mcp, code=1).stderr)
        self.assertEqual(json.loads(self.active.read_bytes()), pending)
        # 显式根优先于 local 下的默认根；未停写时仍能走正常恢复。
        self.execute(mcp, *options)
        self.assertEqual(json.loads(self.active.read_bytes()), dict(active="v1.0.0", previous=None))

    def test_waits_for_console_exit_before_rechecking_schema(self):
        self.home.mkdir()
        with zipfile.ZipFile(self.package) as z:
            z.extract("MemoBridgeUpdater.exe", self.home)
        sample(self.versions / "v1.0.0", "v1.0.0", self.window)
        self.active.write_text('{"active":"v1.0.0","previous":null}')
        stage = self.home / "staging" / ("b" * 32) / "versions" / "v1.1.0"
        sample(stage, "v1.1.0", self.window)
        path = stage / "MANIFEST.json"
        raw = json.dumps(dict(json.loads(path.read_bytes()), data_schema_min=6, data_schema_max=6,
                              requires_exclusive_upgrade=True)).encode()
        path.write_bytes(raw)
        with subprocess.Popen([self.temp / "Fixture.exe", "--hold"], env=self.env, cwd=self.base,
                              stdin=subprocess.PIPE) as console:
            cmd = [self.home / "MemoBridgeUpdater.exe", "--wait", str(console.pid), "--quiet",
                   "--stage", stage, "--version", stage.name, "--digest", sha256(raw).hexdigest()]
            with subprocess.Popen(cmd, env=self.env, cwd=self.base, stderr=subprocess.PIPE) as child:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        child.wait(timeout=0.5)
                finally:
                    console.stdin.close()
                self.assertEqual(console.wait(timeout=10), 0)
                self.assertEqual(child.wait(timeout=10), 1)
                self.assertIn(b"EXCLUSIVE_MIGRATION", child.stderr.read())
        self.assertEqual(json.loads(self.active.read_bytes())["active"], "v1.0.0")
        self.assertTrue(stage.exists())

    def test_flat_upgrade_preserves_profile_and_legacy_runtime(self):
        self.home.mkdir()
        old = {"runtime/python.exe": b"old", "hub.py": b"old hub", "MemoBridge.exe": b"old window"}
        for name, data in old.items():
            target = self.home / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(data)
        (self.home / "MANIFEST.json").write_text(json.dumps(dict(
            version="v1.0.0", files={n: sha256(d).hexdigest() for n, d in old.items()})))
        note = self.base / "MemHub/data/notes"
        note.parent.mkdir(parents=True)
        note.write_bytes(b"private")
        self.execute(self.build / "MemoBridge-Setup.exe", "--extract", self.home)
        self.assertEqual(note.read_bytes(), b"private")
        self.assertEqual((self.home / "runtime/python.exe").read_bytes(), b"old")
        self.assertEqual(json.loads(self.active.read_bytes())["active"], VERSION)
        self.assertIn("MemoBridgeWindow.exe", manifest(self.versions / VERSION))
        self.assertNotEqual((self.home / "MemoBridge.exe").read_bytes(), b"old window")
        self.assertFalse(list(self.base.rglob("*.lnk")))

    def test_versioned_setup_and_missing_pointer_mcp_fallback(self):
        old = self.versions / "v0.9.0"
        sample(old, old.name, self.window)
        self.active.write_text('{"active":"v0.9.0","previous":null}')
        self.execute(self.build / "MemoBridge-Setup.exe", "--extract", self.home)
        self.assertTrue(old.is_dir())
        self.assertEqual(json.loads(self.active.read_bytes()), {"active": VERSION, "previous": old.name})
        # 用同一个包内运行时驱动二进制探针，缺失指针时仍须保留 stdin/stdout/stderr 与非零退出码。
        live = self.versions / VERSION
        (live / "hub.py").write_bytes(
            b"import sys;sys.stdout.buffer.write(sys.stdin.buffer.read());sys.stderr.buffer.write(b'ERR');sys.exit(42)")
        meta = live / "MANIFEST.json"
        doc = json.loads(meta.read_bytes())
        doc["files"]["hub.py"] = sha256((live / "hub.py").read_bytes()).hexdigest()
        meta.write_text(json.dumps(doc), encoding="utf8")
        (self.home / "previous.json").write_text(json.dumps(dict(previous=VERSION)))
        self.active.unlink()
        data = b"\xff\x00bytes\n"
        response = subprocess.run([self.home / "MemoBridgeMcp.exe"], cwd=self.base, env=self.env,
                                  input=data, capture_output=True, timeout=20)
        self.assertEqual((response.returncode, response.stdout), (42, data))
        self.assertTrue(response.stderr.endswith(b"ERR"))
        self.assertIn(VERSION.encode(), response.stderr)

    def test_new_setup_mcp_protocol_and_in_use_version_cleanup(self):
        import queue
        import threading
        from memhub.platforms import render_snippet
        self.execute(self.build / "MemoBridge-Setup.exe", "--extract", self.home)
        installed = self.versions / VERSION
        paths = Runtime(installed, self.user)
        import tomllib
        config = tomllib.loads(render_snippet({"id": "codex"}, root=paths)[1])["mcp_servers"]["capricornus_memobridge"]
        self.assertEqual(Path(config["command"]), self.home / "MemoBridgeMcp.exe")
        self.assertEqual(config["args"], ["--root", str(self.user), "--agent", "codex"])
        log = self.base / "errors"
        with log.open("wb") as stderr, subprocess.Popen(
                [config["command"], *config["args"]], env=self.env, cwd=self.base,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr) as peer:
            lines = queue.Queue()
            def read():
                for line in peer.stdout:
                    lines.put(line)
                lines.put(None)
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            def send(data, request_id):
                peer.stdin.write(data)
                peer.stdin.flush()
                line = lines.get(timeout=30)
                self.assertTrue(line and line.startswith(b"{") and line.endswith(b"\n"), log.read_bytes()[-1500:])
                obj = json.loads(line)
                self.assertEqual((obj["id"], obj["jsonrpc"]), (request_id, "2.0"))
                return obj["result"]
            try:
                init = send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                                  clientInfo=dict(name="m4", version="1")), 1)
                self.assertEqual(init["protocolVersion"], "2025-11-25")
                tools = send(frame("notifications/initialized") + frame("tools/list", 2), 2)
                self.assertIn("memory_meta", [item["name"] for item in tools["tools"]])
                for v in ("v9.8.0", "v9.9.0"):
                    sample(self.versions / v, v, self.window)
                current = Runtime(self.versions / "v9.9.0", self.user, self.base)
                self.active.write_text('{"active":"v9.9.0","previous":"v9.8.0"}')
                result = cleanup_versions(current)
                self.assertTrue(result["busy"], result)
                self.assertTrue(installed.exists())
                self.assertFalse(send(frame("tools/call", 3, name="memory_meta", arguments={}), 3)["isError"])
            finally:
                peer.stdin.close()
                peer.wait(timeout=30)
                reader.join(timeout=5)
            self.assertEqual(peer.returncode, 0, log.read_bytes()[-1500:])
            self.assertIsNone(lines.get(timeout=1), "stdout 出现协议帧外字节")
        self.assertEqual(cleanup_versions(current)["removed"], [VERSION])
        self.assertCountEqual([d.name for d in self.versions.iterdir()], ["v9.8.0", "v9.9.0"])

    def test_old_version_with_local_files_or_lock_is_kept(self):
        for v in ("v1.0.0", "v1.1.0", "v1.2.0", "v1.3.0"):
            sample(self.versions / v, v, self.window)
        modified = self.versions / "v1.0.0/notes"
        modified.write_bytes(b"mine")
        self.active.write_text('{"active":"v1.3.0","previous":"v1.2.0"}')
        current = Runtime(self.versions / "v1.3.0", self.user, self.base)
        locked = self.versions / "v1.1.0/hub.py"
        with locked.open("rb"):
            self.assertTrue(cleanup_versions(current)["busy"])
            self.assertTrue(locked.is_file())
        self.active.write_text('{"active":"v1.3.0","previous":".."}')
        self.assertFalse(cleanup_versions(current)["removed"])
        self.active.write_text('{"active":"v1.3.0","previous":"v1.2.0"}')
        self.assertEqual(cleanup_versions(current)["removed"], ["v1.1.0"])
        self.assertEqual(modified.read_bytes(), b"mine")

