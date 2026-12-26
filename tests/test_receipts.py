"""同一数据集的本机回执跨云盘替换验证。两份用户资料和模拟云盘均在同一夹具内。"""
import json
from hashlib import sha256
from unittest.mock import patch

from memhub import models
from memhub.cloud import Cloud
from memhub.db import Database
from memhub.models import HubError, compact, now
from memhub.search import index_version
from memhub.service import Service
from tests.common import HubCase
from tests.test_v4_migration import legacy_database


class ReceiptTests(HubCase):
    def setUp(self):
        super().setUp()
        self.a = Cloud(self.hub)
        self.b = Cloud(Service(self.root / "另一设备"))
        for device in (self.a, self.b):
            device.config(self.root / "模拟云盘")

    def test_forced_record_after_fast_forward_keeps_only_local_receipt(self):
        args = dict(scope="global", kind="fact", title="原请求", body="旧记录", request_id="same", force=True)
        first = self.hub.record(**args)
        self.a.push()
        self.b.pull()
        other = self.b.hub.record(**dict(args, body="另一设备同名请求"))
        self.b.push()
        self.assertFalse(self.a.pull()["merged"])
        self.assertNotEqual(first["mid"], other["mid"])
        self.assertEqual(self.hub.record(**args), first)
        with self.assertRaises(HubError) as caught:
            self.hub.record(**dict(args, body="另一设备同名请求"))
        self.assertEqual(caught.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.hub.verify()["versions"], 2)

    def test_old_jsonl_cannot_restore_shared_copy_of_private_source(self):
        source = self.hub.record("global", "fact", "旧版", "撤回材料")
        path = self.root / "旧导出.jsonl"
        self.hub.export_jsonl(path)
        self.hub.supersede(source["mid"], source["vid"], body="新版", visibility="private")
        self.hub.import_jsonl(path)
        copied, = [i for i in self.hub.browse()["items"] if i["mid"] != source["mid"]]
        self.assertEqual((copied["body"], copied["visibility"]), ("撤回材料", "private"))

    def test_private_source_restricts_remote_move_and_further_promotion(self):
        source = self.hub.record("项目", "fact", "标题", "收回公开的材料")
        self.a.push()
        self.b.pull()
        self.hub.set_visibility(source["mid"], "private")
        moved = self.b.hub.move_scope(source["mid"], source["vuid"], "另一项目")
        promoted = self.b.hub.promote_memory(moved["mid"], moved["vuid"], "global")
        self.a.push()
        self.b.push()
        self.assertTrue(self.b.pull()["merged"])
        self.b.push()
        self.assertFalse(self.a.pull()["merged"])
        for hub in (self.hub, self.b.hub):
            for ref in (source, moved, promoted):
                self.assertEqual(hub.timeline(mid=ref["mid"])["items"][0]["visibility"], "private")

    def test_v3_signature_and_receipt_only_recover_the_exact_migrated_revision(self):
        # v3 的 result_json 只有本机版号，升级时保留原 vid 并为每个版本分配 vuid。
        root = self.root / "旧版"
        payload = dict(scope="global", kind="fact", title="旧版", body="保留", slot=None, tags=None,
                       importance=0.5, actor="user", reason="", expires_at=None)
        digest = sha256(compact(["record", payload]).encode()).hexdigest()
        mid, stamp = "a" * 32, now()
        with legacy_database(Database(root)) as db:
            db.execute("INSERT INTO memory VALUES(?,'global','fact',NULL,?)", (mid, stamp))
            db.execute("""INSERT INTO version VALUES(7,?,1,NULL,'旧版','保留','[]',0.5,'user','',?,NULL)""",
                       (mid, stamp))
            index_version(db, db.execute("SELECT * FROM current_version").fetchone())
            for key, rev in (("known", 1), ("unknown", 2)):
                result = compact(dict(mid=mid, vid=7, rev=rev, sync_status="pending"))
                db.execute("INSERT INTO request_log VALUES(?,?,?,?)", (key, digest, result, stamp))
        restored = Service(root)
        item = restored.record(**payload, request_id="known", force=True)
        self.assertEqual(item["vuid"], restored.timeline(mid=mid)["items"][0]["vuid"])
        with self.assertRaisesRegex(HubError, "无法核实"):
            restored.record(**payload, request_id="unknown", force=True)
        self.assertEqual(restored.verify()["versions"], 1)

    def test_diverged_vid_remap_and_missing_fork_never_reexecutes(self):
        first = self.hub.record("global", "fact", "同源", "开始")
        self.a.push()
        self.b.pull()
        edit = dict(mid=first["mid"], body="本地版", expected_vuid=first["vuid"], request_id="edit")
        self.hub.supersede(**edit)
        append = dict(scope="global", kind="fact", title="本机", body="追加", request_id="add", force=True)
        local = self.hub.record(**append)
        self.b.hub.supersede(first["mid"], first["vid"], body="另一分叉")
        self.b.hub.record("global", "fact", "占用旧版号", "其他设备")
        self.b.push()
        self.assertTrue(self.a.pull()["merged"])
        replay = self.hub.record(**append)
        self.assertNotEqual(local["vid"], replay["vid"])
        self.assertEqual(local["vuid"], replay["vuid"])
        self.assertEqual(self.hub.timeline(mid=local["mid"])["items"][0]["vid"], replay["vid"])
        with self.assertRaises(HubError) as pending:
            self.hub.supersede(**edit)
        self.assertEqual(pending.exception.code, "RECEIPT_UNVERIFIED")
        with self.assertRaises(HubError) as conflict:
            self.hub.supersede(**dict(edit, body="换参"))
        self.assertEqual(conflict.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.hub.verify()["versions"], 4)

    def test_late_sync_cannot_write_old_vid_over_mapped_receipt(self):
        self.hub.record("global", "fact", "基线", "已有")
        self.a.push()
        self.b.pull()
        self.b.hub.record("global", "fact", "远端", "先写")
        self.b.push()

        def interrupt(point):
            if point == "committed":
                self.hub.sync()
                self.assertTrue(self.a.pull()["merged"])

        args = dict(scope="global", kind="fact", title="本机", body="已提交", request_id="late")
        with patch.object(models, "fault_hook", interrupt):
            first = self.hub.record(**args)
        current = self.hub.timeline(mid=first["mid"])["items"][0]
        self.assertEqual(first["vid"], current["vid"])
        with self.hub.db.read_strict() as conn:
            saved = conn.execute("SELECT result_json FROM request_log WHERE request_id='late'").fetchone()[0]
        self.assertEqual(json.loads(saved)["vid"], current["vid"])
        self.assertEqual(self.hub.record(**args), first)

    def test_crash_after_replace_preserves_archive_move_and_late_receipt_without_material(self):
        args = dict(scope="global", kind="fact", title="原请求", body="正文", request_id="first")
        first = self.hub.record(**args)
        move = dict(source_mid=first["mid"], expected_vuid=first["vuid"], target_scope="项目", request_id="move")
        moved = self.hub.move_scope(**move)
        archive = dict(mid=moved["mid"], archived=True, expected_vuid=moved["vuid"], request_id="archive")
        previous = self.hub.archive_memory(**archive)
        self.a.push()
        self.b.pull()
        self.b.hub.record("global", "fact", "外机", "远端写入")
        self.b.push()
        late = dict(archive, request_id="late", sync=False)
        with self.hub.db.write() as db:
            db.execute("""UPDATE request_log SET result_json=json_set(result_json,'$.body','敏感正文',
                '$.title','旧标题','$.scope_alignment','旧路径') WHERE request_id='first'""")

        def interrupt(point):
            if point == "pull_before_replace":
                self.hub.archive_memory(**late)  # 同状态，无业务水位变化。
            if point == "pull_db":
                raise RuntimeError("替换后中断")

        with patch.object(models, "fault_hook", interrupt), self.assertRaisesRegex(RuntimeError, "替换后中断"):
            self.a.pull()
        reopened = Service(self.root)
        Cloud(reopened).pull()
        self.assertEqual(reopened.record(**args), first)
        self.assertEqual(reopened.move_scope(**move), moved)
        self.assertEqual(reopened.archive_memory(**archive), previous)
        with self.assertRaises(HubError) as conflict:
            reopened.archive_memory(**dict(late, archived=False))
        self.assertEqual(conflict.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_batch_and_file_import_retries_are_scoped_to_original_payload(self):
        items = [dict(action="record", scope="global", kind="fact", title=n, body="强制新增", force=True)
                 for n in ("甲", "乙")]
        first = self.hub.apply_import(dict(items=items, request_id="batch"))
        path = self.root / "整批.jsonl"
        path.write_text("\n".join(map(json.dumps, items)), encoding="utf-8")
        self.hub.import_jsonl(path, request_id="file")
        self.a.push()
        self.b.pull()
        self.b.hub.record("global", "fact", "远端", "变更")
        self.b.push()
        self.a.pull()
        self.assertEqual(self.hub.apply_import(items, request_id="batch"), first)
        self.assertEqual(self.hub.import_jsonl(path, request_id="file")["imported"], 2)
        self.assertEqual(self.hub.verify()["versions"], 5)
        with self.assertRaises(HubError):
            self.hub.apply_import(items[:1], request_id="batch")
        path.write_text("{}", encoding="utf-8")
        with self.assertRaises(HubError) as exc:
            self.hub.import_jsonl(path, request_id="file")
        self.assertEqual(exc.exception.code, "IDEMPOTENCY_CONFLICT")
