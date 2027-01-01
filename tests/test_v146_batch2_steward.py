"""V1.4.6 批次 2。隔离档案、真实预扣与回执，仅替换外部模型。"""
from types import SimpleNamespace
from unittest.mock import patch

from memhub import steward
from memhub.coordination import read_state
from memhub.dreaming import Dreaming, _clean, _extract
from memhub.models import HubError, compact
from memhub.roundtable import adapters
from tests.common import FLAGS, PYTHON, HubCase
from tests.test_archive_m1 import chat
from tests.test_consolidation_v14 import extract


class BatchTwo(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)
        self.sent = []
        self.answers = []
        self.idle = 60
        self.runner = SimpleNamespace(
            headless=True, idle_minutes=lambda: self.idle, check_execution=lambda **kw: None,
            health=lambda: dict(remaining=90, idle_minutes=self.idle),
            adapter=SimpleNamespace(run_turn=self.send))
        self.enterContext(patch.object(steward, "_executor", return_value=self.runner))
        steward.configure_groups(self.hub, builtin={"dreaming": dict(enabled=True)},
                                 models={"L2": dict(enabled=True)})
        self.dream = Dreaming(self.hub, steward.dream_executor(self.hub))

    def sync(self, *texts, **fields):
        turns = [dict(role="user", text=t, created_at=1700000000+i) for i, t in enumerate(texts)]
        return self.archive.sync("codex", account_sig="a", rows=[chat("a", turns=turns, **fields)])

    def send(self, *, prompt, effort, **kw):
        self.sent.append((effort, prompt))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(raw_text=answer if isinstance(answer, str) else compact(answer))

    def account(self):
        return read_state(steward._account(self.hub, steward._settings(self.hub)[1]["L2"])) or {}

    def test_ordinary_progress_and_terms_without_review(self):
        texts = ["本周读到第12章", "对照组采用共享权重", "进程使用共享内存"]
        self.sync(*texts, "基线采用无监督学习", "本地训练耗时 5 s")
        self.answers.append(extract(fact=[dict(seq=i, text=t) for i, t in enumerate(texts, 1)] + [dict(seq=4)],
                                    experience=[dict(seq=5)]))
        texts.extend(["基线采用无监督学习", "本地训练耗时 5 s"])
        state = self.dream.backfill()
        self.assertCountEqual([x["text"] for x in self.dream.current(None)], texts)
        self.assertEqual((state["pending_review"], state["fully_covered"]), (0, 1))

    def test_round_ids_old_text_and_disabled_review(self):
        self.sync("本周读到第12章", "对照组采用共享权重", "允许对外共享数据", "基线采用卷积")
        self.answers.append(extract(fact=[dict(turn_seq=1), dict(seq=2), dict(seq=3),
                                          dict(text=" 基线采用卷积。 ")]))
        self.dream.backfill()
        state = self.dream.backfill()
        self.assertCountEqual([x["text"] for x in self.dream.current(None)],
                              ["本周读到第12章", "对照组采用共享权重", "基线采用卷积"])
        self.assertEqual((state["pending_review"], state["fully_covered"]), (1, 0))
        steward.dreaming_result(self.hub)
        summary = steward.groups(self.hub)["builtin"]["dreaming"]
        self.assertIn("待复核", summary["reason"])
        self.assertGreaterEqual(summary["backlog"], 1)
        self.assertEqual(len(self.sent), 1)
        steward.configure_groups(self.hub, models={"L3": dict(enabled=True, platform="antigravity")})
        self.answers[:] = [dict(format_version=2, source_ranges=[3], contradictions=[], unknowns=[],
                                supported_claims=[dict(turn_seq=3)])]
        self.assertEqual(self.dream.backfill()["pending_review"], 0)
        self.assertEqual([effort for effort, _ in self.sent], ["fast", "deep"])
        self.assertIn("允许对外共享数据", [x["text"] for x in self.dream.current(None)])

    def test_legacy_text_and_no_substitution(self):
        texts = ["不采用12 ms", "撤回甲方案", "助手提议", "重复。", "重复", "保留尾句。"]
        turns = list(_clean([dict(role="assistant" if i == 3 else "user", text_body=t,
                                  created_at="2027", seq=i) for i, t in enumerate(texts, 1)]))
        items = [dict(text=" 不采用12 ms. "), dict(text="保留尾句"), dict(text="重复！"),
                 dict(seq=1, text="不采用13 ms"), dict(seq=1, text="不采用12 s"),
                 dict(seq=1, text="采用12 ms"), dict(seq=2, text="撤回乙方案"),
                 dict(seq=3, text="助手提议"), dict(seq=1, role="assistant", text=texts[0])]
        raw = _extract(extract(fact=items), turns, strict=True)
        self.assertEqual([(i["source"]["seq"], i["text"]) for i in raw["fact"]],
                         [(1, texts[0]), (6, texts[5])])
        self.assertTrue(raw["fact"][0]["review"])

    def test_privacy_change_and_conflicting_claims_stay_pending(self):
        self.sync("将对话设为公开", "容量为1 MB", "容量为2 MB")
        self.answers.append(extract(fact=[dict(seq=1), dict(seq=2, slot="size"), dict(seq=3, slot="size")]))
        self.assertEqual(self.dream.backfill()["pending_review"], 1)
        self.assertFalse(self.dream.current(None))

    def test_idea_by_seq_requires_real_user_evidence(self):
        text = "先记下这个想法：稳定节点能否少算几轮？"
        self.sync(text)
        self.answers.append(extract(tentative_idea=[dict(turn_seq=1)]))
        self.dream.backfill()
        self.assertEqual([i["title"] for i in self.hub.idea_search()["items"]], [text])

    def test_unknown_idle_respects_limit_and_active_waits(self):
        self.sync("本周读到第12章")
        steward.configure_groups(self.hub, models={"L2": dict(daily_calls=1)})
        self.answers.append(extract(fact=[dict(seq=1, text="本周读到第12章")]))
        self.idle = 0
        self.assertFalse(steward.is_idle(self.hub))
        self.assertEqual(self.dream.backfill()["pending"], 1)
        self.assertFalse(self.sent)
        self.idle = None
        self.assertTrue(steward.is_idle(self.hub))
        self.assertEqual(self.dream.backfill(idle=lambda: steward.is_idle(self.hub))["covered"], 1)
        with self.assertRaisesRegex(HubError, "冷却"):
            steward.complete(self.hub, "下一轮", dream_batch="other")
        with patch("memhub.steward.time.time", return_value=steward.time.time()+3600):
            with self.assertRaisesRegex(HubError, "调用次数"):
                steward.complete(self.hub, "下一轮", dream_batch="other")
        self.assertEqual(len(self.sent), 1)

    def test_preflight_and_launch_failure_restore_previous_account(self):
        self.answers.append("ok")
        steward.complete(self.hub, "已完成", manual=True)
        before = self.account()

        def cancel():
            raise HubError("CANCELLED", "已暂停")

        with self.assertRaises(HubError):
            steward.complete(self.hub, "暂停", manual=True, before_send=cancel)
        for exc in (HubError("NOT_CONFIGURED", "未就绪"), FileNotFoundError("尚未启动")):
            with self.subTest(exc=exc), patch.object(self.runner.adapter, "run_turn", side_effect=exc):
                with self.assertRaises(type(exc)):
                    steward.complete(self.hub, "启动前失败", manual=True)
                self.assertEqual(self.account(), before)

    def test_patrol_launch_failure_restores_both_schedules(self):
        path = steward.data_path(self.hub.root, "data", "steward.json")
        steward.run(self.hub, "configure", host="codex", scopes=["项目"], confirm=True,
                    policy=dict(enabled=True, auto_upgrade=True, cooldown_minutes=0))
        steward.configure_groups(self.hub, models={"L3": dict(enabled=True, platform="antigravity")})
        item = self.hub.record("项目", "fact", "巡检", "一次提案", sync=False)
        calls = []

        def execute(level, items):
            calls.append(level)
            if len(calls) in (1, 3):
                raise FileNotFoundError("启动失败")
            return [dict(mid=item["mid"], action="level", constraint_level="core")] if level == "L2" else []

        self.runner.execute = execute
        before = read_state(path)["patrol"]
        for level in ("L2", "L3"):
            with self.subTest(level=level):
                with self.assertRaisesRegex(HubError, "未完成"):
                    steward.run(self.hub, "idle", executor=self.runner)
                after = read_state(path)["patrol"]
                self.assertEqual(after.get("next_upgrade"), before.get("next_upgrade"))
                self.assertEqual(after.get("next"), before.get("next"))
        steward.run(self.hub, "idle", executor=self.runner)
        self.assertEqual(calls, ["L2", "L2", "L3", "L3"])

    def native(self, platform):
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True, platform=platform)})
        route = steward._settings(self.hub)[1]["L2"]
        runner = {"codex": steward._Codex, "antigravity": steward._Agy,
                  "workbuddy": steward._WorkBuddy, "dsh": steward._Dsh}[platform]
        native = runner(self.hub, route)
        native.health = self.runner.health
        native.check_execution = self.runner.check_execution
        self.enterContext(patch.object(steward, "_executor", return_value=native))
        binary = self.root / "broken.exe"
        binary.touch()
        self.enterContext(patch.object(native.adapter, "discover_binary", return_value=str(binary)))
        self.enterContext(patch.object(native.adapter, "_probe", return_value=dict(ok=True, flags=["--model"])))
        self.enterContext(patch.object(adapters, "_mcp_overrides", return_value=[]))
        return native

    def test_codex_missing_reply_is_not_resent(self):
        self.check_unknown_reply("codex", None)

    def test_codex_blank_reply_is_not_resent(self):
        self.check_unknown_reply("codex", "  ")

    def test_agy_blank_reply_is_not_resent(self):
        self.check_unknown_reply("antigravity", "  ")

    def test_workbuddy_blank_reply_is_not_resent(self):
        self.check_unknown_reply("workbuddy", "  ")

    def test_dsh_blank_reply_is_not_resent(self):
        self.check_unknown_reply("dsh", "  ")

    def check_unknown_reply(self, platform, output):
        self.sync("已发送但没有结果")
        self.native(platform)
        account = steward._account(self.hub, steward._settings(self.hub)[1]["L2"])

        def execute(*args, temp_dir, **kwargs):
            if platform == "codex" and output is not None:
                (temp_dir / "reply.txt").write_text(output, "utf-8")
            if platform == "antigravity":
                return 0, dict(status="SUCCESS", response=output), ""
            return 0, output, ""

        with patch.object(adapters, "_execute", side_effect=execute) as run:
            first = self.dream.backfill()
            self.dream.retry_failed()
            other = "codex" if platform != "codex" else "dsh"
            steward.configure_groups(self.hub, models={"L2": dict(platform=other)})
            with patch("memhub.steward.time.time", return_value=steward.time.time()+90000):
                again = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        self.assertEqual(run.call_count, 1)
        self.assertEqual(len(read_state(account)["calls"]), 1)
        for state in (first, again):
            self.assertEqual(state["earliest_gap"]["stage"], "sent_unknown")

    def test_timeout_is_not_reset_by_retry(self):
        self.sync("已发送")
        self.answers.extend([TimeoutError(), extract()])
        self.assertEqual(self.dream.backfill()["earliest_gap"]["stage"], "sent_unknown")
        self.dream.retry_failed()
        with patch("memhub.steward.time.time", return_value=steward.time.time()+90000):
            state = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.account()["calls"]), 1)
        self.assertEqual(state["earliest_gap"]["stage"], "sent_unknown")

    def test_disabled_executor_cannot_consume_quota(self):
        self.runner.adapter = None
        with self.assertRaises(HubError):
            steward.complete(self.hub, "未就绪")
        self.assertFalse(self.account().get("calls"))

    def test_invalid_reply_recovers_on_next_tick(self):
        self.sync("基线采用卷积")
        self.answers.extend(["invalid", "invalid", extract(fact=[dict(seq=1, text="基线采用卷积")])])
        self.assertEqual(self.dream.backfill()["failed"], 1)
        self.dream.backfill()
        self.assertEqual(len(self.sent), 2)
        with patch("memhub.steward.time.time", return_value=steward.time.time()+3600):
            state = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        self.assertEqual((state["failed"], state["covered"], state["current_error"]), (0, 1, None))
        self.assertEqual(self.dream.current(None)[0]["text"], "基线采用卷积")

    def test_late_local_receipt_restores_without_resend(self):
        self.sync("基线采用卷积")
        self.answers.append(extract(fact=[dict(seq=1)]))
        self.dream.backfill()
        # 模拟本地已有完整结果但批次仍是未知状态。仅凭状态或失配的摘要不能签收。
        with self.archive._write() as db:
            digest = db.execute("SELECT result_ref FROM dream_batch").fetchone()[0]
            db.execute("UPDATE dream_batch SET stage='sent_unknown',error_code='INTERRUPTED',result_ref='bad'")
            db.execute("DELETE FROM dream_progress")
        self.assertEqual(self.dream.backfill()["earliest_gap"]["stage"], "sent_unknown")
        with self.archive._write() as db:
            db.execute("UPDATE dream_batch SET result_ref=?", (digest,))
        state = self.dream.backfill()
        self.assertEqual((state["failed"], state["covered"]), (0, 1))
        self.assertEqual(self.dream.current(None)[0]["text"], "基线采用卷积")
        self.assertEqual(len(self.sent), 1)

    def test_connection_refused_is_not_a_sent_request(self):
        self.sync("基线采用卷积")
        with patch.object(self.runner.adapter, "run_turn", side_effect=ConnectionRefusedError()), \
                self.assertRaises(ConnectionRefusedError):
            self.dream.backfill()
        self.assertFalse(self.account().get("calls"))
        self.answers.append(extract(fact=[dict(seq=1)]))
        self.assertEqual(self.dream.backfill()["covered"], 1)
        self.assertEqual(self.dream.progress()["sent_turns"], 1)

    def test_same_snapshot_repairs_missing_page(self):
        self.sync("甲", "乙", "丙")
        with self.archive._write() as db:
            db.execute("DELETE FROM turns WHERE seq=2")
        self.assertEqual(self.dream.backfill()["pending_review"], 1)
        self.assertFalse(self.sent)
        self.sync("甲", "乙", "丙", full_turn_count=3)
        self.answers.append(extract(fact=[dict(seq=2)]))
        state = self.dream.backfill()
        self.assertEqual((state["covered"], state["pending_review"]), (1, 0))
        self.assertEqual([x["text"] for x in self.dream.current(None)], ["乙"])
        self.dream.backfill()
        self.assertEqual(len(self.sent), 1)

    def test_native_launch_before_and_after_dispatch(self):
        self.sync("基线采用卷积")
        native = self.native("codex")
        for exc in (FileNotFoundError(), PermissionError(), OSError("启动失败")):
            with self.subTest(exc=exc), patch.object(adapters.WinJobObject, "spawn", side_effect=exc):
                with self.assertRaises(type(exc)):
                    self.dream.backfill()
                self.assertFalse(self.account().get("calls"))
                self.assertEqual(self.dream.progress()["sent_turns"], 0)
                self.assertEqual(self.dream.progress()["earliest_gap"]["stage"], "pending")

        def interrupted(**kw):
            native.adapter.before_send()
            raise HubError("CANCELLED", "发送后中断")

        with patch.object(native.adapter, "run_turn", side_effect=interrupted) as run:
            self.dream.backfill()
            state = self.dream.backfill()
        self.assertEqual(run.call_count, 1)
        self.assertEqual(state["earliest_gap"]["stage"], "sent_unknown")
        self.assertEqual(len(self.account()["calls"]), 1)

    def test_disconnect_after_stdin_never_refunds_or_resends(self):
        self.sync("基线采用卷积")
        self.native("antigravity")
        spawn = adapters.WinJobObject.spawn
        receipt = self.root / "received"
        child = ("import sys,pathlib; data=sys.stdin.buffer.read(); "
                 "pathlib.Path(sys.argv[1]).write_bytes(data)")

        def disconnect(job, argv, **kwargs):
            proc = spawn(job, [PYTHON, *FLAGS, "-c", child, str(receipt)], **kwargs)
            communicate = proc.communicate

            def interrupted(**options):
                communicate(**options)
                raise ConnectionRefusedError("收件后断联")

            proc.communicate = interrupted
            return proc

        with patch.object(adapters.WinJobObject, "spawn", disconnect):
            state = self.dream.backfill()
        self.assertIn("基线采用卷积", receipt.read_text("utf-8"))
        self.assertEqual(state["earliest_gap"]["stage"], "sent_unknown")
        self.assertEqual(len(self.account()["calls"]), 1)
        with patch.object(steward, "_executor", return_value=self.runner):
            self.assertEqual(self.dream.backfill()["sent_turns"], 1)
        self.assertFalse(self.sent)

    def test_failed_review_resumes_without_resending_extraction(self):
        self.sync("撤回授权")
        steward.configure_groups(self.hub, models={"L3": dict(enabled=True, platform="antigravity")})
        self.answers.extend([extract(decision=[dict(seq=1)]), HubError("CLI_ERROR", "连接被拒绝"),
                             dict(format_version=2, source_ranges=[1], contradictions=[], unknowns=[],
                                  supported_claims=[dict(seq=1)])])
        self.assertEqual(self.dream.backfill()["failed"], 1)
        with patch("memhub.steward.time.time", return_value=steward.time.time()+3600):
            state = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        self.assertEqual((state["failed"], state["covered"]), (0, 1))
        self.assertEqual([effort for effort, _ in self.sent], ["fast", "deep", "deep"])

    def test_regenerate_partial_restore_and_verified_shortening(self):
        def respond(payload):
            self.sent.append([t["text"] for t in payload["turns"]])
            return dict(keywords=["甲", "乙", "丙"], fact=[dict(text=t["text"]) for t in payload["turns"]])

        dream = Dreaming(self.hub, respond)
        self.sync("甲", "乙")
        dream.backfill()
        self.sync("甲", "丙")
        dream.backfill()
        self.assertEqual(self.sent[-1], ["甲", "丙"])
        self.sync("甲")
        dream.backfill()
        self.assertFalse(dream.current(None))
        self.assertEqual(self.archive.recent_chats()["items"][0]["coverage_gap"], "partial_snapshot")
        self.sync("甲", "丙")
        self.assertEqual(dream.backfill()["covered"], 1)
        self.assertCountEqual([x["text"] for x in dream.current(None)], ["甲", "丙"])
        self.assertEqual(len(self.sent), 2)
        self.sync("甲", full_turn_count=1)
        self.assertEqual(dream.backfill()["covered"], 1)
        self.assertEqual([x["text"] for x in dream.current(None)], ["甲"])
