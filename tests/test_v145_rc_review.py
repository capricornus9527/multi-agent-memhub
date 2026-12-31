"""独立验收的合成档案回归。目录替换和桌面预览见 wave4 的核心及管理台测试。"""
import unittest
from unittest.mock import patch

from memhub import dream_store
from memhub.consolidation import idea_intent
from memhub.dreaming import Dreaming
from memhub.models import HubError
from tests.common import HubCase
from tests.test_v145_batch5_steward_ideas import CARD, YES, session, target


SAVE = "帮我记住，稳定节点少算几轮。"
RESEARCH = "将记忆分两层能减少误召回吗？"
SUGGESTION = "我建议使用动态采样。"
APPROVE = "请记住使用动态采样。"
NOISE = {
    "game": "原神能不能用手柄玩？",
    "quota": "Tibo重置后能不能用之前的额度？",
    "send": "能不能把这份文档发给我？",
    "file": "请保存一下，文件名叫学习笔记。",
    "reported": "师兄提出用时间窗口来预测负荷，我只是帮忙传个话。",
}


class IntentTests(unittest.TestCase):
    def check(self, wanted, *utterances):
        for text in utterances:
            with self.subTest(text=text):
                self.assertEqual(idea_intent(text), wanted)

    def test_proposals_across_subjects(self):
        self.check(True, "和师兄聊完，我想试试把游戏机制改成卡牌连携。",
                   "能不能把游戏里的连击改成卡牌连携？", "能不能用手柄震动提示告警？",
                   "能否通过改变出牌顺序降低重复率？", "如果把雨声做成节拍，会怎样？",
                   "我提出用地砖的颜色提示方向。", "我的猜想是不同杯形会影响气味。",
                   "我想试试用树叶拼地图。", "我在想，能不能用旧瓶子做风铃？",
                   "帮我记住，落日时石墙比草地更暖。", "请记录这个想法：用震动提示倒计时。",
                   "帮我记住，按误差动态分配预算", "请保存，改用双层滤网。",
                   "听完大家的建议，我想试试用雨水做打击乐。",
                   "能否让颜色的明暗表示剩余时间？", "把战斗机制改成卡牌连携会更有趣吗？")

    def test_requests_and_reporting_across_subjects(self):
        self.check(False, *NOISE.values(), "能否将这些材料交给对方？", "现在可以用积分兑换吗？",
                   "明年还能用这张卡吗？", "能不能把座位换到前排？", "使用旧凭证能否办理？",
                   "能不能帮我分析如何降低成本？", "如果下雨还能用旧票吗？",
                   "林工建议用海浪预测潮位。", "实验组提出，如果抬高平台能否减少积水？",
                   "Ada 认为把步长减半可以提高精度。", "我同桌说能不能用震动提示来电？",
                   "我替别人传话：我想试试把木片制成琴键。", "据记录员说，用短脉冲能减少误差。",
                   "他的新想法是用影子预测时间。", "我只是代为转达，试试改变出牌顺序。",
                   "请保存，格式为 PDF。", "请记下，导出到桌面的子目录。", "请保存一下，当前附件。",
                   "请保存，命名为最终稿。", "请保存到 D:\\资料\\结果.txt。", "请保存，当前文件的副本。",
                   "请保存，文件名为提高效率的方法。", "请保存一下，按原格式另存。",
                   "能不能把这份附件改成 PDF？", "如果有会员就能用以前的积分吗？",
                   "请保存，按原样把这个附件放到指定目录。", "请保存一下，用 PDF 格式。",
                   "能不能用旧客户端更新软件？", "能不能把结果改成附件格式？",
                   "我只是替人带句话：可以试试把鼓声做成节拍。")


