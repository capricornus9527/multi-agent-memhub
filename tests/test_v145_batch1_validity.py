"""V1.4.5 批次 1。使用隔离双库、真实设备快照及接力来源。"""
import sqlite3
from unittest.mock import patch

from memhub import external_agent as external, lineage, web
from memhub.cloud import Cloud
from memhub.cloud_history import history, restore
from memhub.dreaming import Dreaming
from memhub.history import History
from memhub.models import HubError, compact
from memhub.service import Service
from tests.common import HubCase
from tests.test_archive_m1 import chat
from tests.test_dreaming_m2 import reviewed
from tests.test_v11_quality_gates import SessionSource, project


class RelayValidity(HubCase):
    def test_r02_reviewed_project_slot_cannot_override_redline(self):
        scope, workspace = project(self.hub, "项目")
        policy = "禁止外发"
        with patch("memhub.service.now", return_value="2023-11-01T00:00:00Z"):
            self.hub.record("global", "decision", "红线", policy, slot="policy",
                            constraint_level="redline", sync=False)
        self.hub.archive.authorize("codex", True)
        text = "外发备份"
        row = chat("窗口", cwd=str(workspace), turns=[dict(role="user", text=text, created_at=1700000000)])
        self.hub.archive.sync("codex", rows=[row], account_sig="a")
        dream = Dreaming(self.hub, lambda payload: reviewed(payload, decision=[dict(text=text, slot="policy")]))
        self.assertEqual(dream.backfill()["covered"], 1)
        self.assertEqual([item["body"] for item in self.hub.brief(scope)["items"]], [policy])

    def test_r01_main_correction_stops_archive_action_and_cached_relay(self):
        scope, workspace = project(self.hub, "演练")
        old, other = "今晚执行夜间训练", "保留样本回执"
        self.hub.archive.authorize("workbuddy", True)
        rows = [chat("旧窗口", cwd=str(workspace), turns=[
            dict(role="user", text=old, created_at=1700000000),
            dict(role="assistant", text=other, created_at=1700000100)])]
        self.hub.archive.sync("workbuddy", rows=rows, account_sig="a")
        dream = Dreaming(self.hub, lambda payload: reviewed(payload, decision=[dict(text=old)],
            dormant_candidates=[dict(text=old, tags=["算力"])]))
        self.assertEqual(dream.backfill()["covered"], 1)
        self.assertEqual(dream.current(scope)[0]["text"], old)
        self.assertEqual(dream.suggest(scope, "算力")["text"], old)
        self.hub.record(scope, "decision", "取消安排", "我取消夜间训练，不再执行", slot="stop", sync=False)
        self.assertFalse(dream.current(scope))
        self.assertIsNone(dream.suggest(scope, "算力"))
        reply = History(self.hub).relay(workspace_path=str(workspace), agent="codex")
        self.assertEqual([m["text"] for m in reply["messages"]], [other])

    def test_r01_live_relay_rechecks_correction_and_keeps_control(self):
        scope, workspace = project(self.hub, "训练")
        old, other = "今晚执行夜间训练", "准备样本"
        with patch("memhub.service.now", return_value="2023-11-01T00:00:00Z"):
            self.hub.handoff(scope, "夜间训练", "旧交接", old, sync=False)
            self.hub.handoff(scope, "样本", "独立交接", other, sync=False)
        messages = [dict(role="user", text=text) for text in (old, other)]
        source = SessionSource(self.hub, workspace, messages)
        source.history.refresh(scope=scope, force=True)
        self.hub.archive.authorize("workbuddy", True)
        cancel = "我取消夜间训练，不再执行"
        row = chat("新窗口", cwd=str(workspace), turns=[dict(role="user", text=cancel, created_at=1700000000)])
        self.hub.archive.sync("workbuddy", rows=[row], account_sig="a")
        dream = Dreaming(self.hub, lambda payload: reviewed(payload, decision=[dict(text=cancel)]))
        self.assertEqual(dream.backfill()["covered"], 1)
        reply = source.history.relay(workspace_path=str(workspace), agent="antigravity", source="codex")
        self.assertEqual([m["text"] for m in reply["messages"]], [other])
        self.assertEqual([m["title"] for m in reply["handoffs"]], ["独立交接"])


