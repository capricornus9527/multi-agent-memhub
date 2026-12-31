"""V1.4.4 cce1c08 的现象基线。批次 1–6 已转为正式回归门禁。
用 -m tests.test_v145_batch0_compat --target [类.方法] 单独跑目标红测。
档案附加表使用正式区间格式。所有根、宿主和管道均由 tests 隔离。
"""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

from memhub import archive_backup, cloud_history, coordination, external_agent as external, steward, web
from memhub.archive_collectors import collect_codex
from memhub.cloud import Cloud
from memhub.db import SCHEMA_VERSION
from memhub.consolidation import bind
from memhub.dreaming import Dreaming
from memhub.evidence import verify_evidence
from memhub.history import History
from memhub.migration_db import inspect_databases
from memhub.models import HubError
from memhub.service import Service
from tests.common import ENTRY, FLAGS, ROOT, HubCase, environment
from tests.test_archive_m1 import chat
from tests.test_dreaming_m2 import reviewed
from tests.test_mcp import PipePeer, frame
from tests.test_web_and_platforms import WebCase

TARGET = __name__ == "__main__" and "--target" in sys.argv
IDEAS = "domain:ideas"
WEB = "web_chatgpt_memory"
IDEA = dict(scope=IDEAS, kind="fact", slot="idea.batch0", title="稀疏更新", body="稳定节点能否少算几轮？",
            state="considering", visibility="private", review_after="2030-01-01T00:00:00Z")


def _extend(root):
    """候选进程。沿用产品锁和事务，仅插入一个档案区间标记。"""
    hub = Service(Path(root))
    with hub.archive._write() as db:
        if not db.execute("SELECT 1 FROM dream_batch WHERE stage='archived'").fetchone():
            raise AssertionError("新会话未登记已归档区间")


def _head(hub, mid):
    return hub.timeline(mid=mid, limit=1)["items"][0]


