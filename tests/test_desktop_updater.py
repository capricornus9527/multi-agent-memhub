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
from memhub.db import SCHEMA_VERSION
from memhub.updates import cleanup_versions
from memhub.version import VERSION
from tests import host_environment
from tests.common import FLAGS, PYTHON, ROOT, HubCase
from tests.test_mcp import frame


def manifest(folder):
    doc = json.loads((folder / "MANIFEST.json").read_bytes())
    return doc["files"]


def sample(folder, version, window, *, runtime=b"fixture", schema=SCHEMA_VERSION):
    folder.mkdir(parents=True, exist_ok=True)
    files = {}
    for name, data in {"hub.py": b"# sample", "runtime/python.exe": runtime,
                       "MemoBridgeWindow.exe": window}.items():
        target = folder / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(data)
        files[name] = sha256(data).hexdigest()
    raw = json.dumps(dict(version=version, channel="stable", schema_version=schema, archive_schema_version=1,
                          data_schema_min=schema, data_schema_max=schema,
                          requires_exclusive_upgrade=schema != 5, files=files)).encode()
    (folder / "MANIFEST.json").write_bytes(raw)
    return sha256(raw).hexdigest()


class WindowPreferenceTests(unittest.TestCase):
    def test_compiled_host_reads_current_close_behavior_and_tolerates_invalid_json(self):
        from tools.build_desktop import CORE, CSC, FORMS, SDK_PATH, WINDOW, compile_exe, extract_sdk

        sdk = SDK_PATH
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


def custom_pet(archive_path, data):
    """用随包素材制作可被真实 CLI 和管理台发现的自用角色。"""
    custom = data / "custom_packs/mine"
    custom.mkdir(parents=True)
    with zipfile.ZipFile(archive_path) as archive:
        for name in archive.namelist():
            if name.startswith("addons/pet/packs/default/generic/"):
                content = archive.read(name)
                if name.endswith("pack.json"):
                    content = json.dumps(dict(json.loads(content), id="mine")).encode()
                (custom / Path(name).name).write_bytes(content)


def publish_pet_fixture(root, version, *, extra=None, **bounds):
    from tests.test_pet_lifecycle import package
    from tools.release_check import contract

    tag = "pet-" + version
    folder = root / tag
    folder.mkdir()
    payload = package(folder / "MemoBridge-pet.zip", version, extra=extra, **bounds)
    digest = sha256(payload.read_bytes()).hexdigest()
    with zipfile.ZipFile(payload) as archive:
        manifest = sha256(archive.read("MANIFEST.json")).hexdigest()
    build = json.dumps(dict(product="MemoBridge", component="pet", version=version, release_tag=tag,
                            channel="stable", pet_component=dict(contract(), **bounds),
                            outputs={payload.name: digest, "MANIFEST.json": manifest})).encode()
    (folder / "BUILD.json").write_bytes(build)
    (folder / "SHA256SUMS.txt").write_bytes(
        f"{digest}  {payload.name}\n{sha256(build).hexdigest()}  BUILD.json\n".encode())
    return payload


