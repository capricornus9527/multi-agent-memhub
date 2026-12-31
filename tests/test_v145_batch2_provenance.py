"""批次 2，全部使用隔离的用户根、归档、云盘和模拟宿主。"""
from contextlib import closing
import json
import sqlite3
from unittest.mock import patch

from memhub import archive_backup, cloud_history, coordination, external_agent
from memhub.cloud import Cloud
from memhub.db import SCHEMA_VERSION
from memhub.evidence import verify_evidence
from memhub.installation import preflight
from memhub.models import HubError
from memhub.service import Service
from tests.common import HubCase
from tests.test_archive_m1 import chat


class Provenance(HubCase):
    def test_november_option_and_december_decision(self):
        with patch("memhub.service.now", return_value="2026-11-23T10:00:00.000000Z"):
            first = self.hub.record("计划", "fact", "旧方案", "先考虑", state="considering", sync=False)
        with patch("memhub.service.now", return_value="2026-12-02T10:00:00.000000Z"):
            self.hub.supersede(first["mid"], first["vid"], state="active", body="已确认", sync=False)
        current, old = self.hub.timeline(mid=first["mid"])["items"]
        self.assertEqual((old["historical_state"], old["state_known"], old["current_state"]),
                         ("considering", True, "active"))
        self.assertEqual(current["historical_state"], "active")
        self.assertTrue(old["changes"][0]["recorded_at"].startswith("2026-11"))
        self.assertTrue(current["changes"][0]["effective_at"].startswith("2026-12"))
        self.assertIsNone(old["changes"][0]["occurred_at"])

    def test_session_round_trip(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("one")], account_sig="a")
        cid = archive.recent_chats()["items"][0]["cid"]
        page = archive.conversation_chapter(cid, 1)
        turn, = page["turns"]
        old = dict(kind="session", ref=cid, revision=page["conversation"]["revision"],
                   snippet_hash=turn["snippet_hash"])
        exact = dict(old, seq=turn["seq"], role=turn["role"], proposer=turn["role"])
        saved = self.hub.record("计划", "fact", "原件", "引用", evidence=[exact, old], sync=False)
        item, = Service(self.root, initialize=False).timeline(mid=saved["mid"])["items"]
        self.assertEqual([verify_evidence(ref, session_revisions={cid: page}) for ref in item["evidence"]],
                         ["MATCH", "UNVERIFIABLE"])
        for kwargs in (dict(seq=True), dict(seq=0), dict(role="tool"), dict(proposer=4),
                       dict(confirmed_by_seq=1.5, confirmed_by_role="user"), dict(confirmed_by_role="user")):
            with self.subTest(kwargs=kwargs), self.assertRaises(HubError):
                self.hub.record("计划", "fact", "错误", "指针", evidence=[dict(exact, **kwargs)])

    def _rows(self, hub=None):
        with (hub or self.hub).db.read_strict() as db:
            return {r["change_id"]: dict(r) for r in db.execute("SELECT * FROM memory_change ORDER BY rowid")}

    def test_exclusive_v5_and_recovery_point(self):
        from memhub.installation import layout_path, read_layout

        old = self.hub.record("计划", "fact", "先存", "甲", state="considering", request_id="v5", sync=False)
        current = self.hub.supersede(old["mid"], old["vid"], state="active", sync=False)
        with self.hub.db.write() as db:
            db.execute("DROP TABLE memory_change")
            db.execute("PRAGMA user_version=5")
        layout = read_layout(self.root)
        layout.update(schema_version=5, data_schema_min=5, data_schema_max=5, requires_exclusive_upgrade=False)
        coordination.save_state(layout_path(self.root), layout)
        self.assertEqual(preflight(self.hub.runtime)["state"], "upgrade_required")
        with coordination.access(self.hub.runtime), self.assertRaises(HubError) as err:
            Service(self.root)
        self.assertEqual(err.exception.code, "MIGRATION_BUSY")
        with patch("memhub.db.fault", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            Service(self.root)
        self.assertEqual(preflight(self.hub.runtime)["database_version"], 5)
        point, = self.hub.db.directory.glob("hub.sqlite3.v5.*.bak")
        with closing(sqlite3.connect(point.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(db.execute("SELECT request_id FROM request_log").fetchone()[0], "v5")
            self.assertFalse(db.execute("PRAGMA table_info(memory_change)").fetchall())
        upgraded = Service(self.root)
        self.assertEqual(preflight(upgraded.runtime)["state"], "ready")
        self.assertEqual(read_layout(self.root)["dataset"], layout["dataset"])
        self.assertEqual(read_layout(self.root)["schema_version"], 6)
        self.assertEqual(self._rows(), {})
        upgraded.supersede(old["mid"], current["vid"], body="此时首次已知", sync=False)
        new, v2, v1 = upgraded.timeline(mid=old["mid"])["items"]
        self.assertEqual((new["historical_state"], new["state_known"]), ("active", True))
        for item in (v2, v1):
            self.assertEqual((item["state_known"], item["historical_state"], item["changes"]), (False, None, []))
        declaration = coordination.schema_declaration()
        self.assertEqual(declaration, dict(schema_version=6, archive_schema_version=1, data_schema_min=6,
                                           data_schema_max=6, requires_exclusive_upgrade=True))
        coordination.check_schema(declaration, package=True)
        # 仅验证当前代码在较低支持上界时的门禁。真实 v5 入口见独立子进程用例。
        with patch("memhub.coordination.SCHEMA_VERSION", 5), self.assertRaises(HubError):
            coordination.check_schema(declaration, package=True)
        with patch("memhub.db.SCHEMA_VERSION", 5):
            for access in (upgraded.db.read, upgraded.db.read_strict, upgraded.db.write):
                with self.subTest(access=access), self.assertRaises(HubError) as err, access():
                    self.fail("新版门禁错误放行不支持的库版本")
                self.assertEqual(err.exception.code, "SCHEMA_MISMATCH")

    def test_metadata_time_idempotency_and_rollback(self):
        args = dict(scope="计划", kind="fact", title="待定", body="不应进入差异",
                    occurred_at="2026-11", effective_at="2026-12-01T10:00:00+08:00",
                    backfilled=True, request_id="backfill", sync=False, state="considering")
        with patch("memhub.receipts.save", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.hub.record(**args)
        self.assertEqual(self._rows(), {})
        self.assertFalse(self.hub.timeline(scope="计划")["items"])
        first = self.hub.record(**args)
        self.assertEqual(self.hub.record(**args)["vuid"], first["vuid"])
        with self.assertRaises(HubError) as err:
            self.hub.record(**dict(args, occurred_at="2026-10"))
        self.assertEqual(err.exception.code, "IDEMPOTENCY_CONFLICT")
        mid = first["mid"]
        self.hub.set_visibility(mid, "private")
        self.hub.set_pinned(mid, True)
        archived = self.hub.archive_memory(mid, True, expected_vuid=first["vuid"], reason="撤回", sync=False)
        self.hub.archive_memory(mid, False, expected_vuid=archived["vuid"], sync=False)
        self.hub.promote_memory(mid, archived["vuid"], "domain:应用", sync=False)
        self.hub.move_scope(mid, archived["vuid"], "新计划", sync=False)
        rows = list(self._rows().values())
        self.assertEqual([r["operation"] for r in rows], [
            "record", "update_meta", "update_meta", "archive", "unarchive", "promote", "move_scope", "move_scope"])
        self.assertNotIn(args["body"], str(rows))
        self.assertEqual((rows[0]["backfilled"], rows[0]["occurred_at"], rows[0]["effective_at"]),
                         (1, "2026-11", "2026-12-01T02:00:00.000000Z"))
        self.assertEqual(rows[0]["next_meta_revision"], rows[1]["prev_meta_revision"])
        self.assertEqual(json.loads(rows[1]["before_json"]), {"visibility": "shareable"})
        self.assertEqual(json.loads(rows[1]["after_json"]), {"visibility": "private"})
        self.assertEqual(json.loads(rows[5]["source_ref_json"])["source_vuid"], archived["vuid"])
        self.assertEqual(rows[-1]["mid"], mid)

    def test_missing_middle_is_not_filled_by_current_state(self):
        a = self.hub.record("甲", "fact", "原件", "v1", state="considering", sync=False)
        b = self.hub.supersede(a["mid"], a["vid"], state="active", sync=False)
        self.hub.supersede(a["mid"], b["vid"], body="v3", sync=False)
        with self.hub.db.write() as db:
            db.execute("DELETE FROM memory_change WHERE vuid=?", (b["vuid"],))
        c, b, a = self.hub.timeline(mid=a["mid"])["items"]
        self.assertEqual([v["state_known"] for v in (c, b, a)], [False, False, True])
        self.assertEqual(c["current_state"], "active")

    def test_rebinding_old_and_new_conversations(self):
        path = self.root.parent / "目录"
        path.mkdir()
        self.hub.create_project("甲", str(path))
        archive = self.hub.archive
        archive.authorize("codex", True)
        first = chat("old", cwd=str(path))
        archive.sync("codex", rows=[first], account_sig="a")
        before, = archive.recent_chats()["items"]
        self.hub.unbind_project("甲")
        self.hub.create_project("乙", str(path))
        from memhub.models import now
        stamp = now()
        fresh = chat("new", cwd=str(path), created_at=stamp, updated_at=stamp,
                     turns=[dict(role="user", text="新项目原话", created_at=stamp)])
        report = archive.sync("codex", rows=[first, fresh], account_sig="a")
        self.assertEqual(report["binding_conflict"], 1)
        by_scope = {row["scope"]: row for row in archive.recent_chats()["items"]}
        self.assertEqual(by_scope["甲"]["cid"], before["cid"])
        self.assertTrue(before["binding_revision"])
        self.assertEqual(by_scope["甲"]["binding_revision"], before["binding_revision"])
        self.assertNotEqual(by_scope["乙"]["binding_revision"], before["binding_revision"])

    def _clouds(self):
        left, right = Cloud(self.hub), Cloud(Service(self.root / "另一端"))
        for cloud in (left, right):
            cloud.config(self.root / "云盘")
        return left, right

    def test_cloud_fork_and_resolution_keep_both_sides(self):
        a, b = self._clouds()
        old = self.hub.record("计划", "fact", "提议", "待讨论", state="considering")
        mid = old["mid"]
        self.assertEqual(a.push()["schema_version"], SCHEMA_VERSION)
        b.pull()
        a.hub.supersede(mid, expected_vuid=old["vuid"], state="active", body="采纳")
        b.hub.supersede(mid, expected_vuid=old["vuid"], state="rejected", body="否决", visibility="private")
        expected = self._rows(a.hub) | self._rows(b.hub)
        self.assertEqual(len(expected), 3)
        a.push()
        warning = b.pull()
        self.assertEqual(warning["private_count"], 1)
        self.assertTrue(b.pull(confirm_checkpoint=warning["checkpoint_token"])["merged"])
        self.assertTrue(expected.items() <= self._rows(b.hub).items())
        conflict, = b.conflicts()["items"]
        b.resolve(conflict["id"], "keep_local")
        current = b.hub.timeline(mid=mid)["items"][0]
        self.assertEqual((current["state"], current["visibility"]), ("rejected", "private"))
        self.assertEqual(current["changes"][0]["operation"], "resolve")
        b.push()
        a.pull()
        self.assertEqual(self._rows(a.hub), self._rows(b.hub))
        self.assertTrue(expected.items() <= self._rows().items())

    def _snapshot_v5(self, cloud):
        from hashlib import sha256
        import uuid
        import zipfile
        from memhub.db import file_lock, _transaction
        from memhub.models import compact, now

        # 固定旧格式。旧端没有变更表，云包也没有本机索引和待办。
        with file_lock(cloud.db.lock), cloud.db._writer() as db, _transaction(db):
            for table in ("memory_change", "memory_usage", "dedup_index"):
                db.execute(f"DROP TABLE {table}")
            db.execute("DROP TRIGGER dedup_move")
            for table in ("md_state", "md_outbox", "request_log"):
                db.execute(f"DELETE FROM {table}")
            db.execute("PRAGMA user_version=5")
            seq = db.execute("SELECT int_val FROM hub_meta WHERE key='change_seq'").fetchone()[0]
        sid = uuid.uuid4().hex
        path = self.root / "云盘" / "snapshots" / (sid + ".zip")
        path.parent.mkdir(exist_ok=True)
        m = dict(format_version=1, schema_version=5, snapshot_id=sid, parent_snapshot_ids=[],
                 device_id=cloud.hub.device_id, base_snapshot_id=None, created_at=now(), change_seq=seq,
                 platforms_sha256=None, has_open_conflicts=False, memory_count=1, version_count=1,
                 db_sha256=sha256(cloud.db.path.read_bytes()).hexdigest())
        with zipfile.ZipFile(path, "x") as z:
            z.write(cloud.db.path, "snapshot.sqlite3")
            z.writestr("memories_latest.jsonl", "")
            z.writestr("manifest.json", compact(m))
        m.update(zip_sha256=sha256(path.read_bytes()).hexdigest(), zip_size=path.stat().st_size)
        path.with_suffix(".manifest.json").write_text(compact(m), encoding="utf-8")
        return m

    def test_v5_snapshot_merge_and_single_restore_gap(self):
        a, b = self._clouds()
        first = b.hub.record("甲", "fact", "旧版", "旧内容", state="deferred", visibility="private")
        mid = first["mid"]
        old = self._snapshot_v5(b)
        self.hub.record("甲", "fact", "本机", "独有")
        local = self._rows()
        sid = old["snapshot_id"]
        self.assertTrue(a.pull(sid)["merged"])
        self.assertEqual(self._rows(), local)
        second = self.hub.supersede(mid, expected_vuid=first["vuid"], body="新内容")
        view = cloud_history.history(a, sid, mid=mid)
        self.assertTrue(view["history_gap"])
        result = cloud_history.restore(a, sid, mid, first["vuid"], confirm=True, expected_vuid=second["vuid"],
                                       expected_meta=view["current_meta"], expected_sha256=old["zip_sha256"])
        self.assertTrue(result["history_gap"])
        current = self.hub.timeline(mid=mid)["items"][0]
        self.assertEqual((current["body"], current["state"], current["visibility"]), ("旧内容", "deferred", "private"))

    def test_single_restore_carries_missing_metadata(self):
        a, b = self._clouds()
        old = self.hub.record("甲", "fact", "备选", "初版", state="considering")
        a.push()
        b.pull()
        mid = old["mid"]
        self.hub.set_visibility(mid, "private")
        snap = a.push()
        src = self._rows()
        new = b.hub.supersede(mid, expected_vuid=old["vuid"], body="临时改写")
        sid = snap["snapshot_id"]
        view = cloud_history.history(b, sid, mid=mid)
        self.assertFalse(view["history_gap"])
        opts = dict(confirm=True, expected_vuid=new["vuid"], expected_meta=view["current_meta"],
                    expected_sha256=snap["zip_sha256"])
        for _ in range(2):
            result = cloud_history.restore(b, sid, mid, old["vuid"], **opts)
            self.assertEqual((result["state"], result["visibility"]), ("considering", "private"))
        self.assertTrue(src.items() <= self._rows(b.hub).items())
        self.assertEqual(len(self._rows(b.hub)), 4)

    def test_encrypted_backup_new_and_legacy(self):
        folder = self.root / "换机盘"
        Cloud(self.hub).config(folder)
        self.hub.archive.authorize("codex", True)
        self.hub.archive.sync("codex", rows=[chat("one")], account_sig="a")
        external_agent.save_agent(self.hub, "web_chatgpt_memory", dict(enabled=True, allowed_scopes=["计划"]))
        old = self.hub.record("计划", "fact", "备选", "人工原件", state="considering")
        self.hub.set_visibility(old["mid"], "private")
        pack = archive_backup
        password = "隔离测试换机口令"
        original = pack._objects

        def v5_objects(hub, skipped, omitted_caches):
            for kind, name, raw in original(hub, skipped, omitted_caches):
                if kind == "memory":
                    doc = json.loads(raw)
                    del doc["memory_change"]
                    raw = pack._encode(doc)
                yield kind, name, raw

        # 历史密文清单格式 1，无每设备 schema_version，也没有变更数组。
        with patch.object(pack, "_objects", v5_objects):
            self.hub.backup_machine(folder, password)
        store = folder / "archive_backup"
        key, _ = pack.unlock_key(store, password)
        manifest = pack._open_json(store, key, "manifest")
        manifest["format"] = 1
        del manifest["devices"][self.hub.device_id]["schema_version"]
        del manifest["devices"][self.hub.device_id]["omitted_caches"]
        (store / "manifest.enc").write_bytes(pack.aes_gcm_encrypt(key, pack._encode(manifest), pack._aad("manifest")))
        self.assertFalse(self.hub.verify_recovery(folder, password)["verified_recovery"])
        for version in (5, SCHEMA_VERSION):
            if version == SCHEMA_VERSION:
                self.hub.backup_machine(folder, password)
            target = self.root / f"新根{version}"
            recovered = pack.restore_machine(folder, password, target_root=target)
            self.assertEqual(recovered["source_schema_version"], version)
            self.assertEqual(recovered["missing"], ["memory_change"] if version == 5 else [])
            self.assertEqual(recovered["omitted_caches"],
                             None if version == 5 else dict(dream_batch=1, dream_extract=0))
            fresh = Service(target)
            self.assertEqual(preflight(fresh.runtime)["database_version"], SCHEMA_VERSION)
            self.assertFalse(fresh.archive.grants())
            self.assertFalse(external_agent.get_agent(fresh, "web_chatgpt_memory")["enabled"])
            self.assertEqual(self._rows(fresh), {} if version == 5 else self._rows())
            saved, = fresh.timeline(mid=old["mid"])["items"]
            self.assertEqual((saved["visibility"], saved["state"], saved["state_known"]),
                             ("private", "considering", version != 5))

    def test_concurrent_metadata_restrictions_do_not_lose_to_clock_skew(self):
        a, b = self._clouds()
        item = self.hub.record("计划", "fact", "保留两端", "先存档")
        a.push()
        b.pull()
        mid = item["mid"]
        with patch("memhub.service.now", return_value="2038-01-01T00:00:00.000000Z"):
            a.hub.set_pinned(mid, True)
        b.hub.set_archived(mid, True)
        a.push()
        self.assertTrue(b.pull()["merged"])
        saved, = b.hub.timeline(mid=mid)["items"]
        self.assertIsNotNone(saved["archived_at"])
        self.assertTrue(saved["pinned"])

    def test_markdown_resolution_records_choice(self):
        old = self.hub.record("计划", "fact", "原件", "行一")
        path, = (self.root / "views").glob("*/*/*.md")
        path.write_bytes(path.read_bytes().replace("行一".encode(), "本地行".encode()))
        self.hub.supersede(old["mid"], old["vid"], body="远端行")
        conflict, = self.hub.conflicts()["items"]
        self.hub.resolve(conflict["id"], "db")
        item = self.hub.timeline(mid=old["mid"])["items"][0]
        self.assertEqual(item["body"], "远端行")
        self.assertEqual(item["changes"][-1]["source_ref"]["resolution"], "db")

    def test_proposal_and_confirmation_use_distinct_turns(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        rows = [chat("two", turns=[dict(role="assistant", text="提议", created_at=1700000000),
                                   dict(role="user", text="同意", created_at=1700000001)])]
        archive.sync("codex", rows=rows, account_sig="a")
        cid = archive.recent_chats()["items"][0]["cid"]
        page = archive.conversation_chapter(cid, 1)
        ref = dict(kind="session", ref=cid, role="assistant", proposer="assistant", seq=1,
                   revision=page["conversation"]["revision"], snippet_hash=page["turns"][0]["snippet_hash"],
                   confirmed_by_seq=2, confirmed_by_role="user")
        item = self.hub.record("甲", "fact", "提议", "原件", evidence=[ref], sync=False)
        stored, = self.hub.timeline(mid=item["mid"])["items"][0]["evidence"]
        self.assertEqual(verify_evidence(stored, session_revisions={cid: page}), "MATCH")
        self.assertEqual(verify_evidence(dict(stored, confirmed_by_role="assistant"),
                                         session_revisions={cid: page}), "MISMATCH")
        with self.assertRaises(HubError):
            self.hub.record("甲", "fact", "错位", "错位", evidence=[dict(ref, confirmed_by_seq=1)], sync=False)
        old = dict(kind="session", ref=cid, revision=ref["revision"], start_line=1)
        self.assertEqual(verify_evidence(old, session_revisions={cid: page}), "UNVERIFIABLE")

    def test_old_cid_blocked_in_live_relay_and_same_name_rebinding(self):
        from tests.test_v11_quality_gates import SessionSource, project

        scope, path = project(self.hub, "协作")
        source = SessionSource(self.hub, path, [dict(role="user", text="旧原话")])
        archive = self.hub.archive
        archive.authorize("codex", True)
        row = chat("first", cwd=str(path))
        archive.sync("codex", rows=[row], account_sig="a")
        for target in ("乙", scope):
            self.hub.unbind_project(scope if target == "乙" else "乙")
            if target == scope:
                self.hub.rebind_project(scope, None, str(path))
            else:
                self.hub.create_project(target, str(path))
            archive.sync("codex", rows=[row], account_sig="a")
            source.history.refresh(scope=target, force=True)
            result = source.history.relay(workspace_path=str(path), agent="antigravity")
            self.assertEqual(result["status"], "unavailable")
            self.assertNotIn("旧原话", str(result))

    def test_existing_mcp_write_contract_carries_session_evidence(self):
        from tests.test_mcp import PipePeer

        peer = PipePeer(self, "provenance")
        peer.initialize()
        evidence = dict(kind="session", ref="合成会话", revision="r1", role="user", seq=1)
        args = dict(scope="甲", kind="fact", title="摘录", body="待核", state="considering",
                    occurred_at="2026-11", backfilled=True)
        saved = peer.call(3, "memory_record", evidence=[evidence], **args)
        version, = peer.call(4, "memory_timeline", mid=saved["mid"])["items"]
        self.assertEqual(version["evidence"], [evidence])
        self.assertTrue(version["changes"][0]["backfilled"])
        peer.rejected(5, "memory_record", dict(args, evidence=[dict(evidence, seq=True)]))

    def test_move_alias_privacy_cascade_and_missing_meta_link(self):
        source = self.hub.record("原项目", "fact", "来源", "人工原件")
        child = self.hub.promote_memory(source["mid"], source["vuid"], "global")
        self.hub.merge_scope("原项目", "合并项目")
        self.hub.set_visibility(source["mid"], "private")
        original, = self.hub.timeline(mid=source["mid"])["items"]
        derived, = self.hub.timeline(mid=child["mid"])["items"]
        self.assertEqual(original["scope"], "合并项目")
        self.assertEqual(derived["visibility"], "private")
        self.assertEqual([e["operation"] for e in derived["changes"]], ["promote", "restrict_derived"])
        moved, = [e for e in original["changes"] if e["operation"] == "merge_scope"]
        self.assertEqual((moved["before"], moved["after"]), ({"scope": "原项目"}, {"scope": "合并项目"}))
        self.hub.supersede(source["mid"], expected_vuid=source["vuid"], body="同资格新版本")
        self.assertTrue(self.hub.timeline(mid=source["mid"])["items"][0]["state_known"])
        with self.hub.db.write() as db:
            db.execute("DELETE FROM memory_change WHERE change_id=?", (moved["change_id"],))
        self.assertFalse(self.hub.timeline(mid=source["mid"])["items"][0]["state_known"])

    def test_unsupported_and_corrupt_database_versions(self):
        for number in (0, -1, 5, SCHEMA_VERSION + 1):
            hub = Service(self.root / str(number))
            with hub.db.write() as db:
                db.execute(f"PRAGMA user_version={number}")
            for access in (hub.db.read, hub.db.read_strict, hub.db.write):
                with self.subTest(version=number, access=access), self.assertRaises(HubError), access():
                    self.fail("非法版本获准读写")
            with self.assertRaises(HubError):
                hub.db.initialize()

    def test_frozen_v5_entry_during_exclusive_upgrade(self):
        import subprocess
        import sys
        from tests.common import FLAGS, ROOT, environment
        from memhub.installation import layout_path, read_layout

        # 冻结整个 Python 包，直接在子进程内存中加载，不复用本轮导入的新版模块。
        env = environment(self.root)
        source = subprocess.run(["git", "archive", "--format=zip",
                                 "cce1c08401219dd1eb6053e723414b70a1c14f7e", "memhub"],
                                cwd=ROOT, env=env, capture_output=True, check=True, timeout=30).stdout
        code = """
import importlib.util, io, json, sys, zipfile
from pathlib import Path
files = zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read()))
class Frozen:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] == 'memhub':
            return importlib.util.spec_from_loader(fullname, self, is_package=fullname == 'memhub')
    def create_module(self, spec):
        return None
    def exec_module(self, module):
        name = module.__name__.replace('.', '/')
        name += '/__init__.py' if name == 'memhub' else '.py'
        module.__file__ = str(Path(name).resolve())
        exec(compile(files.read(name), module.__file__, 'exec'), module.__dict__)
sys.meta_path.insert(0, Frozen())
from memhub.cli import dispatch
from memhub.db import Database, SCHEMA_VERSION
from memhub.models import HubError
root = Path(sys.argv[1])
result = [SCHEMA_VERSION]
for command in ('verify', 'init'):
    try:
        dispatch(command, root)
    except HubError as exc:
        result.append(exc.code)
    else:
        result.append('ok')
if sys.argv[2] == 'after':
    with Database(root).read_strict() as db:
        result.append(db.execute('PRAGMA user_version').fetchone()[0])
print(json.dumps(result))
"""
        def probe(stage):
            result = subprocess.run([sys.executable, *FLAGS, "-c", code, self.root, stage],
                                    input=source, cwd=ROOT, env=env, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
            return json.loads(result.stdout)

        with self.hub.db.write() as db:
            db.execute("DROP TABLE memory_change")
            db.execute("PRAGMA user_version=5")
        layout = read_layout(self.root)
        coordination.save_state(layout_path(self.root),
                                {k: v for k, v in layout.items() if k not in coordination.schema_declaration()})
        self.assertEqual(probe("before"), [5, "ok", "ok"])
        observed = []

        def during(point):
            if point == "v6_changes_created":
                observed.append(probe("during"))

        with patch("memhub.db.fault", side_effect=during):
            Service(self.root)
        self.assertEqual(observed, [[5, "MIGRATION_BUSY", "MIGRATION_BUSY"]])
        # 冻结版 CLI 受布局拦截，但直接调用它的 read_strict 仍可读到 v6 库头。
        self.assertEqual(probe("after"), [5, "SCHEMA_MISMATCH", "SCHEMA_MISMATCH", 6])
