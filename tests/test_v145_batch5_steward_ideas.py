"""用合成档案、原始模型响应和真实两库验证管家灵感。"""
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from memhub import archive_backup, changes, steward
from memhub.cloud import Cloud
from memhub.consolidation import bind, idea_intent, is_operation, ordinary_quote, save_object
from memhub.dreaming import Dreaming
from memhub.models import HubError
from memhub.service import Service
from tests.common import HubCase
from tests.test_archive_m1 import chat


QUESTION = "稳定节点能否少算几轮？"
CARD = "建议：1. 轮换采样；2. 按误差动态分配预算；3. 固定窗口"
YES = "第二个不错，替我记下来"


def extract(payload):
    # 故意把每个用户回合也误报为事实，验证服务端独立把关。
    def items(role):
        return [dict(seq=t["seq"], text=t["text"]) for t in payload["turns"] if t["role"] == role]
    return dict(format_version=2, keywords=["采样", "预算", "频率"], tentative_idea=items("user"),
                fact=items("user"), ai_suggestion=items("assistant"))


def session(key, *lines, **options):
    turns = [dict(role=role, text=text, created_at=1700000000+i)
             for i, (role, text) in enumerate(lines)]
    return chat(key, turns=turns, **options)


def target(item):
    return dict(mid=item["mid"], expected_vuid=item["vuid"], expected_meta=item["meta_revision"])


