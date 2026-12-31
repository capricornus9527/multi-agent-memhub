"""双机恢复与已裁决历史的隔离回归。"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from unittest.mock import patch
import zipfile

from memhub import models, platforms
from memhub.cloud import Cloud
from memhub.models import HubError, compact, now
from memhub.service import Service
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment
from tests.test_cloud import view
from tests.test_crash import kill_at


class RecoveryTests(HubCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "cloud"
        self.a = Cloud(self.hub)
        self.b = Cloud(Service(self.root / "peer"))
        for machine in (self.a, self.b):
            machine.config(self.directory)

    def test_oversize_id_core_and_cli(self):
        n = 1 << 63
        with self.assertRaises(HubError) as err:
            self.a.resolve(n, "keep_remote")
        self.assertEqual(err.exception.code, "INVALID_ARGUMENT")
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, "cloud", "conflicts",
                                 "resolve", str(n), "--use", "keep_remote", "--json"],
                                cwd=ROOT, env=environment(self.root), capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "INVALID_ARGUMENT")

    def test_resolved_fork_only_reopens_for_new_local_tip(self):
        root = self.hub.record("项目", "fact", "起点", "共同版本")
        self.a.push()
        self.b.pull()
        local = self.b.hub.supersede(root["mid"], root["vid"], body="本地")
        old_branch = self.b.push()
        self.hub.supersede(root["mid"], root["vid"], body="远端")
        self.a.push()
        self.b.pull()
        conflict, = self.b.conflicts()["items"]
        self.b.resolve(conflict["id"], "merged", body="已合并")
        resolved = self.b.push()
        # 从旧分支启动另一台机器，并追加一个内容不变的检查点，强制走重放路径。
        other = Cloud(Service(self.root / "旧分支"))
        other.config(self.directory)
        other.pull(old_branch["snapshot_id"])
        other.push()
        self.assertFalse(other.pull(resolved["snapshot_id"])["has_open_conflicts"])
        self.assertEqual(other.hub.browse()["items"][0]["body"], "已合并")
        fresh = Cloud(Service(self.root / "新分支"))
        fresh.config(self.directory)
        fresh.pull(old_branch["snapshot_id"])
        fresh.hub.supersede(root["mid"], local["vid"], body="又有新修改")
        self.assertTrue(fresh.pull(resolved["snapshot_id"])["has_open_conflicts"])
        updated, = fresh.conflicts()["items"]
        self.assertNotEqual(updated["fingerprint"], conflict["fingerprint"])

    def test_included_ancestors_preserve_pending_merge_and_unsaved_file(self):
        item = self.hub.record("项目", "fact", "标题", "初稿")
        base = self.a.push()["snapshot_id"]
        self.b.pull(base)
        self.b.hub.supersede(item["mid"], item["vid"], body="本机")
        self.hub.supersede(item["mid"], item["vid"], body="远端")
        remote = self.a.push()["snapshot_id"]
        self.b.pull(remote)
        conflict, = self.b.conflicts()["items"]
        self.b.resolve(conflict["id"], "merged", body="已裁决")
        pending = self.b.status()
        for sid in (remote, base, pending["base_snapshot_id"]):
            result = self.b.pull(sid)
            self.assertTrue(result.get("already_included"))
            self.assertFalse(result["merged"])
            self.assertEqual(self.b.status(), pending)
        self.b.push()
        self.b.hub.record("项目", "fact", "后续", "尚未备份", sync=False)
        path = view(self.b.hub, item["mid"])
        path.write_bytes(path.read_bytes().replace("已裁决".encode(), b"manual"))
        before = self.b.status()
        self.assertTrue(self.b.pull(remote)["already_included"])
        self.assertEqual(self.b.status(), before)
        self.assertIn(b"manual", path.read_bytes())

    def test_reverse_pull_replays_winning_forks_without_losing_governance(self):
        items = {name: self.hub.record("工程", "fact", name, "起点")
                 for name in ("keep_remote", "keep_local", "merged", "archive_both")}
        self.a.push()
        self.b.pull()
        for item in items.values():
            self.hub.supersede(item["mid"], item["vid"], body="远端")
            self.b.hub.supersede(item["mid"], item["vid"], body="本地")
        old = self.b.push()
        self.a.push()
        self.b.pull()
        for row in self.b.conflicts()["items"]:
            name = row["current"]["title"]
            self.b.resolve(row["id"], name, body="已合并" if name == "merged" else None)
        mid = items["merged"]["mid"]
        tip = self.b.hub.timeline(mid=mid)["items"][0]
        self.b.hub.supersede(mid, tip["vid"], body="胜方续写")
        self.b.hub.set_visibility(mid, "private")
        self.b.push()
        stale = Cloud(Service(self.root / "旧分支"))
        stale.config(self.directory)
        stale.pull(old["snapshot_id"])
        stale.hub.set_pinned(mid, True)
        stale.hub.record("独有", "fact", "独有", "保留")
        retry = stale.push()

        def history():
            return {name: [(r["vuid"], r["body"], r["visibility"], r["pinned"], r["archived_at"])
                           for r in self.b.hub.timeline(mid=item["mid"])["items"]]
                    for name, item in items.items()}

        expected = history()
        result = self.b.pull(retry["snapshot_id"])
        self.assertTrue(result["merged"])
        self.assertFalse(result["has_open_conflicts"])
        self.assertEqual(history(), expected)
        self.assertEqual(self.b.hub.recall("工程", "胜方续写")["items"][0]["mid"], mid)
        self.assertEqual(self.b.hub.recall("独有")["items"][0]["body"], "保留")
        self.assertTrue(self.b.hub.verify()["ok"])
        with self.b.db.write() as conn, self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
            conn.execute("DELETE FROM version WHERE mid=?", (mid,))

    def test_merged_aliases_normalize_chain(self):
        self.a.push()
        self.b.pull()
        for machine, scope, alias in ((self.a, "New", "Middle"), (self.b, "Middle", "Old"),
                                      (self.b, "Old", "Older")):
            with machine.db.write() as conn:
                conn.execute("INSERT INTO scope_meta VALUES(?,?,?,?,?)",
                             (scope, scope, compact([alias]), now(), machine.hub.device_id))
        self.a.push()
        for name in ("Old", "Older", "Middle"):
            self.b.hub.record(name, "fact", name, "测试")
        self.b.pull()
        self.assertEqual({r["scope"] for r in self.b.hub.browse()["items"]}, {"New"})

    def test_alias_slot_retires_exact_old_view(self):
        self.a.push()
        self.b.pull()
        with self.hub.db.write() as conn:
            conn.execute("INSERT INTO scope_meta VALUES('New','新','[\"Old\"]',?,?)",
                         (now(), self.hub.device_id))
        self.hub.record("New", "decision", "远端", "原稿", slot="架构")
        self.a.push()
        local = self.b.hub.record("Old", "decision", "本地", "旧稿", slot="架构")
        old = view(self.b.hub, local["mid"])
        manual = old.with_name("manual.md")
        manual.write_bytes(b"keep")
        self.b.pull()
        conflict, = self.b.conflicts()["items"]
        self.assertTrue(old.exists())
        report = Cloud(Service(self.b.hub.root)).resolve(conflict["id"], "keep_local")
        self.assertFalse(report["sync"]["errors"])
        self.assertFalse(old.exists())
        self.assertEqual(manual.read_bytes(), b"keep")
        self.assertIn("scope: New", view(self.b.hub, local["mid"]).read_text("utf-8"))

    def test_slot_replay_file_resolution_and_forged_header(self):
        self.a.push()
        self.b.pull()
        self.hub.record("项目", "fact", "错开行号", "内容")
        for key in ("合法", "伪造"):
            self.hub.record("项目", "decision", "远端", key, slot=key)
            self.b.hub.record("项目", "decision", "本地", "旧稿", slot=key)
        self.a.push()
        self.b.pull()
        for item in self.b.conflicts()["items"]:
            payload = json.loads(item["local_json"])
            mid = payload["memory"]["mid"]
            old_vid = payload["versions"][-1]["vid"]
            path = view(self.b.hub, mid)
            text = path.read_text("utf-8").replace("旧稿", "编辑内容")
            forged = payload["memory"]["slot"] == "伪造"
            if forged:
                text = text.replace(f"base={old_vid}", "base=99999")
            path.write_bytes(("\ufeff" + text.replace("\n", "\r\n")).encode())
            self.b.resolve(item["id"], "keep_local")
            hub = Service(self.b.hub.root)
            frozen = next(r for r in hub.conflicts()["items"] if r["mid"] == mid)
            self.assertNotEqual(hub.timeline(mid=mid)["items"][0]["vid"], old_vid)
            if forged:
                with self.assertRaises(HubError) as err:
                    hub.resolve(frozen["id"], "file")
                self.assertEqual(err.exception.code, "INVALID_MD")
            else:
                hub.resolve(frozen["id"], "file")
                self.assertEqual(hub.timeline(mid=mid)["items"][0]["body"], "编辑内容")
                self.assertIn("编辑内容", path.read_text("utf-8"))

    def test_conflict_clear_and_platform_only_are_dirty(self):
        first = self.hub.record("项目", "fact", "标题", "原文")
        path = view(self.hub, first["mid"])
        path.write_bytes(path.read_bytes().replace("原文".encode(), b"file"))
        latest = self.hub.supersede(first["mid"], first["vid"], body="db")
        pushed = self.a.push()
        self.assertTrue(pushed["has_open_conflicts"])
        self.assertFalse(self.a.status()["dirty"])
        self.hub.resolve(self.hub.conflicts()["items"][0]["id"], "db")
        state = self.a.status()
        # v6 保留本次裁决并推进一次同步水位，选择数据库一侧不新建正文版本。
        self.assertEqual(state["change_seq"], pushed["change_seq"] + 1)
        item = self.hub.timeline(mid=first["mid"], limit=1)["items"][0]
        self.assertEqual(item["vuid"], latest["vuid"])
        self.assertEqual(item["changes"][-1]["source_ref"]["resolution"], "db")
        self.assertTrue(state["dirty"])
        self.assertTrue(state["last_push"]["has_open_conflicts"])
        self.assertTrue(self.a.auto_push(idle_seconds=600)["pushed"])
        self.assertFalse(self.a.status()["dirty"])
        self.b.pull()
        remote = self.b.hub.timeline(mid=first["mid"], limit=1)["items"][0]
        self.assertEqual(remote["changes"][-1]["source_ref"]["resolution"], "db")
        seq = self.a.status()["change_seq"]
        platforms.save_platform({"id": "demo", "name": "仅平台"}, root=self.root)
        self.assertEqual(self.a.status()["change_seq"], seq)
        self.assertTrue(self.a.status()["dirty"])
        self.b.push()
        self.assertTrue(self.a.pull()["merged"])
        self.assertIn("demo", platforms._read(self.root))

    def test_interrupted_pull_resumes_before_any_cloud_operation(self):
        for action, stage in (("push", "pull_db"), ("pull", "pull_platforms"), ("auto", "pull_state")):
            with self.subTest(action=action):
                machine = Cloud(Service(self.root / action))
                machine.config(self.directory)
                platforms.save_platform(dict(id=action, name="远端平台"), root=self.root)
                self.hub.record("项目", "fact", action, stage)
                snap = self.a.push()

                def crash(point):
                    if point == stage:
                        raise RuntimeError("模拟崩溃")

                with patch.object(models, "fault_hook", crash), self.assertRaisesRegex(RuntimeError, "模拟崩溃"):
                    machine.pull(snap["snapshot_id"])
                restored = Cloud(Service(machine.hub.root))
                self.assertTrue(restored.status()["pending_pull"])
                self.assertTrue(restored.status()["dirty"])
                if action == "push":
                    result = restored.push()
                    self.assertEqual(result["parent_snapshot_ids"], [snap["snapshot_id"]])
                    self.assertEqual(result["platforms_sha256"], snap["platforms_sha256"])
                    package = self.directory / "snapshots" / (result["snapshot_id"] + ".zip")
                    with zipfile.ZipFile(package) as archive:
                        self.assertEqual(sha256(archive.read("platforms.json")).hexdigest(), snap["platforms_sha256"])
                elif action == "pull":
                    self.assertFalse(restored.pull(snap["snapshot_id"])["merged"])
                else:
                    self.assertFalse(restored.auto_push(idle_seconds=600)["pushed"])
                self.assertFalse(restored.status()["pending_pull"])
                self.assertFalse(restored.status()["dirty"])
                self.assertIn(action, platforms._read(restored.hub.root))
                self.assertEqual(restored.hub.verify()["change_seq"], snap["change_seq"])

    def test_killed_pull_preserves_new_registry_on_replace_and_delete(self):
        self.hub.record("项目", "fact", "标题", "远端")
        for incoming in (None, dict(id="upstream", name="云端配置")):
            with self.subTest(incoming=incoming):
                peer = Cloud(Service(self.root / ("replace" if incoming else "delete")))
                peer.config(self.directory)
                if incoming:
                    platforms.save_platform(dict(id="mine", name="原配置"), root=self.root)
                    peer.pull(self.a.push()["snapshot_id"])
                    platforms.save_platform(incoming, root=self.root)
                snap = self.a.push()
                kill_at(peer.hub.root, peer.hub, snap["snapshot_id"], "pull_db")
                platforms.save_platform(dict(id="mine", name="崩溃后编辑"), root=peer.hub.root)
                path = peer.hub.root / "integrations/platforms.json"
                mine = path.read_bytes()
                restored = Cloud(Service(peer.hub.root))
                self.assertTrue(restored.status()["pending_pull"])
                restored.auto_push(idle_seconds=0)
                self.assertEqual(path.read_bytes(), mine)
                state = restored.status()
                self.assertFalse(state["pending_pull"])
                self.assertTrue(state["dirty"])
                self.assertEqual(state["base_snapshot_id"], snap["snapshot_id"])
                copies = list(restored.backups.glob("platforms.recovery.*.json"))
                if incoming:
                    copy, = copies
                    self.assertEqual(copy.read_bytes(), (self.root / "integrations/platforms.json").read_bytes())
                else:
                    self.assertFalse(copies)
                self.assertEqual(restored.push()["platforms_sha256"], sha256(mine).hexdigest())

    def test_pull_state_write_failure_survives_concurrent_change(self):
        self.hub.record("项目", "fact", "新库", "远端")
        platforms.save_platform(dict(id="newpeer", name="平台"), root=self.root)
        snap = self.a.push()
        replace = os.replace

        def fail(src, dest):
            if dest == self.b.state.path:
                raise OSError("状态文件被占用")
            replace(src, dest)

        with patch("os.replace", fail), self.assertRaisesRegex(OSError, "状态文件被占用"):
            self.b.pull()
        self.assertTrue(self.b.status()["pending_pull"])
        self.b.hub.record("项目", "fact", "并发", "本地", sync=False)
        restarted = Cloud(Service(self.b.hub.root))
        restarted.auto_push(idle_seconds=0)
        state = restarted.status()
        self.assertFalse(state["pending_pull"])
        self.assertEqual(state["synced_change_seq"], snap["change_seq"])
        self.assertTrue(state["dirty"])

    def test_bad_fts_refuses_push(self):
        self.hub.record("项目", "fact", "索引", "正文")
        for sql in ("DELETE FROM fts_terms", "UPDATE fts_tri SET raw='corrupt'",
                    "INSERT INTO fts_tri(rowid,raw) VALUES(900,'extra')"):
            with self.subTest(sql=sql):
                with self.hub.db.write() as conn:
                    conn.execute(sql)
                with self.assertRaises(HubError) as err:
                    self.a.push()
                self.assertEqual(err.exception.code, "INVALID_SNAPSHOT")
                self.hub.rebuild_index()

    def test_valid_checksums_but_missing_fts_blocks_fast_forward(self):
        self.hub.record("项目", "fact", "标题", "内容")
        sid = self.a.push()["snapshot_id"]
        package = self.directory / "snapshots" / (sid + ".zip")
        with zipfile.ZipFile(package) as z:
            contents = {name: z.read(name) for name in z.namelist()}
        database = self.root / "corrupt.sqlite3"
        database.write_bytes(contents["snapshot.sqlite3"])
        with closing(sqlite3.connect(database, autocommit=True)) as conn:
            conn.execute("DELETE FROM fts_terms")
        contents["snapshot.sqlite3"] = database.read_bytes()
        m = json.loads(contents["manifest.json"])
        m["db_sha256"] = sha256(contents["snapshot.sqlite3"]).hexdigest()
        contents["manifest.json"] = compact(m).encode()
        with zipfile.ZipFile(package, "w") as z:
            for name, data in contents.items():
                z.writestr(name, data)
        m.update(zip_sha256=sha256(package.read_bytes()).hexdigest(), zip_size=package.stat().st_size)
        package.with_suffix(".manifest.json").write_text(compact(m), encoding="utf-8")
        with self.assertRaises(HubError) as err:
            self.b.pull(sid)
        self.assertEqual(err.exception.code, "INVALID_SNAPSHOT")
        self.assertEqual(self.b.hub.verify()["memories"], 0)

    def test_duplicate_jsonl_key_rolls_back_all_lines(self):
        path = self.root / "duplicate.jsonl"
        good = compact(dict(scope="项目", kind="fact", title="标题", body="正文"))
        path.write_text(good + "\n" + good[:-1] + ',"visibility":"private","visibility":"shareable"}\n',
                        encoding="utf-8")
        with self.assertRaises(HubError) as err:
            self.hub.import_jsonl(path)
        self.assertEqual(err.exception.code, "INVALID_ARGUMENT")
        self.assertIn("第 2 行", err.exception.message)
        self.assertEqual(self.hub.verify()["memories"], 0)

    def test_handoff_explicit_metadata_and_cli_omission(self):
        from memhub.cli import dispatch, parser

        def handoff(vid, *args):
            opts = vars(parser().parse_args(["--root", str(self.root), "handoff", "--scope", "项目",
                        "--task", "进展", "--title", "标题", "--body", "正文", "--expected-vid", str(vid), *args]))
            opts.pop("json")
            return dispatch(**opts)

        first = self.hub.handoff("项目", "进展", "初版", "内容")
        second = self.hub.handoff("项目", "进展", "第二版", "内容", expected_vid=first["vid"],
                                  visibility="private", pinned=True)
        row = self.hub.timeline(mid=first["mid"])["items"][0]
        self.assertEqual((row["visibility"], row["pinned"]), ("private", 1))
        self.assertEqual(row["meta_device"], self.hub.device_id)
        third = handoff(second["vid"])
        retained = self.hub.browse()["items"][0]
        self.assertEqual((retained["visibility"], retained["pinned"]), ("private", 1))
        with self.assertRaisesRegex(HubError, "private"):
            handoff(third["vid"], "--visibility", "shareable", "--no-pinned")
        self.assertEqual(self.hub.timeline(mid=first["mid"])["items"][0]["vuid"], third["vuid"])
        handoff(third["vid"], "--no-pinned")
        latest = self.hub.timeline(mid=first["mid"])["items"][0]
        self.assertEqual((latest["visibility"], latest["pinned"]), ("private", 0))
        self.assertGreater(latest["meta_updated_at"], row["meta_updated_at"])

    def interrupted_push(self):
        def interrupt(point):
            if point == "push_manifest":
                raise RuntimeError("断电")

        self.hub.record("项目", "fact", "变更", "内容", sync=False)
        with patch.object(models, "fault_hook", interrupt), self.assertRaisesRegex(RuntimeError, "断电"):
            self.a.push()
        return next((self.directory / "snapshots").glob("*.zip"))

    def test_missing_zip_and_broken_stage_do_not_advance(self):
        path = self.interrupted_push()
        path.unlink()
        self.a.stage.write_bytes(b"incomplete")
        with self.assertRaises(HubError) as error:
            self.a.push()
        self.assertEqual(error.exception.code, "CLOUD_SYNCING")
        state = self.a.status()
        self.assertTrue(state["pending_push"])
        self.assertIsNone(state["synced_change_seq"])
        self.assertIsNone(state["last_push"])
        self.assertFalse(list((self.directory / "heads").iterdir()))
        self.assertEqual(self.a.stage.read_bytes(), b"incomplete")

    def test_restore_published_zip_from_verified_stage(self):
        path = self.interrupted_push()
        data = path.read_bytes()
        for damage in (None, data[:100], bytes(len(data))):
            with self.subTest(size=None if damage is None else len(damage)):
                if damage is None:
                    path.unlink()
                else:
                    path.write_bytes(damage)
                def stop(point):
                    if point == "push_head":
                        raise RuntimeError("断电")
                with patch.object(models, "fault_hook", stop), self.assertRaises(RuntimeError):
                    self.a.push()
                self.assertEqual(path.read_bytes(), data)
        self.assertEqual(self.a.push()["snapshot_id"], path.stem)
        self.assertFalse(self.a.status()["dirty"])

    def test_skip_redirected_leaves_and_reject_zip_link(self):
        path = self.interrupted_push()
        self.a.push()
        leaves = {path.with_suffix(".manifest.json"), next((self.directory / "heads").iterdir())}
        original = Path.is_symlink
        # 普通 Windows 用户未必有创建符号链接的权限，仅替代文件类型探测。
        with patch.object(Path, "is_symlink", lambda p: p in leaves or original(p)):
            self.assertEqual(self.a.status()["snapshots"], [])
            self.assertFalse(self.a.repair_head()["repaired"])
        with patch.object(Path, "is_symlink", lambda p: p == path or original(p)):
            with self.assertRaises(HubError):
                self.b.pull(path.stem)
