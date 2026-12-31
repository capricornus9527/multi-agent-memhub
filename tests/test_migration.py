"""V1 迁出演练。程序、旧数据、协调区与用户根全部位于同一临时夹具。"""
import json
from pathlib import Path
import subprocess
import tomllib
import unittest
from unittest.mock import patch

from memhub.config import runtime
from memhub.service import Service
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, environment, isolated


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.prepare()

    def prepare(self):
        self.box = Path(self.enterContext(isolated()))
        self.target = self.box / "新用户"
        self.paths = runtime(self.target)
        self.old = self.paths.install_root
        self.old.mkdir()
        seed = self.box / "旧数据"
        hub = Service(seed)
        self.item = hub.record("global", "fact", "合成迁移验证", "只保存一次", request_id="existing")
        with hub.db.read_strict() as conn:
            self.seed_version = conn.execute("PRAGMA user_version").fetchone()[0]
        (seed / "data/installation.json").unlink()
        for name in ("data", "views"):
            (seed / name).rename(self.old / name)

    def cli(self, *args, error=None):
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.target, "--json", *args],
                                cwd=self.box, env=environment(self.box), capture_output=True,
                                encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 2 if error else 0, result.stderr)
        if error:
            self.assertEqual(json.loads(result.stderr)["error"]["code"], error)
            return
        return json.loads(result.stdout)

    def test_inspection_is_readonly_and_activation_is_idempotent(self):
        before = {p: p.stat().st_mtime_ns for p in self.old.rglob("*")}
        report = self.cli("migrate")
        self.assertEqual(report["state"], "ready_to_copy")
        self.assertEqual(report["databases"]["hub.sqlite3"]["version"], self.seed_version)
        self.assertEqual({p: p.stat().st_mtime_ns for p in self.old.rglob("*")}, before)
        self.assertFalse(self.target.exists())
        self.cli("migrate", "--apply", error="STOP_REQUIRED")
        self.assertFalse(self.target.exists())
        first = self.cli("migrate", "--apply", "--legacy-stopped")
        self.assertEqual(first["state"], "active")
        self.assertTrue((self.old / "data/hub.sqlite3").exists())
        self.assertEqual(self.cli("recall", "--scope", "global")["items"][0]["mid"], self.item["mid"])
        self.cli("note", "新变化", "切换后增量")
        again = self.cli("migrate", "--apply", "--legacy-stopped")
        self.assertEqual(again["batch"], first["batch"])
        self.assertEqual(self.cli("verify")["versions"], 2)

    def test_exclusive_migration_prevents_child_start(self):
        from memhub.coordination import access

        with access(self.paths, exclusive=True):
            self.cli("init", error="MIGRATION_BUSY")
            self.assertFalse(self.target.exists())

    def test_legacy_writer_and_independent_target_stop_switch(self):
        from memhub.db import file_lock

        for name, offset in (("roundtable_engine.lock", 0), ("catalog.lock", 1),
                             ("request.lock", 4567), ("write.lock", 0)):
            with self.subTest(name=name), file_lock(self.old / "data" / name, offset=offset):
                self.cli("migrate", "--apply", "--legacy-stopped", error="MIGRATION_BUSY")
                self.assertFalse(self.target.exists())
        self.target.mkdir()
        keep = self.target / "important"
        keep.write_text("preserve", encoding="utf-8")
        self.cli("migrate", "--apply", "--legacy-stopped", error="DATA_CONFLICT")
        self.assertEqual(keep.read_text("utf-8"), "preserve")

    def test_capacity_and_incomplete_state_fail_before_copy(self):
        from memhub.cli import dispatch
        from memhub.models import HubError

        with patch("memhub.migration.shutil.disk_usage") as capacity:
            capacity.return_value.free = 0
            with self.assertRaises(HubError) as exc:
                dispatch("migrate", self.target, apply=True, rollback=False, legacy_stopped=True)
            self.assertEqual(exc.exception.code, "NO_SPACE")
        damaged = self.old / "data/ui_prefs.json"
        damaged.write_bytes(b"{")
        self.cli("migrate", "--apply", "--legacy-stopped", error="MIGRATION_FAILED")
        self.assertEqual(damaged.read_bytes(), b"{")
        self.assertFalse(self.target.exists())

    def test_active_child_holds_registration_until_exit(self):
        from memhub.coordination import access
        from memhub.models import HubError

        script = """
from memhub.config import runtime
from memhub.coordination import access
import sys
with access(runtime(sys.argv[1])):
    print("ready")
    input()
"""
        with subprocess.Popen([PYTHON, *FLAGS, "-c", script, self.target], cwd=ROOT,
                              env=environment(self.box), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, encoding="utf-8") as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                with access(self.paths):
                    with self.assertRaises(HubError) as err, access(self.paths, exclusive=True):
                        self.fail("不应在写进程存活时取得迁移权")
                    self.assertEqual(err.exception.code, "MIGRATION_BUSY")
                self.cli("migrate", "--apply", "--legacy-stopped", error="MIGRATION_BUSY")
            finally:
                child.communicate("\n", timeout=10)
        with access(self.paths, exclusive=True):
            self.assertFalse(self.target.exists())

    def stop_at(self, point, action="--apply"):
        script = """
import os, sys
import tests  # 与重启后的 CLI 共用测试解释器，避免生成不同路径的接入片段。
from memhub import models
from memhub.cli import main
point = sys.argv.pop(1)
def crash(stage):
    if stage == point:
        os._exit(73)
models.fault_hook = crash
sys.exit(main())
"""
        result = subprocess.run([PYTHON, *FLAGS, "-c", script, "migration_" + point, "--root", self.target,
                                 "--json", "migrate", action, "--legacy-stopped"],
                                env=environment(self.box), cwd=ROOT, encoding="utf-8",
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 73, (result.stdout, result.stderr))

    def test_source_claim_precedes_staging_and_rejects_second_destination(self):
        self.stop_at("copying")
        self.target = self.box / "另一目录"
        self.cli("migrate", "--apply", "--legacy-stopped", error="RECOVERY_REQUIRED")
        self.assertFalse(self.target.exists())

    def test_legacy_move_holds_file_between_two_unlocked_transactions(self):
        from memhub.catalog import Catalog
        from memhub.models import now
        import uuid

        # 旧版已提交意图、释放 SQLite 写锁，仍持 DELETE 权限的原文件句柄。
        # 模拟该精确窗口，不给旧进程新版本才有的批次锁或协调登记。
        source = self.box / "legacy-source.txt"
        source.write_text("未完成移动", encoding="utf-8")
        cat = Catalog(self.box)
        batch = str(uuid.uuid4())
        with cat.write() as conn:
            conn.execute("INSERT INTO inbox_batch VALUES(?,'running',?,NULL)", (batch, now()))
            conn.execute("""INSERT INTO inbox_move_log(batch_id,seq,src_path,dst_path,status,created_at,intent_id)
                VALUES(?,1,?,?,'pending',?,?)""", (batch, str(source), str(self.box / "dst.txt"), now(),
                                                     f"{source.stat().st_dev}:{source.stat().st_ino}"))
        cat.path.rename(self.old / "data/catalog.sqlite3")
        script = """
import sys
from memhub.config import worker_root
from memhub.catalog import open_file
with open_file(worker_root(sys.argv[1]) / 'legacy-source.txt', delete=True):
    print('ready')
    input()
"""
        with subprocess.Popen([PYTHON, *FLAGS, "-c", script, self.box], cwd=ROOT, env=environment(self.box),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as proc:
            try:
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                self.cli("migrate", "--apply", "--legacy-stopped", error="MIGRATION_BUSY")
                self.assertFalse(self.target.exists())
            finally:
                proc.communicate("\n", timeout=15)
        self.assertEqual(source.read_text("utf-8"), "未完成移动")

    def test_legacy_service_preview_regenerates_separately_and_preserves_registered_alias(self):
        from memhub.platforms import render_snippet

        directory = self.old / "integrations"
        directory.mkdir()
        registry = {"overrides": {"antigravity": {"agent": "custom", "server_name": "personal"}}}
        (directory / "platforms.json").write_text(json.dumps(registry), "utf-8")
        args = [*FLAGS, str(ENTRY), "mcp", "--agent", "codex"]
        old = directory / "codex.toml"
        legacy = ('[mcp_servers.memhub]\ncommand = ' + json.dumps(str(PYTHON))
                  + '\nargs = ' + json.dumps(args)).encode()
        old.write_bytes(legacy)
        registered = dict(id="antigravity", **registry["overrides"]["antigravity"])
        _, custom, _ = render_snippet(registered, root=self.paths)
        (directory / "antigravity.json").write_bytes(custom.encode())
        report = self.cli("migrate")
        self.assertEqual(report["blocking_snippets"], [])
        previews = {s["path"]: s for s in report["snippets"]}
        self.assertEqual(previews["integrations/codex.toml"]["server_rename"],
                         {"from": "memhub", "to": "capricornus_memobridge"})
        self.assertNotIn("server_rename", previews["integrations/antigravity.json"])
        self.assertFalse(self.paths.integration_output.exists())
        self.cli("migrate", "--apply", "--legacy-stopped")
        self.assertEqual(old.read_bytes(), legacy)
        self.assertEqual((self.target / "integrations/codex.toml").read_bytes(), legacy)
        output = self.paths.integration_output
        codex = tomllib.loads((output / "codex.toml").read_text("utf-8"))
        self.assertEqual(list(codex["mcp_servers"]), ["capricornus_memobridge"])
        self.assertEqual(json.loads((output / "antigravity.json").read_bytes()), json.loads(custom))

    def test_unrecognized_old_snippet_requires_explicit_reconciliation(self):
        path = self.old / "integrations/codex.toml"
        path.parent.mkdir()
        path.write_bytes(b"broken [")
        self.assertEqual(self.cli("migrate")["blocking_snippets"], ["integrations/codex.toml"])
        self.cli("migrate", "--apply", "--legacy-stopped", error="SNIPPET_CONFLICT")
        self.assertFalse(self.target.exists())
        self.assertEqual(path.read_bytes(), b"broken [")

    def test_snippet_explicitly_points_to_another_user(self):
        from memhub.platforms import BUILTIN_PLATFORMS, render_snippet

        filename, text, encoding = render_snippet(BUILTIN_PLATFORMS["codex"], root=self.box / "另一用户")
        path = self.old / "integrations" / filename
        path.parent.mkdir()
        path.write_text(text, encoding=encoding)
        report = self.cli("migrate")
        self.assertEqual(report["blocking_snippets"], ["integrations/codex.toml"])
        self.assertNotIn("另一用户", str(report))

    def test_root_level_addition_prevents_both_activation_and_rollback(self):
        self.stop_at("renamed")
        extra = self.target / "keep.jsonl"
        extra.write_bytes(b"increment")
        for op in ("--apply", "--rollback"):
            self.cli("migrate", op, "--legacy-stopped", error="RECOVERY_REQUIRED")
        self.assertEqual(extra.read_bytes(), b"increment")

    def test_can_retarget_after_verified_rollback(self):
        self.stop_at("before_active")
        receipt = self.cli("migrate", "--rollback", "--legacy-stopped")
        backup = Path(receipt["preserved"])
        self.target = self.box / "另一目录"
        self.assertEqual(self.cli("migrate", "--apply", "--legacy-stopped")["state"], "active")
        self.assertTrue((backup / "data/hub.sqlite3").is_file())

    def test_missing_main_with_cloud_watermark(self):
        path = self.old / "data/local_state.json"
        state = json.loads(path.read_bytes())
        state.update(synced_change_seq=7)
        path.write_text(json.dumps(state), encoding="utf-8")
        (self.old / "data/hub.sqlite3").rename(self.box / "held.sqlite3")
        (self.old / "views").rename(self.box / "saved-views")
        self.cli("migrate", error="MIGRATION_FAILED")
        self.cli("migrate", "--apply", "--legacy-stopped", error="MIGRATION_FAILED")
        self.assertFalse((self.target / "data/hub.sqlite3").exists())

    def test_legacy_custom_root_and_without_main(self):
        from memhub.catalog import Catalog
        from memhub.platforms import save_platform

        legacy = self.old / "旧用户"
        legacy.mkdir()
        for name in ("data", "views"):
            (self.old / name).rename(legacy / name)
        self.assertEqual(self.cli("preflight")["state"], "legacy")
        self.cli("migrate", "--source", legacy, "--apply", "--legacy-stopped")
        self.assertEqual(self.cli("recall", "--scope", "global")["items"][0]["mid"], self.item["mid"])
        self.assertTrue((legacy / "data/hub.sqlite3").is_file())
        self.prepare()
        seed = self.box / "仅目录"
        Catalog(seed).initialize()
        save_platform(dict(id="testbot", name="合成平台"), root=seed)
        for name in ("data", "views"):
            (self.old / name).rename(self.box / ("unused-" + name))
        for name in ("data", "integrations"):
            (seed / name).rename(self.old / name)
        self.cli("migrate", "--apply", "--legacy-stopped")
        self.assertFalse((self.target / "data/hub.sqlite3").exists())
        self.assertTrue((self.target / "data/catalog.sqlite3").is_file())
        self.assertIn("testbot", (self.target / "integrations/platforms.json").read_text("utf-8"))
        self.cli("init")
        self.assertEqual(self.cli("verify")["memories"], 0)

    def test_changed_source_and_ambiguous_destination_do_not_resume(self):
        self.stop_at("verified")
        marker = self.old / "data/新增资料"
        marker.write_bytes(b"late")
        self.cli("migrate", "--apply", "--legacy-stopped", error="MIGRATION_CHANGED")
        self.cli("init", error="RECOVERY_REQUIRED")
        self.assertFalse(self.target.exists())
        marker.unlink()
        self.target.mkdir()
        (self.target / "foreign").write_bytes(b"incoming")
        self.cli("migrate", "--apply", "--legacy-stopped", error="RECOVERY_REQUIRED")
        self.assertEqual((self.target / "foreign").read_bytes(), b"incoming")

    def test_rollback_before_and_after_write_open(self):
        self.stop_at("installed")
        result = self.cli("migrate", "--rollback", "--legacy-stopped")
        self.assertEqual(result["state"], "rolled_back")
        self.assertFalse(self.target.exists())
        self.assertTrue(Path(result["preserved"]).is_dir())
        self.cli("init", error="MIGRATION_REQUIRED")
        self.cli("migrate", "--apply", "--legacy-stopped")
        self.cli("note", "只在新库", "增量")
        self.cli("migrate", "--rollback", "--legacy-stopped", error="RECOVERY_REQUIRED")
        self.assertEqual(self.cli("verify")["versions"], 2)

    def test_new_or_unidentified_writes_before_open_are_quarantined(self):
        self.stop_at("renamed")
        extra = self.target / "views/新文件.md"
        extra.write_text("保全", encoding="utf-8")
        for op in ("--apply", "--rollback"):
            self.cli("migrate", op, "--legacy-stopped", error="RECOVERY_REQUIRED")
        self.assertEqual(extra.read_text("utf-8"), "保全")
        self.cli("init", error="RECOVERY_REQUIRED")

    def test_process_exit_at_each_transition_resumes_exactly_once(self):
        from memhub.coordination import control, key, read_state

        for index, stage in enumerate(("claimed", "copying", "databases", "files", "verified",
                                       "renamed", "installed", "before_active", "active")):
            with self.subTest(stage=stage):
                if index:
                    self.prepare()
                self.stop_at(stage)
                claim = read_state(control(self.paths) / (key(self.old) + ".source"))
                if stage != "active":
                    self.cli("init", error="MIGRATION_REQUIRED" if stage == "claimed" else "RECOVERY_REQUIRED")
                result = self.cli("migrate", "--apply", "--legacy-stopped")
                self.assertEqual(result["batch"], claim["batch"])
                self.assertEqual(result["state"], "active")
                data = self.cli("verify")
                self.assertTrue(data["ok"])
                self.assertEqual((data["memories"], data["versions"]), (1, 1))
                receipt = self.cli("record", "--scope", "global", "--kind", "fact", "--title", "合成迁移验证",
                                   "--body", "只保存一次", "--request-id", "existing")
                self.assertEqual(receipt["vuid"], self.item["vuid"])

    def test_rollback_survives_process_exit(self):
        self.stop_at("installed")
        self.stop_at("rolled_back", "--rollback")
        result = self.cli("migrate", "--rollback", "--legacy-stopped")
        self.assertEqual(result["state"], "rolled_back")
        self.assertFalse(self.target.exists())
        self.assertTrue((self.old / "data/hub.sqlite3").exists())

    def test_simulated_volume_boundary_then_reinstall_preserves_three_stores(self):
        from dataclasses import replace
        import errno
        import os
        from memhub.catalog import Catalog
        from memhub.cli import dispatch
        from memhub.installation import preflight
        from memhub.roundtable.store import RoundtableStore

        seed = self.box / "optional"
        catalog = Catalog(seed)
        catalog.initialize()
        meeting = RoundtableStore(seed).create_meeting(title="样例", topic="迁出", seat_ids=["web_chatgpt"],
                                                       request_id="one")["meeting_id"]
        for name in ("catalog.sqlite3", "roundtable.sqlite3"):
            (seed / "data" / name).rename(self.old / "data" / name)
        before = {p.name: p.read_bytes() for p in (self.old / "data").glob("*.sqlite3")}
        switches = []

        def bound(method):
            def move(src, dest, *args, **kwargs):
                if Path(src).is_relative_to(self.old) != Path(dest).is_relative_to(self.old):
                    raise OSError(errno.EXDEV, "模拟不同物理卷")
                if Path(dest) == self.target:
                    switches.append(Path(src))
                return method(src, dest, *args, **kwargs)
            return move

        with patch("os.rename", bound(os.rename)), patch("os.replace", bound(os.replace)):
            result = dispatch("migrate", self.target, apply=True, rollback=False, legacy_stopped=True)
        self.assertEqual(result["state"], "active")
        stage, = switches
        self.assertEqual(stage.parent, self.target.parent)
        self.assertEqual(before, {p.name: p.read_bytes() for p in (self.old / "data").glob("*.sqlite3")})
        self.assertEqual(preflight(self.paths)["state"], "ready")
        self.old.rename(self.old.with_name("原安装已离线"))
        new_program = self.box / "全新程序"
        new_program.mkdir()
        paths = replace(self.paths, install_root=new_program)
        self.assertEqual(preflight(paths)["state"], "ready")
        self.assertEqual(Service(paths).verify()["versions"], 1)
        self.assertEqual(RoundtableStore(paths).read_detail(meeting)["meeting"]["meeting_id"], meeting)
        self.assertEqual(Catalog(paths).search()["items"], [])
        other = Service(self.box / "另一用户")
        other.record("global", "fact", "另一安装", "不属于原迁出批次", sync=False)
        (other.root / "data/installation.json").unlink()
        (other.root / "data").rename(new_program / "data")
        self.assertEqual(preflight(paths)["state"], "conflict")
        new_program.rename(self.old)
        self.assertEqual(preflight(self.paths)["state"], "conflict")
        self.cli("init", error="RECOVERY_REQUIRED")