class StewardIdeas(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)
        self.dream = Dreaming(self.hub, extract)

    def sync(self, *rows):
        self.archive.sync("codex", rows=list(rows), account_sig="a")
        return self.archive.recent_chats()["items"][0]["cid"]

    def refs(self, cid):
        page = self.archive.conversation_chapter(cid, 1)
        return [dict(kind="session", ref=cid, revision=page["conversation"]["revision"],
                     role=t["role"], seq=t["seq"], snippet_hash=t["snippet_hash"]) for t in page["turns"]]

    def test_question_and_isolation(self):
        self.sync(session("research", ("user", QUESTION), ("user", "活动几点结束？"),
                          ("user", "帮我记住，能否让稳定节点少算几轮？")))
        self.dream.backfill()
        rows = self.hub.idea_search()["items"]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual((row["visibility"], row["state"], row["proposer"], row["tool"]),
                             ("private", "considering", "user", "steward"))
            self.assertEqual(self.hub.idea_detail(row["mid"])["evidence"][0]["role"], "user")
        self.assertFalse(self.dream.current(None))
        self.assertFalse(self.hub.recall("domain:ideas")["items"])

    def test_review_disputes_confirmation(self):
        from memhub.consolidation import apply_review
        from memhub.dreaming import _extract
        self.sync(session("disputed", ("assistant", CARD), ("user", YES)))

        def review(payload):
            turns = payload["turns"]
            return apply_review(_extract(extract(payload), turns), dict(
                format_version=2, supported_claims=[], contradictions=[], unknowns=[2], source_ranges=[1]), turns)
        Dreaming(self.hub, review).backfill()
        self.assertFalse(self.hub.idea_search()["items"])

    def test_holdout_topic_switch(self):
        text = "我的假设是，分层烘焙会改变陶片的声学特征。"
        self.sync(session("pottery", ("user", "我是假装来巡查窑炉的王子，嘿嘿。"),
                          ("user", "老师认为可以试试低温釉。"), ("user", "博物馆哪天闭馆？"),
                          ("user", text), ("user", "换个话题，能否通过回声预测山谷积雪厚度？")))
        self.dream.backfill()
        self.assertEqual({r["title"] for r in self.hub.idea_search()["items"]},
                         {text, "换个话题，能否通过回声预测山谷积雪厚度？"})
        self.assertFalse(self.dream.current(None))

    def test_research_questions_vs_service_and_sharing_requests(self):
        research = ["能否用共享编码器降低推理成本？", "如果共享参数，能不能提高小样本精度？",
                    "能否通过分析付款延迟预测退票概率？"]
        excluded = ["可以用微信付款吗？", "能否用身份证取票？", "如果明天下雨，能不能退票？",
                    "能否用手机共享我的私人文件？", "能否把对话共享给同事？", "能否授权助手访问档案？"]
        self.sync(session("intent", *(("user", t) for t in research + excluded)))
        self.dream.backfill()
        self.assertCountEqual([r["title"] for r in self.hub.idea_search()["items"]], research)
        self.assertFalse(self.dream.current(None))

    def test_generalization_and_full_quote(self):
        hypothesis = "如果调整温室遮光周期，能否延长花期？"
        for text in ("公交几点发车？", "我能否退票？", "这场比赛能否入场？", "航空公司能否开具发票？",
                     "我在云端放牧，哈哈", "假装我是航海家，能否用鲸声导航？",
                     "同事建议用菌丝替代塑料，能否降低成本？", "引用：“能否用钟声给鱼群报时？”",
                     "别记住，能否让风筝发电？", "我的假设作废了，能否再提一个？"):
            with self.subTest(text=text):
                self.assertIsNone(bind(dict(seq=1, text=text), [dict(seq=1, role="user", text=text)],
                                       "tentative_idea", strict=True))
        turn = dict(seq=1, role="user", text=hypothesis)
        for obj in (dict(seq=1, text=hypothesis[3:]), dict(seq=1, text=hypothesis, role="assistant")):
            self.assertIsNone(bind(obj, [turn], "tentative_idea", strict=True))
        self.sync(session("new", ("user", "我在风车上当船长，哈哈。请避免剧透。"), ("user", hypothesis)),
                  session("changed", ("user", QUESTION), ("user", "刚才的假设作废。")))
        self.dream.backfill()
        self.assertEqual([r["title"] for r in self.hub.idea_search()["items"]], [hypothesis])
        self.assertEqual([r["text"] for r in self.dream.current(None)], ["请避免剧透。"])

    def test_ambiguous_incomplete_or_negated(self):
        self.sync(session("two", ("assistant", CARD), ("assistant", "方案：甲、乙、丙"), ("user", YES)),
                  session("missing", ("assistant", "1. 风速；3. 风压"), ("user", YES)),
                  session("neg", ("assistant", CARD), ("user", "第二个不错，但别记下来")))
        self.dream.backfill()
        self.assertFalse(self.hub.idea_search()["items"])
        self.assertFalse(self.dream.current(None))
        with self.archive._read() as db:
            self.assertGreaterEqual(db.execute("SELECT count(*) FROM dream_batch WHERE stage='needs_review'"
                                               " AND error_code LIKE 'REFERENCE_%'").fetchone()[0], 2)

    def test_web_import_and_revoked(self):
        path = self.root / "conversations.json"
        def export(key):
            data = [dict(id=key, title="个人讨论", create_time=1700000000, current_node="n", mapping={
                "q": dict(parent=None, message=dict(author=dict(role="user"), content=dict(parts=[QUESTION]))),
                "a": dict(parent="q", message=dict(author=dict(role="assistant"), content=dict(parts=[CARD]))),
                "n": dict(parent="a", message=dict(author=dict(role="user"), content=dict(parts=["我认可第二个"])))
            })]
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(self.archive.import_chatgpt_export(path)["inserted"], 1)
        export("web")
        self.dream.backfill()
        rows = self.hub.idea_search()["items"]
        self.assertEqual(sorted(r["proposer"] for r in rows), ["ai", "user"])
        export("other")
        self.archive.authorize("chatgpt", False)
        self.dream.backfill()
        self.assertEqual(self.hub.idea_search()["total"], 2)
        self.assertTrue(self.hub.idea_detail(rows[0]["mid"], original=True)["unavailable_reason"])

    def test_manual_replay_and_append(self):
        row = session("one", ("user", QUESTION))
        cid = self.sync(row)
        args = dict(evidence=self.refs(cid), request_id="once", _tool="web_ui")
        first = self.hub.idea_save(QUESTION, **args)
        self.assertEqual(first, self.hub.idea_save(QUESTION, **args))
        with self.assertRaises(HubError):
            self.hub.idea_save(QUESTION, title="另一个请求", **args)
        self.dream.backfill()
        edited = self.hub.idea_save("人工补充数据", title="新标题", **target(first))
        last = self.hub.idea_manage(action="defer", request_id="later", **target(edited))
        self.sync(session("one", ("user", QUESTION), ("assistant", "稍后讨论")))
        self.assertNotEqual(args["evidence"][0]["revision"], self.refs(cid)[0]["revision"])
        self.dream.backfill()
        self.assertEqual(first, self.hub.idea_save(QUESTION, **args))
        item, = self.hub.idea_search()["items"]
        detail = self.hub.idea_detail(item["mid"])
        self.assertEqual((item["vuid"], item["title"], detail["body"], item["state"], item["tool"]),
                         (last["vuid"], "新标题", "人工补充数据", "deferred", "web_ui"))
        self.assertEqual(detail["evidence"], args["evidence"])
        self.assertFalse(steward.run(self.hub, "status")["recent"])

    def test_independent_sources_and_projects(self):
        rows = []
        for name in ("海水", "淡水"):
            folder = self.root / name
            folder.mkdir()
            self.hub.create_project(name, str(folder))
            rows.append(session(name, ("user", QUESTION), cwd=str(folder)))
        self.sync(*rows, session("one", ("user", QUESTION), ("user", QUESTION)))
        self.dream.backfill()
        self.assertEqual(sorted(r["scope"] for r in self.hub.idea_search()["items"]),
                         sorted(["海水", "淡水", "domain:ideas", "domain:ideas"]))

    def test_stale_undo_and_rerun(self):
        self.sync(session("edit", ("user", QUESTION)))
        self.dream.backfill()
        receipt, = steward.run(self.hub, "status")["recent"]
        edited = self.hub.idea_save("编辑后正文", **target(receipt))
        self.sync(session("edit", ("user", QUESTION), ("assistant", "收到")))
        self.dream.backfill()
        with self.assertRaisesRegex(HubError, "后续变更"):
            steward.run(self.hub, "undo", confirm=True, entry_id=receipt["id"])
        item, = self.hub.idea_search()["items"]
        self.assertEqual(item["vuid"], edited["vuid"])
        self.assertFalse(steward.run(self.hub, "status")["recent"][0]["can_undo"])

    def test_recovery_replays_after_interrupted_confirmation(self):
        from memhub import ideas
        self.sync(session("lost", ("user", QUESTION)))
        save = ideas.save_steward
        def interrupted(*args):
            save(*args)
            raise TimeoutError
        with patch.object(ideas, "save_steward", interrupted), self.assertRaises(TimeoutError):
            self.dream.backfill()
        original, = self.hub.idea_search()["items"]
        def unexpected(_):
            self.fail("恢复不应重新送模")
        Dreaming(Service(self.root), unexpected).backfill()
        self.assertEqual(self.hub.idea_search()["items"], [original])
        with self.archive._read() as db:
            ref = json.loads(db.execute("SELECT write_ref FROM dream_batch").fetchone()[0])
            self.assertEqual(ref["ideas"][0]["vuid"], original["vuid"])

    def test_crash_then_revoke_reconciles_all_unconfirmed_creations(self):
        from memhub import ideas
        other = "能否通过回声预测积雪厚度？"
        self.sync(session("lost-revoked", ("user", QUESTION), ("user", other)))
        save = ideas.save_steward
        written = []

        def interrupted(*args):
            written.append(save(*args))
            if len(written) == 2:
                raise TimeoutError
            return written[-1]

        with patch.object(ideas, "save_steward", interrupted), self.assertRaises(TimeoutError):
            self.dream.backfill()
        edited = self.hub.idea_save("保留人工修订", **target(written[0]))
        self.archive.authorize("codex", False)
        restart = Dreaming(Service(self.root), lambda _: self.fail("撤权后不应送模"))
        restart.backfill()
        restart.backfill()
        self.assertEqual([r["vuid"] for r in self.hub.idea_search()["items"]], [edited["vuid"]])
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("""SELECT count(*) FROM memory_change
                WHERE mid=? AND operation='idea_undo'""", (written[1]["mid"],)).fetchone()[0], 1)

    def test_duplicate_crash_then_revoke_protects_confirmed_creation(self):
        from memhub import ideas
        self.sync(session("prior", ("user", QUESTION)))
        self.dream.backfill()
        first, = self.hub.idea_search()["items"]
        self.sync(session("prior", ("user", QUESTION), ("assistant", "继续讨论")))
        save = ideas.save_steward

        def interrupted(*args):
            self.assertEqual(save(*args)["status"], "duplicate")
            raise TimeoutError

        with patch.object(ideas, "save_steward", interrupted), self.assertRaises(TimeoutError):
            self.dream.backfill()
        self.archive.authorize("codex", False)
        Dreaming(Service(self.root)).backfill()
        self.assertEqual(self.hub.idea_search()["items"], [first])

    def test_revoke_between_commits(self):
        from memhub import ideas
        self.sync(session("cancel", ("user", QUESTION)))
        save = ideas.save_steward
        def revoke(*args):
            result = save(*args)
            self.archive.authorize("codex", False)
            return result
        with patch.object(ideas, "save_steward", revoke):
            self.dream.backfill()
        self.assertFalse(self.hub.idea_search()["items"])
        with self.archive._read() as db:
            self.assertFalse(db.execute("SELECT * FROM dream_progress").fetchone())

    def test_undo_survives_cloud_and_encrypted_restore(self):
        cloud_dir, encrypted = self.root / "云", self.root / "密文"
        cloud = Cloud(self.hub)
        cloud.config(cloud_dir)
        row = session("transfer", ("user", QUESTION), ("assistant", CARD), ("user", YES))
        cid = self.sync(row)
        self.dream.backfill()
        recent = steward.run(self.hub, "status")["recent"]
        self.assertEqual(len(recent), 2)
        receipt = next(r for r in recent if r["proposer"] == "user")
        steward.run(self.hub, "undo", entry_id=receipt["id"], confirm=True)
        with self.hub.db.read_strict() as db:
            changes.validate_changes(db)
        sid = cloud.push()["snapshot_id"]
        password = "合成管家灵感恢复验证"
        self.assertFalse(self.hub.backup_machine(encrypted, password)["skipped"])
        root = self.root / "换机"
        restored = archive_backup.restore_machine(encrypted, password, target_root=root)
        self.assertTrue(restored["ok"])
        self.assertFalse(restored["missing"])
        other = Cloud(Service(self.root / "同步"))
        other.config(cloud_dir)
        self.assertFalse(other.pull(sid)["merged"])
        for hub in (self.hub, other.hub, Service(root)):
            with self.subTest(root=hub.root):
                # 明确模拟换机丢失请求日志、提取缓存，再走一次完整提炼。
                with hub.db.write() as db:
                    db.execute("DELETE FROM request_log")
                hub.archive.authorize("codex", True)
                hub.archive.sync("codex", rows=[row], account_sig="a")
                with hub.archive._write() as db:
                    for table in ("dream_progress", "dream_batch", "dream_extract"):
                        db.execute("DELETE FROM " + table)
                calls = []
                def rerun(payload):
                    calls.append(payload["cid"])
                    return extract(payload)
                Dreaming(hub, rerun).backfill()
                self.assertEqual(calls, [cid])
                kept, = hub.idea_search()["items"]
                self.assertEqual((kept["proposer"], kept["title"]), ("ai", "按误差动态分配预算"))
                removed, = hub.idea_search(state="archived")["items"]
                self.assertEqual(removed["mid"], receipt["mid"])
                self.assertEqual([e["role"] for e in hub.idea_detail(kept["mid"])["evidence"]],
                                 ["assistant", "user"])
        new = self.hub.idea_save(QUESTION, evidence=self.refs(cid)[:1], request_id="explicit-again")
        self.assertNotEqual(new["mid"], receipt["mid"])
        self.assertEqual(self.hub.idea_search()["total"], 2)

    def test_tampered_provenance_rejected(self):
        from memhub import ideas
        self.sync(session("fake", ("assistant", CARD), ("user", YES)))
        self.dream.backfill()
        with self.assertRaises(HubError):
            self.hub.idea_save(QUESTION, _tool="steward", request_id="forge")
        self.assertFalse(ideas.valid_ref(dict(tool="steward", proposer="user",
                                             confirmed_by="user", source="手动保存")))
        with self.hub.db.read_strict() as primary, closing(sqlite3.connect(":memory:")) as db:
            primary.backup(db)
            db.row_factory = sqlite3.Row
            changes.validate_changes(db)
            db.execute("DROP TRIGGER version_immutable_update")
            db.execute("""UPDATE version SET evidence_json=json_set(evidence_json,'$[1].seq',9)
                          WHERE actor='steward'""")
            with self.assertRaisesRegex(HubError, "变更历史"):
                changes.validate_changes(db)

    def test_ai_selected_only(self):
        cid = self.sync(session("ai", ("assistant", CARD), ("user", YES)))
        self.dream.backfill()
        item, = self.hub.idea_search()["items"]
        detail = self.hub.idea_detail(item["mid"])
        self.assertEqual((detail["body"], detail["proposer"], detail["confirmed_by"]),
                         ("按误差动态分配预算", "ai", "user"))
        self.assertEqual(detail["evidence"], self.refs(cid))
        self.assertFalse(self.dream.current(None))
        with self.archive._read() as db:
            self.assertEqual(db.execute("SELECT stage FROM dream_batch").fetchone()[0], "committed")

    def test_named_and_multiple_options_in_one_turn(self):
        self.sync(session("more", ("assistant", CARD), ("user", "帮我记住，按误差动态分配预算"),
                          ("user", "我认可第三个"), ("user", "第二个不错")))
        self.dream.backfill()
        rows = self.hub.idea_search()["items"]
        self.assertEqual(sorted((r["title"], r["proposer"]) for r in rows),
                         [("固定窗口", "ai"), ("按误差动态分配预算", "ai")])
        self.assertFalse(self.dream.current(None))
        with self.archive._read() as db:
            refs = json.loads(db.execute("SELECT write_ref FROM dream_batch").fetchone()[0])["ideas"]
            self.assertEqual({r["mid"] for r in refs}, {r["mid"] for r in rows})

    def test_named_without_confirmation_and_unclear_reference(self):
        self.sync(session("quote", ("assistant", CARD), ("user", "按误差动态分配预算"),
                          ("user", "按误差动态分配预算。"), ("user", "这个不错，替我记下来")))
        self.dream.backfill()
        self.assertFalse(self.hub.idea_search()["items"])
        self.assertFalse(self.dream.current(None))
        with self.archive._read() as db:
            self.assertEqual(db.execute("SELECT error_code FROM dream_batch").fetchone()[0], "REFERENCE_AMBIGUOUS")

    def test_append_confirmation_in_new_batch(self):
        self.sync(session("append", ("assistant", CARD)))
        self.dream.backfill()
        self.sync(session("append", ("assistant", CARD), ("user", YES)))
        self.dream.backfill()
        first, = self.hub.idea_search()["items"]
        self.assertEqual(first["proposer"], "ai")
        self.sync(session("append", ("assistant", CARD), ("user", YES), ("assistant", "转到其他话题")))
        self.dream.backfill()
        self.assertEqual(self.hub.idea_search()["items"], [first])
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM request_log WHERE request_id LIKE 'dream-idea-%'"
                                        ).fetchone()[0], 1)

    def test_named_confirmation_after_assistant_only_batch_and_rebuild(self):
        assistant = ("assistant", CARD)
        self.sync(session("named", assistant))
        self.dream.backfill()
        cid = self.sync(session("named", assistant, ("user", "帮我记住，按误差动态分配预算")))
        self.dream.backfill()
        original, = self.hub.idea_search()["items"]
        self.assertEqual((original["title"], original["proposer"]), ("按误差动态分配预算", "ai"))
        self.assertEqual(self.hub.idea_detail(original["mid"])["evidence"], self.refs(cid))
        with self.archive._write() as db:
            for table in ("dream_progress", "dream_extract", "dream_batch"):
                db.execute(f"DELETE FROM {table} WHERE cid=?", (cid,))
        Dreaming(Service(self.root), extract).backfill()
        self.assertEqual(self.hub.idea_search()["items"], [original])
        self.assertFalse(self.dream.current(None))

    def test_direct_user_save_without_any_assistant_is_not_a_confirmation(self):
        text = "帮我记住，稳定节点少算几轮。"
        cid = self.sync(session("direct", ("user", text)))
        self.dream.backfill()
        self.assertEqual([(i["title"], i["proposer"]) for i in self.hub.idea_search()["items"]],
                         [(text, "user")])
        item, = self.hub.idea_search()["items"]
        self.assertEqual(self.hub.idea_detail(item["mid"])["evidence"], self.refs(cid))
        self.assertFalse(self.dream.current(None))

    def test_named_confirmation_matches_one_complete_suggestion(self):
        body = "按误差动态分配预算"
        proposal = ("assistant", "建议：" + body + "。")
        self.sync(session("single", proposal))
        self.dream.backfill()
        cid = self.sync(session("single", proposal, ("user", "帮我记住，" + body)))
        self.dream.backfill()
        self.assertEqual([(i["title"], i["proposer"]) for i in self.hub.idea_search()["items"]],
                         [(body, "ai")])
        item, = self.hub.idea_search()["items"]
        self.assertEqual(self.hub.idea_detail(item["mid"])["evidence"], self.refs(cid))

    def test_manual_named_confirmation_preserves_qualifiers(self):
        cases = [("我建议不要自动删除原件。", "自动删除原件"),
                 ("他人说先删记录", "先删记录")]
        self.sync(*(session(str(i), ("assistant", card), ("user", f"请保存‘{body}’。"))
                    for i, (card, body) in enumerate(cases)))
        for chat in self.archive.recent_chats()["items"]:
            card, body = cases[int(chat["external_id"])]
            with self.subTest(card=card):
                with self.assertRaises(HubError) as error:
                    self.hub.idea_save(body, evidence=self.refs(chat["cid"]))
                self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        self.dream.backfill()
        self.assertFalse(self.hub.idea_search()["items"])

    def test_save_instruction_vs_operation_or_second_object(self):
        excluded = ["保存文件会覆盖原件？", "保存文件后如何关闭窗口？",
                    "请保存水质图片，逐层测量叶温先不做。"]
        keep = ["请保存这个问题：分块处理，无损压缩能不能降低文件大小？", "保存实验中间结果能否降低复算成本？",
                "请保存这个想法：逐层测量叶温。"]
        self.sync(*(session(str(i), ("user", t)) for i, t in enumerate(excluded + keep)))
        self.dream.backfill(limit=6)
        titles = [r["title"] for r in self.hub.idea_search()["items"]]
        for text in excluded + keep:
            with self.subTest(text=text):
                self.assertEqual(titles.count(text), int(text in keep))

    def test_save_complements_and_earlier_greeting(self):
        cases = [("测量叶温", "请把‘测量叶温’保存下来。"),
                 ("测量根温", "请保存一下‘测量根温’。"),
                 ("逐层测量叶温", "就这个，记下来。")]
        self.sync(*(session(str(i), *([("assistant", "早上好！")] if i == 2 else []),
                            ("assistant", f"我建议{body}。"), ("user", reply))
                    for i, (body, reply) in enumerate(cases)))
        self.dream.backfill()
        found = {r["title"]: r["proposer"] for r in self.hub.idea_search()["items"]}
        for chat in self.archive.recent_chats()["items"]:
            body, reply = cases[int(chat["external_id"])]
            with self.subTest(reply=reply, entry="steward"):
                self.assertEqual(found.get(body), "ai")
            with self.subTest(reply=reply, entry="manual"):
                result = self.hub.idea_save(body, evidence=self.refs(chat["cid"])[-2:])
                self.assertEqual(result["status"], "duplicate")

    def test_operational_save_does_not_borrow_a_hypothesis(self):
        excluded = ["请保存图表，根温暂时不测。", "保存文件会不会导致原件丢失？"]
        keep = ["请保存这个问题：保存文件会不会导致原件丢失？", "保存原始数据能否减少重复采样？"]
        self.sync(*(session(str(i), ("user", t)) for i, t in enumerate(excluded + keep)))
        self.dream.backfill(limit=4)
        titles = [r["title"] for r in self.hub.idea_search()["items"]]
        for text in excluded + keep:
            with self.subTest(text=text):
                self.assertEqual(titles.count(text), int(text in keep))

    def test_earlier_quoted_suggestion_still_competes(self):
        cid = self.sync(session("quoted", ("assistant", "“测量根温”。"),
                                ("assistant", "我建议测量叶温。"), ("user", "就这个，保存一下。")))
        with self.assertRaises(HubError):
            self.hub.idea_save("测量叶温", evidence=self.refs(cid)[-2:])

    def test_named_confirmation_requires_unique_live_proposal(self):
        save = ("user", "帮我记住，按误差动态分配预算")
        card = ("assistant", CARD)
        self.sync(session("ambiguous", card, card, save),
                  session("withdrawn", card, ("user", "以上方案全部作废"), save),
                  session("unknown", ("assistant", "建议：轮换采样、固定窗口"), ("user", "我认可按误差动态分配预算")))
        self.dream.backfill()
        self.assertFalse(self.hub.idea_search()["items"])
        self.assertFalse(self.dream.current(None))
        with self.archive._read() as db:
            reasons = dict(db.execute("""SELECT external_id,error_code FROM dream_batch
                                   JOIN conversations USING(cid) WHERE stage='needs_review'"""))
        self.assertEqual(reasons, dict(ambiguous="REFERENCE_AMBIGUOUS", withdrawn="REFERENCE_WITHDRAWN",
                                       unknown="REFERENCE_MISSING"))

    def test_discussion_and_silence(self):
        self.sync(session("only", ("assistant", CARD)),
                  session("talk", ("assistant", CARD), ("user", "分析一下第二个"),
                          ("user", "第二个在什么情况下有效？"), ("user", "比较一下前两种"),
                          ("user", "你刚才说第二个是按误差动态分配预算。")))
        self.dream.backfill()
        self.assertEqual(self.hub.idea_search()["total"], 0)
        self.assertFalse(self.dream.current(None))


