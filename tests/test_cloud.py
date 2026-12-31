"""两台真实 SQLite 设备与一个隔离模拟云盘，所有子进程都继承隔离根。"""
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from unittest.mock import patch
import zipfile

from memhub import models, platforms, web
from memhub.cloud import Cloud, MESSAGE, PUSH_POINTS, RESOLUTIONS, _conflict, _payload
from memhub.db import SCHEMA_VERSION, file_lock
from memhub.models import HubError, compact, now
from memhub.search import index_version
from memhub.service import Service
from memhub.sync import Sync
from tests.common import HubCase, ROOT, ENTRY, PYTHON, FLAGS, environment, isolated


def view(hub, mid):
    return next((hub.root / "views").glob(f"*/*/{mid}.md"))


class CheckpointTests(HubCase):
    def setUp(self):
        super().setUp()
        self.folder = self.root / "模拟云盘"
        self.a = Cloud(self.hub)
        self.b = Cloud(Service(self.root / "乙"))
        self.hub.record("学习", "fact", "学习锚点", "study-example")
        self.hub.record("生活", "fact", "私有锚点", "private-example", visibility="private")

    def test_paused_encrypted_schedule_survives_legacy_auto_push(self):
        secret = "isolated-demo-password"
        web._backup_write(self.hub, dict(action="start_auto", confirm=True,
                                         cloud_dir=str(self.folder), secret=secret))
        web._backup_write(self.hub, dict(action="pause_auto", confirm=True))
        self.hub.record("学习", "fact", "暂停后", "after-pause")
        self.assertFalse(self.a.auto_push(idle_seconds=600)["pushed"])
        self.assertFalse((self.folder / "snapshots").exists())
        self.a.config(self.folder)
        manifest = self.folder / "archive_backup" / "manifest.enc"
        before = manifest.read_bytes()
        result = self.a.auto_push(idle_seconds=600)
        self.assertTrue(result["pushed"])
        self.assertFalse(result["archive_pushed"])
        self.assertIn("已暂停", result["archive_reason"])
        self.assertEqual(self.a.status()["archive_reason"], result["archive_reason"])
        self.assertEqual(before, manifest.read_bytes())
        target = self.root / "换机核对"
        self.hub.restore_machine(self.folder, secret, target_root=target)
        with Service(target).db.read_strict() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory").fetchone()[0], 2)
        self.assertFalse(web._backup_status(self.hub, {})["automatic"]["enabled"])

    def diverge(self):
        for cloud in (self.a, self.b):
            cloud.config(self.folder)
        self.a.push()
        self.b.pull()
        self.hub.record("甲", "fact", "甲端新增", "alpha-later")
        self.a.push()
        self.b.hub.record("乙", "fact", "乙端新增", "beta-only", visibility="private")

    def test_only_current_enabled_schedule_can_auto_backup(self):
        self.a.config(self.folder)
        for folder in (self.folder, self.root / "另一个云盘"):
            web._backup_write(self.hub, dict(action="start_auto", confirm=True,
                                             cloud_dir=str(folder), secret="isolated-demo-password"))
            if folder == self.folder:
                web._backup_write(self.hub, dict(action="pause_auto", confirm=True))
        manifest = self.folder / "archive_backup" / "manifest.enc"
        before = manifest.read_bytes()
        for enabled in (True, False):
            if not enabled:
                web._backup_write(self.hub, dict(action="pause_auto", confirm=True))
            self.a.state.update(last_auto_push_at=None)
            self.hub.record("学习", "fact", f"换目录后{enabled}", f"backup-{enabled}")
            with self.subTest(enabled=enabled):
                result = self.a.auto_push(idle_seconds=600)
                self.assertTrue(result["pushed"])
                self.assertFalse(result["archive_pushed"])
                self.assertEqual(manifest.read_bytes(), before)

    def rewrite_private_body(self):
        # 隔离夹具模拟回滚后的另一个分支，仅改正文，连版本标识和变更水位也相同。
        with self.b.db.write() as db:
            trigger = db.execute("SELECT sql FROM sqlite_schema WHERE name='version_immutable_update'").fetchone()[0]
            db.execute("DROP TRIGGER version_immutable_update")
            self.assertEqual(db.execute("UPDATE version SET body='beta-other' WHERE body='beta-only'").rowcount, 1)
            db.execute(trigger)
            row = db.execute("SELECT * FROM version WHERE body='beta-other'").fetchone()
            index_version(db, row, old_vid=row["vid"])
            db.execute("UPDATE hub_meta SET int_val=int_val-1 WHERE key='change_seq'")

    def assert_checkpoint_refused(self, preview):
        before = set(self.folder.rglob("*.zip"))
        with self.assertRaises(HubError) as error:
            self.b.pull(confirm_checkpoint=preview["checkpoint_token"])
        self.assertEqual(error.exception.code, "VERSION_CONFLICT")
        self.assertEqual(set(self.folder.rglob("*.zip")), before)
        self.assertFalse(self.b.status()["pending_push"])
        self.assertFalse(self.b.stage.exists())

    def test_checkpoint_same_watermark_different_private_body(self):
        self.diverge()
        preview = self.b.pull()
        seq = self.b.status()["change_seq"]
        self.rewrite_private_body()
        self.assertEqual(self.b.status()["change_seq"], seq)
        self.assertEqual(self.b.pull()["private_count"], preview["private_count"])
        self.assert_checkpoint_refused(preview)

    def test_checkpoint_same_watermark_rewritten_during_receive(self):
        self.diverge()
        preview = self.b.pull()
        receive = self.b._receive

        def concurrent(*args):
            incoming = receive(*args)
            self.rewrite_private_body()
            return incoming

        with patch.object(self.b, "_receive", concurrent):
            self.assert_checkpoint_refused(preview)

    def test_checkpoint_expires(self):
        self.diverge()
        preview = self.b.pull()
        later = (datetime.fromisoformat(now()) + timedelta(minutes=11)).isoformat()
        with patch("memhub.cloud.now", return_value=later):
            self.assert_checkpoint_refused(preview)

    def test_checkpoint_expires_during_receive(self):
        self.diverge()
        preview = self.b.pull()
        receive = self.b._receive
        with patch("memhub.cloud.now", return_value=now()) as clock:
            def delayed(*args):
                incoming = receive(*args)
                clock.return_value = (datetime.fromisoformat(now()) + timedelta(minutes=11)).isoformat()
                return incoming

            with patch.object(self.b, "_receive", delayed):
                self.assert_checkpoint_refused(preview)

    def shared(self):
        return {p: (p.stat().st_mtime_ns, sha256(p.read_bytes()).digest())
                for p in self.folder.rglob("*") if p.is_file()}

    def test_check_before_private_checkpoint_then_restore_branch(self):
        self.diverge()
        before = self.shared()
        warning = self.b.pull(device_id=self.hub.device_id)
        self.assertEqual(self.shared(), before)
        self.assertTrue(warning["confirmation_required"])
        self.assertEqual(warning["private_count"], 2)
        self.assertIn("未加密", warning["message"])
        self.assertNotIn("beta-only", str(warning))
        result = self.b.pull(device_id=self.hub.device_id, confirm_checkpoint=warning["checkpoint_token"])
        self.assertTrue(result["merged"])
        checkpoint, = [p for p in self.shared().keys() - before.keys() if p.suffix == ".zip"]
        with zipfile.ZipFile(checkpoint) as package:
            self.assertEqual(json.loads(package.read("manifest.json"))["device_id"], self.b.hub.device_id)
            rows = [json.loads(line) for line in package.read("memories_latest.jsonl").splitlines()]
            self.assertIn(("private", "beta-only"), [(r["visibility"], r["body"]) for r in rows])
            self.assertNotIn("alpha-later", [r["body"] for r in rows])
        restored = Cloud(Service(self.root / "恢复乙分支"))
        restored.config(self.folder)
        restored.pull(checkpoint.stem)
        for machine, count in ((self.a, 3), (self.b, 4), (restored, 3)):
            with machine.db.read_strict() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM memory").fetchone()[0], count)
                self.assertEqual(bool(db.execute("SELECT 1 FROM current_version WHERE body='beta-only'").fetchone()),
                                 machine is not self.a)

    def test_private_change_during_download_is_never_published(self):
        self.diverge()
        warning = self.b.pull()
        before = set(self.folder.rglob("*.zip"))
        receive = self.b._receive

        def concurrent(*args):
            incoming = receive(*args)
            self.b.hub.record("乙", "fact", "并发新增", "新内容", visibility="private", sync=False)
            return incoming

        with patch.object(self.b, "_receive", concurrent), self.assertRaises(HubError) as error:
            self.b.pull(confirm_checkpoint=warning["checkpoint_token"])
        self.assertEqual(error.exception.code, "VERSION_CONFLICT")
        self.assertEqual(set(self.folder.rglob("*.zip")), before)
        self.assertFalse(self.b.status()["pending_push"])
        self.assertEqual(self.b.pull()["private_count"], 3)

    def test_interrupted_private_checkpoint_needs_explicit_resume(self):
        self.diverge()
        warning = self.b.pull()

        def interrupt(point):
            if point == "push_pending":
                raise RuntimeError("发布前中断")

        with patch.object(models, "fault_hook", interrupt), self.assertRaisesRegex(RuntimeError, "发布前中断"):
            self.b.pull(confirm_checkpoint=warning["checkpoint_token"])
        reopened = Cloud(Service(self.b.hub.root))
        self.assertTrue(reopened.status()["pending_push"])
        before = self.shared()
        with self.assertRaises(HubError) as error:
            reopened.pull()
        self.assertEqual(error.exception.code, "PUSH_PENDING")
        self.assertEqual(self.shared(), before)
        saved = reopened.push()
        self.assertTrue(reopened.pull()["merged"])
        self.assertIn(saved["snapshot_id"], reopened.status()["pending_merge_parents"])


