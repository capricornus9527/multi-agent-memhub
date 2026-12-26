"""V1.4 M1。通过隔离的服务入口验证有效性、权限与下发契约。"""
from contextlib import contextmanager
import sqlite3
from unittest.mock import patch

from memhub import external_agent as external
from memhub.models import HubError, compact
from memhub.service import Service
from tests import corpus, test_web_and_platforms as web_tests
from tests.common import HubCase


class MemoryValidity(HubCase):
    def add(self, title, body=None, **fields):
        return self.hub.record("项目", "fact", title, body or title, sync=False, force=True, **fields)

    def titles(self, result):
        return {row["title"] for row in result["items"]}

    def test_current_vs_explicit_history(self):
        for state in ("active", "implemented", "rejected", "deferred", "considering"):
            self.add(state, "状态样本", state=state)
        for mode in ("normal", "resume", "independent"):
            for query in ("", "状态样本"):
                for read in (self.hub.recall, self.hub.brief):
                    with self.subTest(mode=mode, query=query, entry=read.__name__):
                        self.assertEqual(self.titles(read("项目", mode=mode, query=query)), {"active", "implemented"})
        history = self.hub.recall("项目", "状态样本", include_superseded=True)
        self.assertEqual(self.titles(history), {"active", "implemented", "rejected", "deferred", "considering"})

    def test_rejected_guards_are_explicitly_negative(self):
        self.add("禁用甲", state="rejected", pinned=True)
        self.add("禁用乙", state="rejected", constraint_level="redline")
        self.add("禁用丙", state="rejected", constraint_level="core")
        for read in (self.hub.recall, self.hub.brief):
            result = read("项目", query="无关任务")
            self.assertEqual(self.titles(result), {"禁用甲", "禁用乙", "禁用丙"})
            for item in result["items"]:
                self.assertIn("已否决", compact(item))
            self.assertFalse(read("项目", mode="independent")["items"])
        self.assertFalse(self.hub.context_pack(scope="项目")["items"])

    def test_machine_drafts_do_not_become_facts_or_redlines(self):
        self.add("事实", "导航")
        self.add("手工红线", "导航", constraint_level="redline")
        self.add("旧草稿", "导航", slot="steward.l0", visibility="private")
        self.add("机器推断", "导航", actor="steward/codex")
        self.add("推断槽位", "导航", slot="inference.summary")
        self.add("衍生草稿", "导航", actor="dreaming/test")
        self.add("机器红线", "导航", actor="steward/test", constraint_level="redline")
        for mode in ("normal", "resume", "independent"):
            for read in (self.hub.recall, self.hub.brief):
                with self.subTest(mode=mode, entry=read.__name__):
                    self.assertEqual(self.titles(read("项目", query="导航", mode=mode)), {"事实", "手工红线"})
        self.assertEqual(self.titles(self.hub.context_pack(scope="项目", preset="cold_review")), {"事实", "手工红线"})
        history = self.hub.recall("项目", include_superseded=True, token_budget=65536)
        self.assertIn("旧草稿", self.titles(history))
        self.assertNotIn("旧草稿", compact(self.hub.meta(scope="项目", detail="compact", mode="independent")))

    def test_outbound_sources_and_authorization(self):
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["项目"]))
        lost = dict(kind="session", ref="archive:lost#chapter-1")
        purged = dict(kind="cid", ref="purged")
        self.add("有效", evidence=[lost, dict(kind="file", ref="sample.txt")])
        self.add("全失效", evidence=[lost, purged])
        self.add("私有", visibility="private")
        self.add("过期", expires_at="2020-01-01T00:00:00Z")
        self.add("草稿", slot="steward.l0")
        for state in ("rejected", "deferred", "considering"):
            self.add(state, state=state)
        archived = self.add("归档")
        self.hub.archive_memory(archived["mid"], True, expected_vuid=archived["vuid"], sync=False)
        self.hub.record("邻域", "fact", "越权", "邻域", sync=False)
        gone = self.add("已撤回")
        self.hub.archive.record_tombstone("hidden_session", "lost")
        self.hub.archive.record_tombstone("purged_range", "purged")
        self.hub.archive.record_tombstone("retracted_belief", gone["vuid"])
        for read in (external.external_recall, external.external_brief, external.external_timeline):
            with self.subTest(entry=read.__name__):
                result = read(self.hub, "dot", scope="项目")
                self.assertEqual(self.titles(result), {"有效"})
                self.assertNotIn("lost", compact(result))
        self.assertEqual(external.external_meta(self.hub, "dot")["scopes"], [dict(scope="项目", count=1)])
        with self.assertRaises(HubError):
            external.external_timeline(self.hub, "dot", mid=gone["mid"])
        self.assertEqual(self.titles(self.hub.context_pack(scope="项目")), {"有效"})
        self.assertEqual(self.titles(self.hub.recall("项目")), {"有效", "私有"})

    def test_invalid_override_does_not_shadow_global(self):
        self.hub.record("global", "fact", "回退", "全局内容", slot="choice", sync=False)
        self.add("无效覆盖", state="deferred", slot="choice")
        for read in (self.hub.recall, self.hub.brief):
            opts = dict(include_global=True) if read == self.hub.recall else {}
            self.assertEqual(self.titles(read("项目", **opts)), {"回退"})

    def test_explicit_expansion_across_service_instances(self):
        body = "详细记录" * 100
        original = self.add("记录", body)
        opts = dict(scope="项目", session_id="会话")
        first, = self.hub.recall(**opts, detail="summary")["items"]
        self.assertLess(len(first["body"]), len(body))
        self.assertFalse(self.hub.recall(**opts, detail="summary")["items"])
        full = Service(self.root, initialize=False, writable=True).recall(**opts, detail="full")
        self.assertEqual([(i["vuid"], i["body"]) for i in full["items"]], [(original["vuid"], body)])
        for detail in ("full", "summary"):
            self.assertFalse(self.hub.recall(**opts, detail=detail)["items"])
        new = self.hub.supersede(original["mid"], expected_vuid=first["vuid"], body="新版本", sync=False)
        self.assertEqual(self.hub.recall(**opts)["items"][0]["vuid"], new["vuid"])

    def test_retraction_after_summary(self):
        item = self.add("失效", "旧来源")
        opts = dict(scope="项目", session_id="会话")
        self.assertTrue(self.hub.recall(**opts, detail="summary")["items"])
        self.hub.archive.record_tombstone("retracted_belief", item["vuid"])
        self.assertFalse(self.hub.recall(**opts)["items"])
        self.assertFalse(self.hub.context_pack(scope="项目")["items"])

    def test_derived_retraction_does_not_erase_corrected_fact(self):
        self.hub.archive.initialize()
        old = self.add("修订", "废止依据")
        new = self.hub.supersede(old["mid"], expected_vuid=old["vuid"], body="更正依据", sync=False)
        self.assertTrue(self.hub.archive.tombstone_filter().blocks_dream("废止依据"))
        for result in (self.hub.recall("项目", include_superseded=True), self.hub.brief("项目"),
                       self.hub.context_pack(scope="项目")):
            self.assertEqual([i["vuid"] for i in result["items"]], [new["vuid"]])

    def test_brief_bounds_materialized_candidates_and_finds_rare_match(self):
        with self.hub.db.write() as conn:
            corpus.seed_corpus(conn, 1000, 42)
        rare = self.hub.record(corpus.SCOPE, "fact", "稀少线索", "独特定位词", importance=0, sync=False)
        self.hub.record(corpus.SCOPE, "decision", "红线", "不可越界", slot="rule",
                        constraint_level="redline", sync=False)
        self.hub.handoff(corpus.SCOPE, "阶段", "交接", "下一步", sync=False)
        read = self.hub.db.read_strict
        bodies = []

        @contextmanager
        def counted():
            with read() as conn:
                def observe(cursor, values):
                    row = sqlite3.Row(cursor, values)
                    if "body" in row.keys():
                        bodies.append(row["body"])
                    return row
                conn.row_factory = observe
                yield conn

        with patch.object(self.hub.db, "read_strict", counted):
            for query in ("", "独特定位词"):
                with self.subTest(query=query):
                    bodies.clear()
                    result = self.hub.brief(corpus.SCOPE, mode="resume", query=query)
                    self.assertTrue({"红线", "交接"} <= self.titles(result))
                    if query:
                        self.assertIn(rare["vuid"], [r["vuid"] for r in result["items"]])
                    self.assertLess(len(bodies), 300)

    def test_archived_project_not_exported_even_with_explicit_scope(self):
        self.hub.create_project("项目")
        self.add("旧成果", slot="portfolio.metrics")
        self.hub.archive_project("项目")
        for read in (self.hub.distill_pack, self.hub.portfolio_ledger, self.hub.context_pack):
            for scope in (None, "项目"):
                with self.subTest(scope=scope, entry=read.__name__):
                    options = dict(include_portfolio=True) if read == self.hub.context_pack else {}
                    self.assertNotIn("旧成果", compact(read(scope=scope, **options)))

    def test_readonly_compact_meta_filters_before_listing_titles(self):
        self.add("无效约束", state="considering", constraint_level="core")
        gone = self.add("撤回标题", constraint_level="redline")
        self.hub.archive.record_tombstone("retracted_belief", gone["vuid"])
        reader = Service(self.root, initialize=False)
        self.assertEqual(reader.meta(scope="项目", detail="compact")["constraints"], [])

    def test_steward_generated_navigation_is_pending_and_auditable(self):
        from memhub.steward import run
        from tests.test_steward_changes import FakePatrol

        executor = FakePatrol()
        opts = dict(host="codex", confirm=True, executor=executor)
        run(self.hub, "configure", scopes=["项目"], policy=dict(enabled=True, models=True, cooldown_minutes=0), **opts)
        source = self.add("依据")
        executor.actions = {source["mid"]: dict(action="draft", body="机器导航")}
        draft, = run(self.hub, "patrol", **opts)["recent"]
        saved, = self.hub.timeline(mid=draft["mid"])["items"]
        self.assertEqual((saved["state"], saved["visibility"], saved["slot"]),
                         ("considering", "private", "steward.l0"))
        for mode in ("normal", "resume", "independent"):
            self.assertNotIn("机器导航", compact(self.hub.brief("项目", mode=mode)))
            self.assertNotIn("机器导航", compact(self.hub.recall("项目", mode=mode)))

    def test_due_core_proposal_is_a_local_review_notice_only(self):
        due = "2020-01-01T00:00:00Z"
        self.add("待复核", state="considering", constraint_level="core", review_after=due)
        self.add("普通设想", state="considering", review_after=due)
        self.add("未到期", state="considering", constraint_level="core")
        for read in (self.hub.recall, self.hub.brief):
            for mode in ("normal", "resume"):
                result = read("项目", mode=mode)
                self.assertEqual(self.titles(result), {"待复核"})
                self.assertIn("待确认", compact(result))
            self.assertFalse(read("项目", mode="independent")["items"])
        self.assertFalse(self.hub.context_pack(scope="项目")["items"])

    def enable(self):
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["项目", "global"],
                                                  approval_mode="auto_low_risk"))

    def revise(self, item):
        row = self.hub.timeline(mid=item["mid"])["items"][0]
        return external.submit_proposal(self.hub, "dot", scope=row["scope"], request_id=row["vuid"],
                                        operation="revise", mid=row["mid"], expected_vuid=row["vuid"],
                                        expected_meta=row["meta_revision"], title="外部更新")

    def test_external_cannot_reissue_invisible_target(self):
        self.enable()
        gone = self.add("撤回目标")
        lost = self.add("来源目标", evidence=[dict(kind="cid", ref="lost")])
        self.hub.archive.record_tombstone("hidden_session", "lost")
        self.hub.archive.record_tombstone("retracted_belief", gone["vuid"])
        for item in (gone, lost, self.add("否决目标", state="rejected"), self.add("导航", slot="steward.l0")):
            with self.subTest(mid=item["mid"]):
                with self.assertRaises(HubError) as error:
                    self.revise(item)
                self.assertEqual(error.exception.code, "FORBIDDEN")
                self.assertEqual(self.hub.timeline(mid=item["mid"])["items"][0]["vuid"], item["vuid"])

    def test_external_rechecks_tombstone_inside_write_transaction(self):
        self.enable()
        item = self.add("提交前有效", "不应复活")
        write = self.hub.db.write

        @contextmanager
        def revoke_before_guard():
            with write() as conn:
                self.hub.archive.record_tombstone("retracted_belief", item["vuid"])
                yield conn

        with patch.object(self.hub.db, "write", revoke_before_guard):
            result = self.revise(item)
        self.assertEqual(result["status"], "queued")
        with self.assertRaises(HubError):
            external.accept_proposal(self.hub, result["proposal_id"], proposal_rev=1)
        self.assertEqual(len(self.hub.timeline(mid=item["mid"])["items"]), 1)
        self.assertFalse(external.external_recall(self.hub, "dot")["items"])

    def patrol(self):
        from memhub.steward import run
        from tests.test_steward_changes import FakePatrol
        executor = FakePatrol()

        def invoke(action="patrol", **kwargs):
            return run(self.hub, action, host="codex", confirm=True, executor=executor, **kwargs)

        invoke("configure", scopes=["项目"], policy=dict(enabled=True, models=True, cooldown_minutes=0))
        return executor, invoke

    def test_steward_filters_lost_sources_and_duplicate_target(self):
        runner, invoke = self.patrol()
        gone = self.add("相同事实", "重复正文")
        live = self.add("相同事实", "重复正文")
        self.add("不可发送", evidence=[dict(kind="session", ref="archive:hidden#1")])
        self.add("已暂缓", state="deferred")
        self.hub.archive.record_tombstone("retracted_belief", gone["vuid"])
        self.hub.archive.record_tombstone("hidden_session", "hidden")
        invoke()
        self.assertEqual([i["mid"] for _, items in runner.calls for i in items], [live["mid"]])
        self.assertNotIn("duplicate_of", runner.calls[0][1][0])

    def test_steward_rechecks_duplicate_after_health_probe(self):
        runner, invoke = self.patrol()
        first = self.add("重复", "同一事实")
        invoke()
        runner.calls.clear()
        self.add("重复", "同一事实")
        health = runner.health

        def revoke():
            self.hub.archive.record_tombstone("retracted_belief", first["vuid"])
            return health()

        with patch.object(runner, "health", revoke), self.assertRaises(HubError):
            invoke()
        self.assertFalse(runner.calls)

    def test_steward_l3_rechecks_source_after_l2(self):
        runner, invoke = self.patrol()
        row = self.add("复核", evidence=[dict(kind="cid", ref="gone")])
        runner.actions[row["mid"]] = dict(action="correct", body="待确认材料")
        card, = invoke()["proposals"]
        self.hub.archive.record_tombstone("purged_range", "gone")
        with self.assertRaises(HubError):
            invoke("refine", entry_id=card["id"], proposal_rev=card["proposal_rev"])
        self.assertEqual([level for level, _ in runner.calls], ["L2"])

    def test_promoted_descendants_follow_exact_source_version(self):
        self.enable()
        self.hub.archive.initialize()
        src = self.add("原件", "错误版本")
        child = self.hub.promote_memory(src["mid"], src["vuid"], "global", body="派生错误", sync=False)
        self.hub.promote_memory(child["mid"], child["vuid"], "domain:playbook", body="二跳错误", sync=False)
        self.assertEqual(len(self.hub.recall("global")["items"]), 1)
        new = self.hub.supersede(src["mid"], expected_vuid=src["vuid"], body="正确版本", sync=False)
        fresh = self.hub.promote_memory(src["mid"], new["vuid"], "global", body="新派生", sync=False)
        for result in (self.hub.recall("global"), self.hub.brief("global"), self.hub.context_pack(scope="global"),
                       external.external_recall(self.hub, "dot", scope="global")):
            with self.subTest(result=list(result)):
                self.assertEqual([i["vuid"] for i in result["items"]], [fresh["vuid"]])
        self.assertFalse(self.hub.recall("domain:playbook", include_global=False)["items"])
        self.assertEqual(self.hub.recall("项目")["items"][0]["vuid"], new["vuid"])

    def test_source_corrected_without_archive_or_after_metadata_only_change(self):
        src = self.add("来源", "旧内容")
        self.hub.promote_memory(src["mid"], src["vuid"], "global", body="派生项目", sync=False)
        review = self.hub.supersede(src["mid"], expected_vuid=src["vuid"], actor="steward/codex",
                                    review_after="2030-01-01T00:00:00Z", sync=False)
        self.assertEqual(len(self.hub.recall("global")["items"]), 1)
        self.hub.supersede(src["mid"], expected_vuid=review["vuid"], body="更正", sync=False)
        self.assertFalse(self.hub.archive.path.exists())
        self.assertFalse(self.hub.recall("global")["items"])
        self.assertFalse(self.hub.archive.path.exists())

    def test_partial_full_can_expand_again_but_same_budget_is_suppressed(self):
        body = "甲乙丙丁" * 1000
        self.add("长文", body)
        for mode in ("utf8_bytes", "estimated_tokens"):
            # 固定时钟，避免衰减分数的浮点序列化长度改变可容纳的正文长度。
            opts = dict(scope="项目", session_id=mode, budget_mode=mode, reference_time=corpus.REFERENCE_TIME)
            self.hub.recall(**opts, detail="summary")
            previous = 0
            for budget in (1024, 2048, 65536):
                result = self.hub.recall(**opts, token_budget=budget)
                self.assertEqual(len(result["items"]), 1)
                size = len(result["items"][0]["body"])
                self.assertGreater(size, previous)
                previous = size
                self.assertFalse(self.hub.recall(**opts, token_budget=budget)["items"])
            self.assertEqual(size, len(body))
            self.assertFalse(self.hub.recall(**opts, detail="summary")["items"])

    def test_only_truncated_item_retries_in_mixed_delivery(self):
        self.add("短文", importance=1)
        long = self.add("长文", "待展开" * 1000, importance=.1)
        opts = dict(scope="项目", session_id="混合", reference_time=corpus.REFERENCE_TIME)
        first = self.hub.recall(**opts, token_budget=2048)
        self.assertEqual(self.titles(first), {"短文", "长文"})
        self.assertTrue(first["truncated"])
        full, = self.hub.recall(**opts, token_budget=65536)["items"]
        self.assertEqual((full["vuid"], full["body"]), (long["vuid"], "待展开" * 1000))
        self.assertFalse(self.hub.recall(**opts, token_budget=65536)["items"])

    def test_upgrade_keeps_2048_distinct_versions(self):
        from memhub.briefing import delivered, delivery
        oldest = self.add("最早版本", tags=["old"])
        self.add("最近版本", tags=["new"])
        with delivery(self.hub, None, "长会话", "项目", "normal") as receipt:
            delivered(receipt, dict(items=[oldest] + [dict(vuid=str(i)) for i in range(2046)]))
        opts = dict(scope="项目", session_id="长会话")
        for detail in ("summary", "full"):
            self.assertTrue(self.hub.recall(**opts, detail=detail, tags=["new"])["items"])
        self.assertFalse(self.hub.recall(**opts, tags=["old"])["items"])

    def test_independent_preserves_maintenance_not_machine_rewrites(self):
        for title, fields in (("人工红线", dict(constraint_level="redline")), ("客观事实", dict(actor="human")),
                              ("机器改写", {}), ("机器自创", dict(actor="steward/test"))):
            row = self.add(title, **fields)
            for i in range(2):
                row = self.hub.supersede(row["mid"], expected_vuid=row["vuid"], actor="steward/codex",
                                         review_after=f"203{i}-01-01T00:00:00Z", sync=False,
                                         body="未经核实" if title == "机器改写" and i == 0 else None)
        for result in (self.hub.recall("项目", mode="independent"), self.hub.brief("项目", mode="independent"),
                       self.hub.context_pack(scope="项目", preset="cold_review")):
            self.assertEqual(self.titles(result), {"人工红线", "客观事实"})

    def test_due_proposal_never_shadows_global_redline(self):
        self.hub.record("global", "fact", "全局禁止", "禁止", slot="policy", constraint_level="redline", sync=False)
        self.add("项目设想", slot="policy", state="considering", constraint_level="core",
                 review_after="2025-01-01T00:00:00Z")
        for result in (self.hub.recall("项目", include_global=True), self.hub.brief("项目")):
            self.assertEqual(self.titles(result), {"全局禁止", "项目设想"})

    def test_brief_reserves_top_guard_and_latest_handoff(self):
        self.add("最高红线", constraint_level="redline", importance=1)
        for i in range(26):
            self.add(f"网络{i}", constraint_level="redline", importance=.3)
            self.hub.handoff("项目", str(i), f"历史网络{i}", "故障", importance=1, sync=False)
        self.hub.handoff("项目", "新任务", "最新交接", "下一步", importance=.1, sync=False)
        result = self.hub.brief("项目", query="网络故障", tier="compact", mode="resume")
        self.assertTrue({"最高红线", "最新交接"} <= self.titles(result))

    def test_brief_diversity_and_phrase_priority(self):
        self.add("特定线索", "网络故障", importance=.1, tags=["精确"])
        self.add("其他主题", importance=.2, tags=["其他"])
        for i in range(100):
            self.add(f"网络{i}", "散词", importance=.9, tags=["密集"])
        self.assertIn("其他主题", self.titles(self.hub.brief("项目")))
        self.assertEqual(self.hub.brief("项目", query="网络故障")["items"][0]["title"], "特定线索")

    def test_brief_rejects_nul(self):
        for call in (self.hub.brief, self.hub.recall):
            with self.assertRaises(HubError) as err:
                call("项目", query="非法\x00查询")
            self.assertEqual(err.exception.code, "INVALID_ARGUMENT")

    def test_deferred_handoff_does_not_suppress_relay(self):
        self.hub.create_project("项目", str(self.root))
        self.add("可用事实")
        self.hub.handoff("项目", "旧任务", "暂缓", "下一步", state="deferred", sync=False)
        args = dict(workspace_path=str(self.root), _agent="codex")
        with patch("memhub.history.History.hint", return_value=dict(available=True, sources=["other"])):
            self.assertTrue(self.hub.recall(**args).get("relay_hint"))
            for detail in ("compact", "full"):
                result = self.hub.meta(**args, detail=detail)
                self.assertFalse(result["active_handoffs"])
                self.assertTrue(result["relay_hint"]["available"])
        self.assertFalse(self.hub.active_handoffs("项目"))