class OriginalIntent(unittest.TestCase):
    def test_clausal_role_determines_speaker_and_play(self):
        originals = ("我想试试把语音问答改成卡牌闯关。", "我想借鉴朋友的建议做一款用声音提示方向的游戏。",
                     "我想试试用角色扮演来练习面试。", "我想试试把访谈提问变成寻宝游戏。",
                     "我想参考大家的建议做一个新实验。", "这是我的主意：用声音提示倒计时。")
        for text in originals:
            with self.subTest(original=text):
                self.assertTrue(idea_intent(text))
                self.assertEqual(ordinary_quote(text), text)
        for text in ("这是老师的主意：用声音提示倒计时。", "这个构想来自小组成员：用色彩提示距离。",
                     "测试员的构想是用纸板模拟轨迹。", "Alex 的主意：用呼吸提示时间。",
                     "记录员问，用声音提示时间能否减少分心？", "用户问用声音提示时间合适吗。",
                     "用户表示用声音提示时间会有帮助。", "请扮演向导，我想试试用光点表示方向。"):
            with self.subTest(reported=text):
                self.assertFalse(idea_intent(text))
                self.assertIsNone(ordinary_quote(text))
        self.assertEqual(ordinary_quote("你来扮演访客。请保留原件。"), "请保留原件。")

    def test_original_question_before_or_after_save(self):
        long = "请记住，" + "".join(f"{i:02d}号记录日均气温，" for i in range(1, 51)) + "按周减少重复计算。"
        self.assertEqual(len(long), 513)
        for text, body in (("能否减少重复计算？这个先记下来。", "能否减少重复计算"),
                           ("能否降低延迟？这个问题帮我记录一下。", "能否降低延迟"),
                           ("请记住这个问题：如果省略重复步骤，能否减少计算量？", "如果省略重复步骤，能否减少计算量"),
                           (long, long[4:-1])):
            with self.subTest(body=body[:30]):
                self.assertEqual(save_object(text), body)
                self.assertTrue(idea_intent(text))
        self.assertFalse(idea_intent("请问能否减少重复计算？这个先不记录。"))

    def test_assignment_and_file_destination_are_not_inventions(self):
        for text in ("能不能把我的昵称改成小明？", "可以将我们的标题改为新版本吗？",
                     "请保存，用原文件名覆盖。", "请保存一下，按原来的路径覆盖原件。",
                     "请保存一下，文件名叫学习笔记。"):
            with self.subTest(operation=text):
                self.assertTrue(is_operation(text))
                self.assertIsNone(save_object(text))
                self.assertFalse(idea_intent(text))
        for text in ("我想试试把我的笔记改成连环画。", "能不能把我的图例改成纹理以减少色彩干扰？",
                     "我想试试用两条线索提高覆盖率。", "请保存这个问题：保存文件会不会导致原件丢失？"):
            with self.subTest(exploration=text):
                self.assertFalse(is_operation(text))
                self.assertTrue(idea_intent(text))
        for text in ("请保存第二个。", "就这个，记下来。", "请记住使用动态采样。"):
            with self.subTest(confirmation=text):
                self.assertFalse(is_operation(text))