class CompatibilityBaseline(HubCase):
    def _peer(self, name, agent=None):
        # 独立工作树没有 .venv。只改 PipePeer 的启动路径，使用本次测试解释器。
        with patch("tests.test_mcp.PYTHON", Path(sys.executable)):
            peer = PipePeer(self, name, agent=agent, extra_args=["--propose-only"] if agent else [])
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo=dict(name="batch0", version="1")))
        self.assertEqual(peer.receive(1)["protocolVersion"], "2025-11-25")
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        return peer, {t["name"] for t in peer.receive(2)["tools"]}

    def _candidate(self):
        self.hub.archive.authorize("codex", True)
        self.hub.archive.sync("codex", rows=[chat("one")], account_sig="a")
        command = "import sys; from tests.test_v145_batch0_compat import _extend; _extend(sys.argv[1])"
        result = subprocess.run([sys.executable, *FLAGS, "-c", command, self.root], cwd=ROOT,
                                env=environment(self.root), capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def _check(self, context, version, table, readonly, count=1):
        with context as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], int(readonly))
            self.assertEqual(db.execute("PRAGMA wal_autocheckpoint").fetchone()[0], 0)
            self.assertEqual([r[0] for r in db.execute("PRAGMA integrity_check")], ["ok"])
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count)

    def test_r03_live_save_revise_move(self):
        peer, tools = self._peer("existing")
        self.assertNotIn("memory_move_scope", tools)
        before = peer.call(3, "memory_record", **IDEA)
        mid = before["mid"]
        original = _head(self.hub, mid)
        self.assertEqual((original["state"], original["visibility"]), ("considering", "private"))
        self._candidate()
        readonly = Service(self.root, initialize=False)
        reopened = Service(self.root)
        for hub, ro in ((readonly, True), (reopened, False)):
            self._check(hub.db.read_strict() if ro else hub.db.write(), SCHEMA_VERSION, "memory_change", ro)
            self._check(hub.archive._read() if ro else hub.archive._write(), 1, "dream_batch", ro)
        self.assertEqual(inspect_databases(self.root)[self.hub.db.path.name]["version"], SCHEMA_VERSION)
        revised = peer.call(4, "memory_supersede", mid=mid, expected_vuid=before["vuid"], body="能否分层更新？")
        current = _head(readonly, mid)
        self.assertEqual(current["vuid"], revised["vuid"])
        for field in ("state", "visibility", "review_after"):
            self.assertEqual(current[field], original[field])
        peer.rejected(5, "memory_supersede", dict(mid=mid, expected_vuid=revised["vuid"],
                                                  visibility="shareable"))
        # 旧 Web 调用 Service 移动。旧 MCP 本身不提供此工具。
        moved = self.hub.move_scope(mid, revised["vuid"], "图学习")
        self.assertNotEqual(moved["mid"], mid)
        self.assertIsNotNone(_head(readonly, mid)["archived_at"])
        new, = peer.call(6, "memory_timeline", mid=moved["mid"])["items"]
        self.assertEqual((new["kind"], new["body"], new["visibility"]), ("fact", "能否分层更新？", "private"))
        with readonly.db.read_strict() as db:
            self.assertCountEqual([tuple(r) for r in db.execute("SELECT operation,mid,vuid FROM memory_change")],
                                  [("record", mid, before["vuid"]), ("supersede", mid, revised["vuid"]),
                                   ("move_scope", mid, revised["vuid"]), ("move_scope", moved["mid"], moved["vuid"])])
        self.assertEqual((new["state"], new["review_after"]),
                         ("considering", original["review_after"]))

    def test_native_slot_without_review_is_not_a_guard(self):
        peer, _ = self._peer("old-native")
        self.hub.record("global", "fact", "对照", "普通资料")
        self._candidate()
        # 候选表已经存在。原生的专用槽、无复查期、私有和非置顶并不限制旧版显式改状态。
        args = dict(IDEA)
        del args["review_after"]
        saved = peer.call(3, "memory_record", **args)
        mid = saved["mid"]
        self.assertEqual(self.hub.recall(IDEAS)["items"], [])
        peer.call(4, "memory_supersede", mid=mid, expected_vuid=saved["vuid"], state="active")
        row = _head(self.hub, mid)
        self.assertEqual((row["state"], row["visibility"], row["slot"]), ("active", "private", args["slot"]))
        self.assertEqual(self.hub.recall(IDEAS)["items"][0]["mid"], mid)
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory_change WHERE mid=?", (mid,)).fetchone()[0], 2)

    def test_exclusive_gate_and_version_only_probe(self):
        peer, _ = self._peer("old")
        mid = self.hub.record(**IDEA)["mid"]
        with self.assertRaises(HubError) as busy, coordination.access(self.hub.runtime, exclusive=True):
            self.fail("旧 MCP 存活时不应拿到独占锁")
        self.assertEqual(busy.exception.code, "MIGRATION_BUSY")
        coordination.check_schema(coordination.schema_declaration())
        for declaration in (dict(schema_version=SCHEMA_VERSION + 1), dict(archive_schema_version=2),
                            dict(requires_exclusive_upgrade=True)):
            with self.assertRaises(HubError) as mismatch:
                coordination.check_schema(declaration)
            self.assertEqual(mismatch.exception.code, "SCHEMA_MISMATCH")
        # 仅证伪版本号可以封住所有访问的假设。没有执行迁移，也没有改布局。
        with self.hub.db.write() as db:
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
        peer.rejected(3, "memory_record", IDEA, "SCHEMA_MISMATCH")
        peer.rejected(4, "memory_timeline", dict(mid=mid), "SCHEMA_MISMATCH")
        peer.close()
        with coordination.access(self.hub.runtime, exclusive=True):
            with self.assertRaises(HubError) as reopen:
                Service(self.root)
            self.assertEqual(reopen.exception.code, "SCHEMA_VERSION")

    def test_cloud_fast_forward_then_divergent_merge(self):
        a, b = Cloud(self.hub), Cloud(Service(self.root / "另一端"))
        for machine in (a, b):
            machine.config(self.root / "云盘")
        first = self.hub.record(**IDEA)
        self._candidate()
        snapshot = a.push()
        self.assertFalse(b.pull()["merged"])
        self._check(b.hub.db.read_strict(), SCHEMA_VERSION, "memory_change", True)
        mid = first["mid"]
        preview = cloud_history.history(b, snapshot["snapshot_id"], mid=mid)
        revised = b.hub.supersede(mid, expected_vuid=first["vuid"], body="临时改写")
        row = _head(b.hub, mid)
        cloud_history.restore(b, snapshot["snapshot_id"], mid, first["vuid"], confirm=True,
                              expected_vuid=revised["vuid"], expected_meta=row["meta_revision"],
                              expected_sha256=preview["zip_sha256"])
        restored = _head(b.hub, mid)
        self.assertEqual((restored["body"], restored["state"], restored["visibility"]),
                         (IDEA["body"], "considering", "private"))
        # 两端都有原生正文变更，确保实际生成两个快照，不能只写探针。
        for machine, key in ((a, "remote"), (b, "local")):
            machine.hub.record("图学习", "fact", key, key)
        expected = set()
        for machine in (a, b):
            with machine.db.read_strict() as db:
                expected.update(r[0] for r in db.execute("SELECT change_id FROM memory_change"))
        a.push()
        warning = b.pull()
        self.assertEqual(warning["private_count"], 1)
        self.assertTrue(b.pull(confirm_checkpoint=warning["checkpoint_token"])["merged"])
        with b.hub.db.read_strict() as db:
            self.assertEqual({r[0] for r in db.execute("SELECT title FROM current_version") if r[0] != IDEA["title"]},
                             {"local", "remote"})
            self.assertEqual({r[0] for r in db.execute("SELECT change_id FROM memory_change")},
                             expected)

    def test_r09_encrypted_backup_to_empty_root(self):
        first = self.hub.record(**IDEA)
        self._candidate()
        self.assertEqual(Dreaming(self.hub, reviewed).backfill()["covered"], 1)
        with self.hub.archive._read() as db:
            for table in ("dream_progress", "dream_extract", "dream_batch"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1)
        folder, target = self.root / "换机盘", self.root / "空根"
        Cloud(self.hub).config(folder)
        external.save_agent(self.hub, WEB, dict(enabled=True, allowed_scopes=[IDEAS]))
        backup = self.hub.backup_machine(folder, "批次零合成口令")
        self.assertEqual(backup["skipped"], [])
        archive_backup.restore_machine(folder, backup["recovery_code"], target_root=target)
        fresh = Service(target)
        self.assertFalse(fresh.archive.grants())
        self.assertFalse(external.get_agent(fresh, WEB)["enabled"])
        row = _head(fresh, first["mid"])
        self.assertEqual((row["state"], row["visibility"], row["body"]), ("considering", "private", IDEA["body"]))
        with fresh.archive._read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM dream_progress").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM turns").fetchone()[0], 1)
            self.assertEqual(tuple(db.execute("SELECT stage,error_code FROM dream_batch").fetchone()),
                             ("needs_review", "RESTORED"))
            self.assertFalse(db.execute("SELECT 1 FROM dream_extract").fetchone())
        with fresh.db.read_strict() as db:
            self.assertEqual(db.execute("SELECT vuid FROM memory_change").fetchone()[0], first["vuid"])

    def _denied_start(self, agent):
        result = subprocess.run([sys.executable, *FLAGS, ENTRY, "--root", self.root, "--json",
                                 "mcp", "--agent", agent, "--propose-only"], cwd=ROOT,
                                env=environment(self.root), capture_output=True, timeout=20)
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "NOT_ENABLED")

    def test_r09_personal_subject_and_live_revocation(self):
        private = self.hub.idea_save("稳定节点能否少算几轮？")
        self.assertNotIn(IDEAS, web._external_available_scopes(self.hub))
        external.save_agent(self.hub, WEB, dict(enabled=True, allowed_scopes=[IDEAS]))
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=[IDEAS]))
        peer, tools = self._peer("web", WEB)
        self.assertFalse(tools)
        self._denied_start("other_agent")
        other, _ = self._peer("other", "dot")
        other.rejected(3, "memory_timeline", dict(mid=private["mid"]), "FORBIDDEN")
        self.assertEqual(other.call(4, "memory_recall", scope=IDEAS)["items"], [])
        self.assertEqual(other.call(5, "memory_meta")["scopes"], [dict(scope=IDEAS, count=0)])
        for i, name in enumerate(("memory_recall", "memory_idea_search", "memory_timeline",
                                  "memory_brief", "memory_meta", "memory_propose"), 3):
            peer.rejected(i, name, {}, "FORBIDDEN")
        peer.rejected(9, "memory_record", IDEA, "UNKNOWN_TOOL")
        external.save_agent(self.hub, WEB, dict(enabled=False))
        peer.rejected(10, "memory_recall", {}, "NOT_ENABLED")
        self._denied_start(WEB)

    def test_r09_manual_queue_and_propose_without_read(self):
        external.save_agent(self.hub, WEB, dict(enabled=True, allowed_scopes=[IDEAS], approval_mode="manual_all",
                                                 capabilities=dict(read=False, propose=True)))
        peer, tools = self._peer("propose", WEB)
        self.assertFalse(tools)
        args = dict(scope=IDEAS, operation="create", request_id="manual", kind="fact", title="试想", body="按月复核")
        peer.rejected(3, "memory_propose", args, "FORBIDDEN")
        peer.rejected(4, "memory_idea_save", dict(body=args["body"], request_id="new"), "FORBIDDEN")
        self.assertFalse(external.list_proposals(self.hub))
        self.assertFalse(self.hub.idea_search()["items"])
        self.assertFalse(self.hub.timeline(scope=IDEAS)["items"])

    def test_legacy_registry_unknown_policy(self):
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["global"]))
        peer, tools = self._peer("registry", "dot")
        self.assertIn("memory_propose", tools)
        path = external._path(self.hub, "agents")
        doc = coordination.read_state(path)
        doc["agents"]["dot"]["policy_version"] = 2
        coordination.save_state(path, doc)
        peer.rejected(3, "memory_recall", {}, "RECOVERY_REQUIRED")
        peer.rejected(4, "memory_propose", {}, "RECOVERY_REQUIRED")
        peer.send(frame("tools/list", 5))
        self.assertFalse(peer.receive(5)["tools"])
        with self.assertRaises(HubError) as resave:
            external.save_agent(self.hub, WEB, dict(display_name="测试"))
        self.assertEqual(resave.exception.code, "RECOVERY_REQUIRED")
        self.assertEqual(coordination.read_state(path), doc)

    def test_session_evidence_verified_and_storable(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("one")], account_sig="a")
        cid = archive.recent_chats()["items"][0]["cid"]
        page = archive.conversation_chapter(cid, 1)
        turn, = page["turns"]
        partial = dict(kind="session", ref=cid, revision=page["conversation"]["revision"],
                       snippet_hash=turn["snippet_hash"])
        exact = dict(partial, seq=turn["seq"], role=turn["role"])
        self.assertEqual(verify_evidence(exact, session_revisions={cid: page}), "MATCH")
        saved = self.hub.record(**IDEA, evidence=[exact, partial])
        precise, stored = _head(self.hub, saved["mid"])["evidence"]
        self.assertEqual(verify_evidence(precise, session_revisions={cid: page}), "MATCH")
        self.assertEqual(verify_evidence(stored, session_revisions={cid: page}), "UNVERIFIABLE")

    def test_r06_reused_workspace_preserves_conversation(self):
        folder = self.root.parent / "复用目录"
        folder.mkdir()
        self.hub.create_project("原项目", str(folder))
        archive = self.hub.archive
        archive.authorize("codex", True)
        record = chat("old", cwd=str(folder))
        archive.sync("codex", rows=[record], account_sig="a")
        before, = archive.recent_chats()["items"]
        self.assertEqual(before["scope"], "原项目")
        self.hub.rebind_project("原项目", str(folder), None)
        self.hub.create_project("新项目", str(folder))
        archive.sync("codex", rows=[record], account_sig="a")
        after, = archive.recent_chats()["items"]
        self.assertEqual(after["cid"], before["cid"])
        self.assertEqual(after["scope"], "原项目")

    def test_offline_rejoin_keeps_private_and_local_changes(self):
        old, local = Cloud(Service(self.root / "离线机")), Cloud(self.hub)
        for machine in (old, local):
            machine.config(self.root / "云盘")
        first = old.hub.record("训练", "fact", "记录", "共享初稿")
        old.push()
        local.pull()
        self._candidate()
        mid = first["mid"]
        self.hub.set_visibility(mid, "private")
        self._check(self.hub.db.read_strict(), SCHEMA_VERSION, "memory_change", True, count=2)
        old.hub.supersede(mid, expected_vuid=first["vuid"], body="离线修改")
        old.push()
        warning = local.pull()
        self.assertEqual(warning["private_count"], 1)
        self.assertTrue(local.pull(confirm_checkpoint=warning["checkpoint_token"])["merged"])
        row = _head(self.hub, mid)
        self.assertEqual((row["body"], row["visibility"]), ("离线修改", "private"))
        with self.hub.db.read_strict() as db:
            self.assertTrue(db.execute("SELECT 1 FROM memory_change WHERE operation='update_meta'").fetchone())


