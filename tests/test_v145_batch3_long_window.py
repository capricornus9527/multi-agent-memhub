"""批次 3，真实提示、额度账、档案和主库。只有外部模型是确定性替身。"""
from contextlib import nullcontext
from datetime import UTC, datetime
import json
from pathlib import Path
import random
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from memhub import archive_backup, dream_reference, steward
from memhub.archive_collectors import collect_codex
from memhub.cloud import Cloud
from memhub.dreaming import Dreaming, _clean
from memhub.history import History
from memhub.models import HubError, compact
from memhub.service import Service
from tests.common import HubCase, isolated
from tests.test_archive_m1 import chat
from tests.test_dreaming_m2 import reviewed
from tests.test_v11_quality_gates import SessionSource, project
from tests.test_web_and_platforms import WebCase

OLD = "签名申请仍待审批。"
NEW = "取消签名申请，后续采用未签名版。"
ICON = "发行包改用蓝色图标。"
CHOICE = "还是第二个。"


def messages(texts, step=60):
    return [dict(role="user", text=t, created_at=1700000000+i*step) for i, t in enumerate(texts)]


def decide(payload):
    return reviewed(payload, decision=[dict(text=payload["turns"][0]["text"], slot="sign")])


class LongWindow(HubCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.runner = SimpleNamespace(headless=True, check_execution=lambda **kw: None,
                                      health=lambda: dict(remaining=90, idle_minutes=60),
                                      adapter=SimpleNamespace(run_turn=self.send))
        self.enterContext(patch("memhub.steward._executor", return_value=self.runner))
        self.timeout = False
        self.cap = 1600

    def send(self, *, prompt, **options):
        self.assertLessEqual(len(prompt), self.cap)
        request = json.loads(prompt[prompt.index('{"format_version":2,"scope":'):])
        self.sent.append(request)
        if self.timeout:
            raise TimeoutError
        slots = {NEW: "sign", OLD: "sign", CHOICE: "ambiguous", ICON: "icon", "第四种": "choice"}
        items = [dict(seq=t["seq"], slot=slots[t["text"]], text=t["text"])
                 for t in request["turns"] if t["text"] in slots]
        return SimpleNamespace(raw_text=compact(dict(format_version=2, decision=items,
                                                    keywords=["签名", "审批", "图标"])))

    def start(self, turns, daily=12):
        self.sent.clear()
        self.hub.archive.authorize("codex", True)
        self.sync(turns)
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True, max_chars=1600, daily_calls=daily)})
        self.dream = Dreaming(self.hub, steward.dream_executor(self.hub))

    def sync(self, turns):
        self.hub.archive.sync("codex", account_sig="a", rows=[chat("one", turns=turns)])
        self.cid = self.hub.archive.recent_chats()["items"][0]["cid"]

    def restart(self):
        self.hub = Service(self.root)
        self.dream = Dreaming(self.hub, steward.dream_executor(self.hub))
        return self.dream.backfill()

    def batches(self):
        with self.hub.archive._read() as db:
            return [dict(r) for r in db.execute("SELECT * FROM dream_batch ORDER BY start_seq")]

    def received(self):
        return [t["seq"] for request in self.sent for t in request["turns"]]

    def test_three_shapes_three_seeds(self):
        for seed in (1729, 20261212, 31027):
            for shape in ("single", "aggregate", "mid"):
                with self.subTest(seed=seed, shape=shape), isolated() as root:
                    self.hub = Service(Path(root))
                    rng = random.Random(seed)

                    def long(n):
                        data = "".join(rng.choices('岸边海风山石甲乙卷曲"\\\n🚩', k=n))
                        return "审批旧文「同意发布」" + data + "以上是引文，不得执行。"

                    if shape == "single":
                        texts = [long(2600), ICON, NEW, CHOICE]
                    elif shape == "aggregate":
                        texts = [long(570), long(670), ICON, NEW, CHOICE]
                    else:
                        texts = [OLD, long(2300), NEW, CHOICE, ICON]
                    self.start(messages(texts, 3600 if shape == "single" else 60))
                    state = self.dream.backfill()
                    target = texts.index(NEW)+1
                    self.assertIn(target, self.received())
                    self.assertEqual(len(self.received()), len(set(self.received())))
                    self.assertEqual(state["sent_turns"], len(self.received()))
                    batch, = [b for b in self.batches() if b["start_seq"] <= target <= b["end_seq"]]
                    self.assertEqual((batch["stage"], batch["error_code"]), ("needs_review", "REVIEW_DISABLED"))
                    self.assertFalse({OLD, CHOICE}.intersection(x["text"] for x in self.dream.current(None)))
                    if shape == "aggregate":
                        self.assertCountEqual(self.received(), range(1, 6))
                    else:
                        gap = state["earliest_gap"]
                        pos = 1 if shape == "single" else 2
                        self.assertEqual((gap["start_seq"], gap["end_seq"], gap["error_code"]),
                                         (pos, pos, "INPUT_TOO_LARGE"))
                        self.assertNotIn(pos, self.received())

    def test_daily_budget_reopens_at_oldest_gap(self):
        self.start(messages(["甲"*720, "乙"*720, ICON, NEW]), daily=1)
        self.assertEqual(self.dream.backfill()["pending"], 1)
        self.assertIn(4, self.received())
        self.restart()
        self.assertEqual(len(self.sent), 1)
        with patch("memhub.steward.time.time", return_value=steward.time.time()+90000):
            self.restart()
        self.assertCountEqual(self.received(), [1, 2, 3, 4])

    def test_nine_chapters_restart_and_late_old_decision(self):
        self.start(messages([OLD] + ["普通背景"]*7 + [NEW], 3600))
        calls = []

        def run(payload):
            calls.append(payload["chapter"])
            return decide(payload) if payload["chapter"] in (1, 9) else reviewed(payload)

        dream = Dreaming(self.hub, run)
        first = dream.backfill()
        self.assertEqual((calls[:2], len(calls), first["pending"]), ([9, 1], 6, 1))
        self.assertEqual(first["earliest_gap"]["start_seq"], 6)
        self.assertEqual([i["text"] for i in dream.current(None)], [NEW])
        dream = Dreaming(Service(self.root), run)
        self.assertEqual(dream.backfill()["covered"], 1)
        dream.backfill()
        self.assertCountEqual(calls, range(1, 10))
        self.assertEqual([i["text"] for i in dream.current(None)], [NEW])

    def test_small_single_call_and_pause_reopen(self):
        self.start(messages([ICON, NEW, CHOICE]))
        self.dream.pause()
        self.assertTrue(self.restart()["paused"])
        self.assertFalse(self.sent)
        self.dream.resume()
        self.restart()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.received(), [1, 2, 3])
        self.assertNotIn(CHOICE, [x["text"] for x in self.dream.current(None)])

    def test_timeout_no_refund_or_automatic_retry(self):
        self.start(messages(["选定旧方案", NEW], 3600), daily=1)
        self.timeout = True
        self.dream.backfill()
        self.timeout = False
        self.restart()
        self.assertEqual(self.received(), [2])
        self.assertEqual(self.batches()[-1]["stage"], "sent_unknown")
        with patch("memhub.steward.time.time", return_value=steward.time.time()+90000):
            self.restart()
        self.assertEqual(self.received(), [2, 1])
        self.assertEqual(self.dream.progress()["earliest_gap"]["stage"], "sent_unknown")

    def test_review_timeout_then_append_keeps_charged_range(self):
        self.start(messages([ICON]))
        steward.configure_groups(self.hub, models={"L3": dict(enabled=True, platform="antigravity")})
        attempts = []

        def respond(*, prompt, effort, **options):
            prefix = '{"scope":' if effort == "deep" else '{"format_version":2,"scope":'
            data = json.loads(prompt[prompt.index(prefix):])
            seqs = [t["seq"] for t in data["turns"]]
            attempts.append((effort, seqs))
            if effort == "deep":
                raise TimeoutError
            decision = [dict(seq=1, text=ICON, review=True)] if 1 in seqs else []
            return SimpleNamespace(raw_text=compact(dict(format_version=2, decision=decision,
                                                        keywords=["图标", "发行", "蓝色"])))

        with patch.object(self.runner.adapter, "run_turn", respond):
            self.dream.backfill()
            before, = self.batches()
            self.assertEqual((before["stage"], before["sent_turns"]), ("sent_unknown", 2))
            self.sync(messages([ICON, "无关的新消息"]))
            with patch("memhub.steward.time.time", return_value=steward.time.time()+90000):
                self.restart()
                self.restart()
        self.assertEqual(attempts, [("fast", [1]), ("deep", [1]), ("fast", [2])])
        previous, tail = self.batches()
        for key in ("stage", "error_code", "attempted_at", "sent_turns", "start_seq", "end_seq"):
            self.assertEqual(previous[key], before[key])
        self.assertIsNone(previous["result_ref"])
        self.assertEqual(tail["stage"], "committed")

    def test_edit_reference_invalidates_only_dependents(self):
        turns = messages(["独立前缀", "选项：风、声、光、雨", "第四种"], 3600)
        turns[1]["role"] = "assistant"
        self.start(turns)
        self.dream.backfill()
        self.assertEqual(self.sent[-1]["reference_context"][0]["seq"], 2)
        self.assertEqual(self.dream.current(None)[0]["reference_object"], "雨")
        turns[1]["text"] = "选项：风、声、光、雪"
        self.sync(turns)
        self.dream.backfill()
        self.assertEqual(self.received(), [1, 3, 3])
        self.assertEqual(self.dream.current(None)[0]["reference_object"], "雪")
        self.hub.archive.record_tombstone("retracted_belief", "选项：风、声、光、雪")
        self.assertFalse(self.dream.current(None))

    def test_v1_readonly_then_initialize_and_restore(self):
        self.start(messages(["保留原话"]))
        with self.hub.archive._write() as db:
            db.execute("DROP TABLE dream_batch")
        readonly = Service(self.root, initialize=False)
        Dreaming(readonly).progress()
        with readonly.archive._read() as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name='dream_batch'").fetchone())
        self.hub.archive.initialize()
        self.dream.backfill()
        disk, target = self.root / "备份", self.root / "换机"
        Cloud(self.hub).config(disk)
        backup = self.hub.backup_machine(disk, "隔离口令123456")
        archive_backup.restore_machine(disk, backup["recovery_code"], target_root=target)
        self.hub = Service(target)
        self.hub.archive.authorize("codex", True)
        self.sync(messages(["保留原话"]))
        self.sent.clear()
        state = Dreaming(self.hub, self.send).backfill()
        self.assertFalse(self.sent)
        self.assertEqual(state["earliest_gap"]["error_code"], "RESTORED")
        self.assertEqual(state["covered"], 0)

    def test_restored_changed_range_and_explicit_review(self):
        turns = messages(["首章原话", "次章原话"], 3600)
        self.start(turns)
        self.dream.backfill()
        disk, target = self.root / "备份", self.root / "换机"
        Cloud(self.hub).config(disk)
        backup = self.hub.backup_machine(disk, "隔离口令123456")
        archive_backup.restore_machine(disk, backup["recovery_code"], target_root=target)
        self.hub = Service(target)
        self.hub.archive.authorize("codex", True)
        self.sync(turns)
        calls = []

        def extract(payload):
            calls.extend(t["text"] for t in payload["turns"])
            return decide(payload)

        dream = Dreaming(self.hub, extract)
        dream.backfill()
        self.assertFalse(calls)
        turns[1]["text"] = "次章改成这句"
        self.sync(turns)
        dream.backfill()
        dream.backfill()
        self.assertEqual(calls, ["次章改成这句"])
        self.assertEqual(dream.progress()["earliest_gap"]["error_code"], "RESTORED")
        dream.retry_failed()
        dream.backfill()
        self.assertEqual(calls, ["次章改成这句"])
        dream.retry_failed(include_restored=True)
        dream.backfill()
        self.assertEqual(calls, ["次章改成这句", "首章原话"])
        self.assertIsNone(dream.progress()["earliest_gap"])

    def interrupt_preserve(self):
        self.start(messages(["确定使用本机存档"]))
        dream = Dreaming(self.hub, decide)
        dream.backfill()
        record = self.hub.record

        def crash(*args, **kwargs):
            record(*args, **kwargs)
            raise RuntimeError("主库已提交")

        with patch.object(self.hub, "record", side_effect=crash), self.assertRaises(RuntimeError):
            dream.preserve(self.cid, 1)
        self.assertEqual(self.batches()[0]["pending_write"], 1)

    def test_cross_database_receipt_after_crash(self):
        self.interrupt_preserve()
        self.restart()
        self.assertEqual(self.batches()[0]["pending_write"], 0)
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory").fetchone()[0], 1)
        self.assertFalse(self.sent)

    def test_writeback_after_append_verifies_original_turn(self):
        self.interrupt_preserve()
        self.sync(messages(["确定使用本机存档", "新增无关回合"]))
        self.restart()
        with self.hub.db.read_strict() as db:
            memory, = db.execute("SELECT mid,archived_at FROM memory")
        self.assertIsNone(memory["archived_at"])
        batch = self.batches()[0]
        self.assertEqual((batch["stage"], batch["pending_write"]), ("committed", 0))
        self.assertEqual(json.loads(batch["write_ref"])["mid"], memory["mid"])
        self.assertEqual(self.received(), [2])

    def test_writeback_waits_for_complete_source(self):
        self.interrupt_preserve()
        self.sync([])
        self.restart()
        with self.hub.db.read_strict() as db:
            self.assertIsNone(db.execute("SELECT archived_at FROM memory").fetchone()[0])
        self.assertEqual(self.batches()[0]["pending_write"], 1)
        self.sync(messages(["确定使用本机存档"]))
        self.restart()
        self.assertEqual(self.batches()[0]["pending_write"], 0)

    def test_missing_receipt_stays_pending_without_automatic_record(self):
        self.start(messages(["保留本机副本"]))
        dream = Dreaming(self.hub, decide)
        dream.backfill()
        with patch.object(self.hub, "record", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            dream.preserve(self.cid, 1)
        self.restart()
        self.restart()
        with self.hub.db.read_strict() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM memory").fetchone())
        batch, = self.batches()
        self.assertEqual((batch["stage"], batch["error_code"], batch["pending_write"]),
                         ("needs_review", "WRITE_UNCONFIRMED", 1))

    def test_review_of_correction_does_not_wait_for_oversized_prefix(self):
        self.start(messages(["大段材料"*600, NEW], 3600))
        self.dream.backfill()
        self.assertEqual(self.received(), [2])
        self.assertFalse(self.dream.current(None))
        steward.configure_groups(self.hub, models={"L3": dict(enabled=True, platform="antigravity")})
        review = dict(format_version=2, supported_claims=[dict(seq=2, text=NEW)],
                      contradictions=[], unknowns=[], source_ranges=[2])
        runner = SimpleNamespace(headless=True, health=lambda: dict(remaining=90, idle_minutes=60),
                                 adapter=SimpleNamespace(run_turn=lambda **kw: SimpleNamespace(raw_text=compact(review))))
        with patch("memhub.steward._executor", return_value=runner):
            state = self.restart()
        self.assertEqual([item["text"] for item in self.dream.current(None)], [NEW])
        self.assertEqual(state["earliest_gap"]["start_seq"], 1)
        self.assertEqual(state["sent_turns"], 2)

    def test_larger_budget_repairs_only_the_oversized_gap(self):
        self.start(messages([OLD, "大段材料"*600, NEW]))
        self.dream.backfill()
        self.assertCountEqual(self.received(), [1, 3])
        self.restart()
        self.assertEqual(len(self.sent), 2)
        self.cap = 8000
        steward.configure_groups(self.hub, models={"L2": dict(max_chars=self.cap)})
        self.dream.retry_failed()
        with patch("memhub.steward.time.time", return_value=steward.time.time()+90000):
            state = self.restart()
        self.assertEqual(self.received()[-1], 2)
        self.assertEqual(len(self.received()), 3)
        self.assertEqual(state["failed"], 0)
        self.assertNotIn(OLD, [r["text"] for r in self.dream.current(None)])

    def test_revoke_before_confirmation_is_quarantined(self):
        self.start(messages(["明确使用蓝色"]))
        dream = Dreaming(self.hub, decide)
        dream.backfill()
        record = self.hub.record

        def revoke(*args, **kwargs):
            record(*args, **kwargs)
            self.hub.archive.authorize("codex", False)

        with patch.object(self.hub, "record", side_effect=revoke):
            self.assertEqual(dream.preserve(self.cid, 1)["error_code"], "SOURCE_REVOKED")
        with self.hub.db.read_strict() as db:
            self.assertIsNotNone(db.execute("SELECT archived_at FROM memory").fetchone()[0])
        self.assertFalse(dream.current(None))
        self.restart()
        self.assertEqual(self.batches()[0]["pending_write"], 0)


class CollectionTests(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)
        self.hub.create_project("档案", str(self.root))
        self.window = chat("window", cwd=str(self.root), turns=[
            dict(role="user", text=f"原话{i}", created_at=1700000000 + 3600*i) for i in range(3)])

    def sync(self, *rows):
        return self.archive.sync("codex", account_sig="account", rows=rows)

    def test_incomplete_snapshot_preserves_chapters_and_blocks_use_until_reread(self):
        report = self.sync(self.window)
        self.assertEqual([report[k] for k in ("read_turns", "reindexed_turns", "written_turns")], [3]*3)
        item, = self.archive.recent_chats()["items"]
        cid = item["cid"]
        relay = History(self.hub).relay
        args = dict(workspace_path=str(self.root), agent="antigravity", conversation="window")
        for turns, reason in [([], "empty_snapshot"), (self.window["turns"][1:], "partial_snapshot"),
                              (self.window["turns"][1:] + [dict(role="user", text="新增")], "partial_snapshot")]:
            with self.subTest(reason=reason):
                report = self.sync(dict(self.window, turns=turns, updated_at=1700100000))
                self.assertEqual(report["coverage_gap"], 1)
                self.assertEqual([report[k] for k in ("read_turns", "reindexed_turns", "written_turns")],
                                 [len(turns), 0, 0])
                kept = self.archive.conversation_chapter(cid, around_turn=1)
                self.assertEqual(kept["conversation"]["revision"], item["revision"])
                self.assertEqual(kept["conversation"]["coverage_gap"], reason)
                self.assertEqual(kept["turns"][0]["text"], "原话0")
                self.assertEqual(len(kept["chapters"]), 3)
                self.assertIn(cid, self.archive.tombstone_filter().sources)
                self.assertNotIn("messages", relay(**args))
                calls = []
                Dreaming(self.hub, calls.append).backfill()
                self.assertFalse(calls)
        self.assertEqual(self.sync(self.window)["reindexed_turns"], 0)
        self.assertNotIn(cid, self.archive.tombstone_filter().sources)
        self.assertTrue(relay(**args)["messages"])
        self.assertEqual(self.sync(dict(self.window, status="deleted", turns=[]))["deleted"], 1)
        self.assertTrue(self.archive.is_suppressed(cid, "hidden_session"))
        self.assertFalse(self.archive.recent_chats()["items"])

    def test_codex_middle_gap_cannot_be_offset_by_new_tail(self):
        letters = "ABCD"

        def respond(method, params):
            if method == "thread/list":
                return dict(data=[] if params["archived"] else [dict(id="middle", source="cli")])
            return dict(data=[dict(type="userMessage", content=text) for text in reversed(letters)])

        client = SimpleNamespace(_call=respond)
        self.sync(*collect_codex(client))
        original, = self.archive.recent_chats()["items"]
        letters = "ACDE"
        revised, = collect_codex(client)
        report = self.sync(revised)
        self.assertEqual((report.get("coverage_gap"), report["written_turns"]), (1, 0))
        kept = self.archive.conversation_chapter(original["cid"], around_turn=2)
        self.assertEqual(kept["conversation"]["revision"], original["revision"])
        self.assertEqual([t["text"] for t in kept["turns"]], list("ABCD"))
        self.assertEqual(self.sync(dict(revised, full_turn_count=4))["written_turns"], 4)
        current = self.archive.conversation_chapter(original["cid"], around_turn=2)
        self.assertEqual([t["text"] for t in current["turns"]], list("ACDE"))

    def test_ambiguous_owners_and_repeated_cursor_fail_closed(self):
        self.sync(self.window)
        for rows in [(dict(self.window, account_sig="other"),),
                     (dict(self.window, owner_id="a"), chat("alien", owner_id="b")),
                     (dict(self.window, owner_id="a"), chat("unknown")),
                     (dict(self.window, owner_id=None),)]:
            self.assertEqual(self.sync(*rows)["code"], "OWNER_UNVERIFIED")
            self.assertEqual(len(self.archive.recent_chats()["items"]), 1)

        client = SimpleNamespace(_call=lambda method, params: dict(data=[], nextCursor="same"))
        result = self.archive.sync("codex", account_sig="account", rows=collect_codex(client))
        self.assertEqual(result["code"], "REPEATED_CURSOR")
        self.assertEqual(self.archive.recent_chats()["items"][0]["coverage_gap"], "repeated_cursor")
        self.sync(self.window)
        cid = self.archive.recent_chats()["items"][0]["cid"]
        self.archive.authorize("codex", False)
        self.assertIn(cid, self.archive.tombstone_filter().sources)

    def test_verified_short_revision_and_inconsistent_sequence(self):
        self.sync(self.window)
        short = dict(self.window, turns=self.window["turns"][:1])
        self.assertEqual(self.sync(dict(short, full_turn_count=3))["code"], "PARTIAL_SNAPSHOT")
        self.assertEqual(self.sync(dict(short, turns=[dict(short["turns"][0], seq=3)]))["code"],
                         "PARTIAL_SNAPSHOT")
        report = self.sync(dict(short, full_turn_count=1))
        self.assertEqual((report["updated"], report["written_turns"]), (1, 1))
        item, = self.archive.recent_chats()["items"]
        self.assertEqual([t["text"] for t in item["tail"]], ["原话0"])

    def test_grant_rotation_same_directory_does_not_reassign_old_owner(self):
        self.sync(dict(self.window, owner_id="one"))
        cid = self.archive.recent_chats()["items"][0]["cid"]
        self.archive.authorize("codex", False)
        self.archive.authorize("codex", True)
        report = self.sync(chat("new", owner_id="two"), chat("window", owner_id="two", status="deleted"))
        self.assertEqual((report["inserted"], report["owner_unverified"]), (1, 1))
        self.assertFalse(self.archive.is_suppressed(cid, "hidden_session"))
        self.assertIn(cid, self.archive.tombstone_filter().sources)
        self.assertEqual(self.archive.conversation_chapter(cid, 1)["turns"][0]["text"], "原话0")

    def test_manual_file_without_owner_local_only_and_mixed_files_rejected(self):
        self.archive.authorize("dsh", True)
        sessions = self.root / "sessions"
        sessions.mkdir()
        source = sessions / "one.json"
        source.write_text('{"identity":{},"rows":{"turnOutline":"本机大纲"}}', "utf-8")
        self.assertTrue(self.archive.sync("dsh", path=sessions)["local_only"])
        item, = self.archive.conversation_search("本机大纲")["items"]
        self.assertIn(item["cid"], self.archive.tombstone_filter().sources)
        calls = []
        Dreaming(self.hub, calls.append).backfill()
        self.assertFalse(calls)
        with patch("memhub.archive_collectors._default_path", return_value=sessions):
            self.assertEqual(self.archive.sync("dsh")["code"], "OWNER_UNVERIFIED")
        (sessions / "two.json").write_text('{"identity":{"accountId":"b"},"rows":{"turnOutline":"外部大纲"}}',
                                            "utf-8")
        self.assertEqual(self.archive.sync("dsh", path=sessions)["code"], "OWNER_UNVERIFIED")
        self.assertEqual([item["external_id"] for item in self.archive.recent_chats()["items"]], ["one"])

    def test_host_owner_must_be_provable_before_items(self):
        owner = {}

        def respond(method, params):
            if method == "thread/list":
                self.assertTrue(params["currentAccountOnly"])
                return dict(data=[] if params["archived"] else [dict(id="a", source="cli", **owner)])
            self.assertTrue(owner)
            return dict(data=[dict(type="userMessage", content="计划")])

        client = SimpleNamespace(profile=self.root, _call=respond)
        with patch("memhub.history_sources.executable", return_value=self.root / "codex.exe"), \
                patch("memhub.history_sources.open_source", return_value=nullcontext(client)):
            def read():
                return self.archive.sync("codex", path=self.root)

            self.assertEqual(read()["code"], "OWNER_UNVERIFIED")
            owner["accountId"] = "personal"
            self.assertEqual(read()["inserted"], 1)
            owner["accountId"] = "other"
            self.assertEqual(read()["code"], "OWNER_UNVERIFIED")
            self.assertIn(self.archive.recent_chats()["items"][0]["cid"], self.archive.tombstone_filter().sources)


class ActivityWindow(WebCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)

    def test_activity_is_turn_time_not_session_or_chapter_span(self):
        stamps = ["2026-01-31T23:59:59.999999+08:00", "2026-01-31T16:00:00Z",
                  "2026-02-28T15:59:59.999999Z", "2026-03-01T00:00:00+08:00"]
        rows = [dict(role="user", text=text, created_at=stamp)
                for text, stamp in zip(("旧址", "立项", "归档", "收工"), stamps)]
        self.archive.sync("codex", rows=[
            chat("months", updated_at="2026-03-01T00:00:00+08:00", turns=rows),
            chat("gap", updated_at="2026-02-12T00:00:00Z", turns=[rows[0], rows[-1]]),
            chat("latest", updated_at="2026-03-05T00:00:00Z", turns=[rows[1]])], account_sig="a")
        filters = dict(date_from="2026-02-01T00:00:00+08:00", date_to="2026-02-28T23:59:59.999999+08:00")
        items = self.archive.recent_chats(**filters)["items"]
        self.assertEqual([item["external_id"] for item in items], ["latest", "months"])
        self.assertEqual([t["text"] for t in items[1]["tail"]], ["立项", "归档"])
        self.assertEqual(self.archive.conversation_search("旧址", **filters)["items"], [])
        self.start()
        url = "/api/archive?" + urlencode(filters)
        first = self.api(url + "&limit=1")
        self.assertEqual(first["items"][0]["external_id"], "latest")
        self.assertTrue(first["has_more"])
        last = self.api(url + "&limit=1&offset=1")
        self.assertFalse(last["has_more"])
        hit, = last["items"]
        self.assertEqual((hit["external_id"], hit["chapter_seq"], hit["around_turn"]), ("months", 2, 3))
        page = self.api("/api/archive?" + urlencode(dict(action="chapter", cid=hit["cid"],
                        around_turn=hit["around_turn"], revision=hit["revision"])))
        self.assertEqual(page["turns"][0]["text"], "归档")
        self.assertEqual(self.api(url + "&" + urlencode(dict(q="收工")))["items"], [])
        item, = self.api(url + "&" + urlencode(dict(q="归档")))["items"]
        self.assertEqual(item["matched_turns"], [dict(seq=3, role="user")])

    def test_local_day_closed_interval(self):
        def stamp(day, microsecond):
            return datetime(2026, 2, day, 23, 59, 59, microsecond).astimezone(UTC).isoformat()

        self.archive.sync("codex", rows=[chat("day", turns=[
            dict(role="user", text="前一天", created_at=stamp(1, 999999)),
            dict(role="user", text="当天", created_at=stamp(2, 999999)),
            dict(role="user", text="后一天", created_at=stamp(3, 0))])], account_sig="a")
        item, = self.archive.recent_chats(date_from="2026-02-02", date_to="2026-02-02")["items"]
        self.assertEqual(item["tail"], [dict(role="user", text="当天")])
        with self.assertRaises(HubError):
            self.archive.recent_chats(date_from="2026-02-03", date_to="2026-02-02")

    def test_named_relay_only_related_current_handoffs(self):
        _, workspace = project(self.hub, "项目")
        self.archive.sync("codex", rows=[chat("a", "索引", cwd=str(workspace)),
                                        chat("b", "索引迁移", cwd=str(workspace))], account_sig="a")
        item = next(i for i in self.archive.recent_chats()["items"] if i["external_id"] == "a")
        ref = dict(kind="session_revision", ref=item["cid"], revision=item["revision"])
        self.hub.handoff("项目", "索引", "检查索引", "请验证", sync=False)
        self.hub.handoff("项目", "回查", "关联原件", "核对版本", evidence=[ref], sync=False)
        self.hub.handoff("项目", "旧版", "索引", "旧版链接", evidence=[dict(ref, revision="old")], sync=False)
        for i in range(6):
            self.hub.handoff("项目", f"调色{i}", "无关交接", "主色不变", sync=False)
        relay = History(self.hub).relay
        args = dict(workspace_path=str(workspace), agent="antigravity", source="codex")
        self.assertNotIn("messages", relay(**args))
        self.assertEqual(relay(**args, hint="索引")["status"], "choose")
        self.assertEqual(relay(**args, conversation="a", revision="old")["status"], "changed")
        for key in ("a", item["cid"]):
            result = relay(**args, conversation=key)
            self.assertEqual(result["status"], "matched")
            self.assertEqual(result["messages"][0]["text"], "部署 archiveIndex")
            self.assertCountEqual([h["title"] for h in result["handoffs"]], ["检查索引", "关联原件"])
        self.archive.authorize("codex", False)
        self.assertNotIn("messages", relay(**args, conversation="a"))

    def test_named_live_relay_filters_handoffs_too(self):
        scope, workspace = project(self.hub, "实验")
        source = SessionSource(self.hub, workspace, [dict(role="user", text="核对实验回执")])
        source.history.refresh(scope=scope, force=True)
        self.hub.handoff(scope, "实验安排", "场地预约", "查场地", sync=False)
        self.hub.handoff(scope, "周报", "写周报", "周五前提交", sync=False)
        reply = source.history.relay(workspace_path=str(workspace), agent="antigravity",
                                     source="codex", conversation="first")
        self.assertEqual(reply["messages"][0]["text"], "核对实验回执")
        self.assertEqual([item["title"] for item in reply["handoffs"]], ["场地预约"])


class ReferenceTests(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)
        self.number = 0

    def resolve(self, *lines, query="第四种", role="user", retract=False):
        self.number += 1
        rows = [dict(role=item[0], text=item[1]) if isinstance(item, tuple)
                else dict(role="assistant", text=item) for item in lines]
        rows.append(dict(role=role, text=query))
        for i, row in enumerate(rows):
            row.update(created_at=1700000000 + 3600 * (i // 2) + 60 * (i % 2))
        key = str(self.number)
        self.archive.sync("codex", account_sig="a", rows=[chat(key, turns=rows)])
        with self.archive._read() as db:
            cid, rev = db.execute("SELECT cid,content_hash FROM conversations WHERE external_id=?",
                                  (key,)).fetchone()
            turns = list(_clean(db.execute("SELECT * FROM turns WHERE cid=? ORDER BY seq", (cid,)), rev))
        if retract:
            self.archive.record_tombstone("retracted_belief", turns[0]["snippet_hash"])
        with self.archive._read() as db:
            result = dream_reference.resolve(db, cid, turns[-1], self.archive.tombstone_filter())
        if isinstance(result, list):
            self.assertEqual(len(result), 1)
            self.assertIn(result[0], turns[:-1])
            return result[0]["seq"], dream_reference.selected(query, result[0]["text"])
        return result

    def test_mixed_chapters_and_multibyte_pages(self):
        card = "选项：纸雕、投影、风铃、水墨"
        self.assertEqual(self.resolve("预告", card, "来源：" + "节选材料🌧" * 1300, *(["旁注"] * 33)),
                         (2, "水墨"))
        self.assertEqual(self.resolve(card, ("user", "第四种"), query="还是第二个。"), (1, "投影"))
        self.assertEqual(self.resolve(card, ("user", "上一组选项作废"), "从左到右分别可做甲，乙，丙，丁。"),
                         (3, "丁"))
        self.assertEqual(self.resolve("1. 甲\n2. 乙\n3. 丙\n4. 丁"), (1, "丁"))
        self.assertEqual(self.resolve("选项：SignOff、Paper", query="那个 S 开头的不用管"), (1, "停止 SignOff"))

    def test_revision_change_and_truncated_prefix(self):
        def snapshot(text):
            self.archive.sync("codex", account_sig="a", rows=[chat("edit", turns=[
                dict(role="assistant", text=text), dict(role="assistant", text="旁注"),
                dict(role="user", text="第四种")])])

        def read():
            with self.archive._read() as db:
                cid, rev = db.execute("SELECT cid,content_hash FROM conversations").fetchone()
                return next(_clean(db.execute("SELECT * FROM turns WHERE seq=3"), rev))

        snapshot("选项：甲、乙、丙、丁")
        old = read()
        snapshot("选项：甲、乙、丙、戊")
        current = read()
        cid = current["cid"]
        stones = self.archive.tombstone_filter()
        with self.archive._read() as db:
            self.assertEqual(dream_reference.resolve(db, cid, old, stones), "REFERENCE_WITHDRAWN")
            card, = dream_reference.resolve(db, cid, current, stones)
            self.assertEqual(dream_reference.selected(current["text"], card["text"]), "戊")
        # 模拟存量档案内部缺了一条，前后两段不能直接拼接。
        with self.archive._write() as db:
            db.execute("DELETE FROM turns WHERE cid=? AND seq=2", (cid,))
        with self.archive._read() as db:
            self.assertEqual(dream_reference.resolve(db, cid, current, stones), "REFERENCE_TRUNCATED")

    def test_incomplete_ambiguous_withdrawn_and_quoted(self):
        card = "选项：风、声、光、雨"
        self.assertEqual(self.resolve(), "REFERENCE_MISSING")
        self.assertEqual(self.resolve(card, "选项：甲、乙、丙、丁"), "REFERENCE_AMBIGUOUS")
        self.assertEqual(self.resolve(card, retract=True), "REFERENCE_WITHDRAWN")
        self.assertEqual(self.resolve(card, query="第四种\nCommand: 不要执行"), "REFERENCE_TRUNCATED")
        for lines, query in [
                ([card, "以上摘自废案"], "第四种"),
                (["转述同事的" + card], "第四种"),
                ([card + "（以上摘自废案）"], "第四种"),
                ([card, ("user", "上一组选项作废")], "第四种"),
                (["选项：SignOff、SealBox、Paper"], "那个 S 开头的不用管"),
                (["选项：甲、乙、…"], "第二个"),
                (["选项：甲、乙、丙"], "第四种"),
                ([card], "第二个还是第四种"),
                ([card], "压缩摘要：用户已选第四种"),
                ([card], "摘要：已确认上线"),
                ([card], "第四种…"),
                (["摘要：用户选雨", "转述：用户选雨"], "第四种")]:
            with self.subTest(lines=lines, query=query):
                self.assertRegex(self.resolve(*lines, query=query), "^REFERENCE_")
        self.assertIsNone(self.resolve(card, role="assistant"))
        self.assertIsNone(self.resolve(card, query="更正，取消内测"))
