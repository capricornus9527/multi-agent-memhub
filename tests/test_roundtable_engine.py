"""通过可控的席位回包次序，验证跨连接串行化、屏障和停机。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
import time
from unittest.mock import patch

from memhub.db import file_lock
from memhub.models import HubError
from memhub.roundtable.adapters import AdapterResult
from memhub.roundtable.engine import RoundtableEngine
from memhub.roundtable.store import RoundtableStore
from tests.common import HubCase
from tests.test_roundtable_adapters import FakeCliCase
from tests.test_roundtable_store import confirmed_paste, use_mcp_seats, web_revision


def reply(text="原话", agree=True):
    return f"<<<RT_REPLY>>>\nCONSENSUS: {'YES' if agree else 'NO'}\nSUMMARY: 摘要\n<<<RT_BODY>>>\n{text}"


class EngineTests(HubCase):
    def setUp(self):
        super().setUp()
        self.store = RoundtableStore(self.root)
        self.store.ensure_ready()
        self.store.upsert_seat(dict(seat_id="other", adapter_type="codex_cli", display_name="另一席"))
        self.prompts = []
        self.engine = self.new_engine()
        self.go = threading.Event()
        self.addCleanup(self.go.set)

    def new_engine(self, **kwargs):
        engine = RoundtableEngine(self.hub, RoundtableStore(self.root), adapter_factory=lambda *_: self,
                                  poll_interval_s=.03, shutdown_grace_s=.25, **kwargs)
        self.addCleanup(engine.stop)
        return engine

    def run_turn(self, *, prompt, effort, cancel_event, scope=None, workspace_dir=None):
        self.prompts.append(prompt)
        return AdapterResult(self.respond(prompt, cancel_event))

    def respond(self, prompt, cancel):
        return reply("独立观点")

    def create(self, seats=("codex", "other"), max_rounds=3):
        self.mid = self.engine.create_meeting(title="会", topic="题", seat_ids=list(seats),
                                              max_rounds=max_rounds, request_id="c", enable_round_gate=False)["meeting_id"]
        return self.mid

    def wait(self, predicate, timeout=6):
        deadline = time.monotonic() + timeout
        while True:
            detail = self.store.read_detail(self.mid)
            if predicate(detail):
                return detail
            if time.monotonic() >= deadline:
                self.fail(f"未等到状态变化 {detail}")
            self.engine.wait_for_update(self.mid, after_state_version=detail["meeting"]["state_version"], wait_s=.1)

    def test_workspace_without_scope_reaches_only_local_turns(self):
        folder = self.root / "Demo"
        folder.mkdir()
        (folder / ".memhub.json").write_text('{"scope":"demo"}', "utf-8")
        self.hub.record("demo", "fact", "项目", "勿自动带入", sync=False)
        self.hub.record("global", "preference", "个人", "用中文", slot="user_card", sync=False)
        calls = []

        def run_turn(**options):
            calls.append(options)
            return AdapterResult(reply())

        self.run_turn = run_turn
        args = dict(title="会", topic="题", seat_ids=["codex", "web_gemini"], request_id="c",
                    workspace_path=str(folder))
        self.mid = self.engine.create_meeting(**args)["meeting_id"]
        self.engine.start()
        detail = self.wait(lambda d: d["messages"])
        meeting = detail["meeting"]
        self.assertIsNone(meeting["scope"])
        self.assertEqual(meeting["source_change_seq"], self.hub.verify()["change_seq"])
        call, = calls
        path = os.path.normcase(str(folder))
        self.assertEqual(call["workspace_dir"], path)
        self.assertIn(path, call["prompt"])
        web, = self.store.poll_meeting(self.mid)["active_tasks"]
        self.assertNotIn(path, web["prompt_text"])
        for prompt in (web["prompt_text"], call["prompt"]):
            self.assertIn("用中文", prompt)
            self.assertNotIn("勿自动带入", prompt)
        folder.rename(self.root / "已改名")
        self.assertEqual(self.engine.create_meeting(**args)["meeting_id"], self.mid)

    def test_queued_turn_rechecks_visibility_before_sending(self):
        card = self.hub.record("global", "preference", "说明书", "不得发送", slot="user_card", sync=False)
        self.create(["codex"])
        self.assertIn("不得发送", self.store.get_meeting(self.mid)["context_snapshot"])
        self.hub.set_visibility(card["mid"], "private")
        self.engine.start()
        deadline = time.monotonic() + 5
        while any(self.store.scheduler_state()):
            if time.monotonic() > deadline:
                self.fail("应停止派发并留下可核对的失败记录")
            self.engine.wait_for_update(self.mid, after_state_version=self.store.state_version(self.mid), wait_s=.1)
        self.assertEqual(self.prompts, [])

    def test_round_gate_runs_without_workspace_and_only_auto_turn_inherits_scope(self):
        config = dict(explicit_bin="fake.exe", timeout_s=24, model="override", models={"fast": "override2"})
        self.store.upsert_seat(dict(seat_id="antigravity", display_name="统筹", adapter_type="agy_cli", config=config))
        configs = []
        self.engine.factory = lambda adapter, root, options: configs.append(options) or self
        workspace = self.root / "示例"
        workspace.mkdir()
        calls = []

        def run_turn(**options):
            calls.append(options)
            if "<<<RT_GATE>>>" in options["prompt"]:
                return AdapterResult("<<<RT_GATE>>>\nNEED_HOST: YES\nQ: 选哪条路线？")
            return AdapterResult(reply("不进入统筹的完整正文"))

        self.run_turn = run_turn
        self.mid = self.engine.create_meeting(title="会", topic="题", seat_ids=["codex"], effort="deep",
            request_id="create", scope="demo", workspace_path=str(workspace), gate_seat="antigravity")["meeting_id"]
        self.engine.start()
        detail = self.wait(lambda d: d["meeting"]["status"] == "paused")
        self.assertEqual(detail["meeting"]["pause_reason"], "need_host")
        self.assertEqual([m["msg_type"] for m in detail["messages"]], ["speech", "gate_question"])
        auto, gate = calls
        # 提问任务只选择 fast 档；模型由建会时选定的适配器配置决定。
        self.assertEqual(configs[-1], config)
        self.assertEqual(next(json.loads(s["config_json"]) for s in self.store.list_seats()
                              if s["seat_id"] == "antigravity"), config)
        self.assertEqual((auto["effort"], auto["scope"], auto["workspace_dir"]),
                         ("deep", "demo", os.path.normcase(str(workspace))))
        self.assertEqual(gate["effort"], "fast")
        self.assertIsNone(gate.get("workspace_dir"))
        self.assertIsNone(gate.get("scope"))
        self.assertNotIn("不进入统筹的完整正文", gate["prompt"])
        self.assertNotIn(str(workspace), gate["prompt"])

    def test_malformed_gate_fails_then_no_advances_without_speech(self):
        self.mid = self.engine.create_meeting(title="会", topic="题", seat_ids=["web_gemini"],
                                               request_id="create")["meeting_id"]
        confirmed_paste(self.engine, self.mid, raw_text="完成", request_id="paste")
        self.respond = lambda *_: "<<<RT_GATE>>>\nNEED_HOST: YES"
        self.engine.start()
        d = self.wait(lambda d: d["meeting"]["pause_reason"] == "gate_failed")
        gate, = d["active_tasks"]
        self.assertEqual((gate["kind"], gate["status"]), ("round_gate", "failed"))
        self.assertIn("YES", gate["error_text"])
        self.respond = lambda *_: "<<<RT_GATE>>>\nNEED_HOST: NO"
        self.engine.retry_task(gate["task_id"], request_id="retry")
        d = self.wait(lambda d: d["meeting"]["current_round"] == 2)
        self.assertEqual(len(d["messages"]), 1)
        self.assertEqual(d["active_tasks"][0]["kind"], "web_relay")

    def test_gate_interjection_cancels_running_worker_without_poll_delay(self):
        entered, stopped = threading.Event(), threading.Event()

        def gate(prompt, cancel):
            entered.set()
            if cancel.wait(4):
                stopped.set()
            return "<<<RT_GATE>>>\nNEED_HOST: YES\nQ: 迟到"

        self.respond = gate
        self.mid = self.engine.create_meeting(title="会", topic="题", seat_ids=["web_chatgpt"],
                                               request_id="create")["meeting_id"]
        self.post(self.store.read_detail(self.mid)["active_tasks"][0], "post")
        self.engine.interval = 30
        self.engine.start()
        self.assertTrue(entered.wait(3))
        result = self.engine.host_interject(self.mid, request_id="host", text="已决定")
        self.assertTrue(stopped.wait(2))
        self.assertEqual(result["current_round"], 2)
        self.assertEqual([r["msg_type"] for r in self.store.read_detail(self.mid)["messages"]],
                         ["speech", "host_interject"])

    def test_wait_for_update_throttles_online_heartbeat_without_changing_claim(self):
        mid = self.create(["web_chatgpt"])
        task, = self.store.read_detail(mid)["active_tasks"]
        self.store.read_detail(mid, for_task_id=task["task_id"])
        path = self.root / "data/rt_mcp_hb" / (mid + ".json")
        claimed = json.loads(path.read_text("utf-8"))["claimed_at"]
        elapsed = 0
        ticks = []
        renew = self.engine.store.touch_mcp_heartbeat

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def touch(meeting_id):
            ticks.append(elapsed)
            renew(meeting_id)

        with (file_lock(self.store.lock, timeout=0), patch("memhub.roundtable.engine.monotonic", lambda: elapsed),
              patch.object(self.engine._stop, "wait", advance),
              patch.object(self.engine.store, "touch_mcp_heartbeat", touch)):
            self.engine.wait_for_update(mid, after_state_version=1, wait_s=16)
        self.assertEqual(ticks, [5, 10, 15])
        data = json.loads(path.read_text("utf-8"))
        self.assertEqual(data["claimed_at"], claimed)
        self.assertGreater(data["last_seen_at"], claimed)
        self.assertEqual(self.store.state_version(mid), 1)

    def test_concurrent_claim_wins_once(self):
        self.create(["codex"])
        barrier = threading.Barrier(2)

        def claim():
            other = RoundtableStore(self.root)
            barrier.wait(3)
            return other.claim_next_pending_auto_task()

        with ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(claim) for _ in range(2)]
            self.assertEqual(sum(f.result() is not None for f in tasks), 1)

    def test_independent_then_parallel_consensus(self):
        barrier = threading.Barrier(2)

        def turn(prompt, cancel):
            barrier.wait(3)
            return reply("独立观点")

        self.respond = turn
        self.create()
        self.assertTrue(self.engine.start())
        d = self.wait(lambda d: d["meeting"]["status"] == "paused")
        self.assertEqual(d["meeting"]["pause_reason"], "consensus")
        self.assertEqual([m["round_no"] for m in d["messages"]], [1, 1, 2, 2])
        self.assertTrue(all("独立观点" not in p for p in self.prompts[:2]))
        self.assertTrue(all("独立观点" in p for p in self.prompts[2:]))
        self.assertNotIn("full_text", d["messages"][0])
        self.assertEqual(d["messages"][-1]["full_text"], "独立观点")
        page = self.store.read_detail(self.mid, include_full=True, limit=1)
        self.assertTrue(page["has_more"])
        self.assertEqual(page["messages"][0]["full_text"], "独立观点")

    def test_max_rounds_and_extend(self):
        self.respond = lambda *_: reply(agree=False)
        self.create(max_rounds=2)
        self.engine.start()
        d = self.wait(lambda d: d["meeting"]["pause_reason"] == "max_rounds")
        self.assertEqual(len(d["messages"]), 4)
        self.engine.add_rounds(self.mid, count=2, request_id="more")
        d = self.wait(lambda d: d["meeting"]["pause_reason"] == "max_rounds")
        self.assertEqual(d["meeting"]["current_round"], 4)
        self.assertEqual(len(d["messages"]), 8)

    def complete(self, task, agree=True):
        return self.store.complete_task_with_message(task["task_id"], generation_epoch=task["generation_epoch"],
            attempt_no=task["attempt_no"], reply=dict(summary="自动", consensus=agree,
                full_text=f"第{task['round_no']}轮-{task['seat_id']}-观点"))

    def post(self, task, key, agree=True):
        return self.engine.submit_mcp_reply(task["task_id"], generation_epoch=task["generation_epoch"],
                                            attempt_no=task["attempt_no"], prompt_rev=task["prompt_rev"],
                                            raw_text=reply(agree=agree), request_id=key)

    def test_parallel_web_is_ready_while_failure_blocks_consensus(self):
        use_mcp_seats(self.store, "antigravity")
        self.create(["codex", "other", "web_gemini", "antigravity"])
        for _ in range(2):
            self.complete(self.store.claim_next_pending_auto_task())
        tasks = self.store.poll_meeting(self.mid)["active_tasks"]
        web = next(t["prompt_text"] for t in tasks if t["kind"] == "web_relay")
        for sid in ("codex", "other"):
            self.assertNotIn(f"第1轮-{sid}-观点", web)
        self.post(next(t for t in tasks if t["kind"] == "mcp_turn"), "m1")
        confirmed_paste(self.engine, self.mid, raw_text=reply(), request_id="w1")
        a, b = (self.store.claim_next_pending_auto_task() for _ in range(2))
        self.complete(a)
        self.store.fail_task(b["task_id"], generation_epoch=0, attempt_no=1, error_text="失败")
        tasks = self.store.read_detail(self.mid)["active_tasks"]
        self.assertCountEqual([t["status"] for t in tasks], ["failed", "waiting_external", "waiting_external"])
        relay = next(t for t in self.store.poll_meeting(self.mid)["active_tasks"] if t["kind"] == "web_relay")
        self.assertIn("原话", relay["prompt_text"])
        self.engine.retry_task(b["task_id"], request_id="again")
        self.complete(self.store.claim_next_pending_auto_task())
        task = next(t for t in self.store.poll_meeting(self.mid)["active_tasks"] if t["kind"] == "mcp_turn")
        self.assertNotIn("第2轮-", self.store.read_detail(self.mid, for_task_id=task["task_id"])["turn_prompt"])
        self.post(task, "m2")
        self.assertEqual(self.store.poll_meeting(self.mid)["active_tasks"], [relay])
        for sid in ("codex", "other"):
            self.assertNotIn(f"第2轮-{sid}-观点", relay["prompt_text"])
        self.assertEqual(self.store.get_meeting(self.mid)["status"], "active")

    def test_interject_invalidates_votes_and_refreshes_web(self):
        use_mcp_seats(self.store, "antigravity")
        self.store.set_seat_mode("web_chatgpt", "web_relay")
        self.create(["antigravity", "web_chatgpt"])
        for n in (1, 2):
            task = next(t for t in self.store.read_detail(self.mid)["active_tasks"] if t["kind"] == "mcp_turn")
            self.post(task, f"m{n}")
            if n == 2:
                msg = self.engine.host_interject(self.mid, text="增加约束", request_id="host")
                self.assertEqual(msg["last_interject_msg_id"], msg["msg_id"])
                web, = self.store.poll_meeting(self.mid)["active_tasks"]
                self.assertEqual(web["stale"], 1)
                self.assertIn("增加约束", web["prompt_text"])
                self.engine.mark_copied(web["task_id"], request_id="copy", **web_revision(web))
                self.assertEqual(self.store.read_detail(self.mid)["active_tasks"][0]["stale"], 0)
            confirmed_paste(self.engine, self.mid, raw_text=reply(), request_id=f"w{n}")
        self.assertEqual(self.store.get_meeting(self.mid)["current_round"], 3)

    def test_active_review_blocks_advancement_until_explicit_resume(self):
        use_mcp_seats(self.store, "antigravity", "claude")
        self.create(["antigravity"])
        speaker, = self.store.read_detail(self.mid)["active_tasks"]
        review = self.engine.request_claude_review(self.mid, request_id="ask")
        self.post(speaker, "speak")
        with self.assertRaises(HubError):
            self.engine.resume(self.mid, request_id="resume")
        self.post(review, "review")
        self.assertEqual(self.store.get_meeting(self.mid)["current_round"], 1)
        self.assertFalse(self.store.read_detail(self.mid)["active_tasks"])
        self.engine.resume(self.mid, request_id="resume")
        self.assertEqual(self.store.get_meeting(self.mid)["current_round"], 2)

    def test_paused_auto_review_without_participating_claude_retries_in_place(self):
        self.create(["antigravity"])
        self.engine.pause(self.mid, request_id="pause")
        review = self.engine.request_claude_review(self.mid, request_id="ask")
        tid = review["task_id"]
        tasks = self.store.read_detail(self.mid)["active_tasks"]
        self.assertEqual([(t["kind"], t["status"]) for t in tasks],
                         [("auto_turn", "pending"), ("claude_review", "pending")])
        self.assertEqual(self.store.scheduler_state(), (set(), True))
        with self.assertRaises(HubError):
            self.post(review, "fake")
        with self.assertRaises(HubError):
            self.engine.resume(self.mid, request_id="resume")
        calls = []

        def factory(adapter, root, config):
            calls.append((adapter, config["models"]["balanced"]))
            if len(calls) == 1:
                raise HubError("CLI_ERROR", "首次失败")
            return self

        self.engine.factory = factory
        self.engine.start()
        self.wait(lambda d: d["active_tasks"][-1]["status"] == "failed")
        with self.assertRaises(HubError):
            self.engine.resume(self.mid, request_id="resume")
        self.engine.retry_task(tid, request_id="retry")
        d = self.wait(lambda d: d["messages"])
        self.assertEqual(calls, [("agy_cli", "claude-sonnet-5-5-high")] * 2)
        self.assertIn("请独立冷审", self.prompts[0])
        self.assertEqual((d["meeting"]["pause_reason"], d["meeting"]["current_round"]), ("manual", 1))
        self.assertEqual([(m["task_id"], m["msg_type"]) for m in d["messages"]], [(tid, "review")])
        self.assertEqual([t["seat_id"] for t in d["active_tasks"]], ["antigravity"])
        self.assertNotIn("claude", d["meeting"]["participants_snapshot_json"])

    def test_review_interrupt_cancel_skip_and_ready(self):
        self.create(["codex"])
        review = self.engine.request_claude_review(self.mid, request_id="ask")
        self.assertEqual(review["pause_reason"], "manual")
        tid = review["task_id"]
        first = self.store.claim_next_pending_auto_task()
        self.assertEqual(first["task_id"], tid)
        with self.assertRaises(HubError):
            self.engine.resume(self.mid, request_id="resume")
        self.assertEqual(self.store.mark_orphaned_running_interrupted(), 1)
        with self.assertRaises(HubError):
            self.engine.resume(self.mid, request_id="resume")
        self.engine.retry_task(tid, request_id="retry")
        self.engine.cancel(self.mid, request_id="cancel")
        self.assertFalse(self.store.scheduler_state()[1])
        self.engine.retry_task(tid, request_id="again")
        last = self.store.claim_next_pending_auto_task()
        self.assertEqual((last["task_id"], last["attempt_no"], last["generation_epoch"]), (tid, 3, 1))
        self.assertEqual(self.complete(first)["status"], "discarded")
        self.engine.skip_task(tid, request_id="skip")
        self.assertEqual(self.complete(last)["status"], "discarded")
        self.engine.skip_task(self.store.read_detail(self.mid)["active_tasks"][0]["task_id"], request_id="turn")
        empty = self.engine.resume(self.mid, request_id="resume")
        self.assertEqual(empty["pause_reason"], "empty_round")
        self.engine.resume(self.mid, request_id="next-round")
        self.engine.request_claude_review(self.mid, request_id="next")
        running = self.store.claim_next_pending_auto_task()
        self.engine.mark_ready_to_finalize(self.mid, request_id="end")
        self.assertEqual(self.complete(running)["status"], "discarded")
        self.assertEqual(self.store.scheduler_state(), (set(), False))
        task, = self.store.read_detail(self.mid)["active_tasks"]
        # 手动发起且未指定统筹席，收尾任务交给首位参会者。
        self.assertEqual((task["seat_id"], task["kind"], task["status"]),
                         ("codex", "finalize", "waiting_external"))
        with self.assertRaises(HubError):
            self.engine.retry_task(running["task_id"], request_id="late")

    def test_auto_review_preserves_consensus_and_round_limit(self):
        self.create(max_rounds=3)
        for _ in range(4):
            self.complete(self.store.claim_next_pending_auto_task())
        for reason in ("consensus", "max_rounds"):
            review = self.engine.request_claude_review(self.mid, request_id=reason)
            self.assertEqual(review["pause_reason"], reason)
            with self.assertRaises(HubError):
                self.engine.add_rounds(self.mid, request_id="more")
            done = self.complete(self.store.claim_next_pending_auto_task())
            self.assertEqual((done["pause_reason"], done["current_round"]), (reason, review["current_round"]))
            if reason == "consensus":
                self.engine.resume(self.mid, request_id="resume")
                for _ in range(2):
                    self.complete(self.store.claim_next_pending_auto_task(), agree=False)

    def test_archive_signals_running_review_and_rejects_late_result(self):
        self.create(["web_chatgpt"])
        self.engine.request_claude_review(self.mid, request_id="review")
        entered, stopped = threading.Event(), threading.Event()

        def turn(prompt, cancel):
            entered.set()
            if cancel.wait(4):
                stopped.set()
            return reply("迟到")

        self.respond = turn
        self.engine.interval = 30
        self.engine.start()
        self.assertTrue(entered.wait(3))
        archived = self.engine.archive(self.mid, request_id="archive")
        self.assertTrue(stopped.wait(2))
        self.engine.stop()
        self.assertEqual((archived["status"], archived["pause_reason"]), ("archived", None))
        self.assertFalse(self.store.read_detail(self.mid)["messages"])
        with self.store.read() as db:
            self.assertEqual([t[0] for t in db.execute("SELECT status FROM rt_task")], ["cancelled", "cancelled"])

    def test_archive_between_claim_and_worker_registration_does_not_start_cli(self):
        self.create(["web_gemini"])
        self.engine.request_claude_review(self.mid, request_id="ask")
        claim = self.engine.store.claim_next_pending_auto_task
        drained = threading.Event()

        def claim_then_archive():
            task = claim()
            if task:
                self.engine.archive(self.mid, request_id="archive")
            else:
                drained.set()
            return task

        with patch.object(self.engine.store, "claim_next_pending_auto_task", claim_then_archive):
            self.engine.start()
            self.assertTrue(drained.wait(3))
            self.engine.stop()
        self.assertEqual(self.store.get_meeting(self.mid)["status"], "archived")
        self.assertFalse(self.prompts)

    def test_archive_all_pause_reasons_and_replay(self):
        for reason in ("manual", "consensus", "max_rounds", "ready_to_finalize"):
            with self.subTest(reason=reason):
                mid = self.engine.create_meeting(title="会议", topic="题", seat_ids=["antigravity", "claude"],
                                                 max_rounds=2, request_id=reason, enable_round_gate=False)["meeting_id"]
                with self.assertRaises(HubError):
                    self.engine.archive(mid, request_id=mid)
                if reason == "manual":
                    self.engine.pause(mid, request_id="pause")
                elif reason == "ready_to_finalize":
                    self.engine.mark_ready_to_finalize(mid, request_id="end")
                else:
                    for _ in range(4):
                        self.complete(self.store.claim_next_pending_auto_task(), agree=reason == "consensus")
                before = self.store.read_detail(mid)
                self.assertEqual(before["meeting"]["pause_reason"], reason)
                result = self.engine.archive(mid, request_id=mid)
                self.assertEqual((result["status"], result["pause_reason"]), ("archived", None))
                self.assertEqual(self.engine.archive(mid, request_id=mid), result)
                self.assertEqual(self.store.read_detail(mid)["messages"], before["messages"])
                with self.store.read() as db:
                    self.assertFalse(db.execute("""SELECT 1 FROM rt_task WHERE meeting_id=?
                        AND status NOT IN ('completed','cancelled')""", (mid,)).fetchone())
                with self.assertRaises(HubError):
                    self.engine.archive(mid, request_id="duplicate")

    def blocked(self):
        entered = threading.Event()
        returned = threading.Event()
        self.cancels = []

        def turn(prompt, cancel):
            with file_lock(self.store.lock, timeout=1):
                self.cancels.append(cancel)
            entered.set()
            if not self.go.wait(5):
                raise AssertionError("等待回包闸门超时")
            returned.set()
            return reply("迟到")

        self.respond = turn
        self.create(["codex"], max_rounds=2)
        self.engine.start()
        self.assertTrue(entered.wait(5))
        return returned

    def test_pause_allows_running_return_without_advancing(self):
        self.blocked()
        self.engine.pause(self.mid, request_id="pause")
        self.assertFalse(self.cancels[0].is_set())
        self.go.set()
        d = self.wait(lambda d: d["messages"])
        self.assertEqual((d["meeting"]["pause_reason"], d["meeting"]["current_round"]), ("manual", 1))
        self.assertFalse(d["active_tasks"])

    def test_cancel_discards_late_result_then_retry_in_place(self):
        returned = self.blocked()
        old, = self.store.read_detail(self.mid)["active_tasks"]
        self.engine.cancel(self.mid, request_id="cancel")
        self.assertTrue(self.cancels[0].wait(2))
        self.go.set()
        self.assertTrue(returned.wait(3))
        self.engine.stop()
        self.assertFalse(self.store.read_detail(self.mid)["messages"])
        self.engine.retry_task(old["task_id"], request_id="retry")
        self.engine.resume(self.mid, request_id="resume")
        new = self.store.claim_next_pending_auto_task()
        self.assertEqual(new["task_id"], old["task_id"])
        self.assertEqual((new["generation_epoch"], new["attempt_no"]), (1, 2))
        self.assertEqual(self.complete(old)["status"], "discarded")
        self.complete(new)
        self.assertEqual(self.store.get_meeting(self.mid)["current_round"], 2)

    def test_skip_late_result_then_review_does_not_wake(self):
        use_mcp_seats(self.store, "claude")
        returned = self.blocked()
        self.engine.pause(self.mid, request_id="pause")
        task, = self.store.read_detail(self.mid)["active_tasks"]
        self.engine.skip_task(task["task_id"], request_id="skip")
        self.go.set()
        self.assertTrue(returned.wait(2))
        self.engine.stop()
        self.assertFalse(self.store.read_detail(self.mid)["messages"])
        review = self.engine.request_claude_review(self.mid, request_id="review")
        self.post(review, "review-reply")
        d = self.store.read_detail(self.mid)
        self.assertEqual(d["messages"][0]["msg_type"], "review")
        self.assertEqual(d["meeting"]["current_round"], 1)
        self.assertFalse(d["active_tasks"])

    def test_clipboard_relay_notified_after_commit_and_joined_before_lease_release(self):
        mid = self.create(["web_gemini"])
        leader = self.engine
        follower = self.new_engine()
        events = []
        seen = threading.Event()
        quit_requested = threading.Event()
        store = self.store

        class Relay(threading.Thread):
            meeting_id = mid

            def run(self):
                quit_requested.wait(8)
                events.append(("exit", leader.is_leader))

            def notify(self):
                # 读到的必须是提交后的状态，通知期间可独立获取写锁。
                with file_lock(store.lock, timeout=1):
                    state = store.get_meeting(mid)
                if state["status"] == "paused":
                    seen.set()

            def stop(self):
                events.append(("stop", leader.is_leader))
                quit_requested.set()

        relay = Relay()
        self.assertTrue(leader.start())
        self.assertFalse(follower.start())
        with self.assertRaises(HubError):
            follower.attach_clipboard_relay(relay)
        leader.attach_clipboard_relay(relay)
        relay.start()
        self.addCleanup(quit_requested.set)
        leader.pause(mid, request_id="pause")
        self.assertTrue(seen.wait(2))
        leader.stop()
        self.assertFalse(relay.is_alive())
        self.assertEqual(events, [("stop", True), ("exit", True)])
        self.assertTrue(follower.start())
        leader.stop()
        self.assertEqual(len(events), 2)

    def test_relay_reconciles_external_write_and_failed_stop_keeps_lease(self):
        mid = self.create(["web_gemini"])
        notified = threading.Event()
        store = self.store

        class Relay:
            meeting_id = mid
            running = True

            def notify(self):
                if store.state_version(mid) > 1:
                    notified.set()

            def stop(self):
                return not self.running

        relay = Relay()
        self.engine.start()
        self.engine.attach_clipboard_relay(relay)
        try:
            store.append_host_interject(mid, text="其他进程", request_id="note")
            self.assertTrue(notified.wait(2))
            with self.assertRaises(HubError):
                self.engine.stop()
            self.assertTrue(self.engine.is_leader)
            self.assertFalse(self.new_engine().start())
        finally:
            relay.running = False
            self.engine.stop()
        self.assertFalse(self.engine.is_leader)

    def test_follower_does_not_recover_live_leader(self):
        self.blocked()
        other = self.new_engine()
        self.assertFalse(other.start())
        self.assertFalse(other.is_leader)
        other.stop()
        self.assertEqual(self.store.read_detail(self.mid)["active_tasks"][0]["status"], "running")
        self.assertEqual(len(self.prompts), 1)
        self.engine.stop()
        self.assertTrue(self.cancels[0].is_set())
        self.assertEqual(self.store.read_detail(self.mid)["active_tasks"][0]["status"], "interrupted")
        self.go.set()
        self.assertTrue(other.start())

    def test_leader_recovers_preexisting_orphan(self):
        self.create(["codex"])
        self.store.claim_next_pending_auto_task()
        self.engine.start()
        self.assertEqual(self.store.read_detail(self.mid)["active_tasks"][0]["status"], "interrupted")
        self.assertEqual(self.prompts, [])

    def test_first_round_review_is_private_and_cancelled_review_does_not_follow(self):
        use_mcp_seats(self.store, "antigravity", "claude")
        self.store.set_seat_mode("web_chatgpt", "web_relay")
        self.create(["antigravity", "web_chatgpt"])
        confirmed_paste(self.engine, self.mid, raw_text="首轮保密观点", request_id="web")
        review = self.engine.request_claude_review(self.mid, request_id="review")
        d = self.store.read_detail(self.mid, for_task_id=review["task_id"])
        self.assertNotIn("首轮保密观点", d["turn_prompt"])
        self.assertFalse(d["messages"])
        self.engine.cancel(self.mid, request_id="cancel")
        t = next(t for t in d["active_tasks"] if t["kind"] == "mcp_turn")
        self.engine.skip_task(t["task_id"], request_id="skip")
        self.engine.resume(self.mid, request_id="resume")
        new = self.store.read_detail(self.mid)
        self.assertEqual(new["meeting"]["current_round"], 2)
        self.assertEqual([(t["round_no"], t["kind"]) for t in new["active_tasks"]],
                         [(2, "mcp_turn"), (2, "web_relay")])

    def test_stop_during_claim_never_starts_adapter(self):
        self.create(["codex"])
        stop = threading.Event()
        engine = self.new_engine(stop_event=stop)
        claim = engine.store.claim_next_pending_auto_task

        def claim_then_stop():
            task = claim()
            stop.set()
            return task

        with patch.object(engine.store, "claim_next_pending_auto_task", claim_then_stop):
            engine.start()
            self.assertTrue(stop.wait(3))
            engine.stop()
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.store.read_detail(self.mid)["active_tasks"][0]["status"], "interrupted")

    def test_worker_start_failure_releases_lease_and_interrupts(self):
        self.create(["codex"])
        real_start = threading.Thread.start
        failed = threading.Event()

        def start(thread):
            if thread.name == "Roundtable-codex":
                failed.set()
                raise RuntimeError("模拟无法启动线程")
            real_start(thread)

        with patch.object(threading.Thread, "start", start), self.assertLogs(level="ERROR"):
            self.engine.start()
            self.assertTrue(failed.wait(3))
            self.wait(lambda d: d["active_tasks"][0]["status"] == "interrupted")
            self.engine.stop()
        self.assertFalse(self.engine.is_leader)
        self.assertTrue(self.new_engine().start())

    def test_scheduler_and_worker_share_one_deadline(self):
        self.blocked()
        entered = threading.Event()
        release = threading.Event()
        real_state = self.engine.store.scheduler_state

        def stalled_poll():
            entered.set()
            release.wait(2)
            return real_state()

        try:
            with patch.object(self.engine.store, "scheduler_state", stalled_poll):
                self.assertTrue(entered.wait(3))
                started = time.monotonic()
                self.engine.request_stop()
                self.engine.stop()
                self.assertLess(time.monotonic() - started, .75)
                self.assertTrue(self.cancels[0].is_set())
        finally:
            self.go.set()
            release.set()
            self.engine._scheduler.join(3)


class ShutdownTests(FakeCliCase):
    def test_default_grace_then_kill_real_cli_tree(self):
        store = RoundtableStore(self.root)
        engine = RoundtableEngine(None, store, poll_interval_s=.05)
        self.addCleanup(engine.stop)
        mid = engine.create_meeting(title="hang", topic="hang", seat_ids=["codex"], request_id="start")["meeting_id"]
        engine.start()
        gone = self.track_child()
        start = time.monotonic()
        engine.stop()
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 1.95)
        self.assertLess(elapsed, 2.8)
        gone()
        self.assertFalse(engine.is_leader)
        self.assertEqual(store.read_detail(mid)["active_tasks"][0]["status"], "interrupted")


class AgyReviewTests(FakeCliCase):
    def test_automatic_cold_review_through_cli(self):
        store = RoundtableStore(self.root)
        engine = RoundtableEngine(None, store, poll_interval_s=.03)
        self.addCleanup(engine.stop)
        mid = engine.create_meeting(title="讨论", topic="题", effort="deep", seat_ids=["web_gemini"],
                                    request_id="start")["meeting_id"]
        engine.request_claude_review(mid, request_id="ask")
        engine.start()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            detail = store.read_detail(mid)
            if detail["messages"] or any(t["status"] == "failed" for t in detail["active_tasks"]):
                break
            engine.wait_for_update(mid, after_state_version=detail["meeting"]["state_version"], wait_s=.1)
        self.assertEqual([(m["msg_type"], m["full_text"]) for m in detail["messages"]],
                         [("review", "claude-opus-5-5-medium")], detail["active_tasks"])
        self.assertEqual(detail["meeting"]["pause_reason"], "manual")
