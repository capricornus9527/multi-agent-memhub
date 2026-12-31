"""R12。真实旧 Python 包与旧 stdio 服务，当前升级入口，全程隔离。"""
from contextlib import closing
import errno
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import unittest
from unittest.mock import patch
import zipfile

from memhub import config, coordination, installation
from memhub.db import Database
from memhub.models import HubError
from memhub.service import Service
from memhub.version import VERSION
from tests import host_environment, HOST
from tests.common import FLAGS, PYTHON, ROOT, environment, isolated
from tests.test_mcp import PipePeer
from tools import release_check

FROZEN = "cce1c08401219dd1eb6053e723414b70a1c14f7e"
# 旧源码和 SQL 从同一 Git 对象解出。只适配测试宿主的根，禁止加载当前包或测试启动钩子。
BOOT = """
import sys
from pathlib import Path
old = Path(sys.argv.pop(1))
sys.path.insert(0, str(old))
from memhub import config, version, db
assert config.ROOT == old and version.VERSION == "v1.4.4" and db.SCHEMA_VERSION == 5
config.ROOT = Path.cwd()
from memhub.cli import main
raise SystemExit(main())
"""


def extract_old(folder):
    src = subprocess.run(["git", "archive", "--format=zip", FROZEN, "memhub", "hub.py"],
                         cwd=ROOT, env=host_environment(HOST), check=True, capture_output=True, timeout=30)
    with zipfile.ZipFile(BytesIO(src.stdout)) as package:
        package.extractall(folder)