class ForkValidity(HubCase):
    def test_both_peers_block_forks_and_derivatives_until_resolution(self):
        left, right = Cloud(self.hub), Cloud(Service(self.root / "另一端"))
        for peer in (left, right):
            peer.config(self.root / "云盘")
        base = self.hub.record("训练", "decision", "争议方案", "待定", slot="plan", sync=False)
        control = self.hub.record("训练", "fact", "环境", "本机可用", sync=False)
        left.push()
        right.pull()
        snapshots = []
        for peer, side in ((left, "甲"), (right, "乙")):
            hub = peer.hub
            version = hub.supersede(base["mid"], expected_vuid=base["vuid"], body=f"采用{side}方案", sync=False)
            hub.promote_memory(base["mid"], version["vuid"], "global", slot=f"summary.{side}",
                               title=f"{side}端摘要", body=f"按{side}方案执行", sync=False)
            snapshots.append(peer.push()["snapshot_id"])

        # 双端各自拉取对端未裁决前的快照，主链分别为乙、甲。离线端无法预知另一端的改动。
        for peer, incoming, side in zip((left, right), reversed(snapshots), ("乙", "甲")):
            self.assertTrue(peer.pull(incoming)["has_open_conflicts"])
            conflict, = peer.conflicts()["items"]
            self.assertEqual(conflict["entity_type"], "version_fork")
            self.assertEqual(conflict["current"]["body"], f"采用{side}方案")
            hub = peer.hub
            external.save_agent(hub, "dot", dict(enabled=True, allowed_scopes=["训练", "global"]))
            with self.subTest(branch=side, entry="local"):
                local = (hub.recall("训练", include_global=True), hub.brief("训练"),
                         hub.meta(scope="训练", detail="compact")["brief"])
                for result in local:
                    self.assertEqual([item["mid"] for item in result["items"]], [control["mid"]])
                    self.assertTrue(result.get("pending_conflicts") or result.get("unresolved_notice"))
                self.assertFalse(hub.recall("训练", vuids=[conflict["current_vuid"]])["items"])
            with self.subTest(branch=side, entry="outbound"):
                outbound = [hub.context_pack(scope="训练")]
                for read in (external.external_recall, external.external_brief, external.external_timeline):
                    outbound.append(read(hub, "dot", limit=1))
                for result in outbound:
                    self.assertEqual([item["mid"] for item in result["items"]], [control["mid"]])
                    self.assertNotIn("争议方案", compact(result))
            with self.subTest(branch=side, entry="count"):
                counts = {r["scope"]: r["count"] for r in external.external_meta(hub, "dot")["scopes"]}
                self.assertEqual((counts["训练"], counts.get("global", 0)), (1, 0))
            with self.subTest(branch=side, entry="mid"):
                with self.assertRaises(HubError) as denied:
                    external.external_timeline(hub, "dot", mid=base["mid"])
                self.assertEqual(denied.exception.code, "FORBIDDEN")

            peer.resolve(conflict["id"], "merged", body="采用丙方案", expected_vuid=conflict["current_vuid"])
            with self.subTest(branch=side, entry="resolved"):
                for result in (hub.recall("训练", include_global=True), hub.brief("训练"), hub.context_pack(scope="训练"),
                               external.external_timeline(hub, "dot", mid=base["mid"])):
                    self.assertIn("采用丙方案", [r["body"] for r in result["items"]])
                    self.assertNotIn("按甲方案执行", compact(result))
                    self.assertNotIn("按乙方案执行", compact(result))