class ValidityBaseline(HubCase):
    """R01/R02/R07 严格验收。"""

    def _review(self, text, *, old=None, **items):
        workspace = self.root.parent / "训练"
        workspace.mkdir()
        self.hub.create_project("训练", str(workspace))
        if old:
            with patch("memhub.service.now", return_value="2023-11-01T00:00:00Z"):
                for project in ("训练", "其他"):
                    self.hub.handoff(project, "夜间训练", "旧交接", old, sync=False)
        self.hub.archive.authorize("codex", True)
        row = chat("新窗口", cwd=str(workspace), turns=[dict(role="user", text=text, created_at=1700000000)])
        self.hub.archive.sync("codex", rows=[row], account_sig="a")
        dream = Dreaming(self.hub, lambda payload: reviewed(payload, decision=[dict(text=text)], **items))
        self.assertEqual(dream.backfill()["covered"], 1)
        self.assertEqual([event["text"] for event in dream.current("训练")], [text])

    def test_r01_cancelled_handoff_survives_diverse_background(self):
        cancel = "我取消夜间训练，不再执行"
        old = "今晚执行夜间训练"
        self._review(cancel, old=old)
        other = self.hub.brief("其他", mode="resume")
        self.assertEqual([item["body"] for item in other["items"]], [old])
        background = []
        for group in ("空", "同标签", "不同标签"):
            for i in range(16 if group != "空" else 0):
                tag = "背景" if group == "同标签" else f"话题{i}"
                if group == "同标签":
                    background.append(self.hub.record("训练", "fact", f"资料{i}", "背景资料", tags=[tag],
                                                      force=True, sync=False))
                else:
                    item = background[i]
                    self.hub.supersede(item["mid"], expected_vuid=item["vuid"], tags=[tag], sync=False)
            for tier in ("compact", "standard", "rich"):
                with self.subTest(group=group, tier=tier):
                    result = self.hub.brief("训练", mode="resume", tier=tier)
                    bodies = [item["body"] for item in result["items"]]
                    self.assertNotIn(old, bodies)
                    self.assertIn(cancel, bodies)

    def test_r02_project_fact_shadows_global_redline(self):
        self.hub.record("global", "fact", "禁止外发", "禁止外发", slot="policy",
                        constraint_level="redline", sync=False)
        self.hub.record("训练", "fact", "项目默认", "允许外发", slot="policy", sync=False)
        self.assertEqual(self.hub.brief("其他")["items"][0]["title"], "禁止外发")
        for result in (self.hub.recall("训练", include_global=True), self.hub.brief("训练")):
            titles = [item["title"] for item in result["items"]]
            self.assertIn("禁止外发", titles)
            self.assertNotIn("项目默认", titles)

    def test_r02_unresolved_fork_still_directs_work(self):
        a, b = Cloud(self.hub), Cloud(Service(self.root / "另一端"))
        for machine in (a, b):
            machine.config(self.root / "云盘")
        base = self.hub.record("训练", "decision", "训练安排", "待定", slot="training", sync=False)
        self.hub.record("训练", "fact", "环境", "使用本机", sync=False)
        a.push()
        b.pull()
        for machine, body in ((a, "执行夜间训练"), (b, "取消夜间训练")):
            machine.hub.supersede(base["mid"], expected_vuid=base["vuid"], body=body, sync=False)
        b.hub.handoff("训练", "夜间训练", "本机交接", "取消夜间训练", sync=False)
        a.push()
        self.assertTrue(b.pull()["merged"])
        conflict, = b.conflicts()["items"]
        self.assertEqual(conflict["entity_type"], "version_fork")
        # 未决主链和冲突副本都不能指挥下一步。
        for result in (b.hub.recall("训练"), b.hub.brief("训练")):
            bodies = [item["body"] for item in result["items"]]
            self.assertIn("使用本机", bodies)
            self.assertNotIn("执行夜间训练", bodies)

    def test_r02_mixed_session_receipts_break_full_recall(self):
        text = "曾缺显存，可以重试轻量训练"
        self._review(text, dormant_candidates=[dict(text=text, tags=["云算力"], condition="曾缺显存")])
        self.hub.handoff("训练", "环境", "准备", "准备环境", sync=False)
        self.hub.record("训练", "fact", "环境", "本机可用", sync=False)
        opts = dict(scope="训练", session_id="同会话", query="云算力", mode="resume")
        first = self.hub.brief(**opts, tier="rich")
        self.assertIsInstance(first["dormant"]["id"], int)
        self.assertCountEqual([item["body"] for item in first["items"]], ["准备环境", "本机可用", text])
        self.assertFalse(self.hub.brief(**opts, tier="rich")["items"])
        self.assertFalse(self.hub.recall(**opts, detail="full")["items"])

    def test_r07_question_idea_currently_filtered(self):
        for text, accepted in (("帮我记住，稳定节点少算几轮。", True),
                               ("帮我记住，能否让稳定节点少算几轮？", True),
                               ("稳定节点能否少算几轮？", True), ("活动几点结束？", False)):
            turn = dict(seq=1, role="user", text=text)
            for kind in ("fact", "decision", "experience", "dormant_candidates"):
                self.assertEqual(bind(dict(seq=1, text=text), [turn], kind, strict=True),
                                 None if "？" in text else turn)
            self.assertEqual(bind(dict(seq=1, text=text), [turn], "tentative_idea", strict=True),
                             turn if accepted else None)


