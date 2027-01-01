from unittest.mock import patch

from memhub.about_me import build_about_me
from memhub.archive import _hash
from memhub.briefing import build_brief
from memhub.consolidation import apply_review
from memhub.dreaming import Dreaming, _extract
from memhub import steward
from memhub.coordination import read_state
from memhub.models import HubError
from tests.common import HubCase
from tests.test_archive_m1 import chat


def reviewed(payload, **items):
    turn = payload["turns"][0]
    raw = _extract(dict(keywords=["计算资源", "显存", "云算力"], **items), payload["turns"])
    return apply_review(raw, dict(format_version=2, supported_claims=[
        dict(seq=turn["seq"], text=turn["text"])], source_ranges=[turn["seq"]],
        contradictions=[], unknowns=[]), payload["turns"])


class DreamingTests(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)
        self.calls = []

        def extract(payload):
            self.calls.append(payload)
            text = payload["turns"][0]["text"]
            return reviewed(payload, decision=[dict(slot="gpu", text=text)],
                            dormant_candidates=[dict(text="曾缺显存，可以重试轻量训练", tags=["云算力"], condition="曾缺显存")])
        self.dream = Dreaming(self.hub, extract)

    def sync(self, *rows):
        self.archive.sync("codex", rows=rows, account_sig="a")

    def test_oversized_chapter_is_skipped_so_next_session_completes(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        self.sync(chat("long", updated_at=1730000000, turns=[
            dict(role="user", text="超长样本" * 800, created_at=1700000000)]),
            chat("normal", updated_at=1720000000))
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True, max_chars=1600, daily_calls=1)})
        runner = SimpleNamespace(headless=True, health=lambda: dict(remaining=90, idle_minutes=60), adapter=Mock())
        runner.adapter.run_turn.return_value = SimpleNamespace(raw_text='{"format_version":2,"keywords":["部署","索引","发布"]}')
        dream = Dreaming(self.hub, steward.dream_executor(self.hub))

        with patch("memhub.steward._executor", return_value=runner):
            state = dream.backfill()
        self.assertEqual((state["failed"], state["covered"], state["pending"]), (1, 1, 0))
        self.assertEqual(state["last_failure"]["code"], "INPUT_TOO_LARGE")
        self.assertIn("超过单次字符上限", state["last_failure"]["message"])
        runner.adapter.run_turn.assert_called_once()
        self.assertIn("部署 archiveIndex", runner.adapter.run_turn.call_args.kwargs["prompt"])
        self.assertEqual(steward.groups(self.hub)["models"]["L2"]["runtime_state"], "cooldown")
        self.assertEqual(dream.retry_failed()["pending"], 1)

        steward.configure_groups(self.hub, models={
            "L3": dict(enabled=True, platform="antigravity", max_chars=8000)})
        runner.adapter.run_turn.reset_mock()
        with patch("memhub.steward._executor", return_value=runner):
            state = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        self.assertEqual((state["failed"], state["covered"], state["pending"]), (0, 2, 0))
        runner.adapter.run_turn.assert_called_once()
        self.assertEqual(runner.adapter.run_turn.call_args.kwargs["effort"], "deep")

    def test_tick_reports_real_backlog_and_clears_current_error_after_success(self):
        self.sync(chat("1"), chat("2"), chat("3"), chat("4"))
        steward.configure_groups(self.hub, builtin={"timeline": {"enabled": False}, "dreaming": {"enabled": True}},
                                 models={"L2": {"enabled": True}})
        good = dict(keywords=["计算资源", "显存", "云算力"])

        def fail(_):
            raise HubError("CLI_ERROR", "宿主连接拒绝 token=synthetic-private")

        with patch("memhub.steward.dream_executor", return_value=lambda _: good), \
                patch("memhub.steward.is_idle", return_value=False):
            self.assertEqual(self.hub.steward_tick()["dreaming"]["pending"], 4)
            self.assertIsNone(steward.groups(self.hub)["builtin"]["dreaming"]["last_success"])
        with patch("memhub.steward.dream_executor", return_value=fail), \
                patch("memhub.steward.is_idle", return_value=True):
            state = self.hub.steward_tick()["dreaming"]
            self.assertEqual(state["current_error"], dict(code="CLI_ERROR", message="宿主连接拒绝 [已脱敏:密钥]",
                                                         platform="codex", level="L2", stage="extract"))
            runtime = steward.groups(self.hub)["builtin"]["dreaming"]
            self.assertEqual((runtime["backlog"], state["failed"]), (1, 3))
            self.assertEqual(runtime["runtime_state"], "error")
            self.assertEqual(runtime["reason"], state["error"])
            self.assertIsNone(runtime["last_success"])
        with patch("memhub.steward.dream_executor", return_value=lambda _: good), \
                patch("memhub.steward.is_idle", return_value=True):
            state = self.hub.steward_tick()["dreaming"]
            self.assertEqual((state["covered"], state["pending"], state["failed"]), (3, 0, 1))
            state = self.hub.steward_tick()["dreaming"]
        self.assertEqual((state["covered"], state["pending"], state["failed"]), (4, 0, 0))
        self.assertIsNone(state["current_error"])
        self.assertIsNone(state["error"])
        self.assertEqual(state["last_error"]["code"], "CLI_ERROR")
        runtime = steward.groups(self.hub)["builtin"]["dreaming"]
        self.assertEqual((runtime["backlog"], runtime["last_success"]), (0, state["last_success"]))
        self.assertIsNotNone(runtime["last_success"])

    def test_changing_model_invalidates_error_without_losing_history(self):
        self.sync(chat("1"))

        def fail(_):
            raise HubError("CLI_ERROR", "无头模式不受支持")

        self.dream.executor = fail
        self.assertEqual(self.dream.backfill()["failed"], 1)
        steward.configure_groups(self.hub, models={"L3": {"model": "different"}})
        state = read_state(self.dream.path)
        self.assertIsNone(state["current_error"])
        self.assertEqual(state["last_error"]["message"], "无头模式不受支持")
        self.assertEqual((state["pending"], state["failed"]), (0, 1))

    def test_incremental_keywords_and_dismiss(self):
        old = chat("1", turns=[dict(role="user", text="曾缺显存，可以重试轻量训练", created_at=1700000000)])
        self.sync(old, chat("bot", origin_kind="machine"))
        self.dream.pause()
        self.assertEqual(self.dream.backfill()["pending"], 1)
        self.dream.resume()
        self.assertEqual(self.dream.backfill()["covered"], 1)
        hit, = self.archive.conversation_search("云算力")["items"]
        self.assertEqual((hit["match_source"], hit["match_field"]), ("generated", "keywords"))
        with self.archive._write() as db:
            db.execute("DELETE FROM archive_fts_tri WHERE rowid=?", (hit["chid"],))
        calls = len(self.calls)
        self.assertEqual(self.archive.rebuild_indexes()["different"], 1)
        self.assertEqual(self.dream.backfill()["pending"], 0)
        self.assertEqual(len(self.calls) - calls, 0)
        hint = self.dream.suggest(None, "已可用云算力")
        self.assertEqual(hint["condition"], "曾缺显存")
        self.dream.dismiss(hint["id"])
        old["turns"].append(dict(role="user", text="只训练一轮", created_at=1700000010))
        self.sync(old)
        self.dream.backfill()
        self.dream.backfill()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([t["text"] for t in self.calls[-1]["turns"]], ["只训练一轮"])
        self.assertIsNone(self.dream.suggest(None, "云算力"))
        self.assertEqual(self.dream.current(None)[0]["text"], "只训练一轮")

    def test_latest_wins_and_retraction(self):
        self.sync(chat("old"), chat("new", updated_at=1720000000,
                  turns=[dict(role="user", text="已变更", created_at=1720000000)]))
        self.assertEqual(self.dream.backfill(limit=1)["pending"], 1)
        self.assertEqual(self.calls[0]["turns"][0]["text"], "已变更")
        self.dream.backfill()
        self.assertEqual([r["text"] for r in self.dream.current(None)], ["已变更"])
        self.archive.record_tombstone("retracted_belief", "gpu")
        self.assertEqual(self.dream.current(None), [])

    def test_newer_decision_blocks_backfill(self):
        self.hub.record("global", "decision", "训练", "新决定", slot="gpu", sync=False)
        self.sync(chat("old"))
        self.dream.backfill()
        self.assertFalse(self.dream.current(None))

    def test_keywords_accept_mixed_entries_and_require_three_distinct_values(self):
        self.sync(chat("keywords"))
        words = [{"text": " 量子传感 "}, {"text": "", "keyword": "热泵技术"}, {"name": "光谱仪器"},
                 {"value": "射电望远镜"}, "", "热泵技术", {"value": 8}, "星际介质", "潮汐演化", "截断条目"]
        dream = Dreaming(self.hub, lambda _: dict(keywords=words))
        self.assertEqual(dream.backfill()["covered"], 1)
        with self.archive._read() as db:
            from json import loads
            keys = loads(db.execute("SELECT keywords_json FROM chapters").fetchone()[0])
        self.assertEqual(keys, ["量子传感", "热泵技术", "光谱仪器", "射电望远镜", "星际介质", "潮汐演化"])
        self.sync(chat("too-few"))
        state = Dreaming(self.hub, lambda _: dict(keywords=["光谱", {"text": "光谱"}, {"name": "热泵"}])).backfill()
        self.assertEqual(state["failed"], 1)
        self.assertIn("3–6", state["last_failure"]["message"])

    def test_backfill_checks_idle_between_sessions_and_batches_three(self):
        self.sync(*(chat(str(i)) for i in range(5)))
        state = self.dream.backfill(idle=lambda: not self.calls)
        self.assertEqual((state["covered"], state["pending"]), (1, 4))
        state = self.dream.backfill()
        self.assertEqual((state["covered"], state["pending"]), (4, 1))

    def test_supersede_retracts_slotless_dream_from_both_views(self):
        old, new = "原先判断采用夜间训练", "纠正为采用白天训练"
        workspace = self.root.parent / "training"
        workspace.mkdir()
        self.hub.create_project("训练项目", str(workspace))
        with patch("memhub.service.now", return_value="2023-11-01T00:00:00Z"):
            entry = self.hub.record("global", "decision", "训练时段", old, slot="training.time", sync=False)
            self.hub.record("训练项目", "decision", "训练轮数", "只训练一轮", slot="training.epochs", sync=False)
            self.hub.record("其他项目", "decision", "其他决定", "使用另一套参数", slot="other", sync=False)
        turns = [dict(role="user", text=old, created_at=1700000000)]
        self.sync(chat("personal", turns=turns), chat("project", cwd=str(workspace), turns=turns))

        def extract(payload):
            self.calls.append(payload)
            return dict(keywords=["训练", "时段", "计划"], decision=[old])

        Dreaming(self.hub, extract).backfill(limit=2)
        self.assertTrue(any(item.get("cid") and item["body"] == old
                            for item in build_brief(self.hub, "训练项目")["items"]))
        self.assertTrue(any("cid" in item["sources"][0] and old in item["paragraph"]
                            for item in build_about_me(self.hub)["sections"]))
        revised = self.hub.supersede(entry["mid"], expected_vuid=entry["vuid"], body=new, sync=False)
        for view in (build_brief(self.hub, "训练项目"), build_about_me(self.hub)):
            self.assertNotIn(old, str(view))
            self.assertIn(new, str(view))
        self.assertIn(revised["vuid"], [i["vuid"] for i in build_brief(self.hub, "训练项目")["items"]])
        self.assertTrue(self.archive.is_suppressed("training.time", "retracted_belief", _hash(old)))
        self.assertCountEqual([p["known_slots"] for p in self.calls], [
            [dict(slot="training.time", title="训练时段")],
            [dict(slot="training.time", title="训练时段"), dict(slot="training.epochs", title="训练轮数")],
        ])

    def test_rebound_account_does_not_extract_previous_history(self):
        self.sync(chat("old"))
        self.archive.authorize("codex", False)
        self.archive.authorize("codex", True)
        self.archive.sync("codex", rows=[chat("new")], account_sig="b")
        self.assertEqual(self.dream.backfill(limit=2)["covered"], 1)
        self.assertEqual(len(self.calls), 1)

    def test_archive_retracts_dream_and_restored_memory_remains_visible(self):
        body = "原个人习惯"
        self.sync(chat("personal", turns=[dict(role="user", text=body, created_at=1700000000)]))
        self.dream.backfill()
        self.assertEqual(self.dream.current(None)[0]["text"], body)
        memory = self.hub.record("global", "fact", "习惯", body, sync=False)
        fields = dict(expected_vuid=memory["vuid"], sync=False)
        self.hub.archive_memory(memory["mid"], True, **fields)
        self.assertEqual(self.dream.current(None), [])
        self.assertTrue(self.archive.is_suppressed(memory["mid"], "retracted_belief", _hash(body)))
        self.hub.archive_memory(memory["mid"], False, **fields)
        self.assertIn(body, str(build_about_me(self.hub)))
        self.assertEqual(self.dream.current(None), [])

    def test_retraction_replayed_after_archive_write_failure(self):
        body = "仍有效的正文"
        self.archive.initialize()
        memory = self.hub.record("global", "fact", "旧标题", body, slot="profile.example", sync=False)
        fields = dict(expected_vuid=memory["vuid"], title="新标题", request_id="fix-title", sync=False)

        def fail_archive_write():
            # 成功取得主库写锁且读到新版，证明副库操作在主库提交并释放锁之后发生。
            with self.hub.db.write(timeout=0) as db:
                self.assertEqual(db.execute("SELECT title FROM current_version WHERE mid=?",
                                            (memory["mid"],)).fetchone()[0], "新标题")
            raise OSError("副库暂不可写")

        with patch.object(self.archive, "_write", fail_archive_write), self.assertRaisesRegex(OSError, "暂不可写"):
            self.hub.supersede(memory["mid"], **fields)
        revised = self.hub.supersede(memory["mid"], **fields)
        self.assertEqual(revised["rev"], 2)
        self.assertTrue(self.archive.is_suppressed(memory["vuid"], "retracted_belief", _hash(body)))
        for view in (build_brief(self.hub, "global"), build_about_me(self.hub)):
            self.assertNotIn("旧标题", str(view))
            self.assertIn("新标题", str(view))
            self.assertIn(body, str(view))

    def test_deferring_or_rejecting_unchanged_memory_retracts_dream(self):
        bodies = {"deferred": "暂缓继续扩展", "rejected": "撤回使用旧数据"}
        self.sync(*(chat(state, turns=[dict(role="user", text=body, created_at=1700000000)])
                    for state, body in bodies.items()))
        dream = Dreaming(self.hub, lambda payload: reviewed(payload, decision=[payload["turns"][0]["text"]]))
        dream.backfill(limit=2)
        self.assertEqual({clue["text"] for clue in dream.current(None)}, set(bodies.values()))
        for state, body in bodies.items():
            memory = self.hub.record("global", "fact", state, body, sync=False)
            self.hub.supersede(memory["mid"], expected_vuid=memory["vuid"], state=state, sync=False)
            self.assertTrue(self.archive.is_suppressed(memory["mid"], "retracted_belief", _hash(body)))
        self.assertEqual(dream.current(None), [])

    def test_import_edit_used_by_cockpit_also_retracts_dream(self):
        old, new = "先前计划", "已纠正的计划"
        self.sync(chat("personal", turns=[dict(role="user", text=old, created_at=1700000000)]))
        self.dream.backfill()
        self.assertEqual(self.dream.current(None)[0]["text"], old)
        memory = self.hub.record("global", "fact", "计划", old, sync=False)
        self.hub.apply_import([dict(action="supersede", mid=memory["mid"], expected_vuid=memory["vuid"],
                                    expected_visibility="shareable", body=new)], request_id="cockpit-edit")
        self.assertEqual(self.dream.current(None), [])
        self.assertIn(new, str(build_about_me(self.hub)))

    def test_fade_noise_and_idle(self):
        self.sync(chat("old", turns=[
            dict(role="user", created_at=1700000000, text="保留决定\n```log\n长日志\n```"),
            dict(role="assistant", created_at=1700000001, text="保留决定"),
            dict(role="assistant", created_at=1700000002, text='{"jsonrpc":"2.0"}')]))
        self.assertEqual(self.dream.backfill(idle=lambda: False)["pending"], 1)
        self.assertFalse(self.calls)
        self.dream.backfill()
        self.assertEqual([(r["role"], r["text"]) for r in self.calls[0]["turns"]],
                         [("user", "保留决定"), ("assistant", "保留决定")])
        self.sync(chat("new", updated_at=1720000000,
                       turns=[dict(role="user", text="不再执行", created_at=1720000000)]))
        Dreaming(self.hub, lambda payload: reviewed(payload,
            decision=[dict(slot="gpu", text="不再执行", action="fade")])).backfill()
        self.assertFalse(self.dream.current(None))
    def test_interrupted_chapter_waits_for_receipt_even_on_retry(self):
        self.sync(chat("long", turns=[dict(role="user", text=f"决定{i}", created_at=1700000000+i)
                                      for i in range(13)]))
        extract = self.dream.executor

        def unstable(payload):
            if payload["chapter"] == 2:
                raise TimeoutError
            return extract(payload)

        state = Dreaming(self.hub, unstable).backfill()
        self.assertEqual((state["failed"], state["last_failure"]["chapter"]), (1, 2))
        self.assertEqual(self.dream.current(None), [])
        self.assertEqual(self.dream.retry_failed()["pending"], 0)
        self.assertEqual(self.dream.backfill()["earliest_gap"]["stage"], "sent_unknown")
        self.assertEqual([p["chapter"] for p in self.calls], [1])
