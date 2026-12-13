"""通过可控的席位回包次序，验证跨连接串行化、屏障和停机。"""
from concurrent.futures import ThreadPoolExecutor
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

    def run_turn(self, *, prompt, effort, cancel_event):
        self.prompts.append(prompt)
        return AdapterResult(self.respond(prompt, cancel_event))

    def respond(self, prompt, cancel):
        return reply("独立观点")

    def create(self, seats=("codex", "other"), max_rounds=3):
        self.mid = self.engine.create_meeting(title="会", topic="题", seat_ids=list(seats),
                                              max_rounds=max_rounds, request_id="c")["meeting_id"]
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
                                            raw_text=reply(agree=agree), request_id=key)

    def test_stage_barrier_failure_blocks_consensus(self):
        self.create(["codex", "other", "web_gemini", "antigravity"])
        for _ in range(2):
            self.complete(self.store.claim_next_pending_auto_task())
        tasks = self.store.poll_meeting(self.mid)["active_tasks"]
        web = next(t["prompt_text"] for t in tasks if t["kind"] == "web_relay")
        for sid in ("codex", "other"):
            self.assertNotIn(f"第1轮-{sid}-观点", web)
        self.post(next(t for t in tasks if t["kind"] == "mcp_turn"), "m1")
        self.engine.ingest_web_reply(self.mid, raw_text=reply(), request_id="w1")
        a, b = (self.store.claim_next_pending_auto_task() for _ in range(2))
        self.complete(a)
        self.store.fail_task(b["task_id"], generation_epoch=0, attempt_no=1, error_text="失败")
        tasks = self.store.read_detail(self.mid)["active_tasks"]
        self.assertEqual([t["status"] for t in tasks], ["failed"])
        self.engine.retry_task(b["task_id"], request_id="again")
        self.complete(self.store.claim_next_pending_auto_task())
        tasks = self.store.poll_meeting(self.mid)["active_tasks"]
        self.assertCountEqual([t["kind"] for t in tasks], ["web_relay", "mcp_turn"])
        web = next(t["prompt_text"] for t in tasks if t["kind"] == "web_relay")
        for sid in ("codex", "other"):
            self.assertIn(f"第2轮-{sid}-观点", web)
        self.assertEqual(self.store.get_meeting(self.mid)["status"], "active")

    def test_interject_invalidates_votes_and_refreshes_web(self):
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
                self.engine.mark_copied(web["task_id"], request_id="copy")
                self.assertEqual(self.store.read_detail(self.mid)["active_tasks"][0]["stale"], 0)
            self.engine.ingest_web_reply(self.mid, raw_text=reply(), request_id=f"w{n}")
        self.assertEqual(self.store.get_meeting(self.mid)["current_round"], 3)

    def test_active_review_blocks_advancement_until_explicit_resume(self):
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
        self.create(["antigravity", "web_chatgpt"])
        self.engine.ingest_web_reply(self.mid, raw_text="首轮保密观点", request_id="web")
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
        self.assertEqual([t["round_no"] for t in new["active_tasks"]], [2, 2])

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