class ReleaseCandidate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old = Path(cls.enterClassContext(isolated())) / "v1.4.4"
        extract_old(cls.old)

    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.paths = config.runtime(self.root)
        self.db = Database(self.paths)
        self.layout = installation.layout_path(self.root)

    def old_args(self, root):
        return [*FLAGS, "-c", BOOT, self.old, "--root", root]

    def old_env(self, root):
        env = environment(root)
        env.pop("PYTHONPATH", None)
        return env

    def old_cli(self, *args, root=None, error=None):
        root = root or self.root
        proc = subprocess.run([PYTHON, *self.old_args(root), "--json", *args], cwd=ROOT,
                              env=self.old_env(root), capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 2 if error else 0, proc.stderr)
        if error:
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], error)
        else:
            return json.loads(proc.stdout)

    def seed(self):
        return self.old_cli("record", "--scope", "工程", "--kind", "fact",
                            "--title", "旧端", "--body", "保留实测点", "--actor", "用户")

    def check_version(self, version):
        with self.db.inspect_schema() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())

    def test_unmarked_v5_never_upgrades_without_exclusive_access(self):
        self.seed()
        self.layout.unlink()
        with coordination.access(self.paths), self.assertRaises(HubError) as caught:
            Service(self.root)
        self.assertEqual(caught.exception.code, "RECOVERY_REQUIRED")
        self.assertFalse(self.layout.exists())
        self.check_version(5)
        installation.create_layout(self.root, has_main=False)
        with self.assertRaises(HubError) as caught:
            Service(self.root)
        self.assertEqual(caught.exception.code, "RECOVERY_REQUIRED")
        self.check_version(5)

    def test_live_144_stdio_blocks_exclusive_upgrade_then_exits(self):
        self.old_cli("init")
        with patch("tests.test_mcp.arguments", return_value=[*self.old_args(self.root), "mcp"]):
            peer = PipePeer(self, "old", env=self.old_env(self.root))
        tools = {t["name"] for t in peer.list_on_start()}
        self.assertIn("memory_record", tools)
        self.assertNotIn("memory_idea_save", tools)
        saved = peer.call(3, "memory_record", scope="工程", kind="fact", title="旧窗口", body="实测记录")
        with self.assertRaises(HubError) as caught:
            installation.upgrade_installed(self.paths)
        self.assertEqual(caught.exception.code, "MIGRATION_BUSY")
        self.check_version(5)
        self.assertFalse(list(self.db.directory.glob("*.bak")))
        self.assertIsNone(peer.proc.poll())
        peer.close()
        hub = Service(self.root)
        self.check_version(6)
        self.assertEqual(hub.timeline(mid=saved["mid"])["items"][0]["body"], "实测记录")
        self.assertEqual(len(list(self.db.directory.glob("hub.sqlite3.v5.*.bak"))), 1)

    def test_paired_offline_restore_before_reopening_writes(self):
        saved = self.seed()
        layout = self.layout.read_bytes()
        with self.db.inspect_schema() as db:
            rows = [tuple(row) for row in db.execute("SELECT * FROM version")]
        # 只运行独占升级，不开放新服务。成对恢复在另一空根演练，禁止覆盖原根。
        installation.upgrade_installed(self.paths)
        self.check_version(6)
        point, = self.db.directory.glob("hub.sqlite3.v5.*.bak")
        with closing(sqlite3.connect(point.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(db.execute("SELECT * FROM version").fetchall(), rows)
        with isolated() as name:
            target = Path(name)
            (target / "data").mkdir()
            shutil.copyfile(point, target / "data/hub.sqlite3")
            installation.layout_path(target).write_bytes(layout)
            self.old_cli("init", root=target)
            self.assertTrue(self.old_cli("verify", root=target)["ok"])
            item, = self.old_cli("timeline", "--mid", saved["mid"], root=target)["items"]
            self.assertEqual((item["body"], item["vuid"]), ("保留实测点", saved["vuid"]))
        self.check_version(6)

    def test_tightened_grants_and_new_writes_block_old_program(self):
        old = self.seed()
        hub = Service(self.root)
        hub.archive.authorize("codex", True)
        hub.archive.authorize("codex", False)
        # 仅文件授权变化，不能只用数据库的版本行数判断是否可以回退。
        self.old_cli("init", error="SCHEMA_MISMATCH")
        self.assertFalse(Service(self.root).archive.grants())
        from tests.common import confirm_share
        confirm_share(hub, old["mid"])
        hub.set_visibility(old["mid"], "private")
        self.old_cli("verify", error="SCHEMA_MISMATCH")
        saved = hub.record("工程", "fact", "新版", "不得覆盖", sync=False)
        self.old_cli("init", error="SCHEMA_MISMATCH")
        current = Service(self.root)
        self.assertEqual(current.timeline(mid=old["mid"])["items"][0]["visibility"], "private")
        self.assertEqual(current.timeline(mid=saved["mid"])["items"][0]["body"], "不得覆盖")
        self.assertFalse(current.archive.grants())
        self.check_version(6)

    def test_low_disk_interrupted_layout_and_failed_new_write(self):
        old = self.seed()
        layout = self.layout.read_bytes()
        full = OSError(errno.ENOSPC, "合成空间不足")
        with patch.object(Path, "rename", side_effect=full), self.assertRaises(OSError) as caught:
            installation.upgrade_installed(self.paths)
        self.assertEqual(caught.exception.errno, errno.ENOSPC)
        self.check_version(5)
        self.assertEqual(self.layout.read_bytes(), layout)
        self.assertFalse(list(self.db.directory.glob("hub.sqlite3.v5.*")))
        with patch("memhub.installation.save_state", side_effect=full), self.assertRaises(OSError):
            installation.upgrade_installed(self.paths)
        self.check_version(6)
        self.assertEqual(self.layout.read_bytes(), layout)
        self.assertEqual(installation.preflight(self.paths)["state"], "upgrade_required")
        point, = self.db.directory.glob("hub.sqlite3.v5.*.bak")
        before = sha256(point.read_bytes()).digest()
        hub = Service(self.root)
        self.assertEqual(installation.preflight(self.paths)["state"], "ready")
        self.assertEqual(hub.timeline(mid=old["mid"])["items"][0]["body"], "保留实测点")
        saved = hub.record("工程", "fact", "恢复后新增", "保留这一版", sync=False)
        with self.assertRaises(OSError), hub.db.write() as db:
            db.execute("UPDATE memory SET state='considering' WHERE mid=?", (saved["mid"],))
            raise full
        again = Service(self.root)
        item = again.timeline(mid=saved["mid"])["items"][0]
        self.assertEqual((item["body"], item["state"]), ("保留这一版", "active"))
        self.assertEqual(list(self.db.directory.glob("hub.sqlite3.v5.*.bak")), [point])
        self.assertEqual(sha256(point.read_bytes()).digest(), before)
        self.assertTrue(again.verify()["ok"])

    def test_empty_and_existing_pet_on_off_and_release_canary(self):
        from addons.pet.version import VERSION as pet_version
        from tests.test_desktop_updater import custom_pet, sample
        from tests.test_pet_lifecycle import package

        self.assertEqual(pet_version, "v1.0.0")
        self.assertEqual(installation.preflight(self.paths)["state"], "empty")
        fresh = Service(self.root)
        self.assertTrue(fresh.verify()["ok"])
        self.assertFalse(list(self.db.directory.glob("*.bak")))
        self.assertFalse((self.paths.install_root / "components").exists())
        self.check_version(6)
        pet_zip = package(self.root / "pet.zip", pet_version)
        for enabled in (False, True):
            with self.subTest(enabled=enabled), isolated() as name:
                root = Path(name)
                paths = config.runtime(root)
                self.old_cli("init", root=root)
                if enabled:
                    self.old_cli("record", "--scope", "工程", "--kind", "fact", "--title", "存量",
                                 "--body", "旧端内容", "--actor", "用户", root=root)
                slot = paths.install_root / "components/pet"
                with zipfile.ZipFile(pet_zip) as bundle:
                    bundle.extractall(slot / "versions" / pet_version)
                (slot / "active.json").write_text(json.dumps(dict(active=pet_version)))
                data = root / "data/pet"
                custom_pet(pet_zip, data)
                (data / "private.txt").write_bytes(release_check.CANARY)
                if enabled:
                    (data / "enabled").write_bytes(b"1")

                def personal():
                    return {p: sha256(p.read_bytes()).digest() for folder in (slot, data)
                            for p in folder.rglob("*") if p.is_file()}

                before = personal()
                hub = Service(root)
                self.assertTrue(hub.verify()["ok"])
                self.assertEqual(len(hub.browse()["items"]), int(enabled))
                core = paths.install_root / "versions" / VERSION
                sample(core, VERSION, b"window")
                with patch.object(config, "ROOT", core):
                    status = config.pet_component_status(root)
                self.assertEqual((status["mode"], status["enabled"], status["component_version"]),
                                 ("component", enabled, pet_version))
                self.assertEqual(personal(), before)
                if enabled:
                    output = root / "preview.zip"
                    release_check.build(output, component="core")
                    with zipfile.ZipFile(output) as bundle:
                        for entry in bundle.namelist():
                            self.assertFalse(entry.startswith(("data/", "addons/", "components/")))
                            self.assertNotIn(release_check.CANARY, bundle.read(entry))

    def test_old_archive_without_dream_tables_readonly_then_initialization(self):
        from memhub.dreaming import Dreaming
        hub = Service(self.root)
        with hub.archive._write() as db:
            db.execute("DROP TABLE dream_events")
        reader = Service(self.root, initialize=False)
        self.assertEqual(Dreaming(reader).current("工程"), [])
        with reader.archive._read() as db:
            self.assertFalse(db.execute("PRAGMA table_info(dream_events)").fetchall())
        hub.archive.initialize()
        with hub.archive._read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertTrue(db.execute("PRAGMA table_info(dream_events)").fetchall())
