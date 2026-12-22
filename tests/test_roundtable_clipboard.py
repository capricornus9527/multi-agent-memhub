"""注入消息队列和内存剪贴板。任何测试都不接入系统剪贴板。"""
import hashlib
import logging
from pathlib import Path
import queue
import threading
import time
import unittest
from unittest.mock import patch

from memhub.models import HubError
from memhub.roundtable import clipboard_relay as clip
from memhub.roundtable.engine import RoundtableEngine
from memhub.roundtable.store import RoundtableStore
from tests.common import isolated


class FakeClipboard:
    def __init__(self):
        self.messages = queue.Queue()
        self.events = []
        self.formats = {}
        self.hwnd = 123
        self.owner_id = 0
        self.seq = 0
        self.opened = self.listening = False
        self.failures = self.reads = self.opens = 0
        self.on_retry = self.after_close = None
        self.notices = []
        self.writes = []

    def create(self):
        self.events.append(("create", threading.get_ident()))

    def post(self, message):
        self.messages.put(message)

    def receive(self):
        return self.messages.get(timeout=15)

    def listen(self, active):
        self.listening = active
        self.events.append(("listen" if active else "unlisten", threading.get_ident()))

    def remove_icon(self):
        self.events.append(("delete", threading.get_ident()))

    def destroy(self):
        self.events.append(("destroy", threading.get_ident()))

    def quit(self):
        self.events.append(("quit", threading.get_ident()))

    def balloon(self, title, text):
        assert not self.opened
        self.notices.append((title, text))

    def open(self):
        assert not self.opened
        self.opens += 1
        if self.failures:
            self.failures -= 1
            if self.on_retry:
                self.on_retry()
            return False
        self.opened = True
        return True

    def close(self):
        assert self.opened
        self.opened = False
        callback, self.after_close = self.after_close, None
        if callback:
            callback()

    def sequence(self):
        return self.seq

    def owner(self):
        assert self.opened
        return self.owner_id

    def empty(self):
        assert self.opened
        self.formats.clear()
        self.owner_id = self.hwnd
        self.seq += 1

    def set_data(self, fmt, data):
        assert self.opened
        self.formats[fmt] = data
        self.seq += 1
        if fmt == clip.CF_UNICODETEXT:
            self.writes.append(data.decode("utf-16-le").rstrip("\0"))
            self.post(clip.WM_CLIPBOARDUPDATE)

    def is_empty(self):
        assert self.opened
        return not self.formats

    def has_format(self, fmt):
        assert self.opened
        return fmt in self.formats

    def size(self):
        assert self.opened
        return len(self.formats[clip.CF_UNICODETEXT])

    def read_text(self, size):
        assert self.opened
        self.reads += 1
        return self.formats[clip.CF_UNICODETEXT][:size].decode("utf-16-le").split("\0")[0]

    def user_copy(self, text, *, protected=False, post=True):
        self.seq += 1
        self.owner_id = 777
        self.formats = {} if text is None else {clip.CF_UNICODETEXT: (text + "\0").encode("utf-16-le")}
        if protected:
            self.formats[clip.EXCLUDE] = b""
        if post:
            self.post(clip.WM_CLIPBOARDUPDATE)


def wait_until(predicate):
    deadline = time.monotonic() + 5
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("等待隔离接力事件超时")
        time.sleep(.01)


def reply(task, body="已收到"):
    code = "{task_id}#{generation_epoch}.{attempt_no}.{prompt_rev}".format(**task)
    return f"<<<RT_REPLY>>>\nTASK: {code}\nSUMMARY: 回复\n<<<RT_BODY>>>\n{body}"


class ClipboardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.store = RoundtableStore(self.root)
        self.engine = RoundtableEngine(None, self.store, poll_interval_s=.03)
        self.addCleanup(self.engine.stop)
        self.assertTrue(self.engine.start())
        self.fake = FakeClipboard()
        self.relay = clip.ClipboardRelay(self.engine, backend=self.fake)
        self.engine.attach_clipboard_relay(self.relay)

    def start(self, seats=("web_gemini",)):
        self.mid = self.engine.create_meeting(title="会", topic="议题", request_id="start",
            seat_ids=list(seats), enable_round_gate=False)["meeting_id"]
        if "web_gemini" in seats:
            wait_until(lambda: self.relay.status()["active_task_id"])
            return self.flush()
        self.assertFalse(self.relay.status()["enabled"])
        self.assertFalse(self.fake.events)
        return self.relay.status()

    def tasks(self):
        return self.store.poll_meeting(self.mid)["active_tasks"]

    def flush(self):
        # 同一消息队列中的幂等控制命令，确保此前的事件已处理。
        return self.relay.configure(enabled=True, meeting_id=self.mid)

    def test_manual_close_persists_across_resume_restart_and_new_meeting(self):
        self.start()
        self.assertFalse(self.relay.configure(enabled=False, meeting_id=self.mid)["enabled"])
        self.engine.pause(self.mid, request_id="pause")
        self.engine.resume(self.mid, request_id="resume")
        self.engine.stop()
        other = RoundtableEngine(None, RoundtableStore(self.root), poll_interval_s=.03,
            clipboard_relay_factory=lambda engine: clip.ClipboardRelay(engine, backend=self.fake))
        self.addCleanup(other.stop)
        self.assertTrue(other.start())
        other.store.append_host_interject(self.mid, text="不要重开", request_id="note")
        other._notify_relay()
        self.assertFalse(other.clipboard_relay.status()["enabled"])
        self.assertEqual(len(self.fake.writes), 1)
        newer = other.create_meeting(title="另一场", topic="议题", request_id="new",
                                     seat_ids=["web_gemini"])["meeting_id"]
        wait_until(lambda: other.clipboard_relay.status()["active_task_id"])
        self.assertEqual(other.clipboard_relay.meeting_id, newer)
        self.assertEqual(len(self.fake.writes), 1)
        other.clipboard_relay.configure(refill=True)
        self.assertEqual(len(self.fake.writes), 2)
        with self.assertRaises(HubError):
            other.clipboard_relay.configure(enabled=False, meeting_id=self.mid)
        self.assertEqual(other.clipboard_relay.meeting_id, newer)
        other.clipboard_relay.configure(enabled=False, meeting_id=newer)
        self.assertTrue(other.clipboard_relay.configure(enabled=True, meeting_id=self.mid)["enabled"])
        self.assertIn("不要重开", self.fake.writes[-1])

    def test_first_web_reply_does_not_wait_for_mcp_in_round_two(self):
        self.start(("web_chatgpt", "web_gemini"))
        work, web = self.tasks()
        self.engine.submit_mcp_reply(work["task_id"], generation_epoch=0, request_id="post", raw_text="首轮窗口",
                                     attempt_no=work["attempt_no"], prompt_rev=work["prompt_rev"])
        self.fake.user_copy(reply(web))
        wait_until(lambda: len(self.fake.writes) == 2)
        work, web = self.tasks()
        self.assertEqual((web["round_no"], web["stale"], web["prompt_rev"]), (2, 0, 1))
        self.assertIn("首轮窗口", self.fake.writes[-1])
        self.fake.user_copy(reply(web, "网页先到"))
        wait_until(lambda: not self.fake.listening)
        self.assertEqual(self.tasks(), [work])
        self.assertNotIn("网页先到", self.store.read_detail(self.mid, for_task_id=work["task_id"])["turn_prompt"])

    def test_own_sequence_hash_and_prompt_do_not_feed_back(self):
        state = self.start()
        self.assertEqual(state["active_task_id"], self.tasks()[0]["task_id"])
        self.flush()
        self.assertEqual(self.fake.reads, 0)
        for fmt in (clip.NO_HISTORY, clip.NO_CLOUD):
            self.assertEqual(self.fake.formats[fmt], b"\0" * 4)
        prompt, = self.fake.writes
        self.fake.user_copy(prompt)
        self.fake.user_copy("<<<RT_PROMPT>>>\n" + reply(self.tasks()[0]))
        self.flush()
        self.assertEqual(len(self.fake.writes), 1)
        self.assertFalse(self.store.read_detail(self.mid)["messages"])
        self.assertFalse(self.relay.status()["warning"])

    def test_hash_alone_stops_a_valid_reply_without_prompt_sentinel(self):
        self.start()
        self.flush()
        text = reply(self.tasks()[0])
        self.relay.self_written_sha256 = hashlib.sha256(text.encode()).hexdigest()
        self.fake.user_copy(text)
        self.assertFalse(self.flush()["warning"])
        self.assertEqual(self.fake.reads, 1)
        self.assertFalse(self.store.read_detail(self.mid)["messages"])

    def test_fallback_with_earlier_rowid_cannot_preempt_active_web_seat(self):
        self.start(("web_chatgpt", "web_gemini"))
        work, web = self.tasks()
        self.store.fallback_web(work["task_id"], expected_state_version=self.store.state_version(self.mid),
                                request_id="fallback")
        self.assertEqual(self.flush()["active_task_id"], web["task_id"])
        self.assertEqual(len(self.fake.writes), 1)
        self.fake.user_copy(reply(web))
        self.assertEqual(self.flush()["active_task_id"], work["task_id"])
        self.assertIn(work["task_id"], self.fake.writes[-1])

    def test_resume_preserves_user_copy(self):
        self.check_restart(False)

    def test_paused_restart_preserves_user_copy(self):
        self.check_restart(True)

    def check_restart(self, pause):
        self.start()
        if pause:
            self.engine.pause(self.mid, request_id="pause")
        self.engine.stop()
        self.fake.user_copy("保留本次复制", post=False)
        before = self.fake.formats.copy()
        engine = RoundtableEngine(None, self.store, poll_interval_s=.03,
            clipboard_relay_factory=lambda e: clip.ClipboardRelay(e, backend=self.fake))
        self.addCleanup(engine.stop)
        self.assertTrue(engine.start())
        if pause:
            engine.resume(self.mid, request_id="resume")
        wait_until(lambda: engine.clipboard_relay and engine.clipboard_relay.status()["active_task_id"])
        relay = engine.clipboard_relay
        relay.configure(enabled=True, meeting_id=self.mid)
        self.assertEqual(self.fake.formats, before)
        relay.configure(refill=True)
        self.assertEqual(len(self.fake.writes), 2)

    def test_cancelled_queue_entry_cannot_complete_the_next_command(self):
        self.start()
        self.flush()
        post = self.fake.post
        delayed = []
        with patch.object(clip, "_CONTROL_TIMEOUT", .1), patch.object(self.fake, "post", delayed.append):
            with self.assertRaises(HubError):
                self.relay.configure(refill=True)
        self.assertEqual(delayed, [clip._CONFIGURE])
        post(delayed[0])
        self.assertFalse(self.relay.configure(enabled=False)["enabled"])
        self.assertEqual(len(self.fake.writes), 1)

    def test_timed_out_refill_cannot_overwrite_after_unlock(self):
        self.start()
        self.flush()
        release = threading.Event()
        self.fake.failures = 1
        self.fake.on_retry = lambda: release.wait(2)
        try:
            with patch.object(clip, "_CONTROL_TIMEOUT", .1), self.assertRaises(HubError):
                self.relay.configure(refill=True)
        finally:
            release.set()
        self.flush()
        self.assertEqual(len(self.fake.writes), 1)
        self.relay.configure(refill=True)
        self.assertEqual(len(self.fake.writes), 2)

    def test_refill_wait_must_not_replace_new_user_copy(self):
        self.start()
        self.fake.failures = 1
        self.fake.on_retry = lambda: self.fake.user_copy("重填等待时的新复制", post=False)
        self.assertTrue(self.relay.configure(refill=True)["warning"])
        self.assertEqual(len(self.fake.writes), 1)
        self.assertFalse(self.relay.configure(refill=True)["warning"])
        self.assertEqual(len(self.fake.writes), 2)

    def test_pause_during_open_or_after_close_cannot_ack_stale_prompt(self):
        self.start()
        self.flush()
        self.fake.failures = 1
        self.fake.on_retry = lambda: self.engine.pause(self.mid, request_id="pause")
        self.engine.host_interject(self.mid, text="更新", request_id="edit")
        self.flush()
        self.assertEqual(len(self.fake.writes), 1)
        self.assertEqual(self.tasks()[0]["stale"], 1)
        self.fake.after_close = lambda: self.engine.pause(self.mid, request_id="again")
        self.engine.resume(self.mid, request_id="resume")
        self.flush()
        self.assertEqual(len(self.fake.writes), 2)
        self.assertEqual(self.tasks()[0]["stale"], 1)

    def test_delete_icon_retries_and_keeps_failure_visible(self):
        backend = clip.Win32Backend()
        backend._icon = clip._Icon()
        backend._added = True
        with patch.object(backend, "_shell", side_effect=[False, False, True], create=True) as shell:
            backend.remove_icon()
            self.assertEqual(shell.call_count, 3)
            self.assertFalse(backend._added)
        backend._added = True
        with patch.object(backend, "_shell", return_value=False, create=True) as shell, self.assertLogs(level="WARNING"):
            backend.remove_icon()
            self.assertEqual(shell.call_count, 3)
            self.assertTrue(backend._added)

    def test_second_reply_arrives_first_without_advancing_prompt(self):
        self.store.set_seat_mode("web_chatgpt", "web_relay")
        self.start(("web_gemini", "web_chatgpt"))
        first, second = self.tasks()
        self.fake.user_copy(reply(second, "后排先答"))
        self.assertEqual(self.flush()["active_task_id"], first["task_id"])
        self.assertEqual(self.tasks(), [first])
        self.assertEqual(len(self.fake.writes), 1)
        for text in ("后排先答", "另一份正文"):
            self.fake.user_copy(reply(second, text))
            self.flush()
        self.fake.user_copy(reply(first, "队首后答"))
        self.flush()
        messages = self.store.read_detail(self.mid)["messages"]
        self.assertEqual([(m["seat_id"], m["full_text"]) for m in messages],
                         [(second["seat_id"], "后排先答"), (first["seat_id"], "队首后答")])
        self.assertEqual(self.tasks()[0]["round_no"], 2)

    def test_explicit_copy_of_gemini_selects_its_reply_and_advances(self):
        self.store.set_seat_mode("web_chatgpt", "web_relay")
        self.start(("web_chatgpt", "web_gemini"))
        first, gemini = self.tasks()
        self.assertEqual(gemini["seat_id"], "web_gemini")
        self.fake.user_copy("已从管理台复制 Gemini 提示词")
        from types import SimpleNamespace
        from memhub.web import _write
        _write(SimpleNamespace(roundtable=self.engine), "rt_task_action", gemini["task_id"],
               dict(action="copied", request_id="copied-gemini",
                    expected_epoch=gemini["generation_epoch"], expected_attempt=gemini["attempt_no"],
                    expected_rev=gemini["prompt_rev"]))
        self.assertEqual(self.relay.status()["active_task_id"], gemini["task_id"])
        self.fake.user_copy(reply(gemini, "Gemini 先答"))
        self.assertEqual(self.flush()["active_task_id"], first["task_id"])
        self.assertEqual(self.tasks(), [first])

    def test_finalize_without_named_host_uses_a_meeting_seat(self):
        self.start()
        result = self.store.mark_ready_to_finalize(self.mid, request_id="finish")
        with self.store.read() as db:
            seat = db.execute("SELECT seat_id FROM rt_task WHERE task_id=?", (result["task_id"],)).fetchone()
        self.assertEqual(seat[0], "web_gemini")

    def test_fifo_receipts_and_idempotent_ingest_after_close(self):
        self.store.set_seat_mode("web_chatgpt", "web_relay")
        self.start(("web_gemini", "web_chatgpt"))
        first, second = self.tasks()
        self.assertIn(first["task_id"], self.fake.writes[0])
        for text in ("<<<RT_REPLY>>>\nSUMMARY: 无回执", reply(dict(first, prompt_rev=0))):
            self.fake.user_copy(text)
            self.assertTrue(self.flush()["warning"])
        self.assertFalse(self.store.read_detail(self.mid)["messages"])
        sent = reply(first)
        ingest = self.engine.ingest_web_reply

        def checked(mid, **kwargs):
            assert not self.fake.opened
            return ingest(mid, **kwargs)

        with patch.object(self.engine, "ingest_web_reply", side_effect=checked) as call:
            self.fake.user_copy(sent)
            self.assertEqual(self.flush()["active_task_id"], second["task_id"])
            options = call.call_args.kwargs
            self.assertTrue(options["require_active"])
            digest = hashlib.sha256(sent.encode()).hexdigest()[:12]
            self.assertEqual(options["request_id"], f"clip-{first['task_id']}-0-1-1-{digest}")
            ingest(self.mid, **options)
        self.assertIn(second["task_id"], self.fake.writes[1])
        self.fake.user_copy(sent)
        self.flush()
        self.assertEqual(len(self.store.read_detail(self.mid)["messages"]), 1)
        self.engine.skip_task(second["task_id"], request_id="skip")
        # 迟到的重复回执不等于本次消费了用户复制的内容，换轮后仍须手动重填。
        self.assertTrue(self.flush()["warning"])
        self.assertEqual(len(self.fake.writes), 2)
        self.relay.configure(refill=True)
        self.assertEqual(len(self.fake.writes), 3)
        self.assertIn(self.tasks()[0]["task_id"], self.fake.writes[-1])

    def test_refresh_rechecks_owner_and_sequence_under_lock_and_allows_refill(self):
        self.start()
        self.flush()
        self.fake.failures = 1
        self.fake.on_retry = lambda: self.fake.user_copy("用户刚复制的内容", post=False)
        self.engine.host_interject(self.mid, text="第一次变更", request_id="first")
        wait_until(lambda: self.relay.status()["warning"])
        self.assertEqual(len(self.fake.writes), 1)
        self.assertIn("重填剪贴板", self.relay.status()["message"])
        self.assertEqual(self.tasks()[0]["stale"], 1)
        self.fake.user_copy(reply(self.tasks()[0]))
        self.assertTrue(self.flush()["warning"])
        self.assertEqual(len(self.store.read_detail(self.mid)["messages"]), 1)
        self.relay.configure(refill=True, meeting_id=self.mid)
        self.assertIn("第一次变更", self.fake.writes[-1])
        self.assertEqual(self.tasks()[0]["stale"], 0)
        self.fake.owner_id = 777  # 即使序列号未变也不能覆写。
        self.engine.host_interject(self.mid, text="第二次变更", request_id="second")
        self.assertTrue(self.flush()["warning"])
        self.assertEqual(len(self.fake.writes), 2)
        self.assertEqual(self.tasks()[0]["stale"], 1)

    def test_switch_preserves_new_copy_between_reply_and_next_prompt(self):
        self.store.set_seat_mode("web_chatgpt", "web_relay")
        self.start(("web_gemini", "web_chatgpt"))
        first, second = self.tasks()
        self.fake.after_close = lambda: self.fake.user_copy("用户刚复制的文档", post=False)
        self.fake.user_copy(reply(first))
        state = self.flush()
        self.assertEqual(state["active_task_id"], second["task_id"])
        self.assertTrue(state["warning"])
        self.assertEqual(len(self.fake.writes), 1)
        self.relay.configure(refill=True)
        self.assertIn(second["task_id"], self.fake.writes[-1])

    def test_switch_during_open_invalidates_old_prompt(self):
        self.start()
        other = self.store.create_meeting(title="切换", topic="新会", request_id="other",
                                          seat_ids=["web_gemini"], enable_round_gate=False)["meeting_id"]
        switching = threading.Thread(target=self.relay.configure, kwargs=dict(enabled=True, meeting_id=other))
        posted = threading.Event()
        post = self.fake.post

        def enqueue(message):
            post(message)
            if message == clip._CONFIGURE:
                posted.set()

        with patch.object(self.fake, "post", enqueue):
            self.fake.failures = 1
            self.fake.on_retry = lambda: (switching.start(), posted.wait(2))
            self.engine.host_interject(self.mid, text="旧会插话", request_id="edit")
            self.assertTrue(posted.wait(3))
            switching.join(5)
        self.assertEqual(self.relay.meeting_id, other)
        self.assertIn("新会", self.fake.writes[-1])
        self.assertFalse(any("旧会插话" in text for text in self.fake.writes))

    def test_conditional_mark_cannot_ack_newer_host_revision(self):
        self.start()
        self.flush()
        calls = []
        mark = self.engine.mark_copied

        def checked(tid, **kw):
            assert not self.fake.opened
            calls.append((kw["expected_rev"], self.tasks()[0]["stale"]))
            return mark(tid, **kw)

        def interrupt():
            self.engine.host_interject(self.mid, text="第二次插话", request_id="second")

        self.fake.after_close = interrupt
        with patch.object(self.engine, "mark_copied", side_effect=checked):
            self.engine.host_interject(self.mid, text="第一次插话", request_id="first")
            wait_until(lambda: len(calls) >= 2 and self.tasks()[0]["stale"] == 0)
        self.assertEqual(calls, [(2, 1), (3, 1)])
        self.assertIn("第二次插话", self.fake.writes[-1])
        self.assertFalse(self.fake.opened)

    def test_late_event_cannot_enter_after_pause(self):
        self.start()
        self.flush()
        self.fake.after_close = lambda: self.engine.pause(self.mid, request_id="pause")
        self.fake.user_copy(reply(self.tasks()[0]))
        state = self.flush()
        self.assertFalse(self.fake.listening)
        self.assertIsNone(state["active_task_id"])
        self.assertFalse(self.store.read_detail(self.mid)["messages"])
        self.engine.resume(self.mid, request_id="resume")
        wait_until(lambda: self.fake.listening)
        self.engine.cancel(self.mid, request_id="cancel")
        wait_until(lambda: not self.fake.listening)
        self.assertIsNone(self.relay.status()["active_task_id"])

    def test_pause_then_interject_does_not_override_a_new_user_copy(self):
        self.start()
        self.engine.pause(self.mid, request_id="pause")
        wait_until(lambda: not self.fake.listening)
        self.fake.user_copy("工作中的其他内容", post=False)
        self.engine.host_interject(self.mid, request_id="note", text="插话")
        self.engine.resume(self.mid, request_id="resume")
        self.assertTrue(self.flush()["warning"])
        self.assertEqual(len(self.fake.writes), 1)
        self.assertEqual(self.tasks()[0]["stale"], 1)

    def test_unready_fallback_does_not_start_listener(self):
        self.store.upsert_seat(dict(seat_id="extra", adapter_type="mcp_agent", display_name="另一个窗口"))
        self.start(("web_chatgpt", "extra"))
        first, other = self.tasks()
        self.store.fallback_web(first["task_id"], request_id="switch", expected_state_version=1)
        self.assertIsNone(self.relay.status()["active_task_id"])
        self.assertFalse(self.fake.listening)
        self.assertFalse(self.fake.writes)
        self.engine.skip_task(other["task_id"], request_id="skip")
        wait_until(lambda: self.fake.listening and self.fake.writes)
        self.assertIn(first["task_id"] + "#0.2.2", self.fake.writes[0])

    def test_protected_large_nontext_and_unrelated_data_never_logged(self):
        self.start()
        self.flush()
        before = self.store.state_version(self.mid)
        secret = "ordinary-text-should-not-appear"
        with self.assertNoLogs(level=logging.DEBUG):
            for text, protected in ((None, False), (secret, True), ("x" * 262144, False)):
                self.fake.user_copy(text, protected=protected)
                self.flush()
            self.assertEqual(self.fake.reads, 0)
            for text in (secret, "prefix" + reply(self.tasks()[0]), "a" * 200 + "\n" + reply(self.tasks()[0])):
                self.fake.user_copy(text)
                self.flush()
            self.assertFalse(self.relay.status()["warning"])
            with patch.object(self.fake, "read_text", side_effect=ValueError(secret)):
                self.fake.user_copy(secret)
                self.assertTrue(self.flush()["warning"])
        self.assertFalse(self.fake.opened)
        self.assertNotIn(secret, repr(self.relay.status()) + repr(self.fake.notices))
        self.assertEqual(before, self.store.state_version(self.mid))
        with self.store.read() as db:
            self.assertNotIn(secret, "\n".join(db.iterdump()))

    def test_busy_clipboard_and_partial_format_failure_do_not_ack(self):
        self.fake.failures = 5
        state = self.start()
        self.assertTrue(state["warning"])
        self.assertEqual(self.fake.opens, 5)
        self.assertFalse(self.fake.writes)
        self.engine.host_interject(self.mid, text="新要求", request_id="host")
        self.flush()
        with patch.object(self.fake, "set_data", side_effect=OSError):
            self.assertTrue(self.relay.configure(refill=True)["warning"])
        self.assertFalse(self.fake.opened)
        self.assertFalse(self.fake.writes)
        self.assertEqual(self.tasks()[0]["stale"], 1)
        self.assertFalse(self.relay.configure(refill=True)["warning"])
        self.assertEqual(self.tasks()[0]["stale"], 0)

    def test_utf16_title_and_body_do_not_split_pairs(self):
        for limit in (63, 255):
            prefix = "中" * (limit - 1)
            self.assertEqual(clip._utf16_limit(prefix + "🌙", limit), prefix)
            self.assertEqual(clip._utf16_limit(prefix[:-1] + "🌙尾", limit), prefix[:-1] + "🌙")

    def test_win32_message_pump_and_balloon_flags_with_injected_dlls(self):
        # 用 Python 函数代替所有 DLL 导出，既验证实际 ctypes 结构和字段，又不接触桌面。
        calls, icons = [], []

        class DLL:
            def __getattr__(self, name):
                def invoke(*args):
                    calls.append((name, args))
                    if name == "GetMessageW":
                        msg = args[0]._obj
                        msg.hWnd = 42
                        msg.message = clip.WM_CLIPBOARDUPDATE
                    if name == "Shell_NotifyIconW":
                        icon = args[1]._obj
                        icons.append((args[0], icon.hWnd, icon.uFlags, icon.dwInfoFlags,
                                      icon.szInfoTitle, icon.szInfo))
                    return 42
                return invoke

        with patch.object(clip.c, "WinDLL", return_value=DLL()):
            self.assertIn("hWnd", dict(clip.w.MSG._fields_))
            backend = clip.Win32Backend()
            backend.create()
            backend.listen(True)
            self.assertEqual(backend.receive(), clip.WM_CLIPBOARDUPDATE)
            backend.balloon("甲" * 62 + "🌙", "乙" * 254 + "🌙")
            backend.post(clip.WM_CLOSE)
            backend.listen(False)
            backend.remove_icon()
            backend.destroy()
            backend.quit()
        self.assertEqual(icons[1], (1, 42, 0x10, 0x90, "甲" * 62, "乙" * 254))
        self.assertEqual([i[0] for i in icons], [0, 1, 2])
        self.assertIn(("AddClipboardFormatListener", (42,)), calls)
        self.assertIn(("PostMessageW", (42, clip.WM_CLOSE, 0, 0)), calls)
        self.assertEqual([name for name, args in calls[-4:]],
                         ["RemoveClipboardFormatListener", "Shell_NotifyIconW", "DestroyWindow", "PostQuitMessage"])

    def test_shutdown_removes_listener_and_tray_on_owner_thread(self):
        self.start()
        self.engine.stop()
        self.assertFalse(self.relay.is_alive())
        self.assertEqual([e[0] for e in self.fake.events], ["create", "listen", "unlisten", "delete", "destroy", "quit"])
        self.assertEqual(len({e[1] for e in self.fake.events}), 1)
        self.assertNotEqual(self.fake.events[0][1], threading.get_ident())
        self.assertFalse(self.engine.is_leader)
