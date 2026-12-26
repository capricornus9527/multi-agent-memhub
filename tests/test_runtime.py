"""真实子进程与项目内合成安装。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.common import ENTRY, FLAGS, HOST, PYTHON, ROOT, environment, isolated


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.box = Path(self.enterContext(isolated()))
        self.install = self.box / "程序 A"
        self.install.mkdir()
        self.profile = self.box / "甲 用户"
        self.profile.mkdir()

    def cli(self, *args, error=None, env=None):
        # 仅替换可信入口位置，操作真实 CLI 和文件系统。无账号、无外部宿主。
        script = """
from pathlib import Path
import sys
from memhub import config
config.ROOT = Path(sys.argv.pop(1))
from memhub.cli import main
sys.exit(main())
"""
        if env is None:
            env = environment(self.box)
            env.pop("MEMHUB_TEST_HOST")
            env.pop("MEMHUB_TEST_ROOT")
            env["LOCALAPPDATA"] = str(self.profile)
        p = subprocess.run([PYTHON, *FLAGS, "-c", script, self.install, "--json", *args],
                           cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=15)
        if error:
            self.assertEqual(p.returncode, 2, (p.stdout, p.stderr))
            self.assertEqual(json.loads(p.stderr)["error"]["code"], error)
            return
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_new_user_is_empty_reinstall_keeps_memory(self):
        report = self.cli("preflight")
        self.assertEqual(report["state"], "empty")
        self.assertEqual(list(self.profile.iterdir()), [])
        db = Path(self.cli("init")["database"])
        self.assertTrue(db.is_relative_to(self.profile))
        item = self.cli("record", "--scope", "global", "--kind", "fact",
                        "--title", "隔离", "--body", "仅用户甲可见")
        self.install.rmdir()
        self.install = self.box / "异地重装 # %"
        self.install.mkdir()
        self.assertEqual(self.cli("preflight")["state"], "ready")
        self.assertEqual(Path(self.cli("init")["database"]), db)
        read = ("recall", "--scope", "global")
        self.assertEqual([r["mid"] for r in self.cli(*read)["items"]], [item["mid"]])
        self.profile = self.box / "用户乙"
        self.assertNotEqual(Path(self.cli("init")["database"]), db)
        self.assertEqual(self.cli(*read)["items"], [])
        self.assertEqual(self.cli("--root", db.parent.parent, *read)["items"][0]["mid"], item["mid"])

    def test_two_real_program_locations_reuse_only_the_profile(self):
        import tomllib

        env = environment(self.box)
        env.pop("MEMHUB_TEST_HOST")
        env.pop("MEMHUB_TEST_ROOT")
        env["LOCALAPPDATA"] = str(self.profile)
        for attempt in range(2):
            with tempfile.TemporaryDirectory(dir=self.box, prefix="独立安装 ") as app:
                program = Path(app)
                # 仅打入运行此用例所需的包代码，始终复用项目解释器。
                for path in (ENTRY, *(ROOT / "memhub").rglob("*.py"), ROOT / "memhub/schema.sql",
                             ROOT / "memhub/web_assets/rt_avatars.json"):
                    dest = program / path.relative_to(ROOT)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, dest)

                def run(*args):
                    result = subprocess.run([PYTHON, *FLAGS, program / "hub.py", "--json", *args],
                                            cwd=self.profile, env=env, encoding="utf-8",
                                            capture_output=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    return json.loads(result.stdout)

                db = Path(run("init")["database"])
                self.assertTrue(db.is_relative_to(self.profile))
                if attempt == 0:
                    mid = run("note", "重装校验", "--body", "原记录")["mid"]
                    previous = db
                else:
                    self.assertEqual(db, previous)
                    self.assertEqual([r["mid"] for r in run("recall", "--scope", "global")["items"]], [mid])
                outputs = [Path(f) for f in run("config", "generate")["files"]]
                self.assertTrue(all(f.is_relative_to(program) for f in outputs))
                config = tomllib.loads(next(p for p in outputs if p.suffix == ".toml").read_text("utf-8"))
                args = config["mcp_servers"]["capricornus_memobridge"]["args"]
                self.assertEqual(Path(args[4]), program / "hub.py")
                self.assertEqual(Path(args[args.index("--root") + 1]), db.parent.parent)
                self.assertNotIn("--isolated", args)
                self.assertFalse(any((program / name).exists() for name in ("data", "views")))
            self.assertFalse(program.exists())

    def test_bad_link_or_sync_target_and_missing_isolation(self):
        import _winapi

        target = self.box / "redirected"
        target.mkdir()
        link = self.box / "junction"
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(link.rmdir)
        self.cli("--root", link / "data", "init", error="INVALID_ARGUMENT")
        env = environment(self.box)
        env.pop("MEMHUB_TEST_HOST")
        env.pop("MEMHUB_TEST_ROOT")
        env.update(OneDrive=str(target), LOCALAPPDATA=str(self.profile))
        self.cli("--root", target / "new", "init", env=env, error="INVALID_ARGUMENT")
        self.cli("--isolated", "--root", self.box, "init", env=env, error="INVALID_ARGUMENT")
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(list(self.profile.iterdir()), [])

    def test_invalid_explicit_root_never_falls_back(self):
        bad = self.box / "not-a-directory"
        bad.write_bytes(b"keep")
        for root in (bad, self.install / "nested", self.box, "relative", ""):
            with self.subTest(root=root):
                self.cli("--root", root, "init", error="INVALID_ARGUMENT")
        self.assertFalse((self.install / "nested").exists())
        self.assertEqual(list(self.profile.iterdir()), [])
        self.assertEqual(bad.read_bytes(), b"keep")

    def test_missing_database_or_unknown_layout_blocks_reinitialization(self):
        db = Path(self.cli("init")["database"])
        manifest = db.with_name("installation.json")
        self.assertTrue(manifest.is_file())
        content = manifest.read_bytes()
        manifest.write_text(json.dumps(dict(json.loads(content), layout=999)), encoding="utf-8")
        self.cli("init", error="RECOVERY_REQUIRED")
        manifest.write_bytes(content)
        db.rename(db.with_suffix(".saved"))
        self.cli("init", error="RECOVERY_REQUIRED")
        self.assertFalse(db.exists())

    def test_old_entry_refuses_exclusive_install_or_data_root_until_repaired(self):
        db = Path(self.cli("init")["database"])
        original = db.read_bytes()
        layout = db.with_name("installation.json")
        before = layout.read_bytes()
        package = self.install / "MANIFEST.json"
        package.write_text(json.dumps(dict(data_schema_min=6, data_schema_max=6,
                                           requires_exclusive_upgrade=True)), "utf-8")
        self.cli("init", error="SCHEMA_MISMATCH")
        package.unlink()
        for fields in (dict(schema_version=6), dict(exclusive_migration=True), dict(archive_schema_version=2)):
            with self.subTest(fields=fields):
                layout.write_text(json.dumps(dict(json.loads(before), **fields)), "utf-8")
                self.cli("init", error="SCHEMA_MISMATCH")
                self.assertEqual(db.read_bytes(), original)
        layout.write_bytes(before)
        self.assertEqual(self.cli("preflight")["database_version"], 5)

    def test_old_version_checks_stable_pointer_and_target_before_initializing(self):
        home = self.install
        self.install = home / "versions/v1.4.0"
        self.install.mkdir(parents=True)
        (self.install / "MemoBridgeWindow.exe").touch()
        (self.install / "MANIFEST.json").write_text('{"schema_version":5}', "utf-8")
        pointer = home / "active.json"
        for flag in (dict(exclusive_migration=True), dict(schema_version=6)):
            with self.subTest(flag=flag):
                pointer.write_text(json.dumps(dict(active=self.install.name, **flag)), "utf-8")
                self.cli("preflight", error="SCHEMA_MISMATCH")
        target = home / "versions/v1.5.0"
        target.mkdir()
        (target / "MANIFEST.json").write_text('{"requires_exclusive_upgrade":true}', "utf-8")
        for pending in (True, False):
            with self.subTest(pending=pending):
                state = dict(active=target.name, previous=self.install.name, pending_health=pending)
                pointer.write_text(json.dumps(state), "utf-8")
                self.cli("init", error="SCHEMA_MISMATCH")
                self.assertEqual(json.loads(pointer.read_bytes()), state)
        self.assertFalse((self.profile / "MemHub").exists())
        pointer.write_text('{"active":"../other"}', "utf-8")
        self.cli("preflight", error="RECOVERY_REQUIRED")
        pointer.write_text(json.dumps(dict(active=self.install.name)), "utf-8")
        self.assertEqual(self.cli("preflight")["state"], "empty")

    def test_shared_root_is_not_split_by_local_app_data(self):
        from dataclasses import replace
        from memhub.config import runtime
        from memhub.coordination import access, control, journal_path, save_state
        from memhub.models import HubError

        a, b = (runtime(self.profile, local_app_data=self.box / suffix) for suffix in ("甲", "乙"))
        b = replace(b, install_root=self.install)  # 不靠共享安装目录间接阻断。
        with access(a):
            self.assertFalse(journal_path(a).parent.exists())
        for exclusive in (False, True):
            with self.subTest(exclusive=exclusive), access(a, exclusive=exclusive):
                with self.assertRaises(HubError) as busy, access(b, exclusive=True):
                    self.fail("不能通过切换本机应用目录抢占同一数据根")
                self.assertEqual(busy.exception.code, "MIGRATION_BUSY")
        self.assertEqual(journal_path(a), journal_path(b))
        legacy = control(a) / journal_path(a).name
        save_state(legacy, dict(schema_version=6))
        with self.assertRaisesRegex(HubError, "独占"), access(a):
            self.fail("旧本机目录中的停写要求仍须生效")
        legacy.unlink()
        with access(a, exclusive=True):
            save_state(journal_path(a), dict(exclusive_migration=True))
        with self.assertRaisesRegex(HubError, "独占"), access(b):
            self.fail("本机应用目录变化不应绕过停写标记")

    def test_first_readonly_registration_excludes_another_process_without_files(self):
        from memhub.config import runtime
        from memhub.coordination import access
        from memhub.models import HubError

        paths = runtime(self.profile)
        self.assertFalse(paths.control_root.exists())
        with access(paths, readonly=True):
            with access(paths, readonly=True):
                self.assertFalse(paths.control_root.exists())
            with self.assertRaises(HubError) as busy, access(paths, exclusive=True, readonly=True):
                self.fail("首次只读启动未持有共享登记")
            self.assertEqual(busy.exception.code, "MIGRATION_BUSY")
            child = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.profile, "--local-app-data",
                                    self.box / "其他本机目录", "migrate", "--apply", "--legacy-stopped"],
                                   cwd=ROOT, env=environment(self.box), capture_output=True, timeout=25)
            self.assertEqual(json.loads(child.stderr)["error"]["code"], "MIGRATION_BUSY")
        with access(paths, exclusive=True):
            with self.assertRaisesRegex(HubError, "停写"), access(paths, readonly=True):
                self.fail("迁移过程中不可重新接入只读进程")
        self.assertEqual(list(self.profile.iterdir()), [])

    def test_switch_install_and_root_preserves_exclusive_barrier(self):
        from dataclasses import replace
        from memhub.config import runtime
        from memhub.coordination import access, journal_path, save_state
        from memhub.models import HubError

        paths = runtime(self.profile)
        def version(tag):
            folder = paths.install_root / "versions" / tag
            folder.mkdir(parents=True)
            for name in ("MANIFEST.json", "MemoBridgeWindow.exe"):
                (folder / name).touch()
            return replace(paths, install_root=folder)
        old = version("v1.4.0")
        new = replace(version("v1.5.0"), user_root=self.box / "乙 用户", local_app_data=self.box / "新本机目录")
        with access(old):
            with self.assertRaises(HubError) as blocked, access(new, exclusive=True):
                self.fail("同一稳定入口仍有旧宿主")
            self.assertEqual(blocked.exception.code, "MIGRATION_BUSY")
        with access(new, exclusive=True):
            save_state(journal_path(new), dict(exclusive_migration=True, schema_version=6))
        with self.assertRaisesRegex(HubError, "独占") as stopped, access(new):
            self.fail("独占迁移未完成不能开放写入")
        self.assertEqual(stopped.exception.code, "SCHEMA_MISMATCH")
        with access(old):
            self.assertFalse(new.user_root.exists())

    def test_unreadable_legacy_folder_blocks_first_use(self):
        from memhub.config import runtime
        from memhub.installation import check_start
        from memhub.models import HubError
        paths = runtime(self.box)
        legacy = paths.install_root / "legacy"
        (legacy / "data").mkdir(parents=True)
        (legacy / "data/hub.sqlite3").write_bytes(b"fixture")
        scan = os.scandir
        def unavailable(path):
            if path == legacy:
                raise PermissionError
            return scan(path)
        with patch("os.scandir", unavailable), self.assertRaises(HubError) as failed:
            check_start(paths)
        self.assertEqual(failed.exception.code, "IO_ERROR")
        self.assertFalse((self.box / "data/hub.sqlite3").exists())

    def test_old_install_blocks_silent_switch(self):
        old = self.install / "data"
        old.mkdir()
        (old / "hub.sqlite3").write_bytes(b"legacy")
        self.assertEqual(self.cli("preflight")["state"], "legacy")
        self.cli("init", error="MIGRATION_REQUIRED")
        self.cli("--root", self.install, "init", error="MIGRATION_REQUIRED")
        self.assertEqual(list(self.profile.iterdir()), [])

    def test_brand_change_keeps_root_and_stops_on_two_data_locations(self):
        self.install = self.box / "MemoBridge"
        self.install.mkdir()
        before = self.cli("preflight")
        self.assertEqual(Path(before["user_root"]), self.profile / "MemHub")
        old = self.box / "MemHub"
        (old / "data").mkdir(parents=True)
        (old / "data/hub.sqlite3").write_bytes(b"old")
        (old / "MemHub.exe").touch()
        self.assertEqual(self.cli("preflight")["state"], "empty")  # 同名第三方程序。
        (old / "hub.py").touch()
        (old / "memhub").mkdir()
        (old / "memhub/config.py").touch()
        self.cli("init", error="MIGRATION_REQUIRED")
        self.assertEqual(list(self.profile.iterdir()), [])
        (old / "data/hub.sqlite3").unlink()
        db = Path(self.cli("init")["database"])
        other = self.profile / "MemoBridge/data/hub.sqlite3"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"keep")
        self.assertEqual(self.cli("preflight")["state"], "conflict")
        self.cli("init", error="RECOVERY_REQUIRED")
        self.assertTrue(db.is_file())
        self.assertEqual(other.read_bytes(), b"keep")

    def test_shortcut_uses_only_manifest_desktop_and_preserves_legacy(self):
        from hashlib import sha256

        old = self.install / "MemHub 管理台.lnk"
        old.write_bytes(b"keep")
        (self.install / "runtime").mkdir()
        for program in ("MemHub.exe", "MemoBridge.exe"):
            files = {}
            for name in (program, "hub.py", "runtime/python.exe"):
                data = name.encode()
                (self.install / name).write_bytes(data)
                files[name] = sha256(data).hexdigest()
            (self.install / "MANIFEST.json").write_text(json.dumps({"files": files}), encoding="utf8")
            link = self.cli("launcher")
            self.assertEqual(Path(link["target"]), self.install / program)
            self.assertEqual(link["preserved"][0]["shortcut"], str(old))
            self.assertFalse(link["preserved"][0]["matches"])
            self.assertEqual(link["arguments"], subprocess.list2cmdline(["--root", str(self.profile / "MemHub")]))
            self.assertEqual(old.read_bytes(), b"keep")
        self.assertEqual(Path(link["shortcut"]).name, "MemoBridge 管理台 (2).lnk")
        (self.install / "MemoBridge.exe").unlink()
        self.cli("launcher", error="RECOVERY_REQUIRED")

    def test_empty_legacy_directories_do_not_block_clean_install(self):
        for name in ("views", "data"):
            (self.install / name).mkdir()
        self.assertEqual(self.cli("preflight")["state"], "empty")
        self.assertTrue(Path(self.cli("init")["database"]).is_file())

    def test_orphaned_legacy_state_cannot_be_masked_by_initialization(self):
        for name in ("data/hub.sqlite3-wal", "data/hub.sqlite3-shm", "data/hub.sqlite3-journal",
                     "views/未回读.md", "views/.x.recovery", "data/roundtable.sqlite3", "data/catalog.sqlite3"):
            with self.subTest(name=name):
                root = self.box / name.split("/")[-1]
                orphan = root / name
                orphan.parent.mkdir(parents=True)
                orphan.write_bytes(b"keep")
                self.cli("--root", root, "init", error="RECOVERY_REQUIRED")
                self.assertFalse((root / "data/hub.sqlite3").exists())
                self.assertEqual(orphan.read_bytes(), b"keep")

    def test_cold_readonly_commands_do_not_create_coordinator(self):
        for command in (("catalog", "sources"), ("catalog", "search", "空"),
                        ("inbox", "history"), ("prompts", "roots")):
            with self.subTest(command=command):
                self.cli(*command)
                self.assertEqual(list(self.profile.iterdir()), [])

    def test_normal_cloud_and_local_export_follow_user_not_program(self):
        db = Path(self.cli("init")["database"])
        root = db.parent.parent
        cloud = self.box / "合成同步区"
        self.cli("record", "--scope", "global", "--kind", "fact", "--title", "换机", "--body", "合成记录")
        self.cli("cloud", "config", "--cloud-dir", cloud)
        sid = self.cli("cloud", "push")["snapshot_id"]
        self.assertTrue((cloud / "snapshots" / (sid + ".zip")).is_file())
        preview = self.cli("cloud", "schedule", "--dry-run")
        command = preview["command"]
        task = command[command.index("/TR") + 1]
        self.assertIn(str(root), task)
        self.assertNotIn("--isolated", task)
        self.cli("export-jsonl", "--output", root / "keep.jsonl")
        self.assertIn("合成记录", (root / "keep.jsonl").read_text("utf-8"))
        self.cli("export-jsonl", "--output", self.install / "leak.jsonl", error="INVALID_ARGUMENT")
        self.assertEqual(list(self.install.iterdir()), [])

    def test_isolated_cloud_cannot_use_other_fixture_or_register_task(self):
        from memhub.cloud import Cloud
        from memhub.models import HubError
        from memhub.service import Service

        other = Path(self.enterContext(isolated()))
        cloud = Cloud(Service(self.box))
        with self.assertRaises(HubError):
            cloud.config(other / "forbidden")
        self.assertEqual(list(other.iterdir()), [])
        with patch("memhub.cloud.subprocess.run", side_effect=AssertionError("不能调用计划任务")):
            with self.assertRaises(HubError):
                cloud.schedule()
        self.assertIn("--isolated", " ".join(cloud.schedule(dry_run=True)["command"]))

    def test_isolated_paths_reject_traversal_before_access(self):
        from memhub.config import runtime
        from memhub.models import HubError

        paths = runtime(self.box)
        for raw in (self.box / ".." / ".." / ".." / "outside", paths.install_root, Path(".")):
            with self.assertRaises(HubError):
                paths.external(raw)

    def test_brief_cannot_write_into_protected_tree(self):
        from memhub.models import HubError
        from memhub.service import Service

        hub = Service(self.box)
        for folder in (hub.db.directory, self.box / "views", hub.runtime.install_root):
            folder.mkdir(exist_ok=True)
            with self.subTest(folder=folder), self.assertRaises(HubError):
                hub.airdrop_brief(folder, scope="global")
            self.assertFalse((folder / ".memhub").exists())

    def test_separate_fixtures_cannot_consume_or_bind_each_others_project(self):
        from memhub.models import HubError
        from memhub.service import Service

        hub = Service(self.box)
        project = Path(self.enterContext(isolated()))
        (project / ".memhub.json").write_text('{"scope":"其他样例"}', encoding="utf-8")
        self.assertIsNone(hub.meta(workspace_path=str(project))["resolved_scope"])
        link = self.box / ".memhub.json"
        os.link(project / ".memhub.json", link)
        self.assertIsNone(hub.meta(workspace_path=str(self.box))["resolved_scope"])
        with self.assertRaises(HubError):
            hub.create_project("不得绑定", str(project))
        scope = hub.create_project("单独项目")["scope"]
        with self.assertRaises(HubError):
            hub.rebind_project(scope, None, str(project))
        self.assertFalse(hub.local_state.read_readonly()["path_to_scope"])

    def test_missing_git_marker_never_escapes_sample_for_brief_or_scope(self):
        from dataclasses import replace
        from memhub.service import Service
        from memhub.models import HubError
        from memhub.config import runtime

        sandbox = self.box / "内层样例"
        target = sandbox / "临时工程"
        target.mkdir(parents=True)
        self.assertEqual(subprocess.run(["git", "init", "-q"], cwd=self.box,
                                        env=environment(self.box), timeout=15).returncode, 0)
        exclude = self.box / ".git/info/exclude"
        before = exclude.read_bytes()
        (self.box / ".memhub.json").write_text('{"scope":"外部诱饵"}', encoding="utf-8")
        paths = replace(runtime(self.box), sandbox=sandbox, install_root=sandbox / "program",
                        user_root=sandbox / "user")
        hub = Service(paths)
        hub.airdrop_brief(target, scope="global")
        self.assertEqual(exclude.read_bytes(), before)
        self.assertIsNone(hub.meta(workspace_path=str(target))["resolved_scope"])
        (target / ".git").write_text("gitdir: " + str(self.box / ".git"), encoding="utf-8")
        with self.assertRaises(HubError):
            hub.airdrop_brief(target, scope="global")
        self.assertEqual(exclude.read_bytes(), before)

    def test_sync_rejects_hard_link_to_a_different_user_file(self):
        from memhub.service import Service

        hub = Service(self.box)
        item = hub.record("global", "fact", "同步", "模拟原文")
        md, = (self.box / "views").glob("*/*/" + item["mid"] + ".md")
        shared = self.box / "外部文件"
        md.rename(shared)
        os.link(shared, md)
        shared.write_text(shared.read_text("utf-8").replace("模拟原文", "不可导入"), encoding="utf-8")
        result = hub.sync()
        self.assertEqual(result["imported"], 0)
        self.assertTrue(result["errors"])
        self.assertEqual(hub.timeline(mid=item["mid"])["items"][0]["body"], "模拟原文")

    def test_replaced_database_directory_cannot_redirect_live_service(self):
        import _winapi
        from memhub.models import HubError
        from memhub.service import Service

        hub = Service(self.box)
        target = self.box / "other"
        other = Service(target)
        other.record("global", "fact", "其他用户", "不可读")
        data = hub.db.directory
        data.rename(self.box / "original")
        _winapi.CreateJunction(str(other.db.directory), str(data))
        self.addCleanup(data.rmdir)
        with self.assertRaises(HubError):
            hub.recall("global")
        with self.assertRaises(HubError):
            hub.record("global", "fact", "错根", "不可写")
        self.assertEqual(other.verify()["memories"], 1)


class TestEnvironment(unittest.TestCase):
    def test_cli_isolation_needs_parent_root_even_for_matching_session(self):
        root = Path(self.enterContext(isolated()))
        env = environment(root)
        del env["MEMHUB_TEST_ROOT"]
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--isolated", "--root", root, "--json", "init"],
                                env=env, cwd=ROOT, timeout=15, capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(list(root.iterdir()), [])

    def test_path_lookup_skips_network_entries(self):
        from tests import host_environment

        with patch.dict(os.environ, PATH=r"\\example.invalid\bin;C:\Tools"), \
                patch("tests.shutil.which", return_value=None) as which:
            host_environment(HOST)
        for call in which.call_args_list:
            self.assertEqual(call.kwargs["path"], r"C:\Tools")

    def test_cannot_mix_two_fixture_owners(self):
        from memhub.models import HubError
        from tests.common import worker_root

        root = Path(self.enterContext(isolated()))
        second = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".test-host-"))
        with patch.dict(os.environ, MEMHUB_TEST_ROOT=str(root), MEMHUB_TEST_HOST=second):
            with self.assertRaises(HubError):
                worker_root(root)

    def test_reject_outside_host_before_any_filesystem_probe(self):
        from memhub.config import test_host
        from memhub.models import HubError

        for bad in (ROOT, ROOT / ".test-data", HOST / "nested", r"\\example.invalid\share\host"):
            with self.subTest(bad=bad), patch.dict(os.environ, MEMHUB_TEST_HOST=str(bad)), \
                    patch.object(Path, "lstat", side_effect=AssertionError), \
                    patch.object(Path, "resolve", side_effect=AssertionError):
                with self.assertRaises(HubError):
                    test_host()

    def test_worker_rejects_matching_but_unsafe_paths(self):
        import _winapi
        from memhub.models import HubError
        from tests.common import worker_root

        root = Path(self.enterContext(isolated()))
        other = Path(self.enterContext(isolated()))
        link = root / "redirect"
        _winapi.CreateJunction(str(other), str(link))
        self.addCleanup(link.rmdir)
        for bad in (ROOT, HOST, Path("."), link):
            with self.subTest(bad=bad), patch.dict(os.environ, MEMHUB_TEST_ROOT=str(bad)):
                with self.assertRaises((RuntimeError, HubError)):
                    worker_root(bad)
        self.assertEqual(list(other.iterdir()), [])

    def test_workers_reject_wrong_or_missing_root_before_open(self):
        root = Path(self.enterContext(isolated()))
        other = Path(self.enterContext(isolated()))
        for command in (["-m", "tests.test_concurrency", other, "0"],
                        ["-m", "tests.test_crash", other, "missing", "inserted"],
                        ["-c", "from tests.test_sync import _sync_worker; _sync_worker()", other]):
            for missing in (False, True):
                with self.subTest(worker=command[1], missing=missing):
                    env = environment(root)
                    if missing:
                        env.pop("MEMHUB_TEST_ROOT")
                    proc = subprocess.run([PYTHON, *FLAGS, *command], cwd=ROOT, env=env, input="",
                                          capture_output=True, encoding="utf-8", timeout=15)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("隔离工作进程", proc.stderr)
                    self.assertEqual(list(other.iterdir()), [])

    def test_worker_must_not_replace_missing_parent_host(self):
        root = Path(self.enterContext(isolated()))
        env = environment(root)
        del env["MEMHUB_TEST_HOST"]
        proc = subprocess.run([PYTHON, *FLAGS, "-m", "tests.test_concurrency", root, "0"],
                              cwd=ROOT, env=env, input="", capture_output=True, encoding="utf-8", timeout=15)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("隔离工作进程", proc.stderr)
        self.assertEqual(list(root.iterdir()), [])

    def test_scope_stops_before_host_project(self):
        from memhub.service import Service
        from tests.test_mcp import PipePeer

        self.root = Path(self.enterContext(isolated()))
        self.assertNotEqual(self.root.parent, ROOT)
        self.assertTrue((self.root.parent / ".git").is_dir())
        outer = self.root.parent.parent
        self.assertNotEqual(outer, ROOT)
        (outer / ".memhub.json").write_text('{"scope":"外层诱饵"}', encoding="utf-8")
        hub = Service(self.root)
        self.assertNotEqual(hub.meta(workspace_path=str(self.root))["resolved_scope"], "外层诱饵")
        p = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, "meta",
                            "--workspace-path", self.root, "--json"], env=environment(self.root),
                           cwd=ROOT, capture_output=True, encoding="utf-8", check=True, timeout=15)
        self.assertNotEqual(json.loads(p.stdout)["resolved_scope"], "外层诱饵")
        peer = PipePeer(self, "scope")
        peer.initialize()
        result = peer.call(3, "memory_meta", workspace_path=str(self.root))
        self.assertNotEqual(result["resolved_scope"], "外层诱饵")

    def test_child_only_inherits_synthetic_profile(self):
        root = Path(self.enterContext(isolated()))
        with patch.dict(os.environ, HOME=str(ROOT), USERPROFILE=str(ROOT),
                        CODEX_HOME=str(ROOT), OPENAI_API_KEY="SYNTHETIC"):
            env = environment(root)
        script = """
import os, json
from pathlib import Path
keys = 'HOME USERPROFILE APPDATA LOCALAPPDATA CODEX_HOME GEMINI_HOME TMP TEMP TMPDIR'.split()
print(json.dumps([str(Path.home()), [os.getenv(k) for k in keys],
                  'OPENAI_API_KEY' in os.environ, os.getenv('MEMHUB_TEST_ROOT')]))
"""
        result = subprocess.run([PYTHON, *FLAGS, "-c", script], env=env, cwd=root,
                                capture_output=True, encoding="utf-8", check=True, timeout=15)
        profile, locations, inherited, child_root = json.loads(result.stdout)
        self.assertFalse(inherited)
        for value in [profile, *locations]:
            self.assertTrue(value and Path(value).is_relative_to(HOST), value)
            self.assertFalse(Path(value).is_relative_to(root))
        self.assertEqual(child_root, str(root))
