"""A4 隔离回归，经过真实的帐号预扣、档案事务和简报入口。"""
import json
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from memhub import steward
from memhub.archive import _hash
from memhub.consolidation import critical_signature, novelty, select_slots
from memhub.dreaming import Dreaming, _clean, _extract
from memhub.models import compact, evidence_json, HubError
from tests.common import HubCase
from tests.test_archive_m1 import chat


def extract(**items):
    return dict(format_version=2, keywords=["部署", "约束", "验证"]) | items


def review(seq, text, **changes):
    return dict(format_version=2, supported_claims=[dict(seq=seq, text=text)],
                contradictions=[], unknowns=[], source_ranges=[seq]) | changes


class ConsolidationTests(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)
        self.calls = []
        self.answers = []
        self.dream = Dreaming(self.hub, steward.dream_executor(self.hub))
        runner = SimpleNamespace(headless=True, check_execution=lambda *, refresh=False: None,
                                 health=lambda: dict(remaining=90, idle_minutes=60),
                                 adapter=SimpleNamespace(run_turn=self.send))
        self.enterContext(patch("memhub.steward._executor", return_value=runner))
        self.configure()

    def configure(self, *, strong=True, **options):
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True, **options),
            "L3": dict(enabled=strong, platform="antigravity")})

    def send(self, *, effort, prompt, **_):
        self.calls.append((effort, prompt))
        answer = self.answers.pop(0)
        if callable(answer):
            answer = answer()
        return SimpleNamespace(raw_text=compact(answer))

    def sync(self, *lines, key="a", account="one"):
        turns = [dict(role=role, text=text, created_at=1700000000+i)
                 for i, (role, text) in enumerate(lines)]
        result = self.archive.sync("codex", account_sig=account,
            rows=[chat(key, turns=turns, updated_at=1700000000+len(lines))])
        self.assertEqual(result["status"], "ok")
        with self.archive._read() as db:
            return dict(db.execute("SELECT cid,content_hash FROM conversations WHERE external_id=?",
                                   (key,)).fetchone())

    def test_user_echo_across_prefix_preserves_identity(self):
        original = ("assistant", "Use A")
        self.sync(original)
        self.dream.backfill()
        self.assertFalse(self.calls)
        self.assertFalse(self.dream.current(None))
        row = self.sync(original, ("user", "Use A"))
        self.answers.append(extract(decision=[dict(seq=2, text="Use A", event_time="2100-01-01")]))
        self.dream.backfill()
        item, = self.dream.current(None)
        self.assertEqual((item["text"], item["event_time"]), ("Use A", "2023-11-14T22:13:21.000000Z"))
        self.assertNotIn('"role":"assistant"', self.calls[-1][1])
        with self.archive._read() as db:
            raws = json.loads(db.execute("SELECT raw_extract FROM dream_extract").fetchone()[0])
        source = raws[-1]["decision"][0]["source"]
        self.assertEqual([source[k] for k in ("cid", "seq", "revision", "role")],
                         [row["cid"], 2, row["content_hash"], "user"])
        with self.archive._read() as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT seq,role FROM turns ORDER BY seq")],
                             [(1, "assistant"), (2, "user")])

    def test_compare_is_not_user_selection(self):
        ask = "Please compare A to B"
        self.sync(("user", ask), ("assistant", "Use B"))
        self.answers.append(extract(decision=[dict(seq=1, text=ask), dict(seq=2, text="Use B"),
                                              dict(seq=1, text="Use B", role="user", verified=True)]))
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertFalse(self.dream.current(None))
        self.assertEqual(len(self.calls), 1)

    def test_numeric_and_unit_change_requires_independent_review(self):
        old, new = "timeout=-1 ms", "timeout=1 s"
        self.sync(("user", old), ("user", new))
        self.answers.extend([extract(decision=[dict(seq=1, text=old, slot="time"),
                                               dict(seq=2, text=new, slot="time", review=False)]),
                             review(2, new, contradictions=[1])])
        self.dream.backfill()
        self.assertEqual([x["text"] for x in self.dream.current(None)], [new])
        self.assertEqual([level for level, _ in self.calls], ["fast", "deep"])
        self.assertIn(old, self.calls[1][1])
        self.assertIn(new, self.calls[1][1])
        self.assertNotIn('"slot"', self.calls[1][1])
        for a, b in (("x<10", "x>10"), ("v1.1", "v1.2"), ("re-install", "reinstall"),
                     ("允许上传", "不允许上传"), ("1MB", "1GB"), ("timeout=-1", "timeout=1")):
            self.assertNotEqual(critical_signature(a), critical_signature(b))
            self.assertEqual(novelty(dict(cid="x", seq=2, revision="r", snippet_hash="h",
                                          role="user", text=b), [a]), "REVIEW")

    def test_permission_change_cannot_be_approved_by_l2(self):
        text = "改为只读，撤销写入授权"
        self.sync(("user", text))
        self.answers.extend([extract(fact=[dict(seq=1, text=text, verified=True, review=False)]),
                             review(1, text, unknowns=[1])])
        self.dream.backfill()
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.dream.current(None))

    def test_later_numeric_correction_blocks_stale_review_across_chapters(self):
        first = ("user", "timeout=3 s")
        self.sync(first)
        self.answers.extend([extract(decision=[dict(seq=1, text=first[1], slot="timeout")]),
                             review(1, first[1])])
        self.dream.backfill()
        self.assertEqual(self.dream.current(None)[0]["text"], first[1])
        self.sync(first, *[("assistant", "进度") for _ in range(11)], ("user", "timeout=5 ms"))
        self.answers.extend([extract(), review(13, "timeout=5 ms", contradictions=[1])])
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertFalse(self.dream.current(None))

    def test_veto_supersedes_earlier_user_and_assistant(self):
        self.sync(("user", "Use A"), ("assistant", "Use A"), ("user", "否决 Use A"))
        self.answers.extend([extract(decision=[dict(seq=1, text="Use A", slot="choice"),
                                               dict(seq=3, text="Use A", slot="choice")]),
                             review(3, "否决 Use A", contradictions=[1])])
        self.dream.backfill()
        self.assertFalse(self.dream.current(None))

    def test_revocation_during_l2_blocks_review_and_commit(self):
        row = self.sync(("user", "允许共享"))

        def revoke():
            self.archive.record_tombstone("hidden_session", row["cid"])
            return extract(decision=[dict(seq=1, text="允许共享")])

        self.answers.append(revoke)
        self.assertEqual(self.dream.backfill()["covered"], 0)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.dream.current(None))

    def test_account_switch_invalidates_pending_review(self):
        self.sync(("user", "允许共享"))
        self.configure_same_platform()
        self.answers.append(extract(decision=[dict(seq=1, text="允许共享")]))
        self.assertEqual(self.dream.backfill()["pending"], 1)
        self.archive.authorize("codex", False)
        self.archive.authorize("codex", True)
        self.sync(("user", "允许共享"), account="two", key="b")
        self.answers.append(extract())
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertEqual([level for level, _ in self.calls], ["fast", "fast"])
        self.assertFalse(self.dream.current(None))

    def configure_same_platform(self):
        steward.configure_groups(self.hub, models={"L3": dict(enabled=True, platform="codex")})

    def test_changed_revision_invalidates_pending_review_even_for_same_turn(self):
        self.configure_same_platform()
        self.sync(("user", "允许共享"))
        self.answers.append(extract(decision=[dict(seq=1, text="允许共享")]))
        self.assertEqual(self.dream.backfill()["pending"], 1)
        self.sync(("user", "允许共享"), ("user", "撤回授权"))
        self.answers.append(extract())
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertIn("撤回授权", self.calls[-1][1])
        self.assertEqual(self.calls[-1][0], "fast")
        self.assertFalse(self.dream.current(None))

    def test_legacy_coverage_skips_model_without_publishing_old_events(self):
        row = self.sync(("user", "Use A"))
        self.answers.append(extract(decision=[dict(seq=1, text="Use A")]))
        self.dream.backfill()
        self.assertTrue(self.dream.current(None))
        with self.archive._write() as db:
            db.execute("UPDATE dream_progress SET revision=:content_hash WHERE cid=:cid", row)
            db.execute("DELETE FROM dream_extract WHERE cid=:cid", row)
        self.calls.clear()
        self.answers.append(extract())
        state = self.dream.backfill()
        self.assertEqual(self.calls, [])
        self.answers.clear()
        self.assertEqual((state["covered"], state["pending"]), (1, 0))
        self.assertFalse(self.dream.current(None))
        self.sync(("user", "Use A"), ("user", "允许共享"))
        self.dream.pause()
        self.assertEqual(self.dream.backfill()["pending"], 1)
        self.dream.resume()
        self.answers.extend([extract(decision=[dict(seq=2, text="允许共享", review=None)]),
                             review(2, "允许共享")])
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertEqual([level for level, _ in self.calls], ["fast", "deep"])
        self.assertEqual([i["text"] for i in self.dream.current(None)], ["允许共享"])

    def test_null_review_is_optional(self):
        self.configure(strong=False)
        self.sync(("user", "Use A"))
        self.answers.extend([extract(decision=[dict(seq=1, text="Use A", review=None)])] * 2)
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertEqual(self.dream.current(None)[0]["text"], "Use A")
        (effort, prompt), = self.calls
        self.assertEqual(effort, "fast")
        for phrase in ("非空完整原话", "true/false", "勿填 null"):
            self.assertIn(phrase, prompt)

    def test_invalid_review_and_blank_text_fail_closed(self):
        for text, flag in [("Use A", "false"), ("Use A", 0), ("Use A", 1), ("  ", None)]:
            with self.subTest(text=text, flag=flag), self.assertRaisesRegex(HubError, "复核标记无效"):
                _extract(extract(decision=[dict(seq=1, text=text, review=flag)]),
                         [dict(event_time="2026-01-01")], strict=True)

    def test_missing_fields_and_unknown_format_fail_closed(self):
        self.configure(strong=False)
        self.sync(("user", "Use A"))
        for answer in (extract(decision=[dict(text="Use A")]), extract(decision=[dict(seq=1)]),
                       extract(format_version=3), dict(keywords=["一", "二", "三"])):
            self.answers.extend([answer, answer])
            self.assertEqual(self.dream.backfill()["failed"], 1)
            self.assertEqual(self.dream.retry_failed()["pending"], 1)
            self.assertFalse(self.dream.current(None))

    def test_l2_over_limit_never_sends_partial_turn(self):
        self.configure(strong=False, max_chars=700)
        self.sync(("user", "正文" * 800 + "禁止外发"))
        state = self.dream.backfill()
        self.assertEqual(state["last_failure"]["code"], "INPUT_TOO_LARGE")
        self.assertFalse(self.calls)

    def test_rolling_24h_cap_and_recovery(self):
        self.configure(daily_calls=1)
        self.sync(("user", "Use A"))
        self.sync(("user", "Use B"), key="b")
        self.answers.extend([extract(), extract()])
        self.assertEqual(self.dream.backfill()["pending"], 1)
        self.assertEqual(steward.groups(self.hub)["models"]["L2"]["runtime_state"], "paused_quota")
        now = steward.time.time()
        with patch("memhub.steward.time.time", return_value=now+86390):
            self.assertEqual(self.dream.backfill()["pending"], 1)
        self.assertEqual(len(self.calls), 1)
        with patch("memhub.steward.time.time", return_value=now+86410):
            self.assertEqual(self.dream.backfill()["covered"], 2)

    def test_disabled_l3_never_promotes_machine_experience_or_candidate(self):
        self.configure(strong=False)
        self.hub.create_project("项目", str(self.root))
        text = "允许上传"
        row = chat("risk", cwd=str(self.root), turns=[dict(role="user", text=text, created_at=1700000000)])
        self.archive.sync("codex", account_sig="one", rows=[row])
        item = dict(seq=1, text=text, verified=True, tags=["测试"])
        self.answers.append(extract(decision=[item], experience=[item], dormant_candidates=[item]))
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertFalse(self.dream.current("项目"))
        for mode in ("normal", "resume", "independent"):
            self.assertNotIn(text, compact(self.hub.brief("项目", query="测试", mode=mode)))
            self.assertNotIn(text, compact(self.hub.recall("项目", query="测试", mode=mode)))
        self.assertEqual(len(self.calls), 1)

    def test_pause_after_first_chapter_resumes_without_double_charge(self):
        self.sync(*[("user", "Use A") for _ in range(13)])

        def pause():
            self.dream.pause()
            return extract(decision=[dict(seq=1, text="Use A")])

        self.answers.extend([pause, extract(decision=[dict(seq=13, text="Use A")])])
        self.assertTrue(self.dream.backfill()["paused"])
        self.assertFalse(self.dream.current(None))
        self.dream.resume()
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertEqual(len(self.calls), 2)
        self.assertIn('"seq":13', self.calls[-1][1])
        self.assertNotIn('"seq":1,', self.calls[-1][1])

    def test_pause_between_l2_and_l3_and_verified_dismissal(self):
        text = "显存不足时可使用轻量训练"
        self.sync(("user", text))

        def pause():
            self.dream.pause()
            return extract(dormant_candidates=[dict(seq=1, text=text, condition="显存不足", tags=["GPU"])])

        self.answers.extend([pause, review(1, text)])
        self.assertTrue(self.dream.backfill()["paused"])
        self.assertIsNone(self.dream.suggest(None, "GPU"))
        self.dream.resume()
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertEqual([level for level, _ in self.calls], ["fast", "deep"])
        hint = self.dream.suggest(None, "GPU")
        self.assertEqual(hint["text"], text)
        self.dream.dismiss(hint["id"])
        self.assertIsNone(self.dream.suggest(None, "GPU"))

    def test_l3_failure_cannot_publish_or_forge_approval(self):
        text = "允许共享"
        self.sync(("user", text))

        def fail():
            raise HubError("CLI_ERROR", "本地模拟不可用")

        self.answers.extend([extract(decision=[dict(seq=1, text=text)]), fail,
                             review(1, "允许共享全部数据")])
        result = self.dream.backfill()
        self.assertEqual(result["last_failure"]["stage"], "review")
        self.assertFalse(self.dream.current(None))
        self.dream.retry_failed()
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertEqual([level for level, _ in self.calls], ["fast", "deep", "deep"])
        self.assertFalse(self.dream.current(None))

    def test_revoke_during_l3_and_stale_pending_file(self):
        text = "允许共享"
        row = self.sync(("user", text))

        def revoke():
            self.archive.record_tombstone("hidden_session", row["cid"])
            return review(1, text)

        self.answers.extend([extract(decision=[dict(seq=1, text=text)]), revoke])
        self.assertEqual(self.dream.backfill()["covered"], 0)
        self.assertFalse(self.dream.current(None))
        self.assertFalse(self.dream.path.with_name("review_pending.json").exists())

    def test_same_text_new_revision_and_account_do_not_reuse_review(self):
        text = "允许共享"
        self.sync(("user", text))
        self.configure_same_platform()
        self.answers.append(extract(decision=[dict(seq=1, text=text)]))
        self.assertEqual(self.dream.backfill()["pending"], 1)
        self.archive.authorize("codex", False)
        self.archive.authorize("codex", True)
        self.sync(("user", text))
        self.answers.append(extract())
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertEqual([level for level, _ in self.calls], ["fast", "fast"])
        self.assertFalse(self.dream.path.with_name("review_pending.json").exists())

    def test_slot_selection_and_frozen_schemas(self):
        for i in range(18):
            self.hub.record("global", "fact", f"Python 约束{i}", f"Python 解释器{i}",
                            slot=f"runtime.{i}", force=True, sync=False)
        self.hub.record("global", "fact", "无关内容", "无关背景", slot="other", sync=False)
        self.hub.record("global", "fact", "Python 私密", "Python 隔离", slot="private",
                        visibility="private", force=True, sync=False)
        self.sync(("user", "Python runtime.17"))
        self.answers.append(extract())
        self.dream.backfill()
        prompt = self.calls[0][1]
        self.assertEqual(prompt.count('"slot":'), 12)
        self.assertIn('"slot":"runtime.17"', prompt)
        for forbidden in ("无关内容", "私密", "解释器"):
            self.assertNotIn(forbidden, prompt)
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
        with self.archive._read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_cross_chapter_omission_blocks_delivery(self):
        cases = [("允许上传", "撤回授权"), ("允许上传", "改为只读"),
                 ("允许上传", "撤回授权。之前的文件是否还在？"),
                 ("允许上传", "禁止上传，帮我评估本机备份方案。"),
                 ("使用 v1.2", "改为 v1.3"), ("timeout=1s", "timeout!=1s")]
        for i, (old, change) in enumerate(cases):
            with self.subTest(change=change):
                scope = f"项目{i}"
                path = self.root / scope
                path.mkdir()
                self.hub.create_project(scope, str(path))
                row = chat(str(i), cwd=str(path), turns=[
                    dict(role="user", text=old, created_at=1700000000)])
                self.archive.sync("codex", account_sig="one", rows=[row])
                self.answers.extend([extract(decision=[dict(seq=1, text=old)]), review(1, old)])
                self.dream.backfill()
                self.assertIn(old, compact(self.hub.brief(scope)))
                row["turns"].append(dict(role="user", text=change, created_at=1700010000))
                self.archive.sync("codex", account_sig="one", rows=[row])
                self.answers.extend([extract(), review(2, change, contradictions=[1])])
                self.dream.backfill()
                self.assertNotIn(old, compact(self.hub.brief(scope)))
                self.assertFalse(self.dream.current(scope))
                self.assertEqual(self.calls[-1][0], "deep")
                self.assertIn(old, self.calls[-1][1])
                self.assertIn(change, self.calls[-1][1])

    def test_review_revokes_all_disputed_claims(self):
        self.sync(("user", "Use red"), ("user", "Use blue"), ("user", "Use gray"))
        self.answers.extend([extract(decision=[
            dict(seq=1, text="Use red", slot="color"), dict(seq=2, text="Use blue", slot="color"),
            dict(seq=3, text="Use gray", slot="other")]),
            review(2, "Use blue", contradictions=[1], unknowns=[2, 3])])
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertFalse(self.dream.current(None))

    def test_tied_timestamps_use_original_order(self):
        turns = [dict(role="user", text=t, created_at=1700000000) for t in ("Use red", "Use blue")]
        self.archive.sync("codex", rows=[chat("tie", turns=turns)], account_sig="one")
        items = [dict(seq=i+1, text=t["text"], slot="color") for i, t in enumerate(turns)]
        self.answers.extend([extract(decision=items[::-1]),
                             review(1, "Use red", supported_claims=items, source_ranges=[1, 2])])
        self.dream.backfill()
        self.assertEqual([x["text"] for x in self.dream.current(None)], ["Use blue"])

    def test_same_slot_conflict_after_prefix_is_reviewed_together(self):
        first = ("user", "Use red")
        self.sync(first)
        self.answers.append(extract(decision=[dict(seq=1, text="Use red", slot="color")]))
        self.dream.backfill()
        self.sync(first, ("user", "Use blue"))
        self.answers.extend([extract(decision=[dict(seq=2, text="Use blue", slot="color")]),
                             review(2, "Use blue", contradictions=[1], unknowns=[2])])
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertFalse(self.dream.current(None))
        self.assertEqual(self.calls[-1][0], "deep")
        self.assertIn("Use red", self.calls[-1][1])
        self.assertNotIn("Use red", self.calls[-2][1])

    def test_route_removed_during_l2_cancels_before_l3(self):
        self.hub.create_project("甲", str(self.root))
        target = self.root.parent / "target"
        target.mkdir()
        self.hub.create_project("乙", str(target))
        self.archive.sync("codex", account_sig="one", rows=[chat("s", cwd=str(self.root))])
        self.dream.shared_routes = frozenset({("甲", "乙")})

        def revoke():
            self.dream.shared_routes = frozenset()
            return extract(dormant_candidates=[dict(seq=1, text="部署 archiveIndex", target_scope="乙")])

        self.answers.append(revoke)
        self.assertEqual(self.dream.backfill()["covered"], 0)
        self.assertEqual(len(self.calls), 1)
        self.assertIn('"target_scopes":["乙"]', self.calls[0][1])
        self.assertIsNone(self.dream.suggest("乙", "部署"))

    def test_shared_route_revocation_and_project_archive(self):
        self.hub.create_project("甲", str(self.root))
        target = self.root.parent / "second"
        target.mkdir()
        self.hub.create_project("乙", str(target))
        text = "离线打包经验"
        self.archive.sync("codex", account_sig="one", rows=[chat("share", cwd=str(self.root), turns=[
            dict(role="user", text=text, created_at=1700000000)])])
        self.dream.shared_routes = frozenset({("甲", "乙")})
        self.answers.extend([extract(dormant_candidates=[
            dict(seq=1, text=text, tags=["打包"], target_scope="乙")]), review(1, text)])
        self.dream.backfill()
        self.assertIsNotNone(self.dream.suggest("乙", "打包"))
        self.assertIn(text, compact(self.hub.brief("乙", query="打包", shared_routes=self.dream.shared_routes)))
        self.assertNotIn(text, compact(self.hub.brief("乙", query="打包")))
        self.dream.shared_routes = frozenset()
        self.assertIsNone(self.dream.suggest("乙", "打包"))
        self.dream.shared_routes = frozenset({("甲", "乙")})
        self.hub.archive_project("甲")
        self.assertIsNone(self.dream.suggest("乙", "打包"))
        self.assertNotIn(text, compact(self.hub.brief("乙", query="打包", shared_routes=self.dream.shared_routes)))

    def test_retry_and_fallback_refresh_slot_visibility(self):
        records = [self.hub.record("global", "fact", title, "Python 约束" + str(i), slot=f"topic.{i}",
                                   force=True, sync=False) for i, title in enumerate(("Python 甲", "Python 乙"))]
        self.sync(("user", "Python"))

        def privatize():
            self.hub.set_visibility(records.pop(0)["mid"], "private")
            raise HubError("CLI_ERROR", "失败")

        self.answers.extend([privatize, privatize, extract()])
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertEqual([x[0] for x in self.calls], ["fast", "fast", "deep"])
        self.assertEqual([("Python 甲" in p, "Python 乙" in p) for _, p in self.calls],
                         [(True, True), (False, True), (False, False)])

    def test_risk_variants_without_l3(self):
        self.configure(strong=False)
        for i, text in enumerate(("请勿上传", "可以写入", "仅本机处理", "请分析两种方案的优劣")):
            with self.subTest(text=text):
                self.sync(("user", text), key=str(i))
                self.answers.append(extract(decision=[dict(seq=1, text=text)]))
                self.dream.backfill()
                self.assertFalse(self.dream.current(None))

    def test_review_reenabled_resumes_only_l3(self):
        self.configure(strong=False)
        text = "授权上传"
        self.sync(("user", text))
        self.answers.append(extract(decision=[dict(seq=1, text=text)]))
        self.dream.backfill()
        self.assertFalse(self.dream.current(None))
        self.dream.backfill()
        self.configure()
        self.answers.append(review(1, text))
        self.dream.backfill()
        self.assertEqual([x[0] for x in self.calls], ["fast", "deep"])
        self.assertEqual(self.dream.current(None)[0]["text"], text)

    def test_review_model_change_resumes_failed_review(self):
        text = "授权上传"
        self.sync(("user", text))

        def fail():
            raise HubError("CLI_ERROR", "复核失败")

        self.answers.extend([extract(decision=[dict(seq=1, text=text)]), fail, review(1, text)])
        self.assertEqual(self.dream.backfill()["failed"], 1)
        steward.configure_groups(self.hub, models={"L3": dict(model="new-review")})
        self.assertEqual(self.dream.backfill()["failed"], 0)
        self.assertEqual([x[0] for x in self.calls], ["fast", "deep", "deep"])
        self.assertEqual(self.dream.current(None)[0]["text"], text)

    def test_slot_evidence_uses_legal_fields_and_ignores_dirty_items(self):
        turn = dict(cid="cid", revision="rev", seq=1, role="user", text="部署", snippet_hash=_hash("部署"))
        ref = dict(kind="session", ref="cid", revision="rev", snippet_hash=turn["snippet_hash"])
        rows = [dict(slot=slot, title="背景", body="内容", evidence_json=raw) for slot, raw in [
            ("dirty", "[null]"), ("other", evidence_json([dict(ref, revision="old")])),
            ("match", evidence_json([ref]))]]
        self.assertEqual(select_slots([turn], rows, limit=1), [dict(slot="match", title="背景")])

    def test_digit_run_has_bounded_signature_cost(self):
        digits = "8" * 8000
        start = perf_counter()
        sig = critical_signature(digits)
        elapsed = perf_counter() - start
        self.assertEqual(sig.signed_numbers, (digits,))
        self.assertFalse(sig.versions)
        self.assertLess(elapsed, 0.1)

    def test_only_identical_events_are_duplicates(self):
        first = dict(cid="x", revision="v", seq=1, role="assistant", created_at="t", text_body="Use A")
        rows = [first, first, dict(first, seq=2), dict(first, seq=2, role="user"), dict(first, revision="w")]
        self.assertEqual(len(list(_clean(rows))), 4)