class BenchmarkValidity(HubCase):
    def test_unknown_cross_scope_hit_or_missing_review_fails_benchmark(self):
        from tools import bench_memory_v14 as bench
        from tests import corpus_v14 as fixtures
        recall = bench.search.recall
        with fixtures.database() as conn:
            dataset = fixtures.challenge(conn)
            for issue in ("scope", "review_due"):
                def faulty(*args, **kwargs):
                    result = recall(*args, **kwargs)
                    if kwargs["query"] == "竹影复核":
                        if issue == "scope":
                            result["items"].append(dict(vuid="not-in-banned", scope="越权"))
                        else:
                            result["items"][0]["review_due"] = False
                    return result

                with self.subTest(issue=issue), patch.object(bench.search, "recall", faulty):
                    with self.assertRaisesRegex(RuntimeError, "D13"):
                        bench.evaluate(conn, dataset, 4096)


class WakeupValidity(web_tests.WebCase):
    def test_negative_decisions_and_inactive_handoffs(self):
        for actor in ("human", "user"):
            item = self.hub.record("demo", "decision", actor, "旧方案", slot=actor, sync=False)
            self.hub.supersede(item["mid"], expected_vuid=item["vuid"], state="rejected",
                               actor=actor, reason="人工否决", sync=False)
        for state in ("deferred", "rejected", "considering"):
            self.hub.handoff("demo", state, state, "旧交接", state=state, sync=False)
        self.start()
        card = self.api("/api/wakeup?scope=demo")
        self.assertFalse(card["recent_decisions"])
        self.assertFalse(card["active_handoffs"])
        self.assertEqual(self.api("/api/overview")["active_handoff_count"], 0)
        for result in (card["pinned_redlines"], self.hub.recall("demo")["items"]):
            self.assertEqual({r["title"] for r in result}, {"human", "user"})
            for row in result:
                self.assertEqual(row["state"], "rejected")
                self.assertIn("禁止采用", compact(row))