class ReviewIdeas(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)

    def sync(self, cases):
        self.archive.sync("codex", rows=[session(key, *lines) for key, lines in cases.items()],
                          account_sig="rc-sample")

    def run_dream(self, nominated=None):
        # 撤回可以完全不提名，也可以把确认重复提名为用户想法。
        def nominate(payload):
            def items(role):
                return [dict(seq=t["seq"], text=t["text"]) for t in payload["turns"]
                        if t["role"] == role and (nominated is None or t["text"] in nominated)]
            return dict(format_version=2, keywords=["采样", "预算", "观察"],
                        tentative_idea=items("user"), ai_suggestion=items("assistant"))

        dream = Dreaming(self.hub, nominate)
        for _ in range(10):
            progress = dream.backfill(limit=6)
            if not progress["pending"]:
                break
        self.assertEqual((progress["failed"], progress["pending"]), (0, 0))
        return progress

    def check_items(self, expected):
        ids = {r["cid"]: r["external_id"] for r in self.archive.recent_chats(limit=60)["items"]}
        self.assertEqual(set(ids.values()), set(expected))
        results = {k: [] for k in expected}
        for item in self.hub.idea_search(limit=100)["items"]:
            record = self.hub.idea_detail(item["mid"])
            evidence = record["evidence"]
            key = ids[evidence[0]["ref"]]
            results[key].append((record["body"], record["proposer"]))
            self.assertEqual([r["role"] for r in evidence],
                             ["assistant", "user"] if record["proposer"] == "ai" else ["user"])
            self.assertEqual((record["confirmed_by"], record["state"], record["visibility"]),
                             ("user", "considering", "private"))
        for key, want in expected.items():
            with self.subTest(key=key):
                self.assertCountEqual(results[key], [want] if want else [])

    def test_independent_review(self):
        card = [("assistant", SUGGESTION), ("user", APPROVE)]
        direct = [("user", SAVE)]
        self.sync({
            "first": direct, "after_ok": [("assistant", "好的。"), *direct],
            "after_chat": [("user", "现在几点了？"), ("assistant", "现在八点。"), *direct],
            "research": [("user", RESEARCH)], "approve": card,
            "withdraw": [*card, ("user", "刚才的建议撤回。")],
            "withdraw_prefix": [*card, ("user", "算了，刚才的建议撤回。")],
            "do_not_save": [*card, ("user", "算了，别保存刚才的建议了。")],
            "wait": [*card, ("user", "等一下，刚才那条不要保存。")],
            **{k: [("user", msg)] for k, msg in NOISE.items()},
        })
        self.run_dream({SAVE, SUGGESTION, RESEARCH, *NOISE.values()})
        self.check_items(dict(first=(SAVE, "user"), after_ok=(SAVE, "user"), after_chat=(SAVE, "user"),
                              research=(RESEARCH, "user"), approve=("使用动态采样", "ai"), withdraw=None,
                              withdraw_prefix=None, do_not_save=None, wait=None, **dict.fromkeys(NOISE)))

    def test_withdrawal_scope_and_topic(self):
        one = [("assistant", SUGGESTION), ("user", APPROVE)]
        chosen = [("assistant", CARD), ("user", YES)]
        self.sync({
            "later": [*one, ("assistant", "明白。"), ("user", "嗯，想了一下，还是别记刚才那个了。")],
            "defer": [*one, ("user", "先不实施，先记着。")],
            "other_name": [*one, ("user", "算了，撤回刚才的固定窗口建议。")],
            "other_num": [*chosen, ("user", "撤回第一条，第二条留着。")],
            "named": [*chosen, ("user", "嗯，按误差动态分配预算这个建议，还是不要保存了。")],
            "by_num": [*chosen, ("user", "好吧，第二项撤回。明天几点？")],
            "new_topic": [*one, ("user", "换个话题，帮我看看行程。"), ("assistant", "我建议乘船。"),
                          ("user", "算了，刚才那条不要保存。")],
            "other_task": [*one, ("user", "先看看行程。"), ("user", "算了，取消刚才的预约。")],
            "specific": [*one, ("user", "说点别的。"), ("user", "对了，撤回动态采样的想法。")],
            "question": [*one, ("user", "是否撤回刚才的建议？")],
            "user": [("user", SAVE), ("user", "啊，刚才那条不要保存。")],
            "all": [*one, ("user", "等一下，刚刚你提出的建议全部撤回。")],
            "another": [*one, ("user", "另一个问题，先考虑场地选择。"), ("user", "那个先取消吧。")],
            "negative": [*one, ("user", "刚才的建议不要撤回。")],
            "named_defer": [*chosen, ("user", "按误差动态分配预算，先不实施，记着就行。")],
            "split": [*one, ("user", "动态采样，还是别保存了。")],
            "split_other": [*chosen, ("user", "固定窗口，还是不要保存了。")],
            "pointer": [*one, ("user", "刚才那条，还是不要保存了。")],
        })
        self.run_dream({SAVE, SUGGESTION, CARD})
        ai = ("使用动态采样", "ai")
        self.check_items(dict(later=None, defer=ai, other_name=ai, other_num=("按误差动态分配预算", "ai"),
                              named=None, by_num=None, new_topic=ai, other_task=ai, specific=None,
                              question=ai, user=None, all=None, another=ai, negative=ai,
                              named_defer=("按误差动态分配预算", "ai"), split=None,
                              split_other=("按误差动态分配预算", "ai"), pointer=None))

    def test_ambiguous_withdrawal_is_reviewed(self):
        two = [("assistant", CARD), ("user", YES), ("user", "我认可第三个")]
        self.sync({"unclear": [*two, ("user", "唉，刚才那条还是撤回吧。")],
                   "explicit": [*two, ("user", "唉，撤回第三个。")]})
        progress = self.run_dream({CARD})
        self.check_items(dict(unclear=None, explicit=("按误差动态分配预算", "ai")))
        self.assertEqual(progress["pending_review"], 1)
        with self.archive._read() as db:
            reason, = db.execute("""SELECT error_code FROM dream_batch JOIN conversations USING(cid)
                                  WHERE external_id='unclear' AND stage='needs_review'""").fetchone()
            self.assertIn("AMBIGUOUS", reason)

    def test_attribution_across_batches_and_duplicate_nominations(self):
        body = "稳定节点少算几轮"
        proposal = "我建议" + body + "。"
        cases = {
            "user": [("assistant", "好的。")],
            "ai": [("assistant", proposal)],
            "option": [("assistant", "建议：先固定步长、稳定节点少算几轮、调小窗口")],
            "long": [("assistant", "我建议让稳定节点少算几轮以减少开销。")],
            "reason": [("assistant", "我建议稳定节点少算几轮，这样可以降低开销。")],
            "repeat": [("assistant", proposal), ("assistant", proposal)],
            "list": [("assistant", "建议：轮换采样、固定窗口")],
        }
        self.sync(cases)
        self.run_dream()
        self.sync({k: [*v, ("user", "帮我记住，按误差动态分配预算" if k == "list" else SAVE)]
                   for k, v in cases.items()})
        self.run_dream()
        with self.archive._read() as db:
            self.assertGreaterEqual(db.execute("""SELECT count(*) FROM dream_batch JOIN conversations USING(cid)
                                               WHERE external_id='ai'""").fetchone()[0], 2)
        self.check_items(dict(user=(SAVE, "user"), ai=(body, "ai"), option=(body, "ai"),
                              long=("让稳定节点少算几轮以减少开销", "ai"), reason=(body, "ai"), repeat=None,
                              list=("帮我记住，按误差动态分配预算", "user")))

    def test_confirmation_outside_first_six_batches_still_competes(self):
        row = session("partial", ("assistant", CARD), ("user", YES),
                      *(("user", f"第{i}次旁注") for i in range(5)),
                      ("user", "我认可第三个"), ("user", "等等，刚才那条撤回。"))
        for i, t in enumerate(row["turns"]):
            t["created_at"] += 3600 * max(0, i-1)
        self.archive.sync("codex", rows=[row], account_sig="rc-sample")
        sent = []

        def nominate(payload):
            sent.extend(t["seq"] for t in payload["turns"])
            return dict(format_version=2, keywords=["采样", "预算", "观察"],
                        ai_suggestion=[dict(seq=1, text=CARD)] if payload["turns"][0]["seq"] == 1 else [])

        progress = Dreaming(self.hub, nominate).backfill()
        self.assertIn(2, sent)
        self.assertNotIn(8, sent)
        self.assertEqual(progress["pending_review"], 1)
        self.check_items(dict(partial=None))
        self.assertEqual(self.run_dream({CARD})["pending_review"], 1)
        self.check_items(dict(partial=None))

    def test_containment_is_not_permission_to_drop_polarity_or_save_file_metadata(self):
        self.sync({k: [("assistant", SUGGESTION), ("user", msg)] for k, msg in {
            "negated": "请记住不要使用动态采样。", "metadata": "请保存，文件名叫使用动态采样。",
            "duplicate": APPROVE, "expanded": "帮我记住，使用动态采样来降低开销。",
        }.items()})
        self.run_dream()
        self.check_items(dict(negated=None, metadata=None, duplicate=("使用动态采样", "ai"),
                              expanded=("使用动态采样", "ai")))

    def test_user_nomination_alone_cannot_reassign_the_assistant(self):
        self.sync({"original": [("assistant", SUGGESTION), ("user", APPROVE)]})
        self.run_dream({APPROVE})
        self.check_items(dict(original=("使用动态采样", "ai")))

    def test_incomplete_history_and_references_never_become_originals(self):
        cases = {
            "gap": [("assistant", "第一句。"), ("assistant", "好的。"), ("user", SAVE)],
            "summary": [("outline", "节选"), ("user", SAVE)],
            "cut": [("assistant", "原文已截断"), ("user", SAVE)],
            "withdrawn_card": [("assistant", SUGGESTION), ("user", "以上方案全部作废"), ("user", APPROVE)],
            "implicit": [("assistant", "好的。"), ("user", "请记住刚才那条。")],
            "ordinal": [("assistant", "好的。"), ("user", "请保存第二个。")],
            "complex": [("outline", "摘要"), ("user", "请记住，如果下雨，减少浇水次数。")],
            "multiple": [("assistant", "建议：让稳定节点少算几轮、稳定节点少算几轮后再评估"),
                         ("user", SAVE)],
        }
        self.sync(cases)
        with self.archive._write() as db:
            db.execute("DELETE FROM turns WHERE seq=1 AND cid IN (SELECT cid FROM conversations WHERE external_id='gap')")
        self.run_dream()
        self.check_items(dict.fromkeys(cases))
        with self.archive._read() as db:
            issues = dict(db.execute("""SELECT external_id,error_code FROM dream_batch JOIN conversations USING(cid)
                                      WHERE stage='needs_review'"""))
        self.assertEqual(set(issues), set(cases))
        self.assertEqual(issues["gap"], "REFERENCE_TRUNCATED")

    def test_withdrawal_object_and_independent_topic(self):
        card = [("assistant", SUGGESTION), ("user", APPROVE)]
        cases = {
            "modal": "刚才那条就别保存了。", "polite": "麻烦你撤回刚才的建议。",
            "about": "请撤回刚才那条关于动态采样的建议。", "object": "取消使用动态采样的演示预约。",
            "other": "请取消关于动态采样的下周讨论。", "related": "之前关于固定窗口的提议撤销吧。",
            "specific": "请把之前关于动态采样的想法撤回。",
        }
        new = [("assistant", "我建议使用分层采样。"), ("user", "请记住使用分层采样。")]
        self.sync({**{k: [*card, ("user", msg)] for k, msg in cases.items()},
                   "alarm": [("user", "取消明早的闹钟。"), ("user", "换个话题。"), ("user", SAVE)],
                   "unsaved": [("user", "不用保存刚才那句了。"), ("user", SAVE)],
                   "past": [("assistant", "已撤回。"), ("user", SAVE)],
                   "fresh": [*card, ("user", "撤回刚才的建议。"), ("user", "换个话题。"), *new],
                   "fresh_ai": [("user", "取消明早的闹钟。"), *new]})
        self.run_dream()
        keep = ("使用动态采样", "ai")
        self.check_items(dict(modal=None, polite=None, about=None, specific=None, object=keep, other=keep,
                              related=keep, alarm=(SAVE, "user"), past=(SAVE, "user"), unsaved=(SAVE, "user"),
                              fresh=("使用分层采样", "ai"), fresh_ai=("使用分层采样", "ai")))

    def test_append_undo_only_untouched_steward_creations(self):
        card = [("assistant", SUGGESTION), ("user", APPROVE)]
        cases = dict(auto=card, edited=card, manual=card, unrelated=card)
        self.sync(cases)
        ids = {r["external_id"]: r["cid"] for r in self.archive.recent_chats()["items"]}
        manual = self.hub.idea_save("使用动态采样", evidence=self.evidence(ids["manual"]))
        self.run_dream()
        first = {self.hub.idea_detail(i["mid"])["evidence"][0]["ref"]: i
                 for i in self.hub.idea_search()["items"]}
        self.assertEqual(len(first), 4)
        edited = self.hub.idea_save("人工接管后的版本", **target(first[ids["edited"]]))
        self.sync({k: [*card, ("user", "取消刚才的建议。")] for k in ("auto", "edited", "manual")})
        self.run_dream()
        self.assertEqual({r["vuid"] for r in self.hub.idea_search()["items"]},
                         {edited["vuid"], manual["vuid"], first[ids["unrelated"]]["vuid"]})
        old, = self.hub.idea_search(state="archived")["items"]
        self.assertEqual(old["mid"], first[ids["auto"]]["mid"])
        self.sync({"auto": [*card, ("user", "取消刚才的建议。"), ("user", "下午再聊。")]})
        self.run_dream()
        self.assertEqual(self.hub.idea_search(state="archived")["items"], [old])

    def test_ambiguous_append_then_close_and_reconfirm(self):
        first = [("assistant", CARD), ("user", YES), ("user", "我认可第三个")]
        unclear = [*first, ("user", "刚才那条不要保存。")]
        new = [*unclear, ("user", "全部取消保存。"), ("user", "请保存第二个。")]
        self.sync({"append": first})
        self.run_dream()
        self.assertEqual(self.hub.idea_search()["total"], 2)
        self.sync({"append": unclear})
        self.assertEqual(self.run_dream()["pending_review"], 1)
        with self.subTest("ambiguous"):
            self.check_items(dict(append=None))
        self.sync({"append": new, "once": new})
        self.assertEqual(self.run_dream()["pending_review"], 0)
        expected = ("按误差动态分配预算", "ai")
        self.check_items(dict(append=expected, once=expected))
        for item in self.hub.idea_search()["items"]:
            self.assertEqual(self.hub.idea_detail(item["mid"])["evidence"][-1]["seq"], len(new))

    def test_legacy_receipt_and_human_edit_between_read_and_undo(self):
        from memhub import ideas

        card = [("assistant", SUGGESTION), ("user", APPROVE)]
        self.sync(dict(legacy=card, race=card))
        make_key = ideas.steward_key
        # 用旧策略和旧请求标识实际创建首版。重算会重排批次，原 write_ref 不保证保留。
        with patch.object(dream_store, "POLICY", 3), patch.object(
                ideas, "steward_key", lambda *args, **kw: make_key(*args, legacy=True)):
            self.run_dream()
        ids = {r["cid"]: r["external_id"] for r in self.archive.recent_chats()["items"]}
        first = {ids[self.hub.idea_detail(i["mid"])["evidence"][0]["ref"]]: i
                 for i in self.hub.idea_search()["items"]}
        self.sync({k: [*card, ("user", "取消刚才的建议。")] for k in ("legacy", "race")})
        manage = self.hub.idea_manage
        changes = []

        def intercept(mid, action, **options):
            if mid == first["race"]["mid"]:
                changes.append(self.hub.idea_save("人工新版本", **target(first["race"])))
            return manage(mid, action, **options)

        with patch.object(self.hub, "idea_manage", intercept):
            self.run_dream()
        changed, = changes
        live, = self.hub.idea_search()["items"]
        undone, = self.hub.idea_search(state="archived")["items"]
        self.assertEqual((live["vuid"], undone["mid"]), (changed["vuid"], first["legacy"]["mid"]))

    def test_retraction_of_save_does_not_destroy_the_proposal(self):
        self.sync({"closed": [("assistant", CARD), ("user", YES), ("user", "我认可第三个"),
                              ("user", "刚才那条撤回。"), ("user", "全部取消。"), ("user", "请保存第二个。")],
                   "retired": [("assistant", CARD), ("user", "第二个方案作废。"), ("user", YES)],
                   "other": [("assistant", CARD), ("user", "第一个方案作废。"), ("user", YES)]})
        self.run_dream()
        kept = ("按误差动态分配预算", "ai")
        self.check_items(dict(closed=kept, retired=None, other=kept))

    def test_shared_topic_is_ambiguous_but_an_unrelated_task_is_not(self):
        card = "建议：1. 采用动态采样；2. 采用分层采样"
        self.sync({"topic": [("assistant", card), ("user", "请保存第一个。"), ("user", YES),
                             ("user", "请撤回关于采样的建议。")],
                   "other": [("assistant", card), ("user", YES), ("user", "取消分层采样的展示排期。")]})
        progress = self.run_dream()
        self.check_items(dict(topic=None, other=("采用分层采样", "ai")))
        self.assertEqual(progress["pending_review"], 1)

    def evidence(self, cid):
        page = self.archive.conversation_chapter(cid, 1)
        return [dict(kind="session", ref=cid, revision=page["conversation"]["revision"],
                     role=t["role"], seq=t["seq"], snippet_hash=t["snippet_hash"]) for t in page["turns"]]

    def test_explicit_originals_and_operations(self):
        long = "请记住，" + "稳定节点" * 125 + "每个周期少算几轮。"
        self.assertEqual(len(long), 513)
        real = ["能否减少重复计算？这个先记下来。", "请记住这个问题：如果省略重复步骤，能否减少计算量？",
                "请记住这个想法：通过截断长尾降低计算开销。", long]
        other = [NOISE["file"], "请保存，用原文件名覆盖。", "请保存一下，格式为 PDF。"]
        self.sync({str(i): [("user", t)] for i, t in enumerate(real + other)})
        progress = self.run_dream()
        self.check_items({str(i): (t, "user") if t in real else None for i, t in enumerate(real + other)})
        self.assertEqual(progress["pending_review"], 0)

    def test_negative_qualifiers_are_never_confirmation(self):
        suffixes = ["以外的方法", "之外的方案", "之前的做法", "之后再改用固定窗口", "来替代旧提案以外的方法"]
        self.sync({s: [("assistant", SUGGESTION), ("user", "请记住使用动态采样" + s + "。")]
                   for s in suffixes})
        for chat in self.archive.recent_chats()["items"]:
            with self.subTest(manual=chat["external_id"]), self.assertRaises(HubError):
                self.hub.idea_save("使用动态采样", evidence=self.evidence(chat["cid"]))
        self.run_dream()
        self.check_items(dict.fromkeys(suffixes))

    def test_origin_independent_of_nomination_and_batch_shape(self):
        body = "用震动提示倒计时"
        proposal, repeat, save = "我建议" + body + "。", body + "。", "请记住" + body + "。"
        rows, expected = [], {}
        for shape in ("one", "split"):
            for mode in ("echo", "none", "only_user", "both", "denied"):
                key = shape + mode
                row = session(key, ("assistant", proposal), ("user", repeat if mode == "echo" else save))
                if shape == "split":
                    row["turns"][-1]["created_at"] += 3600
                rows.append(row)
                expected[key] = (body, "ai") if mode in ("only_user", "both") else None
        self.archive.sync("codex", rows=rows, account_sig="rc-sample")
        ids = {r["cid"]: r["external_id"] for r in self.archive.recent_chats(limit=60)["items"]}

        def nominate(payload):
            key = ids[payload["cid"]]
            users = [dict(seq=2, text=t["text"], action="fade" if key.endswith("denied") else "merge")
                     for t in payload["turns"] if t["role"] == "user" and not key.endswith("none")]
            ai = [dict(seq=1, text=proposal) for t in payload["turns"]
                  if t["role"] == "assistant" and key.endswith(("both", "denied"))]
            return dict(format_version=2, keywords=["声音", "时间", "提醒"], tentative_idea=users, ai_suggestion=ai)
        dream = Dreaming(self.hub, nominate)
        for _ in range(3):
            if not dream.backfill(limit=6)["pending"]:
                break
        self.check_items(expected)

    def test_multisentence_proposal_echo_is_not_an_original(self):
        self.sync({"echo": [("assistant", "对。建议用震动提示倒计时。我建议用声音提示方向。"),
                            ("user", "用声音提示方向。")]})
        self.run_dream({"用声音提示方向。"})
        self.check_items(dict(echo=None))

    def test_stale_extraction_cannot_be_preserved_before_refresh(self):
        text = "确定使用本机存档"
        self.sync({"stale": [("user", text)]})
        cid = self.archive.recent_chats()["items"][0]["cid"]
        dream = Dreaming(self.hub, lambda payload: dict(format_version=2, keywords=["保留", "记录", "本机"],
                                                        decision=[dict(seq=1, text=text)]))
        with patch.object(dream_store, "POLICY", 3):
            dream.backfill()
            self.assertTrue(dream.current(None))
        self.assertFalse(dream.current(None))
        with self.assertRaises(HubError):
            dream.preserve(cid, 1)
        dream.backfill()
        self.assertTrue(dream.preserve(cid, 1))

    def test_missing_tail_may_hide_a_withdrawal(self):
        lines = [("assistant", SUGGESTION), ("user", APPROVE), ("user", "撤回刚才的建议。")]
        rows = [session(key, *lines) for key in ("one", "split")]
        for i, turn in enumerate(rows[1]["turns"]):
            turn["created_at"] += 3600 * i
        self.archive.sync("codex", rows=rows, account_sig="rc-sample")
        with self.archive._write() as db:
            missing = list(db.execute("SELECT * FROM turns WHERE seq=3"))
            db.execute("DELETE FROM turns WHERE seq=3")
        progress = self.run_dream()
        self.check_items(dict(one=None, split=None))
        with self.archive._read() as db:
            ranges = list(db.execute("SELECT stage,error_code FROM dream_batch WHERE end_seq=3"))
        self.assertEqual([tuple(r) for r in ranges], [("needs_review", "REFERENCE_TRUNCATED")] * 2)
        self.assertEqual((progress["covered"], progress["pending_review"]), (0, 2))
        with self.archive._write() as db:
            db.executemany("INSERT INTO turns VALUES(" + ",".join("?" for _ in missing[0]) + ")", missing)
        self.assertEqual(self.run_dream()["pending_review"], 0)
        self.check_items(dict(one=None, split=None))

    def test_policy_invalidates_finished_progress_without_recreating_idea(self):
        self.sync({"policy": [("user", SAVE)]})
        with patch.object(dream_store, "POLICY", 3):
            self.run_dream()
        old, = self.hub.idea_search()["items"]
        seen = []

        def nominate(payload):
            seen.append(payload["cid"])
            return dict(format_version=2, keywords=["节点", "预算", "观察"],
                        tentative_idea=[dict(seq=1, text=SAVE)])
        dream = Dreaming(self.hub, nominate)
        dream.backfill()
        dream.backfill()
        self.assertGreater(dream_store.POLICY, 3)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.hub.idea_search()["items"], [old])
        with self.archive._read() as db:
            self.assertEqual(tuple(db.execute("SELECT policy,stage FROM dream_batch").fetchone()),
                             (dream_store.POLICY, "committed"))
            self.assertEqual(db.execute("SELECT json_extract(write_ref,'$.ideas[0].mid') FROM dream_batch").fetchone()[0],
                             old["mid"])

    def test_cold_withdrawal_requires_a_direct_affirmative_instruction(self):
        keep = ["不要取消刚才的建议。", "如果撤回刚才的建议，会怎样？", "老师说撤回刚才的建议。",
                "别撤回刚才的建议。", "假如取消刚才那条，我还能恢复吗？", "他建议取消刚才的建议。",
                "我不想撤销刚才的建议。", "刚才的建议要不要撤回？", "我不是要撤回刚才的建议。",
                "我没有让你取消之前的建议。"]
        stop = ["请把刚才那个建议撤销掉。", "这条建议我撤回。", "刚才那条建议我不想保存了。",
                "刚才的建议也别保存了。", "帮我撤回一下刚才的建议。", "这条想法我还是不打算保存了。",
                "上次的方案我决定撤销掉了。"]
        card = [("assistant", SUGGESTION), ("user", APPROVE)]
        self.sync({str(i): card for i in range(len(keep + stop))})
        self.run_dream({SUGGESTION})
        self.assertEqual(self.hub.idea_search()["total"], len(keep + stop))
        self.sync({str(i): [*card, ("user", text)] for i, text in enumerate(keep + stop)})
        self.run_dream({SUGGESTION})
        self.check_items({str(i): ("使用动态采样", "ai") if text in keep else None
                          for i, text in enumerate(keep + stop)})

    def test_cold_reverse_schedule_uses_actual_creation_receipt(self):
        lines = [("assistant", SUGGESTION), *(("user", f"旁注{i}") for i in range(2, 7)),
                 ("user", APPROVE), ("user", APPROVE)]

        def sync():
            row = session("reverse", *lines)
            for i, turn in enumerate(row["turns"]):
                turn["created_at"] += 4000 * i
            self.archive.sync("codex", rows=[row], account_sig="rc-sample")

        def nominate(payload):
            return dict(format_version=2, keywords=["计划", "评估", "时间"],
                        tentative_idea=[dict(seq=t["seq"], text=t["text"]) for t in payload["turns"]
                                        if t["text"] == APPROVE])

        sync()
        dream = Dreaming(self.hub, nominate)
        self.assertEqual(dream.backfill()["pending"], 1)
        item, = self.hub.idea_search()["items"]
        evidence = self.hub.idea_detail(item["mid"])["evidence"]
        self.assertEqual([e["seq"] for e in evidence], [1, 8])
        self.assertEqual(dream.backfill()["pending"], 0)
        self.assertEqual(self.hub.idea_search()["items"], [item])
        lines.append(("user", "取消刚才的建议。"))
        sync()
        dream.backfill()
        with self.subTest("cancel"):
            self.assertFalse(self.hub.idea_search()["items"])
        lines.append(("user", "换个话题。"))
        sync()
        dream.backfill()
        dream.backfill()
        self.assertFalse(self.hub.idea_search()["items"])
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory_change WHERE mid=? AND operation='idea_undo'",
                                        (item["mid"],)).fetchone()[0], 1)

    def test_cold_gap_defers_undo_until_context_is_complete(self):
        card = [("assistant", SUGGESTION), ("user", APPROVE)]
        self.sync(dict(keep=card, undo=card))
        self.run_dream()
        original = self.hub.idea_search()["items"]
        self.assertEqual(len(original), 2)
        self.sync({k: [*card, ("user", msg), ("user", "刚才那条不要保存了。")]
                   for k, msg in (("keep", "换个话题。"), ("undo", "嗯。"))})
        with self.archive._write() as db:
            missing = list(db.execute("SELECT * FROM turns WHERE seq=3"))
            db.execute("DELETE FROM turns WHERE seq=3")
        self.assertEqual(self.run_dream()["pending_review"], 2)
        with self.subTest("gap"):
            self.assertEqual(self.hub.idea_search()["items"], original)
            self.assertFalse(self.hub.idea_search(state="archived")["items"])
        with self.archive._write() as db:
            db.executemany("INSERT INTO turns VALUES(" + ",".join("?" for _ in missing[0]) + ")", missing)
        self.assertEqual(self.run_dream()["pending_review"], 0)
        self.check_items(dict(keep=("使用动态采样", "ai"), undo=None))

    def test_cold_echo_questions_and_contradictory_saves(self):
        proposal = "我建议用震动提示倒计时。"
        rows = []
        for i in range(8):
            row = session(str(i), ("assistant", proposal), ("user", "用震动提示倒计时" + ("?" if i & 1 else "？")))
            if i & 2:
                row["turns"][1]["created_at"] += 4000
            rows.append(row)
        rows.append(session("8", ("assistant", SUGGESTION), ("user", "请记住使用动态采样，但我不采纳。")))
        self.archive.sync("codex", rows=rows, account_sig="rc-sample")
        ids = {r["cid"]: int(r["external_id"]) for r in self.archive.recent_chats()["items"]}

        def nominate(payload):
            def items(role):
                return [dict(seq=t["seq"], text=t["text"]) for t in payload["turns"] if t["role"] == role]
            return dict(format_version=2, keywords=["提醒", "时间", "操作"], tentative_idea=items("user"),
                        ai_suggestion=items("assistant") if ids[payload["cid"]] & 4 else [])
        dream = Dreaming(self.hub, nominate)
        for _ in range(3):
            if not dream.backfill(limit=6)["pending"]:
                break
        self.check_items(dict.fromkeys(str(i) for i in range(9)))

    def test_cold_creative_changes_vs_service_requests_and_owners(self):
        real = ["请保存这个想法：把我的日记改成漫画。", "请记住这个灵感：把我的梦境改成游戏。",
                "请记住这个想法：把我的照片改成拼图。", "请记住，把我的旧衣服改成抱枕。",
                "我想借鉴朋友的建议做一款用声音提示方向的游戏。", "请记录这个构想：把旧木箱改成乐器。",
                "请记住这个想法：把我的图片改成拼图。"]
        noise = ["请保存，按日期命名。", "请把文件名改成终稿。", "请把昵称改成小明。",
                 "能不能把这份报告改成英文？", "我朋友的点子是用震动提示倒计时。",
                 "请保存，使用序号来命名。", "麻烦将这篇介绍改为法文。", "邻居的点子为用铃声提示方向。"]
        self.sync({str(i): [("user", text)] for i, text in enumerate(real + noise)})
        self.run_dream()
        self.check_items({str(i): (text, "user") if text in real else None for i, text in enumerate(real + noise)})

    def test_cold_topic_scopes_echo_isolation_for_decisions(self):
        phrase = "按周归档。"
        prefix = [("user", "项目周报怎么处理？"), ("assistant", phrase)]
        self.sync({"other": [*prefix, ("user", "换个话题，以下决定财务单据的存放方式。"), ("user", phrase)],
                   "question": [*prefix, ("user", "好，换个话题，财务票据怎么处理？"), ("user", phrase)],
                   "same": [*prefix, ("user", "嗯。"), ("user", phrase)]})
        dream = Dreaming(self.hub, lambda payload: dict(format_version=2, keywords=["记录", "周期", "归档"],
                                                        decision=[dict(seq=4, text=phrase)]))
        dream.backfill()
        ids = {r["cid"]: r["external_id"] for r in self.archive.recent_chats()["items"]}
        with self.archive._read() as db:
            self.assertCountEqual([(ids[cid], text) for cid, text in db.execute(
                "SELECT cid,text FROM dream_events WHERE kind='decision'")], [("other", phrase), ("question", phrase)])

    def test_cold_individual_clarification_starts_new_confirmation(self):
        first = [("assistant", CARD), ("user", YES), ("user", "我认可第三个"), ("user", "刚才那条别保存了。")]
        self.sync({k: first for k in ("二", "三")})
        self.assertEqual(self.run_dream()["pending_review"], 2)
        cases = {k: [*first, ("user", f"第{other}个别保存了。"), ("user", f"请保存第{k}个。")]
                 for k, other in (("二", "三"), ("三", "二"))}
        self.sync(cases)
        progress = self.run_dream()
        self.check_items({"二": ("按误差动态分配预算", "ai"), "三": ("固定窗口", "ai")})
        self.assertEqual(progress["pending_review"], 0)
        for item in self.hub.idea_search()["items"]:
            self.assertEqual(self.hub.idea_detail(item["mid"])["evidence"][-1]["seq"], 6)

    def test_six_withdrawal_polarity_and_clause_scope(self):
        keep = ["我不同意撤回刚才的建议。", "我没打算取消刚才的建议。", "不可以取消刚才的建议。",
                "先别急着撤回刚才的建议。", "我没让你取消刚才的建议。", "我没有保存刚才的建议。",
                "我没记住刚才的建议。", "我反对立即取消刚才的建议。", "请勿擅自撤销刚才的建议。",
                "我不记得之前的建议了。", "我没保存刚才的建议。",
                "如果撤回刚才的建议，会怎样？", "要不要撤回刚才的建议？", "老师说，撤回刚才的建议。"]
        stop = ["请撤回刚才的建议，能不能给我换一个？", "撤回刚才的建议，明天几点开会？",
                "请撤回刚才的建议，如果有需要我会再提。", "请取消刚才的建议，再对比另两种。",
                "刚才的建议我不想保存了。", "不用记住刚才的建议。", "之前那条不再保存。",
                "刚才那条我不保存了。", "这条我决定不记了。"]
        card = [("assistant", SUGGESTION), ("user", APPROVE)]
        self.sync({str(i): card for i in range(len(keep + stop))})
        self.run_dream({SUGGESTION})
        self.assertEqual(self.hub.idea_search()["total"], len(keep + stop))
        self.sync({str(i): [*card, ("user", text)] for i, text in enumerate(keep + stop)})
        self.run_dream({SUGGESTION})
        self.check_items({str(i): ("使用动态采样", "ai") if text in keep else None
                          for i, text in enumerate(keep + stop)})
        self.assertEqual(self.hub.idea_search(state="archived")["total"], len(stop))

    def test_six_topic_boundaries_are_independent_of_followup(self):
        from memhub.consolidation import withdrawal_targets
        shifts = ["好，换个话题，财务单据怎么处理？", "我们换个话题，明天怎么出行？",
                  "换个话题，如果改坐高铁呢？", "好，换个话题，财务票据怎么处理？"]
        same = ["别换话题。", "要不要换个话题？", "我们先不换话题，继续讨论。"]
        for text in shifts + same:
            with self.subTest(text=text):
                self.assertEqual(list(withdrawal_targets(text)), [None] if text in shifts else [])
        self.sync({str(i): [("assistant", SUGGESTION), ("user", APPROVE), ("user", text),
                            ("user", "刚才那条不要保存了。")] for i, text in enumerate(shifts + same)})
        self.run_dream({SUGGESTION})
        self.check_items({str(i): ("使用动态采样", "ai") if t in shifts else None
                          for i, t in enumerate(shifts + same)})

    def test_six_followup_echo_vs_save(self):
        body = "用震动提示倒计时"
        tails = ["吗？", "么？", "呢？", "吧？", "呀？", "啊？", "，对吗？", "，是这个意思吗？",
                 ", 是吗?", "行吗？", "，好吗？", "，可以吗？", "，是不是？", "对不对？"]
        self.sync({str(i): [("assistant", "我建议" + body + "。"), ("user", body + tail)]
                   for i, tail in enumerate(tails + ["？这个先记下来。", "不错，帮我记下来。"])})
        self.run_dream()
        self.check_items({str(i): None if i < len(tails) else (body, "ai") for i in range(len(tails)+2)})
        for item in self.hub.idea_search()["items"]:
            self.assertEqual([e["seq"] for e in self.hub.idea_detail(item["mid"])["evidence"]], [1, 2])

    def test_six_result_noun_vs_operation_and_attribution(self):
        real = ["请记住这个想法：把日记改成成长漫画。", "请记住这个想法：把废纸改成成套卡片。",
                "请记住这个想法：把词表改成成语接龙。", "请保存这个构想：把路线改成到站谜题。",
                "请记住这个想法：把日记改成成长散文。", "请记住这个想法：把插图改成成语。",
                "我想借鉴朋友的建议做一款用声音提示方向的游戏。", "能不能把游戏机制改成卡牌连携？"]
        excluded = ["请保存，按日期命名即可。", "请保存，用当前日期命名为日报。", "把文件名改成终稿。",
                    "把昵称改成小明。", "能不能把昵称改成小明？", "我朋友的点子就是用震动提示倒计时。",
                    "作者的想法正是用震动提示倒计时。", "小组的主意便是用震动提示倒计时。",
                    "对方的构想其实就是用震动提示倒计时。", "将显示名称改为春天。",
                    "请记住这个想法：把原文改成英文。", "请保存这个想法：把报告改成 PDF。"]
        self.sync({str(i): [("user", t)] for i, t in enumerate(real + excluded)})
        self.run_dream()
        self.check_items({str(i): (t, "user") if t in real else None for i, t in enumerate(real + excluded)})

    def test_seven_conditional_scope(self):
        from memhub.consolidation import withdrawal_targets
        keep = ["如果实验失败，就撤回刚才的建议。", "如果效果不好，再撤回刚才的建议。",
                "如果效果不好，取消刚才的建议。", "如果实验失败，就不要保存刚才那条建议了。",
                "假如数据不足，先讨论，再撤回刚才的建议。", "若条件不满足，取消刚才的建议。",
                "要是成本太高，请撤回刚才的建议。", "实验要是失败，就撤回刚才的建议。",
                "成本要是太高，请撤回刚才的建议。", "我将不会撤回刚才的建议。", "我将不再撤回刚才的建议。"]
        stop = ["实验已经失败，请撤回刚才的建议。", "请撤回刚才的建议，如果有需要我会再提。",
                "请撤回刚才的建议，能不能给我换一个？", "如果失败，再讨论。请撤回刚才的建议。",
                "如果失败，再讨论；请取消刚才的建议。", "主要是成本太高，请撤回刚才的建议。",
                "我将撤回刚才的建议。"]
        self.assertEqual(list(withdrawal_targets("换个话题，如果改坐高铁呢？")), [None])
        boundary = list(withdrawal_targets("如果失败，换个话题，请撤回刚才的建议。"))
        with self.subTest("boundary"):
            self.assertEqual(len(boundary), 2)
            self.assertIsNone(boundary[0])
        card = [("assistant", SUGGESTION), ("user", APPROVE)]
        self.sync({str(i): card for i in range(len(keep + stop))})
        self.run_dream({SUGGESTION})
        self.assertEqual(self.hub.idea_search()["total"], len(keep + stop))
        self.sync({str(i): [*card, ("user", msg)] for i, msg in enumerate(keep + stop)})
        self.run_dream({SUGGESTION})
        self.check_items({str(i): ("使用动态采样", "ai") if msg in keep else None
                          for i, msg in enumerate(keep + stop)})
        self.assertEqual(self.hub.idea_search(state="archived")["total"], len(stop))

    def test_seven_fronted_object_polarity(self):
        bodies = ["用颜色识别异常节点", "使用人脸识别", "识别异常节点", "处理不同节点",
                  "标注未分类样本", "分离没有标签的数据", "识别不同模式"]
        commands = [f"把{body}的建议撤回。" for body in bodies[:-1]] + ["识别不同模式的方案我撤回。"]
        protected = ["我不同意撤回刚才的建议。", "我没打算取消刚才的建议。", "不可以取消刚才的建议。",
                     "先别急着撤回刚才的建议。", "我没让你取消刚才的建议。",
                     "不要把识别不同模式的建议撤回。", "将识别不同模式的建议先别撤回。"]
        texts = bodies + [bodies[-1]] * len(protected)
        cases = {str(i): [("assistant", f"我建议{body}。"), ("user", f"请记住{body}。")]
                 for i, body in enumerate(texts)}
        self.sync(cases)
        self.run_dream()
        self.assertEqual(self.hub.idea_search()["total"], len(cases))
        self.sync({str(i): [*cases[str(i)], ("user", msg)] for i, msg in enumerate(commands + protected)})
        self.run_dream()
        self.check_items({str(i): None if i < len(commands) else (body, "ai")
                          for i, body in enumerate(texts)})

    def test_seven_decimal_parameters_and_file_values(self):
        real = ["请记住这个想法：把学习率改成0.001。", "请记住这个想法：把阈值改成0.5。",
                "请记住这个假设：把采样比例改成0.25。", "我想试试把采样比例改成0.25。",
                "请记住这个假设：把采样比例改成25%。", "请保存这个构想：将偏移量改为-1.75。"]
        excluded = ["请保存这个想法：把报告改成.pdf。", "请保存这个想法：把报告改成.md。",
                    "请保存这个想法：把报告改成.json。", "请保存这个想法：把报告改成结果.json。",
                    "把文件名改成终稿。", "请记住这个想法：把原文改成英文。"]
        self.sync({str(i): [("user", t)] for i, t in enumerate(real + excluded)})
        self.run_dream()
        self.check_items({str(i): (t, "user") if t in real else None for i, t in enumerate(real + excluded)})