class LongWindowBaseline(WebCase):
    """R04/R05，保留旧输入，严格验证长聊修复。"""

    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)

    def test_r05_nonempty_tail_preserves_prefix(self):
        # 首次两页，第二次宿主仅返回最新一页，且没有 nextCursor。
        def snapshot(full):
            def reply(method, params):
                if method == "thread/list":
                    return dict(data=[] if params["archived"] else [
                        dict(id="window", name="复盘", source="cli", updatedAt=1700000100)])
                self.assertEqual(method, "thread/items/list")
                first = "cursor" in params
                return dict(data=[dict(item=dict(type="userMessage",
                                                content=[dict(type="text", text="前文取消" if first else "尾页补充")]))],
                            nextCursor="previous" if full and not first else None)

            return self.archive.sync("codex", account_sig="a",
                                     rows=collect_codex(SimpleNamespace(_call=reply)))

        self.assertEqual(snapshot(True)["inserted"], 1)
        cid = self.archive.recent_chats()["items"][0]["cid"]

        def texts():
            return [t["text"] for t in self.archive.conversation_chapter(cid, 1)["turns"]]

        self.assertEqual(texts(), ["前文取消", "尾页补充"])
        status = snapshot(False)
        self.assertEqual(texts(), ["前文取消", "尾页补充"])
        self.assertEqual((status["partial_snapshot"], status["written_turns"]), (1, 0))

    def test_r04_oversize_allows_later_correction_in_same_session(self):
        self.archive.sync("codex", account_sig="a", rows=[
            chat("long", updated_at=1730000000, turns=[
                dict(role="user", text="超长样本" * 800, created_at=1700000000),
                dict(role="user", text="更正，取消内测", created_at=1700003600)]),
            chat("control", updated_at=1720000000)])
        hit, = self.archive.conversation_search("取消内测")["items"]
        self.assertEqual(hit["chapter_seq"], 2)
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True, max_chars=1600, daily_calls=6)})
        runner = SimpleNamespace(headless=True, health=lambda: dict(remaining=90, idle_minutes=60), adapter=Mock())
        runner.adapter.run_turn.return_value = SimpleNamespace(raw_text='{"format_version":2,"keywords":["部署","索引","发布"]}')
        with patch("memhub.steward._executor", return_value=runner):
            state = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        failure = state["last_failure"]
        self.assertEqual((failure["cid"], failure["chapter"], failure["code"]),
                             (hit["cid"], 1, "INPUT_TOO_LARGE"))
        prompts = [c.kwargs["prompt"] for c in runner.adapter.run_turn.call_args_list]
        self.assertTrue(any("部署 archiveIndex" in p for p in prompts))
        self.assertTrue(any("取消内测" in p for p in prompts))

    def test_r05_month_activity_hits_web_list(self):
        self.archive.sync("codex", account_sig="a", rows=[
            chat("months", created_at="2026-01-15T12:00:00Z", updated_at="2026-03-15T12:00:00Z",
                 turns=[dict(role="user", text=text, created_at=f"2026-0{i}-15T12:00:00Z")
                        for i, text in enumerate(("启动", "确认方案", "结束"), 1)])])
        self.start()
        url = "/api/archive?date_from=2026-02-01&date_to=2026-02-28"
        hit, = self.api(url + "&action=search&q=" + quote("确认方案"))["items"]
        self.assertEqual((hit["external_id"], hit["chapter_seq"]), ("months", 2))
        self.assertEqual([i["external_id"] for i in self.api(url)["items"]], ["months"])

    def test_r05_unrelated_handoff_allows_explicit_relay(self):
        workspace = self.root / "工程"
        workspace.mkdir()
        self.hub.create_project("工程", str(workspace))
        self.archive.sync("codex", account_sig="a", rows=[chat("idx", "索引", cwd=str(workspace))])
        relay = History(self.hub).relay
        args = dict(workspace_path=str(workspace), agent="antigravity", source="codex", conversation="idx")
        self.assertEqual(relay(**args)["messages"][0]["text"], "部署 archiveIndex")
        self.hub.handoff("工程", "调色", "已定主色", "请调整配色", sync=False)
        after = relay(**args)
        self.assertEqual([m["text"] for m in after.get("messages", [])], ["部署 archiveIndex"])


if __name__ == "__main__":
    if TARGET:
        sys.argv.remove("--target")
    unittest.main()