class CloudTests(HubCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "cloud"
        self.snapshots = self.directory / "snapshots"
        self.a = Cloud(self.hub)
        self.b = Cloud(Service(self.root / "B"))
        for machine in (self.a, self.b):
            machine.config(self.directory)

    def cli(self, machine, *args):
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", machine.hub.root,
                                 "cloud", *args, "--json"], cwd=ROOT, env=environment(self.root),
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def share(self):
        first = self.hub.record("工程", "fact", "标题", "基线", request_id="request")
        self.a.push()
        result = self.b.pull()
        self.assertFalse(result["merged"])
        self.assertFalse(self.b.status()["dirty"])
        return first

    def blocked(self, code, fn, *args):
        with self.assertRaises(HubError) as error:
            fn(*args)
        self.assertEqual(error.exception.code, code, error.exception)

    def test_legacy_hex_mid_survives_both_transfers(self):
        from memhub import archive_backup, changes
        from memhub.db import Database
        from memhub.search import index_version
        from tests.test_v4_migration import legacy_database

        old = Database(self.root / "旧库")
        mid = "a" * 32
        with legacy_database(old) as db:
            stamp = now()
            db.execute("INSERT INTO memory VALUES(?, '工程','fact',NULL,?)", (mid, stamp))
            db.execute("INSERT INTO version VALUES(7,?,1,NULL,'标题','正文','[]',0.5,'我','',?,NULL)", (mid, stamp))
            index_version(db, db.execute("SELECT * FROM current_version").fetchone())
        hub = Service(old.runtime)
        cloud = Cloud(hub)
        cloud.config(self.directory)
        source, = hub.timeline(mid=mid)["items"]
        promoted = hub.promote_memory(mid, source["vuid"], "global")
        moved = hub.move_scope(mid, source["vuid"], "新范围")
        with hub.db.read_strict() as db:
            changes.validate_changes(db)
        self.b.pull(cloud.push()["snapshot_id"])
        password = "旧库迁移合成口令"
        hub.backup_machine(self.directory, password)
        target = self.root / "新机"
        archive_backup.restore_machine(self.directory, password, target_root=target)
        for reader in (self.b.hub, Service(target)):
            for item in (promoted, moved):
                row, = reader.timeline(mid=item["mid"])["items"]
                self.assertEqual(row["changes"][0]["source_ref"]["source_mid"], mid)

    def test_merge_pinning_and_state_inherits_body_revision(self):
        first = self.share()
        mid = first["mid"]
        updated = self.hub.supersede(mid, first["vid"], state="considering", body="先讨论")
        current, _ = self.hub.timeline(mid=mid)["items"]
        self.b.hub.set_pinned(mid, True)
        self.b.push()
        self.assertTrue(self.a.pull()["merged"])
        self.hub.supersede(mid, expected_vuid=updated["vuid"], body="仍在讨论")
        v3, v2, _ = self.hub.timeline(mid=mid)["items"]
        self.assertTrue(v3["pinned"])
        self.assertEqual((v3["historical_state"], v3["state_known"]), ("considering", True))
        combined, = [r for r in v2["changes"] if r["operation"] == "merge"]
        self.assertEqual(combined["prev_meta_revision"], current["meta_revision"])
        self.assertNotIn("state", combined["after"])

    def test_orphan_change_is_not_a_valid_snapshot(self):
        import uuid
        original = self.hub.record("工程", "fact", "原件", "正式内容")
        self.hub.set_pinned(original["mid"], True)
        with self.hub.db.write() as db:
            db.execute("UPDATE memory_change SET vuid=? WHERE operation='update_meta'", (str(uuid.uuid4()),))
        self.blocked("INVALID_SNAPSHOT", self.a.push)

    def test_conflict_branch_proof_survives_machine_restore(self):
        from memhub import archive_backup, changes
        import uuid

        first = self.share()
        mid = first["mid"]
        local = self.hub.supersede(mid, first["vid"], body="本地分支")
        self.b.hub.supersede(mid, first["vid"], body="远端分支")
        self.b.push()
        self.a.pull()
        with self.hub.db.read_strict() as db:
            changes.validate_changes(db)
        # 仅 mid 命中冲突不足以证明某个任意版本存在。
        with self.assertRaises(HubError) as error, self.hub.db.write() as db:
            db.execute("UPDATE memory_change SET vuid=? WHERE vuid=?", (str(uuid.uuid4()), local["vuid"]))
            changes.validate_changes(db)
        self.assertEqual(error.exception.code, "INVALID_SNAPSHOT")
        conflict, = self.a.conflicts()["items"]
        self.a.resolve(conflict["id"], "keep_remote")
        password = "裁决历史合成口令"
        self.hub.backup_machine(self.directory, password)
        target = self.root / "裁决后新机"
        archive_backup.restore_machine(self.directory, password, target_root=target)
        with Service(target).db.read_strict() as db:
            self.assertTrue(db.execute("SELECT 1 FROM memory_change WHERE vuid=?", (local["vuid"],)).fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM version WHERE vuid=?", (local["vuid"],)).fetchone())
            changes.validate_changes(db)

    def test_v4_empty_projects_round_trip_and_fork_after_removal(self):
        def empty_projects(machine):
            with machine.db.read() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual([row[1] for row in conn.execute("PRAGMA table_info(scope_meta)")],
                                 ["scope", "display_name", "aliases_json", "updated_at", "updated_device"])
                self.assertEqual(conn.execute("SELECT count(*) FROM memory").fetchone()[0], 0)
                return {r["scope"]: dict(r) for r in conn.execute("SELECT * FROM scope_meta")}

        self.hub.create_project("主题", str(self.root))
        self.hub.update_project_prefs("主题", pinned=True, archived=True)
        first = empty_projects(self.a)
        self.assertEqual(set(first), {"主题"})
        self.a.push()
        self.assertFalse(self.b.pull()["merged"])
        self.assertEqual(empty_projects(self.b), first)
        self.assertFalse(self.b.state.project_snapshot()["project_prefs"])
        self.assertFalse(self.b.state.project_snapshot()["path_to_scope"])
        self.hub.create_project("仅甲")
        self.b.hub.create_project("仅乙")
        self.a.push()
        self.b.push()
        self.assertTrue(self.b.pull()["merged"])
        merged = empty_projects(self.b)
        self.assertEqual(set(merged), {"主题", "仅甲", "仅乙"})
        self.b.push()
        self.assertFalse(self.a.pull()["merged"])
        self.assertEqual(empty_projects(self.a), merged)
        self.assertEqual(self.a.state.project_snapshot()["archived_scopes"], {"主题"})
        self.assertEqual(self.hub.remove_project("主题")["status"], "ok")
        self.assertNotIn("主题", empty_projects(self.a))
        self.assertTrue(self.a.status()["dirty"])
        self.b.hub.create_project("乙分叉")
        self.a.push()
        self.b.push()
        self.assertTrue(self.a.pull()["merged"])
        # v4 没有删除墓碑，另一支仍有登记行时允许重现，不恢复本机偏好。
        self.assertEqual(empty_projects(self.a)["主题"], first["主题"])
        self.assertNotIn("主题", self.a.state.project_snapshot()["project_prefs"])

    def test_five_crash_windows_and_frozen_watermark(self):
        self.hub.record("项目", "fact", "开始", "内容")
        for i, point in enumerate(PUSH_POINTS, 1):
            with self.subTest(point=point):
                seq = self.hub.verify()["change_seq"]

                def crash(stage):
                    if stage == point:
                        raise RuntimeError("模拟断电")

                with patch.object(models, "fault_hook", crash), self.assertRaisesRegex(RuntimeError, "模拟断电"):
                    self.a.push()
                pending = self.a._pending()
                sid = pending["manifest"]["snapshot_id"]
                Service(self.root).record("并发", "fact", point, "稍后写入", sync=False)
                restored = Cloud(Service(self.root))
                done = restored.push()
                self.assertEqual(done["snapshot_id"], sid)
                self.assertEqual(len(list(self.snapshots.glob("*.zip"))), i)
                self.assertEqual(len(list(self.snapshots.glob("*.manifest.json"))), i)
                state = restored.status()
                self.assertTrue(state["dirty"])
                self.assertFalse(state["pending_push"])
                self.assertEqual(state["synced_change_seq"], seq)
                self.assertEqual(state["change_seq"], seq + 2)
                self.assertFalse(restored.stage.exists())
                self.assertEqual(state["heads"][self.hub.device_id]["snapshot_id"], sid)

        def concurrent(point):
            if point == PUSH_POINTS[3]:
                Service(self.root).record("同时", "fact", "追加", "写入", sync=False)
        with patch.object(models, "fault_hook", concurrent):
            result = self.a.push()
        status = self.a.status()
        self.assertEqual(status["synced_change_seq"], result["change_seq"])
        self.assertTrue(status["dirty"])

    def test_snapshot_contents_no_cloud_temp_or_local_state(self):
        parents = [self.a.push()["snapshot_id"], self.a.push()["snapshot_id"]]
        platforms.save_platform({"id": "mybot", "name": "平台"}, root=self.root)
        item = self.hub.record("项目", "fact", "中文", "保密", visibility="private", request_id="a")
        self.hub.supersede(item["mid"], item["vid"], body="当前版", sync=False)
        with self.hub.db.write() as conn:
            conn.execute("INSERT INTO hub_meta VALUES('pending_merge_parents',NULL,?)",
                         (compact(parents),))
        writes, original = [], Path.open
        head = self.directory / "heads" / (self.hub.device_id + ".json")

        def inspect(path, *args, **kwargs):
            if path.is_relative_to(self.directory):
                if any(flag in kwargs.get("mode", args[0] if args else "r") for flag in "wx+a"):
                    writes.append(path)
                if path.suffix == ".tmp":
                    # 仅允许头指针用同目录临时文件原子发布，不允许云盘暂存数据库或包。
                    self.assertEqual(path.parent, head.parent)
                    self.assertRegex(path.name, rf"^\.{self.hub.device_id}\.[a-f0-9]{{32}}\.tmp$")
                    self.assertEqual(args[0], "xb")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", inspect), patch("os.replace", wraps=os.replace) as replace:
            result = self.a.push()
        sid = result["snapshot_id"]
        path = self.snapshots / (sid + ".zip")
        self.assertEqual(writes[:2], [path, path.with_suffix(".manifest.json")])
        temporary, = writes[2:]
        replace.assert_any_call(temporary, head)
        self.assertFalse(temporary.exists())
        self.assertEqual(json.loads(head.read_bytes())["snapshot_id"], sid)
        self.assertEqual(result["zip_sha256"], sha256(path.read_bytes()).hexdigest())
        self.assertEqual(result["zip_size"], path.stat().st_size)
        self.assertFalse(list(self.directory.rglob("*.tmp")))
        with zipfile.ZipFile(path) as z:
            self.assertCountEqual(z.namelist(), ["snapshot.sqlite3", "platforms.json",
                                                 "memories_latest.jsonl", "manifest.json"])
            m = json.loads(z.read("manifest.json"))
            self.assertEqual((m["memory_count"], m["version_count"], m["schema_version"]), (1, 2, SCHEMA_VERSION))
            self.assertEqual(m["parent_snapshot_ids"], parents)
            self.assertEqual(sha256(z.read("platforms.json")).hexdigest(), m["platforms_sha256"])
            self.assertEqual(sha256(z.read("snapshot.sqlite3")).hexdigest(), m["db_sha256"])
            self.assertEqual(json.loads(z.read("memories_latest.jsonl"))["body"], "当前版")
            db = self.root / "inspect.sqlite3"
            db.write_bytes(z.read("snapshot.sqlite3"))
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            for table in ("md_state", "md_intent", "md_outbox", "md_conflict", "request_log"):
                self.assertEqual(conn.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertFalse(conn.execute("SELECT key FROM hub_meta WHERE key LIKE 'pending_%'").fetchall())
        self.assertFalse(self.a.status()["pending_merge_parents"])

    def test_readonly_status_skips_zip_but_repair_verifies_it(self):
        self.b.push()
        self.a.push()
        latest = self.a.push()
        path = self.directory / "heads" / (self.hub.device_id + ".json")
        other = path.with_name(self.b.hub.device_id + ".json")
        original = other.read_bytes()
        old_open = Path.open

        def no_zip(p, *args, **kwargs):
            if p.suffix == ".zip":
                self.fail("查询触发整包读取")
            return old_open(p, *args, **kwargs)

        for missing in (True, False):
            if missing:
                path.unlink()
            else:
                path.write_bytes(b"broken")
            with patch.object(Path, "open", no_zip), patch("zipfile.ZipFile", side_effect=AssertionError):
                with patch.object(self.a.db, "write", side_effect=AssertionError), \
                        patch.object(self.a.state, "read", side_effect=AssertionError):
                    status = self.a.status()
                    self.assertEqual(status["days_since_last_push"], 0)
                    self.assertEqual(status["message"], MESSAGE)
                    self.assertTrue(status["needs_head_repair"])
                    self.assertEqual(path.exists(), not missing)
                    if not missing:
                        self.assertEqual(path.read_bytes(), b"broken")
            # V1 修复必须验证包体。状态查询仍严禁下载 ZIP 或改写任何文件。
            self.assertTrue(self.a.repair_head()["repaired"])
            self.assertEqual(json.loads(path.read_bytes())["snapshot_id"], latest["snapshot_id"])
            self.assertEqual(other.read_bytes(), original)
        self.assertFalse(self.a.status()["needs_head_repair"])

    def test_default_pull_uses_lineage_and_requires_branch_choice(self):
        third = Cloud(Service(self.root / "C"))
        third.config(self.directory)
        self.hub.record("项目", "fact", "旧分叉", "未合并")
        older = self.a.push()
        self.b.hub.record("项目", "fact", "较新", "独立")
        newer = self.b.push()
        self.assertCountEqual(third.status()["remote_candidates"], [older["snapshot_id"], newer["snapshot_id"]])
        self.blocked("MULTIPLE_HEADS", third.pull)
        third.pull(newer["snapshot_id"])
        self.assertEqual(third.status()["remote_candidates"], [older["snapshot_id"]])
        self.assertEqual(third.pull()["snapshot_id"], older["snapshot_id"])
        self.assertEqual(third.hub.verify()["memories"], 2)
        self.assertTrue(third.pull()["already_included"])

    def test_damaged_or_incomplete_branch_never_repairs_or_claims_current(self):
        first = self.a.push()
        last = self.a.push()
        head = self.directory / "heads" / (self.hub.device_id + ".json")
        parent = self.snapshots / (first["snapshot_id"] + ".manifest.json")
        raw = parent.read_bytes()
        parent.unlink()
        self.blocked("CLOUD_SYNCING", self.b.pull)
        parent.write_bytes(raw)
        tip = self.snapshots / (last["snapshot_id"] + ".manifest.json")
        latest = tip.read_bytes()
        tip.unlink()
        self.assertFalse(self.a.repair_head()["repaired"])
        self.assertEqual(json.loads(head.read_bytes())["snapshot_id"], last["snapshot_id"])
        self.blocked("CLOUD_SYNCING", self.b.pull)
        tip.write_bytes(latest)
        self.b.pull()
        from memhub.cloud_devices import snapshot
        self.assertIn(last["snapshot_id"], snapshot(self.directory)[self.b.hub.device_id]["dependencies"])
        head.unlink()
        package = self.snapshots / (last["snapshot_id"] + ".zip")
        package.write_bytes(bytes(package.stat().st_size))
        self.blocked("INVALID_SNAPSHOT", self.a.repair_head)
        package.unlink()
        self.blocked("CLOUD_SYNCING", self.b.pull, last["snapshot_id"])
        self.assertFalse(head.exists())

    def test_cloud_copy_missing_digest_and_schema_guards(self):
        sid = self.a.push()["snapshot_id"]
        path = self.snapshots / (sid + ".zip")
        side = path.with_suffix(".manifest.json")
        copy = self.snapshots / (sid + " (1).zip")
        copy.write_bytes(b"conflicting")
        self.assertTrue(self.b.status()["warnings"])
        self.blocked("CLOUD_CONFLICT_COPY", self.b.pull, sid)
        copy.unlink()
        m = json.loads(side.read_bytes())
        side.write_text(compact(dict(m, schema_version=SCHEMA_VERSION + 1)), encoding="utf-8")
        self.blocked("SCHEMA_MISMATCH", self.b.pull, sid)
        side.write_text(compact(m), encoding="utf-8")
        path.write_bytes(bytes(path.stat().st_size))
        self.blocked("INVALID_SNAPSHOT", self.b.pull, sid)
        path.unlink()
        self.blocked("CLOUD_SYNCING", self.b.pull, sid)

    def test_dirty_views_and_write_races(self):
        row = self.share()
        path = view(self.b.hub, row["mid"])
        previous = path.read_bytes()
        self.hub.supersede(row["mid"], row["vid"], body="更新")
        self.a.push()
        path.write_bytes(previous.replace("基线".encode(), b"human"))
        self.blocked("DIRTY_VIEWS", self.b.pull)
        path.write_bytes(previous)

        def race(stage):
            if stage == "pull_before_replace":
                with self.assertRaises(HubError), file_lock(Sync(self.b.hub).lock, timeout=0):
                    self.fail("脏检后提前释放了同步锁")
                path.write_bytes(previous.replace("基线".encode(), b"again"))

        with patch.object(models, "fault_hook", race):
            self.blocked("DIRTY_VIEWS", self.b.pull)
        self.assertIn(b"again", path.read_bytes())
        path.write_bytes(previous)

        def write(stage):
            if stage == "pull_before_replace":
                Service(self.b.hub.root).record("其他", "fact", "MCP", "并发", sync=False)

        with patch.object(models, "fault_hook", write):
            self.blocked("VERSION_CONFLICT", self.b.pull)
        self.assertEqual(self.b.hub.browse(query="MCP")["total_matched"], 1)
        self.assertEqual(path.read_bytes(), previous)

    def test_fast_forward_open_reader_scope_cleanup_and_locked_file(self):
        row = self.share()
        old = view(self.b.hub, row["mid"])
        note = old.with_name("用户文件.md")
        note.write_bytes(b"manual")
        with self.hub.db.write() as conn:
            conn.execute("UPDATE memory SET scope='新项目',meta_updated_at=?", (now(),))
        self.a.push()
        with self.b.db.read() as reader:
            self.assertEqual(reader.execute("SELECT scope FROM memory").fetchone()[0], "工程")
            result = self.b.pull()
            self.assertEqual(reader.execute("SELECT scope FROM memory").fetchone()[0], "工程")
        self.assertFalse(result["merged"])
        self.assertFalse(old.exists())
        self.assertEqual(note.read_bytes(), b"manual")
        self.assertEqual(result["sync"]["removed"], 1)
        self.assertTrue(self.b.hub.verify()["ok"])
        self.assertIn("新项目", (self.b.hub.root / "views/INDEX.md").read_text("utf-8"))
        bak = self.b.backups / "hub.sqlite3.pre_pull.bak"
        with closing(sqlite3.connect(bak.as_uri() + "?mode=ro", uri=True)) as before:
            self.assertEqual(before.execute("SELECT scope FROM memory").fetchone()[0], "工程")
        self.hub.supersede(row["mid"], row["vid"], body="替换后", sync=False)
        self.a.push()
        path = view(self.b.hub, row["mid"])
        with path.open("rb"), patch("memhub.sync.time.sleep"):
            result = self.b.pull()
            self.assertEqual(result["sync"]["pending"], 1)
            self.assertEqual(self.b.hub.browse()["items"][0]["body"], "替换后")
        self.assertEqual(self.b.hub.sync(limit=1)["pending"], 0)
        self.assertIn("替换后", path.read_text(encoding="utf-8"))
        self.assertFalse(self.b.status()["dirty"])

    def test_open_markdown_and_sync_conflicts(self):
        row = self.share()
        path = view(self.hub, row["mid"])
        path.write_bytes(path.read_bytes().replace("基线".encode(), b"human"))
        self.hub.supersede(row["mid"], row["vid"], body="machine")
        self.assertTrue(self.a.push()["has_open_conflicts"])
        self.blocked("OPEN_CONFLICTS", self.b.pull)
        self.blocked("OPEN_CONFLICTS", self.a.pull)
        self.hub.resolve(self.hub.conflicts()["items"][0]["id"], "db")
        self.a.push()
        self.b.hub.supersede(row["mid"], row["vid"], body="branch")
        self.b.pull()
        self.blocked("OPEN_CONFLICTS", self.b.pull)
        blocked = self.b.push()
        self.assertTrue(blocked["has_open_conflicts"])
        self.blocked("OPEN_CONFLICTS", self.a.pull)
        with zipfile.ZipFile(self.snapshots / (blocked["snapshot_id"] + ".zip")) as z:
            path = self.root / "conflict.sqlite3"
            path.write_bytes(z.read("snapshot.sqlite3"))
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM sync_conflict").fetchone()[0], 1)

    def test_opposing_slot_decisions_need_reconciliation(self):
        for machine, choice in ((self.a, "甲"), (self.b, "乙")):
            machine.hub.record("工作", "decision", choice, choice, slot="route")
        left, right = self.a.push()["snapshot_id"], self.b.push()["snapshot_id"]
        for machine, incoming in ((self.a, right), (self.b, left)):
            machine.pull(incoming)
            machine.resolve(machine.conflicts()["items"][0]["id"], "keep_remote")
        left, right = self.a.push()["snapshot_id"], self.b.push()["snapshot_id"]
        for machine, incoming in ((self.a, right), (self.b, left)):
            self.assertTrue(machine.pull(incoming)["has_open_conflicts"])
            conflict, = machine.conflicts()["items"]
            machine.resolve(conflict["id"], "keep_local")
            self.assertEqual(machine.hub.browse(scope="工作")["total_matched"], 1)

    def test_opposing_resolutions_need_reconciliation(self):
        first = self.share()
        for machine, body in ((self.a, "甲方案"), (self.b, "乙方案")):
            machine.hub.supersede(first["mid"], expected_vuid=first["vuid"], body=body)
        left, right = self.a.push()["snapshot_id"], self.b.push()["snapshot_id"]
        for machine, incoming in ((self.a, right), (self.b, left)):
            machine.pull(incoming)
            machine.resolve(machine.conflicts()["items"][0]["id"], "keep_remote")
        left, right = self.a.push()["snapshot_id"], self.b.push()["snapshot_id"]
        for machine, incoming in ((self.a, right), (self.b, left)):
            self.assertTrue(machine.pull(incoming)["has_open_conflicts"])

    def test_fast_forward_cannot_drop_local_versions(self):
        original = self.hub.record("工作", "fact", "本机内容", "保留历史", visibility="private")
        first = self.a.push()
        self.b.pull(first["snapshot_id"])
        # 模拟旧端在空库继承了同一父快照。只使用合成目录。
        empty = Cloud(Service(self.root / "empty"))
        empty.config(self.directory)
        empty.state.update(base_snapshot_id=first["snapshot_id"])
        incoming = empty.push()
        self.blocked("INVALID_SNAPSHOT", self.b.pull, incoming["snapshot_id"])
        self.assertEqual(self.b.hub.timeline(mid=original["mid"])["items"][0]["vuid"], original["vuid"])

    def test_fast_forward_cannot_shorten_chain(self):
        row = self.share()
        old = Cloud(Service(self.root / "old"))
        old.config(self.directory)
        old.pull()
        newer = self.hub.supersede(row["mid"], row["vid"], body="必须保留的版本")
        tip = self.a.push()["snapshot_id"]
        self.b.pull(tip)
        old.state.update(base_snapshot_id=tip)
        old.hub.create_project("旧端")
        incoming = old.push()
        self.blocked("INVALID_SNAPSHOT", self.b.pull, incoming["snapshot_id"])
        self.assertEqual(self.b.hub.timeline(mid=row["mid"])["items"][0]["vuid"], newer["vuid"])

    def test_push_stops_on_regressed_watermark(self):
        self.share()
        state = self.a.status()
        self.a.state.update(synced_change_seq=state["change_seq"] + 1)
        self.blocked("INVALID_STATE", self.a.push)

    def test_incomplete_pushed_package_is_not_a_complete_backup(self):
        self.hub.record("工作", "fact", "标题", "待核验")
        sid = self.a.push()["snapshot_id"]
        package = self.snapshots / (sid + ".zip")
        package.write_bytes(package.read_bytes()[:10])
        self.assertTrue(self.a.status()["incomplete_heads"])
        self.assertTrue(self.b.status()["incomplete_heads"])
        self.assertIn("未完整", str(self.a.auto_push(idle_seconds=1200)))
        self.blocked("CLOUD_SYNCING", self.b.pull, sid)

    def test_history_restore_respects_other_branch_sources(self):
        from memhub.cloud_history import history, restore
        target = self.hub.record("工作", "decision", "甲", "本机选择", slot="route")
        source = self.b.hub.record("工作", "decision", "乙", "来源内容", slot="route")
        left, right = self.a.push()["snapshot_id"], self.b.push()["snapshot_id"]
        self.a.pull(right)
        self.b.pull(left)
        self.a.resolve(self.a.conflicts()["items"][0]["id"], "keep_local")
        self.b.resolve(self.b.conflicts()["items"][0]["id"], "merged",
                       primary_mid=target["mid"], body="合并内容 SRC-MATERIAL")
        sid = self.b.push()["snapshot_id"]
        self.hub.set_visibility(source["mid"], "private")
        preview = history(self.a, sid, mid=target["mid"])
        def apply():
            return restore(self.a, sid, target["mid"], preview["items"][0]["vuid"],
                           expected_vuid=preview["current_vuid"], expected_meta=preview["current_meta"],
                           expected_sha256=preview["zip_sha256"], confirm=True)
        self.assertFalse(preview["can_restore"])
        self.blocked("VERSION_CONFLICT", apply)
        self.assertNotIn("SRC-MATERIAL", self.hub.context_pack(scope="工作")["markdown"])

    def test_merge_into_local_slot_honors_private_after_conflict(self):
        self.hub.record("冲突", "decision", "远端", "受限材料", slot="选择")
        local = self.b.hub.record("冲突", "decision", "本地", "本地条目", slot="选择")
        self.a.push()
        self.b.pull()
        conflict, = self.b.conflicts()["items"]
        self.b.hub.set_visibility(conflict["current"]["mid"], "private")
        self.b.resolve(conflict["id"], "merged", primary_mid=local["mid"], body="合并后的受限材料")
        latest = self.b.hub.timeline(mid=local["mid"])["items"][0]
        self.assertEqual(latest["visibility"], "private")
        self.assertNotIn("受限材料", self.b.hub.context_pack(scope="冲突")["markdown"])

    def test_restrict_archived_source_after_slot_merge(self):
        for choice in ("远端", "本地"):
            remote = self.hub.record("冲突", "decision", "远端", "原始", slot=choice)
            local = self.b.hub.record("冲突", "decision", "本地", "分支", slot=choice)
            self.a.push()
            self.b.pull()
            conflict, = self.b.conflicts()["items"]
            main, source = (remote, local) if choice == "远端" else (local, remote)
            self.b.resolve(conflict["id"], "merged", primary_mid=main["mid"], body="合并结果")
            self.b.push()
            self.a.pull()
            self.hub.set_visibility(source["mid"], "private")
            self.assertNotIn("合并结果", self.hub.context_pack(scope="冲突")["markdown"])

    def test_branch_and_slot_four_resolutions_and_repeat_fingerprints(self):
        forks, slots = {}, {}
        for name in RESOLUTIONS:
            forks[name] = self.hub.record("分叉", "fact", name, "初始", sync=False)
        self.a.push()
        self.b.pull()
        for name, row in forks.items():
            for machine, label in ((self.a, "远端"), (self.b, "本地")):
                hub = machine.hub
                hub.supersede(row["mid"], row["vid"], body=label, sync=False)
                added = hub.record("槽位", "decision", name, label, slot=name, sync=False)
                slots.setdefault(name, []).append(added["mid"])
                hub.supersede(added["mid"], added["vid"], body=label + "续写", sync=False)
        remote = self.a.push()
        local_seq = self.b.hub.verify()["change_seq"]
        result = self.b.pull()
        self.assertTrue(result["merged"])
        self.assertEqual(result["change_seq"], max(local_seq, remote["change_seq"]) + 1)
        status = self.b.status()
        self.assertTrue(status["dirty"])
        parents = status["pending_merge_parents"]
        self.assertEqual(parents[0], remote["snapshot_id"])
        self.assertEqual(parents[1], status["heads"][self.b.hub.device_id]["snapshot_id"])
        self.blocked("PUSH_PENDING", self.b.config, self.root / "另一云盘")
        rows = self.b.conflicts()["items"]
        self.assertEqual(len(rows), 8)
        with self.b.db.write() as conn:
            for conflict in rows:
                local = json.loads(conflict["local_json"])
                other = json.loads(conflict["remote_json"])
                self.assertEqual(len(local["versions"]), 2)
                self.assertEqual(_payload(conn, other["memory"]["mid"])["versions"][-1]["vuid"],
                                 other["versions"][-1]["vuid"])
                local["versions"][-1]["vid"] += 123
                _conflict(conn, conflict["entity_type"], conflict["entity_key"], other, local)
        self.assertEqual(self.b.conflicts()["items"], rows)
        for row in rows:
            name = json.loads(row["local_json"])["versions"][-1]["title"]
            with self.subTest(kind=row["entity_type"], name=name):
                self.b.resolve(row["id"], name, body="合并版" if name == "merged" else None)
                if row["entity_type"] == "version_fork":
                    history = self.b.hub.timeline(mid=forks[name]["mid"])["items"]
                    self.assertEqual(history[0]["body"], {"keep_local": "本地", "merged": "合并版"}.get(name, "远端"))
                    self.assertEqual(len(history), 3 if name in ("keep_local", "merged") else 2)
                    self.assertEqual(bool(history[0]["archived_at"]), name == "archive_both")
                else:
                    a, b = [self.b.hub.timeline(mid=mid)["items"] for mid in slots[name]]
                    self.assertEqual(len(b), 2)
                    self.assertEqual(bool(a[0]["archived_at"]), name in ("keep_local", "archive_both"))
                    self.assertEqual(bool(b[0]["archived_at"]), name != "keep_local")
                    if name == "merged":
                        self.assertEqual(a[0]["body"], "合并版")
                self.assertTrue(self.b.hub.verify()["ok"])
        self.assertFalse(self.b.conflicts()["items"])
        final = self.b.push()
        self.assertEqual(final["parent_snapshot_ids"], parents)
        self.assertFalse(self.b.status()["pending_merge_parents"])
        self.assertFalse(self.a.pull()["merged"])
        self.assertTrue(self.hub.verify()["ok"])
        self.assertEqual(self.hub.verify()["versions"], self.b.hub.verify()["versions"])

    def test_local_alias_normalizes_remote_only_and_remote_winning_memories(self):
        shared = self.hub.record("旧", "fact", "共享", "基线")
        self.a.push()
        self.b.pull()
        self.hub.merge_scope("旧", "新")
        active = self.hub.record("新", "decision", "本机", "原决定", slot="路线")
        self.b.hub.set_pinned(shared["mid"], True)
        extra = self.b.hub.record("旧", "fact", "远端新增", "独有")
        collision = self.b.hub.record("旧", "decision", "远端", "另一决定", slot="路线")
        self.b.push()

        result = self.a.pull()
        self.assertTrue(result["merged"])
        self.assertFalse(result["sync"]["errors"])
        for name in ("旧", "新"):
            result = self.hub.recall(name)
            self.assertTrue(result["unresolved_notice"])
            self.assertEqual({r["mid"] for r in result["items"]}, {shared["mid"], extra["mid"]})
            rows = self.hub.timeline(scope=name)["items"]
            self.assertEqual({r["vuid"] for r in rows},
                             {r["vuid"] for r in (shared, extra, active, collision)})
        self.assertTrue(self.hub.timeline(mid=shared["mid"])["items"][0]["pinned"])
        self.assertTrue(self.hub.timeline(mid=active["mid"])["items"][0]["archived_at"])
        self.assertIsNone(self.hub.timeline(mid=collision["mid"])["items"][0]["archived_at"])
        conflict, = self.a.conflicts()["items"]
        self.assertEqual(conflict["entity_type"], "slot_collision")
        self.assertEqual(json.loads(conflict["entity_key"]), ["新", "decision", "路线"])
        self.assertEqual(json.loads(conflict["local_json"])["memory"]["mid"], active["mid"])
        self.assertEqual(json.loads(conflict["remote_json"])["memory"]["mid"], collision["mid"])
        with self.a.db.read() as conn:
            self.assertEqual({r[0] for r in conn.execute("SELECT scope FROM memory")}, {"新"})
        for item in (shared, extra, active, collision):
            path, = (self.root / "views").glob(f"*/*/{item['mid']}.md")
            self.assertIn("scope: 新", path.read_text("utf-8"))
        self.a.resolve(conflict["id"], "keep_remote")
        winner, = self.hub.recall("新", kinds=["decision"])["items"]
        self.assertEqual(winner["mid"], collision["mid"])
        self.assertTrue(self.hub.verify()["ok"])

    def test_alias_slot_resolution_preserves_live_governance_on_both_sides(self):
        self.hub.record("旧", "fact", "基线", "内容")
        self.a.push()
        self.b.pull()
        self.hub.merge_scope("旧", "新")
        pairs = {}
        for name in ("keep_local", "keep_remote"):
            local = self.hub.record("新", "decision", name, "本机", slot=name)
            remote = self.b.hub.record("旧", "decision", name, "远端", slot=name)
            pairs[name] = local["mid"], remote["mid"]
        self.b.push()
        self.a.pull()
        for conflict in self.a.conflicts()["items"]:
            name = conflict["current"]["title"]
            for mid in pairs[name]:
                self.hub.set_visibility(mid, "private")
                self.hub.set_pinned(mid, True)
            self.a.resolve(conflict["id"], name)
            for mid, side in zip(pairs[name], ("keep_local", "keep_remote")):
                row = self.hub.timeline(mid=mid)["items"][0]
                self.assertEqual((row["visibility"], row["pinned"], row["scope"]), ("private", 1, "新"))
                self.assertEqual(row["archived_at"] is None, side == name)
        self.assertEqual(self.hub.browse()["total_matched"], 3)

    def test_pending_conflict_blocks_scope_merge_and_resolution_rechecks_alias(self):
        self.share()
        local = self.hub.record("旧", "decision", "本机", "决定", slot="路线")
        remote = self.b.hub.record("旧", "decision", "远端", "决定", slot="路线")
        self.b.push()
        self.a.pull()
        conflict, = self.a.conflicts()["items"]
        report = self.hub.merge_scope("旧", "新", dry_run=True)
        self.assertFalse(report["can_merge"])
        self.assertEqual(report["conflicts"][0]["code"], "CONFLICT_PENDING")
        self.blocked("CONFLICT_PENDING", self.hub.merge_scope, "旧", "新")
        # 模拟早期版本已在冲突冻结后合并作用域。
        with self.a.db.write() as conn:
            conn.execute("INSERT INTO scope_meta VALUES(?,?,?,?,?)",
                         ("新", "", compact(["旧"]), now(), self.hub.device_id))
            conn.execute("UPDATE memory SET scope='新' WHERE mid=?", (remote["mid"],))
        self.hub.set_archived(remote["mid"], True)
        third = self.hub.record("新", "decision", "第三条", "决定", slot="路线")
        self.blocked("SLOT_CONFLICT", self.a.resolve, conflict["id"], "keep_local")
        self.hub.set_archived(third["mid"], True)
        self.a.resolve(conflict["id"], "keep_local")
        self.assertEqual(self.hub.timeline(mid=local["mid"])["items"][0]["scope"], "新")
        self.assertIn("scope: 新", view(self.hub, local["mid"]).read_text("utf-8"))

    def test_alias_ownership_and_reserved_scopes_survive_both_merge_directions(self):
        self.share()
        for cloud, scope, stamp in ((self.a, "Z", "2026-01-01"), (self.b, "A", "2026-01-02")):
            with cloud.db.write() as conn:
                conn.execute("INSERT INTO scope_meta VALUES(?,?,?,?,?)",
                             (scope, scope, compact(["共享", "global", "domain:ai"]), stamp, cloud.hub.device_id))
        for name in ("global", "domain:ai"):
            self.hub.record(name, "fact", name, "保留")
        left, right = self.a.push(), self.b.push()
        for cloud, other in ((self.a, right), (self.b, left)):
            cloud.pull(other["snapshot_id"])
            meta = cloud.hub.meta(scope="共享")
            self.assertEqual(meta["resolved_scope"], "A")
            names = {row["scope"]: row["aliases"] for row in meta["scopes"]}
            self.assertEqual((names["A"], names["Z"]), (["共享"], []))
            self.assertTrue({"global", "domain:ai"} <= names.keys())
            path, = cloud.backups.glob("merge_log.*.json")
            log = json.loads(path.read_bytes())["metadata"]
            self.assertTrue(any(r.get("alias") == "共享" and r.get("chosen") == "A" for r in log))

    def test_resolve_reactivates_primary_and_downgrades_sync_timeout(self):
        first = self.share()
        self.hub.supersede(first["mid"], first["vid"], body="本机")
        self.b.hub.supersede(first["mid"], first["vid"], body="远端")
        self.b.push()
        self.a.pull()
        conflict, = self.a.conflicts()["items"]
        self.hub.set_archived(first["mid"], True)
        with self.assertRaises(HubError) as invalid:
            self.a.resolve(conflict["id"], "merged", body="裁决结果", expected_vuid="bad")
        self.assertEqual(invalid.exception.code, "INVALID_ARGUMENT")
        with patch.object(Sync, "run", side_effect=HubError("LOCK_TIMEOUT", "同步锁超时")):
            report = self.a.resolve(conflict["id"], "merged", body="裁决结果")
        self.assertEqual(report["sync_status"], "pending")
        self.assertEqual(report["sync"]["errors"][0]["code"], "LOCK_TIMEOUT")
        self.assertFalse(self.a.conflicts()["items"])
        self.assertEqual(self.hub.recall("工程")["items"][0]["body"], "裁决结果")
        self.assertEqual(self.hub.sync(check=True)["pending"], 1)
        self.assertEqual(self.hub.sync()["pending"], 0)
        self.assertIn("裁决结果", view(self.hub, first["mid"]).read_text("utf-8"))

    def test_lww_scope_alias_union_platforms_and_nonfork_replay(self):
        first = self.share()
        self.hub.set_visibility(first["mid"], "private")
        self.b.hub.set_pinned(first["mid"], True)
        extra = self.b.hub.record("旧项目", "fact", "别名", "旧名")
        self.hub.record("其他", "fact", "错开编号", "编号不同")
        self.b.hub.supersede(first["mid"], first["vid"], body="本地进展")
        for i, machine in enumerate((self.a, self.b)):
            with machine.db.write() as conn:
                conn.execute("INSERT INTO scope_meta VALUES('新项目',?,?,?,?)",
                             ("远端" if not i else "本地", compact(["别名" if i else "旧项目"]),
                              f"2026-12-1{i}T00:00:00Z", machine.hub.device_id))
            platforms.save_platform(dict(id="shared", name="本地" if i else "远端"), root=machine.hub.root)
            platforms.save_platform(dict(id=f"extra{i}", name="独立"), root=machine.hub.root)
        self.a.push()
        self.b.push()
        result = self.b.pull()
        self.assertTrue(result["merged"])
        self.assertFalse(result["has_open_conflicts"])
        self.assertEqual(self.b.hub.browse(scope="新项目")["items"][0]["mid"], extra["mid"])
        latest = self.b.hub.timeline(mid=first["mid"])["items"][0]
        self.assertEqual((latest["pinned"], latest["visibility"], latest["body"]), (1, "private", "本地进展"))
        self.assertEqual(latest["parent_vuid"], first["vuid"])
        with self.b.db.read() as conn:
            scope = conn.execute("SELECT * FROM scope_meta").fetchone()
            self.assertEqual(scope["display_name"], "本地")
            self.assertCountEqual(json.loads(scope["aliases_json"]), ["旧项目", "别名"])
        log, = self.b.backups.glob("merge_log.*.json")
        self.assertGreaterEqual(len(json.loads(log.read_bytes())["metadata"]), 2)
        backup, = self.b.backups.glob("platforms.conflict.*.json")
        self.assertEqual(json.loads(backup.read_bytes())["shared"]["local"]["name"], "本地")
        items = platforms._read(self.b.hub.root)
        self.assertEqual(items["shared"]["name"], "远端")
        self.assertTrue({"extra0", "extra1"} <= items.keys())
        self.assertTrue(self.b.hub.verify()["ok"])

    def test_pull_waits_for_frozen_finalize_and_preserves_local_private_on_fast_forward(self):
        from memhub.roundtable.store import RoundtableStore
        first = self.hub.record("项目", "fact", "保留隐私", "内容", visibility="private")
        self.a.push()
        self.b.pull()
        rt = RoundtableStore(self.b.hub.root)
        mid = rt.create_meeting(title="对账", topic="待定", seat_ids=["web_chatgpt"],
                                request_id="meeting")["meeting_id"]
        rt.mark_ready_to_finalize(mid, request_id="finish")
        plan = [dict(tool="memory_record", args=dict(request_id="pending", scope="demo", actor="test",
                                                      kind="fact", title="未完成", body="待确认"))]
        rt.save_finalize_plan(mid, finalize_plan_json=json.dumps(plan), request_id="freeze")
        # 合成旧客户端，未携带恢复共享的依据。
        with self.hub.db.write() as conn:
            conn.execute("UPDATE memory SET visibility='shareable', pinned=1 WHERE mid=?", (first["mid"],))
        self.a.push()
        with self.assertRaisesRegex(HubError, "收尾"):
            self.b.pull()
        rt.archive_meeting(mid, request_id="stop", expected_state_version=rt.state_version(mid))
        self.assertFalse(self.b.pull()["merged"])
        latest = self.b.hub.timeline(mid=first["mid"])["items"][0]
        self.assertEqual((latest["pinned"], latest["visibility"]), (1, "private"))
        self.assertTrue(self.b.status()["dirty"])

    def test_fast_forward_edit_after_db_replace_accepts_trusted_old_header(self):
        first = self.share()
        path = view(self.b.hub, first["mid"])
        self.hub.supersede(first["mid"], first["vid"], body="远端更新")
        self.a.push()

        def edit(point):
            if point == "pull_db":
                path.write_bytes(path.read_bytes().replace("基线".encode(), b"manual"))

        with patch.object(models, "fault_hook", edit):
            self.assertFalse(self.b.pull()["merged"])
        frozen, = self.b.hub.conflicts()["items"]
        self.assertEqual(frozen["base_vid"], first["vid"])
        self.b.hub.resolve(frozen["id"], "file")
        history = self.b.hub.timeline(mid=first["mid"])["items"]
        self.assertEqual([r["body"] for r in history], ["manual", "远端更新", "基线"])

    def test_auto_push_uses_first_publish_confirmation_after_resume(self):
        self.hub.record("工程", "fact", "快照", "内容")
        created, published, retry = [f"2026-12-01T0{h}:00:00Z" for h in (1, 4, 5)]

        def stop(point):
            if point == stage:
                raise RuntimeError(stage)

        for stage, stamp in ((PUSH_POINTS[0], created), (PUSH_POINTS[4], published)):
            with patch("memhub.cloud.now", return_value=stamp), patch.object(models, "fault_hook", stop):
                with self.assertRaisesRegex(RuntimeError, stage):
                    self.a.auto_push(idle_seconds=600)
        with patch("memhub.cloud.now", return_value=retry):
            resumed = self.a.auto_push(idle_seconds=600)
        self.assertEqual(resumed["created_at"], created)
        state = self.a.status()
        self.assertEqual(state["last_push"]["time"], published)
        self.assertEqual(state["last_auto_push_at"], published)
        self.assertFalse(state["pending_push"])

    def test_status_fills_optional_fields_without_writing_state(self):
        path = self.a.state.path
        self.a.state.lock.unlink()
        raw = compact(dict(device_id=self.hub.device_id)).encode()
        path.write_bytes(raw)
        self.assertFalse(self.a.status()["dirty"])
        self.assertEqual(path.read_bytes(), raw)
        for bad in (b'{}', b'{"device_id":"bad"}', None):
            if bad is None:
                path.unlink()
            else:
                path.write_bytes(bad)
            self.blocked("INVALID_STATE", self.a.status)
        self.assertFalse(self.a.state.lock.exists())
        self.assertFalse(path.exists())

    def test_auto_push_idle_rate_lock_and_platform_only(self):
        self.hub.record("A", "fact", "a", "自动")
        self.assertFalse(self.a.auto_push(idle_seconds=599)["pushed"])
        with file_lock(self.a.lock):
            self.assertFalse(self.a.auto_push(idle_seconds=600)["pushed"])
        with patch("memhub.cloud.os.access", return_value=False):
            self.assertFalse(self.a.auto_push(idle_seconds=600)["pushed"])
        with patch.object(self.a, "pull", side_effect=AssertionError):
            self.assertTrue(self.a.auto_push(idle_seconds=600)["pushed"])
        self.assertTrue(self.a.status()["last_auto_push_at"])
        platforms.save_platform(dict(id="client", name="新平台"), root=self.root)
        self.assertFalse(self.a.auto_push(idle_seconds=3600)["pushed"])
        self.assertIn("1 小时", self.a.status()["last_auto_skip_reason"])
        self.a.state.update(last_auto_push_at="2000-01-01T00:00:00Z")
        self.assertTrue(self.a.auto_push(idle_seconds=601)["pushed"])
        self.a.state.update(last_auto_push_at="2000-01-01T00:00:00Z")
        self.assertFalse(self.a.auto_push(idle_seconds=601)["pushed"])
        self.assertEqual(len(list(self.snapshots.glob("*.zip"))), 2)

    def test_cli_confirm_private_checkpoint(self):
        self.share()
        self.b.hub.record("本机", "fact", "私有", "仅留本机", visibility="private")
        self.hub.record("甲", "fact", "分叉", "后来新增")
        sid = self.a.push()["snapshot_id"]
        warning = self.cli(self.b, "pull", sid)
        self.assertEqual(warning["private_count"], 1)
        self.assertTrue(self.cli(self.b, "pull", sid, "--confirm-checkpoint", warning["checkpoint_token"])["merged"])

    def test_cli_reconfig_schedule_preview_and_conflicts(self):
        self.cli(self.a, "config", "--cloud-dir", self.directory)
        first = self.hub.record("项目", "fact", "标题", "基线")
        sid = self.cli(self.a, "push")["snapshot_id"]
        result = self.cli(self.b, "reconfig", self.directory)
        self.assertEqual(result["device_id"], self.b.hub.device_id)
        self.assertEqual(result["available_snapshots"][0]["snapshot_id"], sid)
        for path in result["files"]:
            self.assertTrue(Path(path).is_relative_to(self.b.hub.runtime.integration_output))
        self.assertFalse(self.cli(self.b, "pull", "--snapshot-id", sid)["merged"])
        self.b.hub.supersede(first["mid"], first["vid"], body="分支")
        self.hub.supersede(first["mid"], first["vid"], body="主链")
        self.a.push()
        self.assertTrue(self.cli(self.b, "pull")["merged"])
        conflict, = self.cli(self.b, "conflicts", "list")["items"]
        self.cli(self.b, "conflicts", "resolve", str(conflict["id"]), "--use", "merged", "--body", "结果")
        self.assertFalse(self.cli(self.b, "status")["has_open_conflicts"])
        preview = self.cli(self.b, "schedule", "--dry-run")
        self.assertTrue(preview["dry_run"])
        self.assertIn("pythonw.exe", str(preview["command"]))
        self.assertIn("auto-push", str(preview["command"]))
        action = preview["command"][preview["command"].index("/TR") + 1]
        self.assertIn(str(self.b.hub.root), action)
        self.assertIn("--isolated", action)
        calls = []
        with patch("memhub.cloud.subprocess.run", side_effect=AssertionError):
            self.b.schedule(executor=calls.append)
            self.b.schedule("remove", executor=calls.append)
        self.assertEqual(calls[0], preview["command"])
        self.assertIn("/Delete", calls[1])


    def test_locked_old_scope_retry_keeps_cleanup_intent(self):
        item = self.share()
        path = view(self.b.hub, item["mid"])
        with self.hub.db.write() as conn:
            conn.execute("UPDATE memory SET scope='迁移后',meta_updated_at=?", (now(),))
        self.a.push()
        with path.open("rb"), patch("memhub.sync.time.sleep"):
            report = self.b.pull()
            self.assertEqual(report["sync"]["pending"], 1)
            self.assertTrue(path.exists())
        result = Service(self.b.hub.root).sync(limit=1)
        self.assertEqual(result["pending"], 0)
        self.assertFalse(path.exists())
        self.assertIn("迁移后", view(self.b.hub, item["mid"]).read_text(encoding="utf-8"))

    def test_legacy_platform_pull_preserves_snapshot_bytes_until_save(self):
        path = self.root / "integrations/platforms.json"
        path.parent.mkdir(exist_ok=True)
        raw = '{"overrides":{"dsh":{"agent":"old"},"workbuddy":{"format":"cli"}}}\r\n'.encode("utf-8-sig")
        path.write_bytes(raw)
        manifest = self.a.push()
        self.assertFalse(self.b.pull()["merged"])
        dest = self.b.hub.root / "integrations/platforms.json"
        cards = {c["id"]: c for c in platforms.list_platforms(self.b.hub.root)}
        self.assertEqual((cards["dsh"]["agent"], cards["workbuddy"]["format"]), ("old", "cli"))
        self.assertFalse(cards["dsh"]["builtin"] or cards["workbuddy"]["builtin"])
        self.assertEqual(dest.read_bytes(), raw)
        self.assertEqual(manifest["platforms_sha256"], sha256(raw).hexdigest())
        self.assertEqual(self.b.state.read()["synced_platforms_hash"], manifest["platforms_sha256"])
        self.assertFalse(self.b.status()["dirty"])
        platforms.save_platform(dict(id="dsh", notes="改动"), root=self.b.hub.root)
        saved = dest.read_bytes()
        self.assertEqual(json.loads(saved)["overrides"], {})
        self.assertTrue(self.b.status()["dirty"])
        self.assertEqual(self.b.push()["platforms_sha256"], sha256(saved).hexdigest())
        self.assertFalse(self.b.status()["dirty"])

    def test_legacy_platform_fork_merges_by_id_and_records_conflicts(self):
        self.share()
        remote = self.root / "integrations/platforms.json"
        local = self.b.hub.root / "integrations/platforms.json"
        remote.parent.mkdir(exist_ok=True)
        remote.write_bytes(b'{"overrides":{"dsh":{"agent":"remote"},"codex":{"format":"cli"}}}')
        local.write_bytes(b'{"overrides":{"workbuddy":{"server_name":"mine"}},'
                          b'"custom":[{"id":"dsh","name":"Local","agent":"local"}]}')
        self.a.push()
        self.b.push()
        self.assertTrue(self.b.pull()["merged"])
        raw = local.read_bytes()
        merged = json.loads(raw)
        self.assertEqual(merged["overrides"], {"codex": {"format": "cli"}})
        self.assertCountEqual([p["id"] for p in merged["custom"]], ["dsh", "workbuddy"])
        items = platforms._read(self.b.hub.root)
        self.assertEqual((items["workbuddy"]["name"], items["workbuddy"]["server_name"]), ("WorkBuddy", "mine"))
        self.assertEqual((items["dsh"]["name"], items["dsh"]["agent"]), ("DSH", "remote"))
        backup, = self.b.backups.glob("platforms.conflict.*.json")
        conflict = json.loads(backup.read_bytes())["dsh"]
        self.assertEqual(conflict["local"]["agent"], "local")
        self.assertEqual(conflict["remote"], items["dsh"])
        self.assertTrue(self.b.status()["dirty"])
        digest = sha256(raw).hexdigest()
        self.assertEqual(self.b.push()["platforms_sha256"], digest)
        self.assertFalse(self.a.pull()["merged"])
        self.assertEqual(remote.read_bytes(), raw)
        self.assertEqual(self.a.state.read()["synced_platforms_hash"], digest)
        self.assertFalse(self.a.status()["dirty"])

    def test_invalid_legacy_registry_never_replaces_live_snapshot(self):
        row = self.share()
        self.hub.supersede(row["mid"], row["vid"], body="远端")
        path = self.root / "integrations/platforms.json"
        path.parent.mkdir(exist_ok=True)
        for raw in (b'{"overrides":{"unknown":{}}}', b'{"overrides":{"dsh":{"bad":1}}}',
                    b'{"overrides":{"workbuddy":{}},"custom":[{"id":"workbuddy","name":"duplicate"}]}'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.a.push()
                self.blocked("INVALID_ARGUMENT", self.b.pull)
                self.assertEqual(self.b.hub.browse()["items"][0]["body"], "基线")
                self.assertFalse((self.b.hub.root / "integrations/platforms.json").exists())
                self.assertFalse(self.b.status()["dirty"])

    def test_unsynced_legacy_zero_seq_and_platform_hash(self):
        self.b.hub.record("旧库", "fact", "遗留", "不能覆盖")
        with self.b.db.write() as conn:
            conn.execute("UPDATE hub_meta SET int_val=0 WHERE key='change_seq'")
        self.assertTrue(self.b.status()["dirty"])
        self.hub.record("新库", "fact", "远端", "新内容")
        platforms.save_platform(dict(id="extra", name="新平台"), root=self.root)
        self.a.push()
        report = self.b.pull()
        self.assertTrue(report["merged"])
        self.assertEqual(report["memory_count"], 2)
        self.assertEqual(len(self.b.status()["pending_merge_parents"]), 2)
        self.b.push()
        self.assertFalse(self.a.pull()["merged"])
        state = self.a.state.read()
        raw = (self.root / "integrations/platforms.json").read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), state["synced_platforms_hash"])
        self.assertFalse(self.a.auto_push(idle_seconds=601)["pushed"])

    def test_hardlinked_head_and_manifest_cannot_damage_other_files(self):
        other = Path(self.enterContext(isolated())) / "外部哨兵"
        other.write_bytes(b"outside")
        self.a.push()
        head = self.directory / "heads" / (self.hub.device_id + ".json")
        head.unlink()
        os.link(other, head)
        for operation in (self.a.repair_head, self.a.push):
            with self.subTest(operation=operation.__name__):
                with self.assertRaises(HubError):
                    operation()
                self.assertEqual(other.read_bytes(), b"outside")
                self.assertTrue(head.samefile(other))
        head.unlink()
        self.a.push()

        def stop(stage):
            if stage == PUSH_POINTS[1]:
                raise RuntimeError("模拟中断")

        with patch.object(models, "fault_hook", stop), self.assertRaises(RuntimeError):
            self.a.push()
        m = self.a._pending()["manifest"]
        manifest = self.snapshots / (m["snapshot_id"] + ".manifest.json")
        prefix = compact(m).encode()[:32]
        other.write_bytes(prefix)
        os.link(other, manifest)
        with self.assertRaises(HubError):
            self.a.push()
        self.assertEqual(other.read_bytes(), prefix)
        self.assertTrue(manifest.samefile(other))

    def test_isolated_auto_push_never_queries_real_idle_state(self):
        with patch("memhub.cloud._idle_seconds", return_value=9999) as idle:
            self.assertFalse(self.a.auto_push()["pushed"])
            idle.assert_not_called()

    def test_recovery_of_incomplete_cloud_writes(self):
        for point in PUSH_POINTS[:2]:
            def interrupt(stage):
                if stage == point:
                    raise RuntimeError("断开")
            with patch.object(models, "fault_hook", interrupt), self.assertRaises(RuntimeError):
                self.a.push()
            m = self.a._pending()["manifest"]
            path = self.snapshots / (m["snapshot_id"] + ".zip")
            if point == PUSH_POINTS[0]:
                path.write_bytes(self.a.stage.read_bytes()[:120])
            else:
                path.with_suffix(".manifest.json").write_bytes(compact(m).encode()[:50])
            self.assertEqual(self.a.push()["snapshot_id"], m["snapshot_id"])
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), m["zip_sha256"])
            self.assertEqual(json.loads(path.with_suffix(".manifest.json").read_bytes()), m)

    def test_apply_registry_failure_restores_live_database(self):
        row = self.share()
        self.hub.supersede(row["mid"], row["vid"], body="更新")
        platforms.save_platform(dict(id="changed", name="变更"), root=self.root)
        self.a.push()
        with patch("memhub.cloud.os.replace", side_effect=OSError("注册表占用")), self.assertRaises(OSError):
            self.b.pull()
        self.assertEqual(self.b.hub.browse()["items"][0]["body"], "基线")
        self.assertTrue(self.b.hub.verify()["ok"])
        self.assertFalse(self.b.status()["dirty"])
        self.assertFalse(self.b.pull()["merged"])


    def test_status_idle_creates_nothing_and_active_wal_is_visible(self):
        self.a.push()

        def files():
            return {p: (p.stat().st_size, p.stat().st_mtime_ns)
                    for p in self.root.rglob("*") if p.is_file()}

        before = files()
        self.assertFalse(self.cli(self.a, "status")["dirty"])
        self.assertEqual(files(), before)
        with self.a.db.read() as reader:
            reader.execute("SELECT count(*) FROM memory").fetchone()
            self.hub.record("并发", "fact", "新提交", "仍在 WAL", sync=False)
            with patch.object(self.a.db, "read", wraps=self.a.db.read) as read:
                status = self.a.status()
                self.assertTrue(read.called)
            self.assertTrue(status["dirty"])
            self.assertEqual(status["change_seq"], 2)
