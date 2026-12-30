"""M2 公开接口与真实 stdio 的隔离回归。"""
from memhub.models import compact
from memhub.service import Service
from tests.common import HubCase
from tests.test_mcp import PipePeer
from tests.test_about_m2 import AboutMeTests
from tests.test_dreaming_m2 import DreamingTests
from tests.test_title_m2 import TitleTests
from tests.test_archive_m1 import chat
from memhub.dreaming import Dreaming


class BriefTests(HubCase):
    def test_tombstones_filter_before_recall_limit_and_brief_summary(self):
        from hashlib import sha256

        hub = self.hub
        lost = dict(kind="chat", ref="archive:lost#chapter-1")
        purged = dict(kind="cid", ref="purged")
        live = dict(kind="file", ref="results.csv")
        body = "完整正文" * 180
        keep = hub.record("项目", "fact", "双来源", "仍有文件支撑", evidence=[lost, live], sync=False)
        hub.record("项目", "fact", "完全失效", "只剩撤掉的对话", evidence=[lost, purged],
                   importance=1, sync=False)
        hub.record("项目", "fact", "已撤回", body, evidence=[live], importance=1, sync=False)
        hub.record("项目", "fact", "槽位撤回", "槽位已失效", slot="obsolete", sync=False)
        hub.archive.record_tombstone("hidden_session", "lost")
        hub.archive.record_tombstone("purged_range", "purged")
        hub.archive.record_tombstone("retracted_belief", "old", sha256(body.encode()).hexdigest())
        hub.archive.record_tombstone("retracted_belief", "old-slot", sha256(b"obsolete").hexdigest())
        for mode in ("normal", "independent"):
            with self.subTest(mode=mode):
                result = hub.recall("项目", limit=1, detail="summary", mode=mode)
                self.assertEqual([x["mid"] for x in result["items"]], [keep["mid"]])
                self.assertEqual(hub.recall("项目", "槽位撤回", mode=mode)["items"], [])
                brief = hub.brief("项目", mode=mode)
                self.assertEqual([x["mid"] for x in brief["items"]], [keep["mid"]])

    def test_session_delta(self):
        hub = self.hub
        first = hub.record("项目", "fact", "首版", "初始正文", sync=False)
        opts = dict(scope="项目", session_id="首轮")
        self.assertIn("初始正文", compact(hub.brief(**opts)))
        self.assertNotIn("首版", compact(hub.meta(**opts, detail="compact")))
        self.assertFalse(Service(self.root).recall(**opts)["items"])
        hub.supersede(first["mid"], expected_vuid=first["vuid"], title="纠正", body="新正文", sync=False)
        self.assertIn("新正文", compact(hub.meta(**opts, detail="compact")))
        self.assertFalse(hub.brief(**opts)["items"])
        self.assertTrue(hub.brief(**opts, mode="independent")["items"])
        self.assertTrue(hub.recall(**opts, actor_instance="另一个宿主")["items"])

    def test_budget_and_isolation(self):
        from memhub.briefing import render_l0_pointer
        hub = self.hub
        hub.record("global", "fact", "不外发", "先脱敏", constraint_level="redline", sync=False)
        hub.record("项目", "preference", "旧偏好", "旧方案", slot="plan", sync=False)
        hub.record("其他", "fact", "别处正文", "无关", sync=False)
        for i in range(16):
            hub.record("项目", "fact", f"主题{i}", str(i)*600, tags=[str(i)], force=True, sync=False)
        for tier, budget in (("compact", 1200), ("standard", 2200), ("rich", 3800)):
            result = compact(hub.brief("项目", mode="independent", tier=tier))
            self.assertLessEqual(len(result), budget)
            self.assertIn("先脱敏", result)
            self.assertNotIn("旧偏好", result)
            self.assertNotIn("别处正文", result)
        pointer = render_l0_pointer(hub)
        self.assertLessEqual(len(pointer), 400)
        self.assertIn("memory_brief", pointer)
        self.assertNotIn("旧方案", pointer)

    def test_stdio_increment(self):
        self.hub.record("项目", "decision", "唯一条目", "原文", slot="d")
        peer = PipePeer(self, "brief")
        peer.initialize()
        args = dict(scope="项目", session_id="s")
        self.assertTrue(peer.call(3, "memory_recall", **args)["items"])
        self.assertFalse(peer.call(4, "memory_brief", **args)["items"])
        self.assertNotIn("唯一条目", compact(peer.call(5, "memory_meta", detail="compact", **args)))

    def test_topic_balance_and_stable_window(self):
        for i in range(12):
            tag = "密集任务" if i > 2 else f"闲聊{i}"
            self.hub.record("项目", "fact", f"{tag}{i}", str(i)*100, tags=[tag], sync=False, force=True)
        args = dict(scope="项目", session_id="s", tier="compact")
        first = self.hub.brief(**args)
        self.assertIn("闲聊", compact(first))
        self.assertLessEqual(compact(first).count("密集任务"), 2)
        second = self.hub.brief(**args)
        self.assertEqual(first["brief_digest"], second["brief_digest"])
        self.assertEqual(second["items"], [])

    def test_explicit_reuse_route_and_shared_dismissal(self):
        from tests.test_dreaming_m2 import reviewed

        hub = self.hub
        hub.create_project("甲", str(self.root))
        for name in ("乙", "丙"):
            path = self.root.parent / name
            path.mkdir()
            hub.create_project(name, str(path))
        hub.archive.authorize("codex", True)
        turns = [dict(role="user", text="可复用离线检查", created_at=1700000000)]
        hub.archive.sync("codex", rows=[chat(key, cwd=str(self.root), turns=turns) for key in ("1", "2")],
                         account_sig="test")
        def extract(payload):
            return reviewed(payload, dormant_candidates=[
                dict(seq=1, text="可复用离线检查", tags=["打包"], slot=payload["cid"], target_scope=scope)
                for scope in ("乙", "丙")])
        dream = Dreaming(hub, extract, shared_routes=[("甲", "乙")])
        dream.backfill(limit=2)
        self.assertNotIn("dormant", hub.brief("丙", query="打包", shared_routes=dream.shared_routes))
        hint = hub.brief("乙", query="打包", shared_routes=dream.shared_routes)["dormant"]
        dream.dismiss(hint["id"])
        self.assertNotIn("dormant", hub.brief("乙", query="打包", shared_routes=dream.shared_routes))

    def test_dormant_resurface(self):
        from tests.test_dreaming_m2 import reviewed

        hub = self.hub
        hub.create_project("项目", str(self.root))
        hub.archive.authorize("codex", True)
        old = chat("old", cwd=str(self.root), created_at="2026-06-21T00:00:00Z",
                   updated_at="2026-06-21T00:00:00Z", turns=[
                       dict(role="user", text="显存不足时先搁置训练，之后可再试训练", created_at="2026-06-21T00:00:00Z")])
        hub.archive.sync("codex", rows=[old], account_sig="test")
        dream = Dreaming(hub, lambda payload: reviewed(payload, dormant_candidates=[
            dict(seq=1, text="显存不足时先搁置训练，之后可再试训练", tags=["GPU"], condition="显存不足")]))
        dream.backfill()
        args = dict(workspace_path=str(self.root), query="现在有云 GPU", session_id="s")
        self.assertNotIn("dormant", hub.brief(**args, mode="independent"))
        self.assertNotIn("dormant", hub.brief("其他", query="GPU"))
        hint = hub.brief(**args)["dormant"]
        self.assertNotIn("dormant", hub.recall(**args))
        self.assertEqual(hub.recall("项目", "GPU")["dormant"], hint)
        dream.dismiss(hint["id"])
        self.assertNotIn("dormant", hub.brief("项目", query="GPU"))
