"""V1.4-A3 渐进披露、最终 JSON 计费与进程边界。"""
from datetime import datetime
import json
from unittest.mock import patch

from memhub import external_agent as external
from memhub.budget import estimated_tokens
from memhub.models import HubError, compact
from tests.common import HubCase, environment
from tests.test_archive_m1 import chat
from tests.test_mcp import PipePeer, frame


READ = {"memory_meta", "memory_recall", "memory_timeline"}


class ProgressiveContext(HubCase):
    def add(self, title, body=None, scope="项目", **fields):
        return self.hub.record(scope, "fact", title, body or title, sync=False, force=True, **fields)

    def check_size(self, result):
        text = compact(result)
        self.assertEqual(result["utf8_bytes"], len(text.encode()))
        self.assertEqual(result["estimated_tokens"], estimated_tokens(text))

    def check_budget(self, result):
        self.check_size(result)
        self.assertEqual(result["used_budget"], result[result["budget_mode"]])
        self.assertLessEqual(result["used_budget"], result["token_budget"])

    def test_final_relay_and_dormant(self):
        self.hub.create_project("项目", str(self.root))
        self.add("约束", '中🌏"\\\n' * 1800, pinned=True)
        hint = dict(available=True, sources=["other"])
        dormant = dict(id="d1", text="待核实" * 20)
        with patch("memhub.history.History.hint", return_value=hint), \
                patch("memhub.briefing.suggestion", return_value=dormant):
            for unit in ("utf8_bytes", "estimated_tokens"):
                result = self.hub.recall(workspace_path=str(self.root), query="约束", _agent="codex",
                                         budget_mode=unit, token_budget=4096)
                self.assertIn("pinned_heading", result)
                self.assertEqual(result["relay_hint"], hint)
                self.assertEqual(result["dormant"], dormant)
                self.check_budget(result)

    def test_brief_upgrade(self):
        body = "正文" * 400
        self.add("长记录", body)
        args = dict(scope="项目", session_id="同会话")
        first = self.hub.brief(**args, tier="compact")
        self.assertEqual(first["utf8_bytes"], len(compact(first).encode()))
        self.assertEqual(first["estimated_tokens"], estimated_tokens(compact(first)))
        self.assertEqual(first["budget"]["used"], len(compact(first)))
        self.assertLessEqual(len(compact(first)), 1200)
        self.assertLess(len(first["items"][0]["body"]), len(body))
        self.assertFalse(self.hub.recall(**args, detail="summary")["items"])
        self.assertEqual([r["body"] for r in self.hub.recall(**args, detail="full")["items"]], [body])
        self.assertFalse(self.hub.recall(**args, detail="full")["items"])

    def test_exact_current_scope_and_upgrade(self):
        body = "长文🌏" * 1600
        original = self.add("精确", body, tags=["可查"])
        self.add("无关红线", constraint_level="redline")
        other = self.add("精确", body, scope="邻域", tags=["可查"])
        args = dict(scope="项目", session_id="会话", tags=["可查"])
        first, = self.hub.recall(**args, detail="summary")["items"]
        self.assertLessEqual(len(first["body"]), 160)
        args.update(vuids=[first["vuid"], other["vuid"], first["vuid"]])
        self.assertFalse(self.hub.recall(**args, detail="summary")["items"])
        for budget in (1024, 4096, 32768):
            result = self.hub.recall(**args, token_budget=budget)
            self.check_budget(result)
            row, = result["items"]
            self.assertEqual(row["vuid"], original["vuid"])
            self.assertTrue(row["body"])
            self.assertFalse(self.hub.recall(**args, token_budget=budget)["items"])
        self.assertEqual(row["body"], body)
        updated = self.hub.supersede(row["mid"], expected_vuid=row["vuid"], body="修订", sync=False)
        self.assertFalse(self.hub.recall("项目", vuids=args["vuids"], include_superseded=True)["items"])
        args.update(vuids=[updated["vuid"]])
        self.assertEqual(self.hub.recall(**args)["items"][0]["body"], "修订")
        self.hub.archive.record_tombstone("retracted_belief", updated["vuid"])
        self.assertFalse(self.hub.recall("项目", vuids=args["vuids"])["items"])

    def test_filters_and_cold_review(self):
        good = self.add("AlphaKernel", tags=["有效"])
        rows = [good, self.add("AlphaKernel机器", actor="steward/test"),
                self.add("AlphaKernel画像", slot="profile.test"),
                self.add("过期", expires_at="2001-01-01T00:00:00Z"), self.add("草稿", slot="draft.a")]
        ids = [row["vuid"] for row in rows]
        for opts in (dict(vuids=ids), dict(query="MissingTerm", alternatives=["AlphaKernel"])):
            result = self.hub.recall("项目", mode="independent", include_superseded=True, **opts)
            self.assertEqual([r["vuid"] for r in result["items"]], [good["vuid"]])
            self.assertNotIn("dormant", result)
            self.check_budget(result)
        with self.hub.db.read_strict() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM memory_usage").fetchone()[0], 0)
        self.assertFalse(self.hub.recall("项目", vuids=ids, tags=["不存在"])["items"])
        self.assertFalse(self.hub.recall("项目", vuids=ids, kinds=["handoff"])["items"])
        global_id = self.add("全局", scope="global", slot="x")["vuid"]
        args = dict(scope="项目", vuids=[global_id], session_id="授权")
        self.assertFalse(self.hub.recall(**args)["items"])
        self.assertTrue(self.hub.recall(**args, include_global=True, detail="summary")["items"])
        self.assertFalse(self.hub.recall(**args)["items"])
        self.add("覆盖", slot="x")
        self.assertFalse(self.hub.recall(**args, include_global=True)["items"])

    def test_metadata_change_rechecks_same_version(self):
        item = self.add("普通记录")
        args = dict(scope="项目", session_id="可见性", vuids=[item["vuid"]])
        self.assertEqual(self.hub.recall(**args)["items"][0]["visibility"], "shareable")
        self.assertFalse(self.hub.recall(**args)["items"])
        self.hub.set_visibility(item["mid"], "private")
        # 可信本机能看到当前可见性，旧回执不能压掉变化。
        self.assertEqual([r["visibility"] for r in self.hub.recall(**args)["items"]], ["private"])
        self.assertFalse(self.hub.recall(**args)["items"])
        self.hub.set_archived(item["mid"], True)
        self.assertFalse(self.hub.recall("项目", vuids=args["vuids"])["items"])

    def test_rewrites_bounded_merged_and_ephemeral(self):
        a = self.add("LunarDatabase")
        b = self.add("OrbitB")
        self.add("OrbitB", scope="越界")
        self.add("OrbitB", state="deferred")
        args = dict(scope="项目", query="LunarDatabase", alternatives=["OrbitB", "OrbitB"], session_id="合并")
        result = self.hub.recall(**args, detail="summary")
        self.assertEqual([r["vuid"] for r in result["items"]], [a["vuid"], b["vuid"]])
        self.check_budget(result)
        self.assertFalse(self.hub.recall(**args, detail="summary")["items"])
        self.assertEqual(len(self.hub.recall(**args)["items"]), 2)
        self.assertNotIn("OrbitB", (self.root / "data/steward/sessions.json").read_text("utf-8"))
        self.assertEqual([r["vuid"] for r in self.hub.recall("项目", "LunarDatabase")["items"]], [a["vuid"]])
        for bad in (dict(vuids=[]), dict(vuids=[a["vuid"]]*6), dict(vuids=["wrong"]),
                    dict(alternatives=["a"]*3), dict(alternatives=["字"*97]), dict(alternatives=[" "]),
                    dict(alternatives="OrbitA"), dict(vuids=[a["vuid"]], alternatives=["OrbitB"])):
            with self.subTest(bad=bad), self.assertRaises(HubError):
                self.hub.recall("项目", **bad)

    def start(self, name, *flags, agent="codex"):
        peer = PipePeer(self, name, agent=agent, extra_args=flags)
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo=dict(name="progressive", version="1")))
        peer.receive(1)
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        listing = peer.receive(2)
        tools = {t["name"]: t["inputSchema"]["properties"] for t in listing["tools"]}
        return peer, tools, listing

    def finish(self, peer):
        peer.proc.stdin.close()
        self.assertEqual(peer.proc.wait(timeout=15), 0)
        peer.assert_end()

    def test_slim_stdio_and_daily(self):
        body = "正文🌏" * 200
        row = self.add("OrbitX", body)
        peer, tools, listing = self.start("slim", "--tool-profile", "slim")
        self.assertEqual(set(tools), READ)
        encoded = compact(listing).encode()
        self.assertEqual(json.loads(peer.last_frame), dict(jsonrpc="2.0", id=2, result=listing))
        self.assertLessEqual(len(encoded), 5120)
        self.assertLessEqual(len(peer.last_frame), 5120)
        peer.rejected(3, "memory_record", {}, "UNKNOWN_TOOL")
        peer.rejected(4, "memory_recall", dict(scope="项目", vuids=[row["vuid"]]*6))
        peer.rejected(5, "memory_recall", dict(scope="项目", alternatives=["a"]*3))
        args = dict(scope="项目", session_id="真实管道")
        summary = peer.call(6, "memory_recall", query="Missing", alternatives=["OrbitX"], detail="summary", **args)
        self.check_budget(summary)
        self.assertLess(len(summary["items"][0]["body"]), len(body))
        peer.send(frame("tools/call", 7, name="memory_recall", arguments=dict(args, vuids=[row["vuid"]])))
        block, = peer.receive(7)["content"]
        result = json.loads(block["text"])
        self.assertEqual(result["utf8_bytes"], len(block["text"].encode()))
        self.check_budget(result)
        self.assertEqual(result["items"][0]["body"], body)
        self.assertFalse(peer.call(8, "memory_recall", **args)["items"])
        self.finish(peer)
        peer, tools, _ = self.start("daily", "--tool-profile", "daily")
        self.assertEqual(set(tools), READ | {"memory_record", "memory_supersede", "memory_handoff", "memory_relay"})
        peer.rejected(3, "conversation_chapter", {}, "UNKNOWN_TOOL")
        self.finish(peer)

    def test_external_id_isolation_and_revocation(self):
        from memhub.mcp_server import _tools
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["项目"]))
        with self.assertRaises(HubError) as denied:
            _tools("dot", hub=self.hub, profile="slim")
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        visible = self.add("公开")
        blocked = [self.add("私密", visibility="private"), self.add("越权", scope="其他"),
                   self.add("草稿", slot="draft.x"), self.add("画像", slot="ｐＲＯＦＩＬＥ．x"),
                   self.add("个人", slot="user_card"), self.add("口令", slot="prompt.cmd")]
        peer, tools, _ = self.start("external", "--propose-only", agent="dot")
        self.assertNotIn("vuids", tools["memory_recall"])
        self.assertNotIn("alternatives", tools["memory_recall"])
        self.assertEqual(peer.call(3, "memory_meta")["scopes"], [dict(scope="项目", count=1)])
        self.assertEqual([r["mid"] for r in peer.call(4, "memory_recall")["items"]], [visible["mid"]])
        for i, row in enumerate(blocked, 1):
            peer.rejected(10*i, "memory_recall", dict(scope="项目", vuids=[row["vuid"]]))
            peer.rejected(10*i+1, "memory_timeline", dict(mid=row["mid"]), "FORBIDDEN")
        self.assertTrue(peer.call(70, "memory_timeline", mid=visible["mid"])["items"])
        external.save_agent(self.hub, "dot", dict(allowed_scopes=["其他"]))
        peer.rejected(71, "memory_timeline", dict(mid=visible["mid"]), "FORBIDDEN")
        external.save_agent(self.hub, "dot", dict(capabilities={"read": False}))
        peer.rejected(72, "memory_recall", {}, "FORBIDDEN")
        self.finish(peer)

    def test_restricted_profiles_cannot_elevate_seats(self):
        self.add("任务")
        peer, tools, _ = self.start("readonly", "--readonly", "--tool-profile", "daily")
        self.assertEqual(set(tools), READ)
        peer.rejected(3, "memory_record", {}, "UNKNOWN_TOOL")
        peer.rejected(4, "memory_relay", {}, "UNKNOWN_TOOL")
        self.finish(peer)
        env = dict(environment(self.root), MEMHUB_WORK_CONNECTION_ID="fixture", MEMHUB_WORK_ACCOUNT_ID="test")
        with patch("tests.test_mcp.environment", return_value=env):
            peer, tools, _ = self.start("seat", "--work", "--tool-profile", "full")
        self.assertEqual(set(tools), {"work_read", "work_post"})
        peer.rejected(3, "memory_recall", {}, "UNKNOWN_TOOL")
        peer.rejected(4, "work_read", dict(meeting_id="a"*32), "FORBIDDEN")
        self.finish(peer)

    def test_chapter_paging_and_versions(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        text = '文🌏"\n' * 300
        archive.sync("codex", account_sig="a", rows=[chat("one", turns=[
            dict(role="user", text=text), dict(role="assistant", text="尾部")])])
        cid = archive.recent_chats()["items"][0]["cid"]
        peer = PipePeer(self, "chapter")
        schema = peer.initialize()["conversation_chapter"]["properties"]
        self.assertTrue({"offset", "text_offset", "limit", "max_bytes", "revision"} <= schema.keys())
        args = dict(cid=cid, chapter_seq=1)
        self.assertEqual(peer.call(3, "conversation_chapter", **args), archive.conversation_chapter(**args))
        restored, cursor = "", {}
        for index in range(20):
            page = peer.call(4 + index, "conversation_chapter", **args, **cursor, limit=1, max_bytes=1536)
            self.assertLessEqual(len(compact(page).encode()), 1536)
            self.assertEqual(len(page["turns"]), 1)
            restored += page["turns"][0]["text"]
            cursor = page["next_page"]
            if index == 0:
                self.assertGreater(cursor["text_offset"], 0)
            if cursor is None:
                break
        self.assertIsNone(cursor)
        self.assertEqual(restored, text + "尾部")
        peer.rejected(30, "conversation_chapter", dict(args, revision="old"), "VERSION_CONFLICT")
        self.finish(peer)
        with self.hub.db.read_strict() as conn, archive._read() as db:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_guard_survives_large_evidence(self):
        evidence = [dict(kind="file", ref=str(i) + "证"*1000) for i in range(5)]
        guard = self.hub.record("项目", "fact", "禁止发布", "红线正文", constraint_level="redline",
                                evidence=evidence, sync=False)
        self.hub.record("项目", "fact", "普通", "事实"*3000, sync=False)
        self.hub.handoff("项目", "任务", "交接", "进展"*3000, sync=False)
        for unit in ("utf8_bytes", "estimated_tokens"):
            with self.subTest(unit=unit):
                result = self.hub.recall("项目", token_budget=4096, budget_mode=unit)
                self.check_budget(result)
                row = result["items"][0]
                self.assertEqual(row["vuid"], guard["vuid"])
                self.assertEqual((row["constraint_level"], row["body"]), ("redline", "红线正文"))
                self.assertEqual(row["evidence_count"], len(evidence))
                self.assertIn("pinned_heading", result)

        veto = self.add("否决", "不可发布", pinned=True, state="rejected", evidence=evidence)
        self.hub.supersede(guard["mid"], expected_vuid=guard["vuid"], body="约束"*1600, sync=False)
        for unit in ("utf8_bytes", "estimated_tokens"):
            with self.subTest(unit=unit, guards=2):
                result = self.hub.recall("项目", token_budget=4096, budget_mode=unit)
                self.check_budget(result)
                self.assertEqual([r["mid"] for r in result["items"][:2]], [guard["mid"], veto["mid"]])
                self.assertIn("否决", result["items"][1]["recall_reason"])

    def test_brief_escaped_guard_and_dormant(self):
        self.hub.archive.initialize()
        hint = dict(id="fixture", text="待"*360)
        for scope in ("项目", "长"*230):
            guard = self.hub.record(scope, "fact", '"'*90, '"'*600, constraint_level="redline", sync=False)
            with self.subTest(scope=len(scope)), patch("memhub.briefing.suggestion", return_value=hint):
                result = self.hub.brief(scope, tier="compact", query="工作")
                self.assertEqual([row["vuid"] for row in result["items"]], [guard["vuid"]])
                self.assertTrue(result["items"][0]["body"].startswith('"'))
                self.assertLessEqual(len(compact(result)), 1200)
                self.assertEqual(result["budget"]["used"], len(compact(result)))
                self.check_size(result)
                if len(scope) > 100:
                    self.assertNotIn("dormant", result)

    def test_reserved_create_and_queued_transaction(self):
        from hashlib import sha256
        from memhub.coordination import read_state, save_state

        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["项目"]))

        def counts():
            with self.hub.db.read_strict() as db:
                return tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                             for table in ("memory", "version", "request_log"))

        before = counts()
        slots = ("user_card", "profile.x", "prompt.run", "draft.x", "ＵＳＥＲ＿ＣＡＲＤ", "ＰｒｏＦＩＬＥ．x",
                 "PrOmPt．x", "Ｄｒａｆｔ.x", "steward.x", "inference.x", "dreaming.x")
        for i, slot in enumerate(slots):
            with self.subTest(slot=slot):
                with self.assertRaises(HubError) as denied:
                    external.submit_proposal(self.hub, "dot", scope="项目", request_id=f"test{i}",
                                             operation="create", kind="fact", title=slot, body=slot, slot=slot)
                self.assertEqual(denied.exception.code, "FORBIDDEN")
        self.assertEqual(counts(), before)
        self.assertFalse(external.list_proposals(self.hub))
        # 模拟升级前已入队的保留槽位；采纳时不能依赖新提交入口。
        external.save_agent(self.hub, "dot", dict(approval_mode="manual_all"))
        queued = external.submit_proposal(self.hub, "dot", scope="项目", request_id="old",
                                          operation="create", kind="fact", title="旧提案", body="内容", slot="old")
        path = self.root / "data/steward/external_proposals.json"
        box = read_state(path)
        card, = box["proposals"]
        card["payload"]["slot"] = "ＰＲＯＭＰＴ．old"
        digest = sha256(external._canonical(card["payload"])).hexdigest()
        card["payload_digest"] = box["ledger"]["dot:old"]["payload_digest"] = digest
        save_state(path, box)
        with self.assertRaises(HubError) as conflict:
            external.accept_proposal(self.hub, queued["proposal_id"], proposal_rev=1)
        self.assertEqual(conflict.exception.code, "VERSION_CONFLICT")
        self.assertEqual(counts(), before)

    def test_strong_primary_precedes_rewrite(self):
        item = self.hub.record("项目", "handoff", "部署接力", "当前进度", slot="handoff.now", sync=False)
        self.hub.record("项目", "fact", "备选资料", "普通事实", sync=False)
        for query in ("handoff.now", "部署接力"):
            with self.subTest(query=query):
                primary = self.hub.recall("项目", query, limit=1)
                self.assertEqual(primary["items"][0]["vuid"], item["vuid"])
                merged = self.hub.recall("项目", query, alternatives=["备选资料"], limit=1)
                self.assertEqual(merged["items"][0]["vuid"], item["vuid"])
        guard = self.hub.record("项目", "fact", "禁止", "否决", pinned=True, state="rejected", sync=False)
        merged = self.hub.recall("项目", "handoff.now", alternatives=["备选资料"], limit=2)
        self.assertEqual([r["vuid"] for r in merged["items"]], [guard["vuid"], item["vuid"]])

    def test_distinct_partial_windows_and_legacy_receipt(self):
        from memhub.briefing import delivery
        body = "甲"*800 + " needle " + "乙"*3800 + " otherword " + "丙"*800
        item = self.hub.record("项目", "fact", "长文", body, sync=False)
        for unit in ("utf8_bytes", "estimated_tokens"):
            with self.subTest(unit=unit):
                args = dict(scope="项目", session_id=unit, budget_mode=unit, token_budget=1024,
                            reference_time="2026-12-12T00:00:00Z")
                for word in ("needle", "otherword"):
                    result = self.hub.recall(query=word, **args)
                    self.check_budget(result)
                    self.assertEqual(len(result["items"]), 1)
                    self.assertIn(word, result["items"][0]["body"])
                for word in ("needle", "otherword"):
                    self.assertFalse(self.hub.recall(query=word, **args)["items"])
                    self.assertFalse(self.hub.recall(query=word, **dict(args, token_budget=900))["items"])
                args["token_budget"] = 65536
                self.assertEqual(self.hub.recall(**args)["items"][0]["body"], body)
                self.assertFalse(self.hub.recall(query="needle", **args)["items"])
        with delivery(self.hub, None, "旧版", "项目", "normal") as receipt:
            receipt.update(seen=[item["vuid"]], partial_full={item["vuid"]: 700})
        legacy = dict(scope="项目", session_id="旧版", query="otherword", token_budget=1024)
        self.assertIn("otherword", self.hub.recall(**legacy)["items"][0]["body"])
        self.assertFalse(self.hub.recall(**legacy)["items"])

    def test_compact_meta_whole_response(self):
        from memhub.title_patrol import TitlePatrol
        self.hub.record("global", "fact", "原始说明", '引号"🌏', pinned=True)
        direct = self.hub.meta(scope="global", detail="compact")
        self.check_size(direct["brief"])
        self.check_size(direct)
        self.assertGreater(direct["utf8_bytes"], direct["brief"]["utf8_bytes"])
        self.hub.archive.authorize("antigravity", True)
        self.hub.archive.sync("antigravity", account_sig="test", rows=[
            chat("宿主", "合成标题", updated_at="2026-12-26T00:00:00Z")])
        TitlePatrol(self.hub).run(at=datetime.fromisoformat("2026-12-26T01:00:00Z"))
        peer = PipePeer(self, "compact", agent="antigravity")
        peer.initialize()
        outer = peer.call(3, "memory_meta", detail="compact", scope="global")
        self.assertTrue(outer["pending_title_writebacks"])
        self.check_size(outer["brief"])
        self.check_size(outer)
        self.finish(peer)