# 在嵌入解释器中只注入隔离 HTTP 传输，真实管理台、发现、下载、切换、验活路径不替换。
EMBEDDED_WEB = """
from email.message import Message
from functools import partial
from io import BytesIO
import json, os
from pathlib import Path
from memhub import cli, pet_install, updates

class Official:
    def open(self, req, timeout):
        rows, files = [], {}
        for folder in Path(os.environ["TEST_PET_RELEASES"]).glob("pet-v*"):
            assets = []
            for file in folder.iterdir():
                url = updates._DOWNLOAD + folder.name + "/" + file.name
                assets.append(dict(name=file.name, browser_download_url=url))
                files[url] = file
            rows.append(dict(tag_name=folder.name, draft=False, prerelease=False, assets=assets,
                             published_at="2026-12-29T00:00:00Z"))
        if req.full_url == updates._API + "?per_page=100&page=1":
            body = json.dumps(rows).encode()
        else:
            body = files[req.full_url].read_bytes()
        response = BytesIO(body)
        response.status, response.headers = 200, Message()
        response.headers["Content-Length"] = str(len(body))
        return response

pet_install.manage = partial(pet_install.manage, opener=Official())
raise SystemExit(cli.main())
"""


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
        subprocess.run([PYTHON, *FLAGS, "tools/build_desktop.py", "--write-checksums", cls.build],
                       cwd=ROOT, env=cls.env, check=True, timeout=120)
        cls.package = cls.build / "MemoBridge-portable.zip"
        from tools import build_pet
        cls.pet_build = cls.temp / "pet-release"
        build_pet.build_pet(cls.pet_build)
        cls.pet_zip = cls.pet_build / build_pet.PET_ARCHIVE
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

    def test_pet_core_upgrade_recovery_and_patch_reuse(self):
        """真实 Updater + 嵌入解释器；相邻版本用同批运行时生成，窗口仅替代就绪信号。"""
        from memhub import updates
        from tools import build_desktop as builder

        self.assertEqual(updates.CURRENT, VERSION)
        old = self.versions / "v1.4.3"
        slot = self.home / "components/pet"
        from tests.test_pet_lifecycle import package
        with zipfile.ZipFile(self.package) as archive:
            for name in builder.ENTRIES:
                archive.extract(name, self.home)

        def prepare(folder, builtin=False):
            # 不改发行包。替换模拟版本号时同步更新 unchecked-hash pyc 和内层清单。
            if folder.name != VERSION:
                with zipfile.ZipFile(self.package) as archive:
                    for name in archive.namelist():
                        if name.startswith(builder.PREFIX):
                            dest = folder / name.removeprefix(builder.PREFIX)
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(archive.read(name))
            meta = folder / "MANIFEST.json"
            doc = json.loads(meta.read_bytes())
            files = doc["files"]

            def replace(name, content):
                (folder / name).write_bytes(content)
                files[name] = sha256(content).hexdigest()

            if builtin:
                doc.pop("component")
                with zipfile.ZipFile(self.pet_zip) as archive:
                    payload = json.loads(archive.read("MANIFEST.json"))["files"]
                    archive.extractall(folder, members=payload)
                    files.update(payload)
                # 相邻版本由同批代码模拟。旧内置版随旧核心发行，使用该核心的兼容下限。
                declaration = "addons/pet/version.py"
                replace(declaration, (folder / declaration).read_bytes().replace(
                    b'CORE_MIN = "v1.4.4"', f'CORE_MIN = "{folder.name}"'.encode()))
            doc["version"] = folder.name
            module = "memhub/version.py"
            code = (folder / module).read_bytes().replace(VERSION.encode(), folder.name.encode())
            replace(module, code)
            replace(*builder.bytecode(module, code))
            replace(builder.WINDOW, self.window)
            meta.write_text(json.dumps(doc), "utf-8")
            return sha256(meta.read_bytes()).hexdigest()

        def active():
            return self.versions / json.loads(self.active.read_bytes())["active"]

        def cli(*args):
            core = active()
            result = self.execute(core / "runtime/python.exe", *FLAGS, core / "hub.py", "--root", self.user,
                                  "--json", *args)
            return json.loads(result.stdout)

        def check(tag, mode, enabled):
            self.assertEqual(active().name, tag)
            result = self.execute(active() / "runtime/python.exe", *FLAGS, "-c",
                                  "import json,sys;from memhub.config import pet_component_status;"
                                  "print(json.dumps(pet_component_status(sys.argv[1])))", self.user)
            status = json.loads(result.stdout)
            self.assertEqual((status["core_version"], status["mode"], status["enabled"], status["saved_enabled"]),
                             (tag, mode, enabled, True))
            self.assertEqual({p: p.read_bytes() for p in saved}, saved)
            self.assertEqual(cli("preflight")["state"], baseline)
            if enabled:
                packs = cli("pet", "packs")
                self.assertEqual(packs["gpt"]["source"], "builtin")
                self.assertEqual(packs["mine"]["source"], "custom")
                self.assertIn("characters", cli("pet", "status"))
            if mode == "component":
                self.assertEqual(status["component_version"], "v1.0.1")

        def upgrade(stage, digest):
            self.execute(self.home / "MemoBridgeUpdater.exe", "--quiet", "--root", self.user,
                         "--stage", stage, "--version", stage.name, "--digest", digest)

        prepare(old, builtin=True)
        self.active.write_text(json.dumps(dict(active=old.name, previous=None)))
        cli("init")
        baseline = cli("preflight")["state"]
        data = self.user / "data/pet"
        custom_pet(self.pet_zip, data)
        for path, contents in ((data / "enabled", b"1"), (data / "custom_bg/desk.png", b"personal"),
                               (data / "config.json", b'{"sound_enabled":true}')):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
        saved = {p: p.read_bytes() for p in data.rglob("*") if p.is_file()}
        check(old.name, "builtin", True)
        work = self.home / "staging" / ("a" * 32)
        staged = updates._unpack(self.package, work, old.name, version=VERSION, progress=lambda phase: None)
        stage = Path(staged["stage"])
        digest = prepare(stage)
        snapshot = self.base / "pending.json"
        self.env["TEST_HEALTH_POINTER"] = str(snapshot)
        upgrade(stage, digest)
        self.env.pop("TEST_HEALTH_POINTER")
        check(VERSION, "absent", False)
        self.assertFalse(slot.exists() or (active() / "addons").exists())
        pet_zip = package(self.base / "v1.0.1.zip", "v1.0.1", extra={"addons/pet/new.py": b"# new"})
        install = self.execute(active() / "runtime/python.exe", *FLAGS, "-c",
                               "import sys,json;from memhub import config,pet_install;"
                               "print(json.dumps(pet_install.manage(config.runtime(sys.argv[1]),"
                               "'install_local',path=sys.argv[2])))", self.user, pet_zip)
        self.assertEqual(json.loads(install.stdout)["component_version"], "v1.0.1")
        check(VERSION, "component", True)
        before = {p: sha256(p.read_bytes()).digest() for p in slot.rglob("*") if p.is_file()}

        major_minor, number = VERSION.rsplit(".", 1)
        patch = self.home / "staging" / ("b" * 32) / "versions" / f"{major_minor}.{int(number) + 1}"
        patch_snapshot = self.base / "patch-pending.json"
        self.env["TEST_HEALTH_POINTER"] = str(patch_snapshot)
        upgrade(patch, prepare(patch))
        self.env.pop("TEST_HEALTH_POINTER")
        check(patch.name, "component", True)
        self.assertEqual({p: sha256(p.read_bytes()).digest() for p in slot.rglob("*") if p.is_file()}, before)

        # 重放每次确认前的真实指针，稳定入口先回退补丁，再恢复内置桌宠优先的旧核心。
        for pending, target, mode in ((patch_snapshot, VERSION, "component"), (snapshot, old.name, "builtin")):
            self.assertTrue(json.loads(pending.read_bytes())["pending_health"])
            self.active.write_bytes(pending.read_bytes())
            self.execute(self.home / "MemoBridgeMcp.exe", "--root", self.user, "--help")
            check(target, mode, True)
        upgrade(stage, digest)
        check(VERSION, "component", True)
        self.assertEqual({p: sha256(p.read_bytes()).digest() for p in slot.rglob("*") if p.is_file()}, before)

    def test_split_embedded_pet(self):
        from tests.test_interfaces import request

        # 与构建一样使用干净解释器，避免测试进程已驻留的字符串改变 marshal 引用编码。
        result = subprocess.run([PYTHON, *FLAGS, "tools/audit_desktop.py", "--folder", self.build],
                                cwd=ROOT, env=host_environment(self.base), capture_output=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr[-1000:])
        audit = json.loads(result.stdout)
        expected = {"MemoBridge-portable.zip", "MemoBridge-Setup.exe",
                    "BUILD.json", "MANIFEST.json", "SHA256SUMS.txt"}
        self.assertEqual({file.name for file in self.build.iterdir()}, expected)
        sums = (self.build / "SHA256SUMS.txt").read_text("ascii").splitlines()
        self.assertEqual(set(sums), {sha256((self.build / name).read_bytes()).hexdigest() + "  " + name
                                     for name in expected - {"SHA256SUMS.txt"}})
        self.assertEqual(audit["version"], VERSION)
        self.assertEqual(audit["changed"], [])
        self.assertNotIn("pet_component", json.loads((self.build / "BUILD.json").read_bytes()))
        self.assertEqual({p.name for p in self.pet_build.iterdir()},
                         {"MemoBridge-pet.zip", "BUILD.json", "SHA256SUMS.txt"})
        with zipfile.ZipFile(self.package) as archive:
            archive.extractall(self.home)
        core = self.versions / VERSION
        self.assertFalse((core / "addons").exists())
        self.assertEqual(json.loads((core / "MANIFEST.json").read_bytes())["component"], "core")
        # 嵌入版有自己的 ROOT。仅在其隔离夹具下模拟用户目录和宿主，退出后复核核心实物。
        with tempfile.TemporaryDirectory(dir=core, prefix=".test-host-") as host:
            prefix = Path(host).name.replace(".test-host-", ".test-") + "-"
            with tempfile.TemporaryDirectory(dir=core, prefix=prefix) as sandbox:
                user = Path(sandbox) / "repo/user"
                user.mkdir(parents=True)
                env = dict(host_environment(host), MEMHUB_TEST_ROOT=str(user), PYTHONPATH=str(ROOT))
                self.check_embedded(core, user, env, request)
        files = manifest(core)
        self.assertEqual({p.relative_to(core).as_posix(): sha256(p.read_bytes()).hexdigest()
                          for p in core.rglob("*") if p.is_file() and p != core / "MANIFEST.json"}, files)
        # 重装会触发 Layout.Verify(full=true)，组件必须在校验边界外且保留下来。
        self.execute(self.build / "MemoBridge-Setup.exe", "--extract", self.home)
        self.assertTrue((self.home / "components/pet/versions/v1.0.0/addons/pet/cli.py").is_file())

    def check_embedded(self, core, user, env, request):
        import shutil
        import time
        python = [core / "runtime/python.exe", *FLAGS]
        options = ["--isolated", "--root", user, "--json"]
        hub = [*python, core / "hub.py", *options]

        def run(*args, code=0):
            proc = subprocess.run(args, cwd=user, env=env, capture_output=True, timeout=60)
            self.assertEqual(proc.returncode, code, (proc.stderr or proc.stdout)[-1200:].decode("utf-8", "replace"))
            if code == 0:
                self.assertFalse(proc.stderr, proc.stderr[-500:])
            return json.loads(proc.stderr if code else proc.stdout)

        def pet(*args, **kwargs):
            return run(*hub, "pet", *args, **kwargs)

        self.assertEqual(run(*hub, "preflight")["state"], "empty")
        self.assertEqual(pet("status", code=2)["error"]["code"], "NOT_FOUND")
        run(*hub, "init")
        releases = user.parent / "releases"
        from addons.pet.version import VERSION as pet_version
        if pet_version == "v1.0.0":
            shutil.copytree(self.pet_build, releases / "pet-v1.0.0")
        else:
            # 日后单独提升桌宠版本时，仍按首发版本重放本场景。
            releases.mkdir()
            publish_pet_fixture(releases, "v1.0.0")
        with subprocess.Popen([*python, "-c", EMBEDDED_WEB, *options, "web"], cwd=user,
                              env=dict(env, TEST_PET_RELEASES=str(releases)), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as server:
            try:
                url = server.stdout.readline().decode().strip()
                self.assertTrue(url, server.poll())
                status, headers, _ = request(url)
                self.assertEqual(status, 303)
                auth = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
                def get(target):
                    status, _, raw = request(url, headers=auth, target=target, timeout=20)
                    self.assertEqual(status, 200, raw[:300])
                    return json.loads(raw)["data"]
                from urllib.parse import urlsplit
                initial = get("/api/overview")
                self.assertFalse(initial["pet_installed"])
                self.assertEqual(get("/api/pet"), initial["pet_component"])
                headers = {**auth, "Origin": "http://" + urlsplit(url).netloc, "Content-Type": "application/json",
                           "X-MemHub-CSRF": initial["csrf_token"]}

                def change(action, *, expected=200, **options):
                    body = json.dumps(dict(action=action, confirm=True, **options)).encode()
                    status, _, raw = request(url, target="/api/pet/component", method="POST", body=body,
                                             headers=headers, timeout=90)
                    self.assertEqual(status, expected, raw[:500])
                    if expected != 200:
                        return json.loads(raw)["error"]
                    result = json.loads(raw)["data"]
                    self.assertEqual(get("/api/pet/component"), result)
                    self.assertEqual(get("/api/overview")["pet_component"], result)
                    return result

                slot = self.home / "components/pet"
                component = slot / "versions/v1.0.0"
                data = user / "data/pet"
                custom_pet(self.pet_zip, data)
                (data / "enabled").touch()
                (data / "config.json").write_text(json.dumps(dict(sound_enabled=True, permissions={"sample": True})))
                (data / "custom_bg").mkdir()
                (data / "custom_bg/keep").write_bytes(b"keep")
                local = releases / "pet-v1.0.0/MemoBridge-pet.zip"
                saved = {p: p.read_bytes() for p in data.rglob("*") if p.is_file()}
                first = change("install_online", version="v1.0.0")
                self.assertEqual((first["core_version"], first["component_version"]), (VERSION, "v1.0.0"))
                self.assertEqual(first["verification"]["source"], "official_release")
                self.assertTrue(first["enabled"] and not first["restart_required"])
                self.assertEqual(get("/api/pet")["packs"]["mine"]["source"], "custom")
                self.assertEqual(len(get("/api/pet/providers")["providers"]), 4)
                newer = publish_pet_fixture(releases, "v1.0.1", extra={"addons/pet/new.py": b"# new"})
                publish_pet_fixture(releases, "v2.0.0", core_min="v1.5.0")
                found = change("check")
                self.assertTrue(found["update_available"])
                self.assertEqual(found["latest_version"], "v1.0.1")
                self.assertEqual(found["latest_incompatible"]["version"], "v2.0.0")
                # 另一资料根的两个前台入口均持有活跃租约。停止或卸载不能跨根。
                other = user / "second"
                alternate = other / "data/pet"
                alternate.mkdir(parents=True)
                (alternate / "enabled").touch()
                (alternate / "config.json").write_text('{"permissions":{"sample":true}}')
                for kind in ("daemon", "desktop"):
                    command = [*python, core / "hub.py", "--isolated", "--root", other, "--json", "pet", kind, "run"]
                    with subprocess.Popen(command, env=dict(env, MEMHUB_TEST_ROOT=str(other)), cwd=other,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                        try:
                            ticket = alternate / (kind + ".pid")
                            deadline = time.monotonic() + 25
                            while child.poll() is None and time.monotonic() < deadline:
                                try:
                                    if json.loads(ticket.read_bytes())["phase"] == "running":
                                        break
                                except (FileNotFoundError, PermissionError):
                                    pass
                                time.sleep(0.05)
                            else:
                                self.fail("前台桌宠没有登记运行状态")
                            for action, params in (("uninstall", {}), ("install_local", {"path": str(newer)})):
                                error = change(action, expected=503, **params)
                                self.assertIn("其他资料目录", error["message"])
                                self.assertIsNone(child.poll())
                        finally:
                            if child.poll() is None:
                                child.terminate()
                            child.communicate(timeout=10)
                from tests.test_pet_lifecycle import package
                failed = package(user.parent / "failed.zip", "v1.0.1",
                                 extra={"addons/pet/cli.py": b"raise RuntimeError()"})
                try:
                    self.assertTrue(pet("desktop", "start")["running"])
                    self.assertTrue(pet("daemon", "status")["running"])
                    failure = change("install_local", path=str(failed), expected=409)
                    self.assertEqual(failure["code"], "PET_HEALTH")
                    self.assertIn("已恢复原桌宠进程", failure["message"])
                    self.assertEqual(get("/api/pet/component")["component_version"], "v1.0.0")
                    for kind in ("desktop", "daemon"):
                        self.assertTrue(pet(kind, "status")["running"])
                    with (component / "addons/pet/web_stage.css").open("rb"):
                        self.assertEqual(change("uninstall", expected=503)["code"], "PET_BUSY")
                    for kind in ("desktop", "daemon"):
                        self.assertTrue(pet(kind, "status")["running"])
                    updated = change("install_online", version="v1.0.1")
                    self.assertEqual(updated["component_version"], "v1.0.1")
                    self.assertFalse(updated["update_available"])
                    self.assertEqual(updated["latest_incompatible"]["core_min"], "v1.5.0")
                    self.assertEqual((slot / "versions/v1.0.1/addons/pet/new.py").read_bytes(), b"# new")
                    self.assertTrue(get("/api/pet")["restart_required"])
                    self.assertFalse(pet("desktop", "status")["running"])
                    self.assertFalse(pet("daemon", "status")["running"])
                finally:
                    for kind in ("desktop", "daemon"):
                        pet(kind, "stop")
                publish_pet_fixture(releases, "v1.0.2")
                current = change("install_online", version="v1.0.2")
                self.assertEqual((current["core_version"], current["component_version"]), (VERSION, "v1.0.2"))
                pointer = (slot / "active.json").read_bytes()
                bad = publish_pet_fixture(releases, "v1.0.3", extra={"addons/pet/cli.py": b"raise RuntimeError()"})
                self.assertEqual(change("install_online", version="v1.0.3", expected=409)["code"], "PET_HEALTH")
                self.assertEqual((slot / "active.json").read_bytes(), pointer)
                self.assertEqual(get("/api/pet/component")["component_version"], "v1.0.2")
                self.assertFalse((slot / "versions/v1.0.3").exists())
                self.assertEqual(pet("packs")["mine"]["source"], "custom")
                bad.parent.rename(user.parent / "withdrawn")
                absent = change("uninstall")
                self.assertFalse(absent["enabled"] or absent["installed"])
                self.assertTrue(absent["saved_enabled"])
                self.assertEqual(get("/api/pet"), absent)
                self.assertFalse(slot.exists())
                self.assertEqual({p: p.read_bytes() for p in saved}, saved)
                reinstalled = change("install_online")
                self.assertTrue(reinstalled["enabled"] and reinstalled["saved_enabled"])
                self.assertEqual(reinstalled["component_version"], "v1.0.2")
                self.assertEqual(pet("packs")["mine"]["source"], "custom")
                self.assertEqual({p: p.read_bytes() for p in saved}, saved)
                # 恢复 Web 进程最初加载的版本，继续验证离线安装和损坏后的卸载。
                self.assertEqual(change("uninstall")["state"], "absent")
                self.assertTrue(change("install_local", path=str(local))["enabled"])
                restored = get("/api/pet")
                self.assertTrue(restored["config"]["sound_enabled"])
                self.assertEqual(restored["packs"]["mine"]["source"], "custom")
                # 真实在运行的 PID，破坏正文及三种指针后仍可安全卸载；不导入损坏代码。
                started = pet("daemon", "start")
                import _winapi
                handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, started["pid"])
                try:
                    (component / "addons/pet/web_player.js").write_bytes(b"altered")
                    self.assertEqual(request(url, headers=auth, target="/api/pet/stage.js")[0], 409)
                    for name in ("active", "pending", "previous"):
                        (slot / (name + ".json")).write_bytes(b"{")
                    self.assertEqual(change("uninstall")["state"], "absent")
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 3000), 0)
                finally:
                    _winapi.CloseHandle(handle)
                self.assertTrue(change("install_local", path=str(local))["enabled"])
                self.assertEqual({p: p.read_bytes() for p in saved}, saved)
            finally:
                server.terminate()
                _, errors = server.communicate(timeout=10)
                self.assertFalse(errors, errors[-500:])

        self.assertIn("characters", pet("status"))
        self.assertEqual(set(pet("packs")), {"generic", "gpt", "gemini", "claude", "deepseek", "mine"})
        info = run(*python, "-c", """
import json, os, sys
from pathlib import Path
from memhub.config import ensure_pet_importable
base = ensure_pet_importable()
import _common, addons.pet
from addons.pet.packs import resolve_studio_asset, custom_bg_dir
from addons.pet.protocol import set_enabled, update_config
user = Path(os.environ["MEMHUB_TEST_ROOT"])
set_enabled(user, True)
update_config(user, {"providers_file": "data/pet/legacy.json", "permissions": {"sample": True, "sessions": True, "session_sources": ["codex", "workbuddy", "qoder_cn"]}})
print(json.dumps([sys.flags.isolated, str(base), str(Path(_common.__file__).parent),
                  str(resolve_studio_asset(user, "day")), str(custom_bg_dir(user))]))
""")
        assets = component / "addons/pet"
        self.assertEqual(info, [1, str(component), str(assets / "providers"),
                                str(assets / "assets/studio/studio_day.webp"), str(user / "data/pet/custom_bg")])
        try:
            for kind in ("daemon", "desktop"):
                started = pet(kind, "start")
                self.assertTrue(started["running"])
                self.assertEqual(pet(kind, "status")["pid"], started["pid"])
        finally:
            try:
                self.assertFalse(pet("desktop", "stop")["running"])
            finally:
                self.assertFalse(pet("daemon", "stop")["running"])
        data = user / "data/pet"
        sessions = data / "codex_sessions"
        sessions.mkdir(exist_ok=True)
        now = int(time.time())
        rows = [dict(type="session_meta", payload=dict(id="split")),
                dict(type="event_msg", timestamp=now - 2, payload=dict(type="task_started", turn_id="test"))]
        (sessions / "rollout-split.jsonl").write_text("\n".join(map(json.dumps, rows)))
        import sqlite3
        from contextlib import closing
        cockpit = data / "cockpit"
        cockpit.mkdir(exist_ok=True)
        with closing(sqlite3.connect(cockpit / "antigravity_accounts.sqlite")) as db:
            db.execute("CREATE TABLE account_index_state(singleton, state)")
            db.execute("CREATE TABLE summaries(source, account_id, created_at)")
            db.execute("INSERT INTO summaries VALUES (0, 'fixture', 123)")
            db.execute("INSERT INTO account_index_state VALUES (1, ?)", (json.dumps(dict(current_id="fixture", source=0)),))
            db.commit()
        with closing(sqlite3.connect(cockpit / "platform-quota-history-v1.sqlite")) as db:
            db.execute("CREATE TABLE quota_observations(platform,account_id,account_created_at,"
                       "metric,observed_at,remaining,reset_at)")
            db.execute("INSERT INTO quota_observations VALUES ('antigravity','fixture',123,'gemini-5h',?,62,?)",
                       ((now - 60) * 1000, (now + 300) * 1000))
            db.commit()
        self.assertEqual(pet("provider", "test", "antigravity")["items"][0]["remaining_percent"], 62)
        project = data / "workbuddy/projects/fixture"
        project.mkdir(parents=True, exist_ok=True)
        (project / "split.jsonl").write_text(json.dumps(dict(type="reasoning", sessionId="wb-split",
            conversationRequestId="wb-turn", requestModelId="auto", timestamp=now * 1000)))
        wb = pet("provider", "test", "workbuddy", "--mode", "status")
        self.assertEqual(wb["runs"][0]["run_id"], "wb-turn")
        qoder = data / "qoder_cn/AppData"
        qoder.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(qoder / "main.sqlite")) as db:
            db.execute("CREATE TABLE chat_sessions(session_id,model,deleted_at)")
            db.execute("CREATE TABLE chat_session_messages(session_id,turn_id,status,updated_at,"
                       "role,sequence,turn_credits,payload_json)")
            db.execute("CREATE TABLE chat_session_active_turns(session_id,turn_id,observed_at)")
            db.execute("INSERT INTO chat_sessions VALUES ('split','qwen-plus',NULL)")
            db.execute("INSERT INTO chat_session_messages VALUES ('split','r1','completed',?,'assistant',1,3.5,'{}')",
                       (now * 1000,))
            db.commit()
        self.assertEqual(pet("provider", "test", "qoder_cn")["items"][0]["text"], "3.5 积分")
        registry = data / "legacy.json"
        old = self.versions / "v1.4.2"
        stale = old / "addons/pet/providers/codex_cli.py"
        stale.parent.mkdir(parents=True)
        stale.write_text("raise SystemExit(99)")
        for exe, script in ((None, None), ("{python}", "{repo}/addons/pet/providers/codex_cli.py"),
                            (str(old / "runtime/python.exe"), str(stale)),
                            ("{python}", "-m")):
            if script:
                entry = [script, "addons.pet.providers.codex_cli"] if script == "-m" else [script]
                cmd = [exe, *entry, "--mode", "status", "--sessions-dir", "{root}/data/pet/codex_sessions"]
                registry.write_text(json.dumps({"codex": {"status_cmd": cmd}}))
            result = pet("provider", "test", "codex", "--mode", "status")
            self.assertTrue(result["ok"], (script, result))
            self.assertEqual(result["runs"][0]["session_id"], "split")
        for script in ("{repo}/addons/pet/providers/../codex_cli.py", "{repo}/addons/pet/providers/unknown.py",
                       str(user / "versions/v1.4.3/addons/pet/providers/codex_cli.py")):
            registry.write_text(json.dumps({"codex": {"status_cmd": ["{python}", script]}}))
            self.assertTrue(pet("provider", "list")["errors"])

    def test_real_switch_recheck_and_automatic_rollback(self):
        self.home.mkdir()
        with zipfile.ZipFile(self.package) as z:
            z.extract("MemoBridgeUpdater.exe", self.home)
        sentinel = self.home / "components/pet/active.json"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"unchanged")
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
        self.assertEqual(sentinel.read_bytes(), b"unchanged")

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
        future = SCHEMA_VERSION + 1
        for fields in (dict(data_schema_min=future, data_schema_max=future, requires_exclusive_upgrade=True),
                       dict(schema_version=future), dict(archive_schema_version=2),
                       dict(exclusive_migration=True), dict(requires_exclusive_upgrade=False)):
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
            mark.write_text(json.dumps(dict(schema_version=SCHEMA_VERSION + 1)), "utf-8")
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
        raw = json.dumps(dict(json.loads(path.read_bytes()), data_schema_min=SCHEMA_VERSION + 1,
                              data_schema_max=SCHEMA_VERSION + 1,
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
        from tests.test_v145_batch8_rc import extract_old

        # 用冻结旧源码写真实 v5 数据。安装目录用上一版清单夹具，升级由本轮 Setup 完成。
        legacy = self.base / "legacy"
        extract_old(legacy)
        saved = json.loads(self.execute(PYTHON, *FLAGS, legacy / "hub.py", "--root", self.user, "--json",
                                        "record", "--scope", "工程", "--kind", "fact", "--title", "旧版",
                                        "--body", "切换前保留", "--actor", "用户").stdout)
        old = self.versions / "v1.4.4"
        sample(old, old.name, self.window, schema=5)
        self.active.write_text(json.dumps(dict(active=old.name, previous=None)))
        self.execute(self.build / "MemoBridge-Setup.exe", "--extract", self.home)
        self.assertTrue(old.is_dir())
        self.assertEqual(json.loads(self.active.read_bytes()), {"active": VERSION, "previous": old.name})
        live = self.versions / VERSION
        cli = [live / "runtime/python.exe", *FLAGS, live / "hub.py", "--root", self.user, "--json"]
        self.assertEqual(json.loads(self.execute(*cli, "preflight").stdout)["database_version"], 5)
        self.execute(*cli, "init")
        self.assertEqual(json.loads(self.execute(*cli, "preflight").stdout)["database_version"], SCHEMA_VERSION)
        item, = json.loads(self.execute(*cli, "timeline", "--mid", saved["mid"]).stdout)["items"]
        self.assertEqual((item["body"], item["vuid"]), ("切换前保留", saved["vuid"]))
        self.execute(*cli, "record", "--scope", "工程", "--kind", "fact", "--title", "新版",
                     "--body", "切换后新增", "--actor", "用户")
        # Setup 可识别上一代安装，实际数据切换后入口不得退回 v5。
        previous = self.home / "previous.json"
        previous.write_text(json.dumps(dict(previous=old.name)))
        self.active.unlink()
        blocked = self.execute(self.home / "MemoBridgeMcp.exe", "--root", self.user, code=1)
        self.assertIn(b"EXCLUSIVE_MIGRATION", blocked.stderr)
        # 用同一个包内运行时驱动二进制探针，缺失指针时仍须保留 stdin/stdout/stderr 与非零退出码。
        self.assertEqual(len(json.loads(self.execute(*cli, "timeline", "--scope", "工程").stdout)["items"]), 2)
        (live / "hub.py").write_bytes(
            b"import sys;sys.stdout.buffer.write(sys.stdin.buffer.read());sys.stderr.buffer.write(b'ERR');sys.exit(42)")
        meta = live / "MANIFEST.json"
        doc = json.loads(meta.read_bytes())
        doc["files"]["hub.py"] = sha256((live / "hub.py").read_bytes()).hexdigest()
        meta.write_text(json.dumps(doc), encoding="utf8")
        previous.write_text(json.dumps(dict(previous=VERSION)))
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