class ScopeValidity(HubCase):
    def _head(self, item):
        return self.hub.timeline(mid=item["mid"], limit=1)["items"][0]

    def _original(self, state="considering", visibility="private", level="redline"):
        return self.hub.record("domain:ideas", "fact", state, "原件", slot=state + visibility,
                               state=state, constraint_level=level, visibility=visibility, force=True,
                               review_after="2030-02-01T00:00:00Z", expires_at="2031-01-01T00:00:00Z",
                               evidence=[dict(kind="file", ref="来源.md")], sync=False)

    def _same(self, source, target):
        for key in ("state", "visibility", "constraint_level", "pinned", "review_after", "expires_at", "evidence"):
            self.assertEqual(target[key], source[key], key)

    def test_r03_move_back_and_forth(self):
        for state in ("considering", "deferred", "rejected", "implemented", "active"):
            for visibility in ("private", "shareable"):
                with self.subTest(state=state, visibility=visibility):
                    source = self._head(self._original(state, visibility))
                    for scope in ("图学习", "domain:ideas"):
                        options = dict(expected_meta=source["meta_revision"], request_id=source["vuid"], sync=False)
                        args = source["mid"], source["vuid"], scope
                        moved = self.hub.move_scope(*args, **options)
                        self.assertEqual(self.hub.move_scope(*args, **options), moved)
                        self.assertIsNotNone(self._head(source)["archived_at"])
                        current = self._head(moved)
                        self.assertEqual(current["scope"], scope)
                        self._same(source, current)
                        with self.hub.db.read_strict() as conn:
                            self.assertIn((current["mid"], *args[:2]), lineage.edges(conn))
                        if state in ("considering", "deferred", "rejected"):
                            self.assertNotIn(current["mid"], [i["mid"] for i in self.hub.recall(scope)["items"]])
                        source = current

    def test_r03_move_guard_and_archive_rollback(self):
        source = self._head(self._original(visibility="shareable", level="core"))
        args = source["mid"], source["vuid"], "图学习"
        self.hub.set_visibility(source["mid"], "private")
        with self.assertRaises(HubError) as error:
            self.hub.move_scope(*args, expected_meta=source["meta_revision"])
        self.assertEqual(error.exception.code, "VERSION_CONFLICT")
        # 在数据库内检查首次 INSERT 即正确，随后让归档失败，检查整笔事务回滚。
        with self.hub.db.write() as conn:
            conn.execute("""CREATE TRIGGER guard BEFORE INSERT ON memory
                WHEN NEW.state <> 'considering' OR NEW.visibility <> 'private'
                BEGIN SELECT RAISE(ABORT, 'unsafe insert'); END""")
            conn.execute("""CREATE TRIGGER fail BEFORE UPDATE OF archived_at ON memory
                BEGIN SELECT RAISE(ABORT, 'archive failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "archive failed"):
            self.hub.move_scope(*args, request_id="rollback")
        self.assertIsNone(self._head(source)["archived_at"])
        self.assertFalse(self.hub.timeline(scope="图学习")["items"])
        with self.hub.db.write() as conn:
            self.assertFalse(lineage.edges(conn))
            self.assertFalse(conn.execute("SELECT 1 FROM request_log WHERE request_id='rollback'").fetchone())
            conn.execute("DROP TRIGGER fail")
            conn.execute("DROP TRIGGER guard")
        self.hub.record("图学习", "fact", "占位", "冲突", slot=source["slot"], sync=False)
        with self.assertRaises(HubError) as error:
            self.hub.move_scope(*args, request_id="rollback")
        self.assertEqual(error.exception.code, "SLOT_CONFLICT")
        self.assertIsNone(self._head(source)["archived_at"])

    def test_r03_move_cannot_lower_constraint_by_changing_kind(self):
        source = self._head(self._original(level="core"))
        moved = self.hub.move_scope(source["mid"], source["vuid"], "项目", kind="decision", pinned=False)
        self._same(source, self._head(moved))

    def test_r03_import_copy_archive_restore_merge(self):
        row = self._head(self._original())
        item = dict(action="promote", source_mid=row["mid"], expected_vuid=row["vuid"],
                    kind="decision", target_scope="global", visibility="shareable", state="active", pinned=False)
        copied, = self.hub.apply_import([item])["results"]
        self._same(row, self._head(copied))
        moved = self.hub.move_scope(row["mid"], row["vuid"], "项目甲", archive_source=False)
        revised = self.hub.supersede(moved["mid"], expected_vuid=moved["vuid"], body="修订")
        for archived in (True, False):
            revised = self.hub.archive_memory(moved["mid"], archived, expected_vuid=revised["vuid"], reason="核对")
            self._same(row, self._head(revised))
        self.hub.merge_scope("项目甲", "项目乙")
        latest = self._head(revised)
        self.assertEqual(latest["scope"], "项目乙")
        self._same(row, latest)

    def test_r03_import_new_memory_keeps_state(self):
        item = dict(action="record", scope="项目", kind="fact", title="待验证", body="可以吗",
                    visibility="private", state="considering", constraint_level="core",
                    review_after="2030-01-01T00:00:00Z", evidence=[dict(kind="file", ref="原文.md")])
        saved, = self.hub.apply_import([item])["results"]
        row = self._head(saved)
        self.assertEqual((row["state"], row["constraint_level"], row["pinned"], row["visibility"]),
                         ("considering", "core", 1, "private"))
        self.assertEqual(row["review_after"], "2030-01-01T00:00:00.000000Z")
        self.assertEqual(row["evidence"], item["evidence"])

    def test_r03_cloud_late_pin_does_not_activate_candidate(self):
        a, b = Cloud(self.hub), Cloud(Service(self.root / "乙"))
        for peer in (a, b):
            peer.config(self.root / "云盘")
        first = self.hub.record("项目", "fact", "第一版", "现行依据")
        a.push()
        b.pull()
        candidate = self.hub.supersede(first["mid"], expected_vuid=first["vuid"], body="候选",
                                       state="considering", visibility="private", review_after="2030-01-01T00:00:00Z")
        b.hub.set_pinned(first["mid"], True)
        b.push()
        warning = a.pull()
        self.assertEqual(warning["private_count"], 1)
        self.assertTrue(a.pull(confirm_checkpoint=warning["checkpoint_token"])["merged"])
        head = self._head(first)
        self.assertEqual((head["vuid"], head["visibility"], head["pinned"]), (candidate["vuid"], "private", 1))
        self.assertEqual(head["state"], "considering")
        self.assertEqual(head["review_after"], "2030-01-01T00:00:00.000000Z")

    def test_r03_import_old_jsonl_respects_local_candidate(self):
        first = self.hub.record("项目", "fact", "候选", "同一内容")
        path = self.root / "旧导出.jsonl"
        self.hub.export_jsonl(path)
        current = self.hub.supersede(first["mid"], expected_vuid=first["vuid"], state="considering",
                                     visibility="private", review_after="2030-01-01T00:00:00Z")
        self.hub.import_jsonl(path)
        copied, = [i for i in self.hub.timeline(scope="项目")["items"] if i["mid"] != first["mid"]]
        self._same(self._head(current), copied)

    def test_r03_cloud_merged_body_retains_candidate_limits(self):
        a, b = Cloud(self.hub), Cloud(Service(self.root / "乙"))
        for peer in (a, b):
            peer.config(self.root / "云盘")
        first = self.hub.record("项目", "fact", "第一版", "现行依据")
        a.push()
        b.pull()
        candidate = self.hub.supersede(first["mid"], expected_vuid=first["vuid"], body="候选",
                                       state="considering", visibility="private", review_after="2030-01-01T00:00:00Z")
        before = self._head(candidate)
        b.hub.supersede(first["mid"], expected_vuid=first["vuid"], body="另一端")
        b.push()
        warning = a.pull()
        self.assertEqual(warning["private_count"], 1)
        self.assertTrue(a.pull(confirm_checkpoint=warning["checkpoint_token"])["has_open_conflicts"])
        conflict, = a.conflicts()["items"]
        with self.assertRaises(HubError) as error:
            self.hub.move_scope(first["mid"], conflict["current_vuid"], "另一个项目")
        self.assertEqual(error.exception.code, "CONFLICT_PENDING")
        a.resolve(conflict["id"], "merged", body="含候选的合并")
        self._same(before, self._head(first))

    def test_r03_cloud_cannot_restore_candidate_into_active(self):
        cloud = Cloud(self.hub)
        cloud.config(self.root / "云盘")
        first = self._original()
        old = cloud.push()["snapshot_id"]
        current = self.hub.supersede(first["mid"], expected_vuid=first["vuid"], body="确认结果",
                                     state="active", expected_meta=self._head(first)["meta_revision"])
        preview = history(cloud, old, mid=first["mid"])
        with self.assertRaises(HubError) as caught:
            restore(cloud, old, first["mid"], first["vuid"], expected_vuid=current["vuid"],
                    expected_meta=preview["current_meta"], expected_sha256=preview["zip_sha256"], confirm=True)
        self.assertEqual(caught.exception.code, "VERSION_CONFLICT")
        self.assertFalse(preview["can_restore"])
        self.assertEqual(self._head(first)["body"], "确认结果")


class CurrentBasis(HubCase):
    def _review(self, workspace, text, **items):
        self.hub.archive.authorize("codex", True)
        row = chat("新窗口", cwd=str(workspace), turns=[dict(role="user", text=text, created_at=1700000000)])
        self.hub.archive.sync("codex", rows=[row], account_sig="a")
        dream = Dreaming(self.hub, lambda data: reviewed(data, decision=[dict(text=text)], **items))
        self.assertEqual(dream.backfill()["covered"], 1)

    def test_r01_cancellation_not_crowded_out(self):
        scope, path = project(self.hub, "训练")
        old, stop = "今晚执行夜间训练", "我取消夜间训练，不再执行"
        with patch("memhub.service.now", return_value="2023-11-01T00:00:00Z"):
            previous = self.hub.handoff(scope, "夜间训练", "旧交接", old, sync=False)
            self.hub.handoff("同名任务", "夜间训练", "旧交接", old, sync=False)
        self.hub.handoff(scope, "校验", "检查样本", "核对样本", sync=False)
        self._review(path, stop)
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=[scope]))
        for group in ("空", "同标签", "不同标签"):
            if group == "同标签":
                items = [self.hub.record(scope, "fact", str(i), "资料", tags=["背景"], force=True, sync=False)
                         for i in range(16)]
            if group == "不同标签":
                for i, item in enumerate(items):
                    self.hub.supersede(item["mid"], expected_vuid=item["vuid"], tags=[str(i)], sync=False)
            with self.subTest(group=group):
                for tier in ("compact", "standard", "rich"):
                    brief = self.hub.brief(scope, tier=tier, mode="resume")
                    self.assertNotIn(old, compact(brief))
                    self.assertIn(stop, compact(brief))
                for result in (self.hub.recall(scope, limit=50), self.hub.meta(scope=scope, detail="compact"),
                               self.hub.context_pack(scope=scope), external.external_recall(self.hub, "dot"),
                               external.external_timeline(self.hub, "dot")):
                    self.assertNotIn("旧交接", compact(result))
                    self.assertIn("检查样本", compact(result))
                self.assertFalse(self.hub.recall(scope, vuids=[previous["vuid"]])["items"])
                self.assertEqual(self.hub.meta(scope=scope)["kind_counts"]["handoff"], 1)
                self.assertIn(old, compact(self.hub.brief("同名任务", mode="resume")))
        row, = self.hub.timeline(mid=previous["mid"])["items"]
        self.assertEqual((row["eligibility"], row["body"], row["corrections"][0]["text"]),
                         ("invalidated", old, stop))

    def test_r01_targeted_private_replacement_and_uncertain_actions(self):
        old = self.hub.record("训练", "decision", "旧策略", "采用甲", slot="policy", sync=False)
        self.hub.handoff("训练", "训练", "计划", "今晚执行夜间训练", sync=False)
        self.hub.handoff("训练", "检查", "环境", "校验本机", sync=False)
        for i, text in enumerate(("是否取消夜间训练？", "他说取消夜间训练", "“取消夜间训练”", "取消夜间训练，开玩笑的")):
            self.hub.record("训练", "decision", str(i), text, slot=str(i), force=True, sync=False)
        self.assertIn("今晚执行夜间训练", compact(self.hub.brief("训练", mode="resume")))
        self.hub.record("训练", "decision", "更正", "私有改用乙", slot="new", visibility="private",
                        evidence=[dict(kind="supersedes", ref=old["vuid"])], sync=False)
        self.hub.record("训练", "decision", "疑点", "取消夜间", slot="stop", sync=False)
        result = self.hub.recall("训练", mode="resume")
        self.assertTrue(result["unresolved_notice"])
        self.assertNotIn("今晚执行夜间训练", compact(result))
        self.assertIn("校验本机", compact(result))
        pack = self.hub.context_pack(scope="训练")
        for text in ("私有改用乙", "旧策略", "今晚执行夜间训练"):
            self.assertNotIn(text, compact(pack))
        self.assertIn("校验本机", compact(pack))

    def test_r02_slots_and_independent(self):
        for scope, body in (("global", "默认短文"), ("项目", "项目长文")):
            self.hub.record(scope, "preference", body, body, slot="length", sync=False)
        self.hub.record("global", "fact", "硬约束", "禁止发布", slot="publish",
                        constraint_level="redline", sync=False)
        self.hub.record("项目", "preference", "放宽", "允许发布", slot="publish", sync=False)
        for result in (self.hub.recall("项目", include_global=True), self.hub.brief("项目")):
            self.assertEqual({i["title"] for i in result["items"]}, {"硬约束", "项目长文"})
        self.assertEqual([r["title"] for r in self.hub.brief("项目", mode="independent")["items"]], ["硬约束"])
        self.hub.record("例外", "fact", "授权范围", "仅发布脱敏摘要", slot="publish", actor="user",
                        constraint_level="redline", expires_at="2035-01-01T00:00:00Z", sync=False)
        for year, expected in ((2034, "授权范围"), (2036, "硬约束")):
            result = self.hub.recall("例外", include_global=True, reference_time=f"{year}-01-01T00:00:00Z")
            self.assertEqual([r["title"] for r in result["items"] if r["slot"] == "publish"], [expected])

    def test_r02_receipts_do_not_hide_expansion_or_revision(self):
        scope, path = project(self.hub, "算力")
        text = "曾缺显存，可用轻量训练"
        self._review(path, text, dormant_candidates=[dict(text=text, tags=["显存"], condition="曾缺显存")])
        item = self.hub.record(scope, "fact", "环境", "显存正常", sync=False)
        self.hub.handoff(scope, "准备", "准备", "检查输入", sync=False)
        opts = dict(scope=scope, mode="resume", session_id="窗口一", query="显存")
        first = self.hub.brief(**opts, tier="rich")
        self.assertIsInstance(first["dormant"]["id"], int)
        self.assertEqual(len(first["items"]), 3)
        self.assertFalse(self.hub.brief(**opts)["items"])
        self.assertFalse(self.hub.recall(**opts, detail="full")["items"])
        expanded, = self.hub.recall(**opts, vuids=[item["vuid"]])["items"]
        self.assertEqual(expanded["body"], "显存正常")
        revised = self.hub.supersede(item["mid"], expected_vuid=item["vuid"], body="显存不足", sync=False)
        self.assertEqual([r["vuid"] for r in self.hub.recall(**opts)["items"]], [revised["vuid"]])
        opts.update(session_id="窗口二")
        self.assertIn("检查输入", compact(self.hub.brief(**opts)))

    def test_r02_web_filters_before_count_and_offset(self):
        for i in range(3):
            item = self.hub.record("项目", "fact", str(i), "正文", force=True, sync=False)
        self.hub.archive.record_tombstone("retracted_belief", item["vuid"])
        opts = dict(scope="项目", query="", status="active", limit=1, kinds=None, actor=None,
                    include_expired=False, include_archived_scopes=False)
        first = self.hub.browse(**opts)
        second = web._memory_page(self.hub, 1, **opts)
        for i, page in enumerate((first, second)):
            self.assertEqual(page["total_matched"], 2)
            self.assertEqual(page["items"][0]["title"], str(1-i))

    def test_r02_archive_revoked_during_outbound_projection(self):
        item = self.hub.record("项目", "fact", "待撤回", "旧依据", sync=False)
        self.hub.archive.initialize()
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["项目"]))
        project_row = external._project

        def revoke(row, stones):
            self.hub.archive.record_tombstone("retracted_belief", item["vuid"])
            return project_row(row, stones)

        with patch.object(external, "_project", side_effect=revoke), self.assertRaises(HubError) as error:
            external.external_recall(self.hub, "dot")
        self.assertEqual(error.exception.code, "VERSION_CONFLICT")
        self.assertFalse(external.external_recall(self.hub, "dot")["items"])

    def test_r02_old_receipt_does_not_restore_cancelled_action(self):
        args = dict(scope="项目", task="训练", title="训练计划", body="启动训练", request_id="r1", sync=False)
        old = self.hub.handoff(**args)
        self.hub.handoff("项目", "训练", "取消计划", "取消训练", state="deferred",
                         expected_vuid=old["vuid"], sync=False)
        self.assertEqual(self.hub.handoff(**args)["vuid"], old["vuid"])
        self.assertFalse(self.hub.recall("项目", vuids=[old["vuid"]])["items"])
        current, earlier = self.hub.timeline(mid=old["mid"])["items"]
        self.assertEqual((current["state"], earlier["body"]), ("deferred", "启动训练"))
        self.assertNotIn("state", earlier)
        self.assertEqual(earlier["eligibility"], "invalidated")

class ColdReviewValidity(HubCase):
    def decision(self, slot, body, *, prior=None, **opts):
        evidence = [dict(kind="replaces", ref=prior)] if prior else []
        return self.hub.record("项目", "decision", slot, body, slot=slot, evidence=evidence,
                               force=True, sync=False, **opts)

    def active(self, **options):
        return {r["mid"] for r in self.hub.recall("项目", **options)["items"]}

    def test_nonsemantic_edit_preserves_cancelled_action(self):
        a = self.decision("部署", "执行部署")
        self.decision("停用", "取消部署")
        self.assertNotIn(a["mid"], self.active())
        latest = self.hub.supersede(a["mid"], a["vid"], tags=["文档"], importance=1, sync=False)
        self.assertNotIn(a["mid"], self.active())
        new, old = self.hub.timeline(mid=a["mid"])["items"]
        self.assertEqual(new["changes"][0]["effective_at"], old["changes"][0]["effective_at"])
        self.hub.supersede(a["mid"], latest["vid"], body="执行发布", sync=False)
        self.assertIn(a["mid"], self.active())

    def test_backfilled_cancellation_cannot_override_later_action(self):
        a = self.decision("部署", "执行部署", effective_at="2025-12-01T00:00:00Z")
        self.decision("停用", "取消部署", prior=a["mid"], backfilled=True, effective_at="2025-11-01T00:00:00Z")
        self.assertIn(a["mid"], self.active())

    def test_future_cancellation_only_applies_when_due(self):
        a = self.decision("部署", "执行部署")
        stop = self.decision("停用", "取消部署", effective_at="2090-01-01T00:00:00Z")
        self.assertEqual(self.active(), {a["mid"]})
        due = "2090-01-01T00:00:00Z"
        self.assertEqual(self.active(reference_time=due), {stop["mid"]})
        self.assertEqual([r["mid"] for r in self.hub.context_pack(scope="项目", reference_time=due)["items"]],
                         [stop["mid"]])

    def test_correction_can_itself_be_replaced(self):
        a = self.decision("甲", "采用甲")
        b = self.decision("乙", "采用乙", prior=a["mid"])
        c = self.decision("丙", "采用丙", prior=b["vuid"])
        self.assertEqual(self.active(), {c["mid"]})
        self.hub.supersede(b["mid"], b["vid"], tags=["复核"], sync=False)
        self.assertEqual(self.active(), {c["mid"]})

    def test_correction_cycle_needs_review(self):
        a = self.decision("甲", "采用甲")
        b = self.decision("乙", "采用乙", prior=a["mid"])
        self.hub.supersede(a["mid"], a["vid"], evidence=[dict(kind="corrects", ref=b["mid"])], sync=False)
        self.assertFalse(self.active())
        self.assertTrue(self.hub.recall("项目")["unresolved_notice"])
        for mid in (a["mid"], b["mid"]):
            self.assertEqual(self.hub.timeline(mid=mid)["items"][0]["eligibility"], "needs_review")

    def test_redline_blocked_correction_cannot_cancel(self):
        a = self.decision("部署", "执行部署")
        self.hub.record("global", "decision", "红线", "保留部署", slot="权限", constraint_level="redline", sync=False)
        self.decision("权限", "取消部署", prior=a["mid"])
        self.assertEqual(self.active(), {a["mid"]})
        self.assertIn("执行部署", compact(self.hub.context_pack(scope="项目")))
        # 只有用户明确设置的项目红线例外才能在同槽发出更正。
        current, = self.hub.timeline(scope="项目", limit=1)["items"]
        self.hub.supersede(current["mid"], current["vid"], actor="user", constraint_level="redline", sync=False)
        self.assertEqual(self.active(), {current["mid"]})

    def test_unconfirmed_source_suspends_derived_chain(self):
        a = self.decision("执行", "采用新策略")
        b = self.hub.promote_memory(a["mid"], a["vuid"], "global", body="派生摘要", sync=False)
        c = self.hub.promote_memory(b["mid"], b["vuid"], "domain:材料", body="二次派生", sync=False)
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["global", "domain:材料"]))
        self.assertIn("派生摘要", compact(external.external_recall(self.hub, "dot")))
        self.hub.supersede(a["mid"], a["vid"], state="considering", sync=False)
        for scope, item in (("global", b), ("domain:材料", c)):
            self.assertFalse(self.hub.recall(scope)["items"])
            self.assertFalse(self.hub.context_pack(scope=scope)["items"])
            self.assertTrue(self.hub.timeline(mid=item["mid"])["items"])
        self.assertFalse(external.external_recall(self.hub, "dot")["items"])

    def test_pending_notice_independent_of_fork_head_state(self):
        a, b = Cloud(self.hub), Cloud(Service(self.root / "另一端"))
        for peer in (a, b):
            peer.config(self.root / "云盘")
        old = self.decision("部署", "初稿")
        a.push()
        b.pull()
        a.hub.supersede(old["mid"], expected_vuid=old["vuid"], body="未确认", state="considering", sync=False)
        b.hub.supersede(old["mid"], expected_vuid=old["vuid"], body="已采用", state="active", sync=False)
        a.push()
        self.assertTrue(b.pull()["has_open_conflicts"])
        self.assertEqual(b.hub.timeline(mid=old["mid"])["items"][0]["state"], "considering")
        self.assertTrue(b.hub.recall("项目").get("unresolved_notice"))
        self.assertNotIn("unresolved_notice", b.hub.recall("项目", mode="independent"))
        self.assertNotIn("unresolved_notice", b.hub.recall("无关项目"))

    def test_source_expiry_and_withdrawal_do_not_suppress_an_explicit_move(self):
        source = self.decision("候选", "执行候选")
        child = self.hub.promote_memory(source["mid"], source["vuid"], "global", sync=False)
        self.hub.archive_memory(source["mid"], True, expected_vuid=source["vuid"], sync=False)
        with self.subTest(reason="withdrawn"):
            self.assertFalse(self.hub.context_pack(scope="global")["items"])
        self.hub.archive_memory(source["mid"], False, expected_vuid=source["vuid"], sync=False)
        self.assertEqual(self.hub.context_pack(scope="global")["items"][0]["mid"], child["mid"])
        self.hub.supersede(source["mid"], source["vid"], expires_at="2020-01-01T00:00:00Z", sync=False)
        with self.subTest(reason="expired"):
            self.assertFalse(self.hub.context_pack(scope="global")["items"])
        other = self.decision("移动", "执行测试")
        moved = self.hub.move_scope(other["mid"], other["vuid"], "新项目", sync=False)
        self.assertEqual([r["mid"] for r in self.hub.recall("新项目")["items"]], [moved["mid"]])
