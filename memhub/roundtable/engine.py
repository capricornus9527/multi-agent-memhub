"""只有 Web 进程调用 start。MCP 复用同一批业务入口，不启动巡检。"""
import json
import logging
import threading
from time import monotonic

from ..models import invalid
from .adapters import get_adapter
from .protocol import build_context_snapshot, parse_reply
from .store import EngineLease


class RoundtableEngine:
    def __init__(self, hub, store, *, adapter_factory=None, poll_interval_s=1.0, shutdown_grace_s=2.0,
                 stop_event=None):
        self.hub = hub
        self.store = store
        self.factory = adapter_factory or get_adapter
        self.interval = poll_interval_s
        self.grace = shutdown_grace_s
        self.lease = EngineLease(store.directory / "roundtable_engine.lock")
        self._stop = stop_event or threading.Event()
        self._guard = threading.Lock()
        self._workers = {}
        self._scheduler = None

    @property
    def is_leader(self):
        return self.lease.is_leader

    def start(self, *, wait_for_database=False):
        if self._scheduler:
            return self.is_leader
        self._stop.clear()
        # 普通管理台冷启动有零落盘约束。在首次建库前只观察文件是否出现。
        lazy = wait_for_database and not self.store.path.exists()
        if not lazy and not self._elect():
            return False
        self._scheduler = threading.Thread(target=self._loop, name="Roundtable-scheduler", daemon=True)
        try:
            self._scheduler.start()
        except BaseException:
            self._scheduler = None
            self.lease.release()
            raise
        return self.is_leader

    def _elect(self):
        if not self.lease.try_acquire():
            return False
        try:
            self.store.mark_orphaned_running_interrupted()
        except BaseException:
            self.lease.release()
            raise
        return True

    def _loop(self):
        while not self._stop.is_set():
            try:
                if not self.is_leader and self.store.path.exists() and not self._elect():
                    return  # 已有 Leader，Follower 不扫描也不派单。
                if self.is_leader:
                    self._dispatch()
            except Exception:
                logging.exception("圆桌巡检失败，下个周期重试")
            self._stop.wait(self.interval)

    def _dispatch(self):
        with self._guard:
            running, pending = self.store.scheduler_state()
            self._signal_cancelled(running)
            # 回写连接暂时不可用时线程已退出。只回收缺少本机执行者的确切尝试。
            for key in running - self._workers.keys():
                self.store.interrupt_attempt(*key)
        while pending and not self._stop.is_set():
            with self._guard:
                if self._stop.is_set() or len(self._workers) >= 8:
                    return
                task = self.store.claim_next_pending_auto_task()
                if not task:
                    return
                key = (task["task_id"], task["generation_epoch"], task["attempt_no"])
                cancel = threading.Event()
                worker = threading.Thread(target=self._run, args=(key, task, cancel),
                                          name=f"Roundtable-{task['seat_id']}", daemon=True)
                self._workers[key] = (worker, cancel)
                worker.start()

    def _run(self, key, task, cancel):
        task_id, epoch, attempt = key
        token = dict(generation_epoch=epoch, attempt_no=attempt)
        try:
            try:
                seat, meeting = task["seat"], task["meeting"]
                adapter = self.factory(seat["adapter_type"], self.store.root, json.loads(seat["config_json"]))
                response = adapter.run_turn(prompt=task["prompt_text"], effort=meeting["effort"], cancel_event=cancel)
                seats = {s["seat_id"]: s for s in json.loads(meeting["participants_snapshot_json"])}
                reply = parse_reply(response.raw_text, expected_task_id=task_id, known_seats=seats)
            except Exception as exc:
                if not cancel.is_set():
                    self.store.fail_task(task_id, **token, error_text=str(exc))
            else:
                if not cancel.is_set():
                    self.store.complete_task_with_message(task_id, **token, reply=reply)
        finally:
            with self._guard:
                self._workers.pop(key, None)

    def _signal_cancelled(self, running):
        for key, (_, cancel) in self._workers.items():
            if key not in running:
                cancel.set()

    def _cancel_obsolete(self):
        if self.is_leader:
            with self._guard:
                running, _ = self.store.scheduler_state()
                self._signal_cancelled(running)

    def stop(self):
        self._stop.set()
        if self._scheduler:
            self._scheduler.join()
            self._scheduler = None
        if not self.is_leader:
            return
        with self._guard:
            workers = list(self._workers.values())
        deadline = monotonic() + self.grace
        for worker, _ in workers:
            worker.join(max(0, deadline - monotonic()))
        for worker, cancel in workers:
            if worker.is_alive():
                cancel.set()
        # 已发出取消，允许适配器回收进程句柄。异常挂起的第三方线程没有写回权限。
        deadline = monotonic() + 1
        for worker, _ in workers:
            worker.join(max(0, deadline - monotonic()))
        try:
            self.store.mark_orphaned_running_interrupted()
        finally:
            self.lease.release()

    def wait_for_update(self, meeting_id, *, after_state_version, wait_s):
        if type(wait_s) not in (float, int) or not 0 <= wait_s <= 30:
            invalid("wait_s 应在 0..30 秒之间")
        deadline = monotonic() + wait_s
        while True:
            version = self.store.state_version(meeting_id)
            left = deadline - monotonic()
            if version != after_state_version or left <= 0 or self._stop.is_set():
                return self.store.get_meeting(meeting_id)
            self._stop.wait(min(1, left))

    def create_meeting(self, *, title, topic, seat_ids, request_id, scope=None, effort="balanced", max_rounds=5):
        context, seq = build_context_snapshot(self.hub, scope)
        return self.store.create_meeting(title=title, topic=topic, seat_ids=seat_ids, scope=scope, effort=effort,
                                         max_rounds=max_rounds, context_snapshot=context, source_change_seq=seq,
                                         request_id=request_id)

    def ingest_web_reply(self, meeting_id, **kwargs):
        return self.store.ingest_web_reply(meeting_id, **kwargs)

    def submit_mcp_reply(self, task_id, **kwargs):
        return self.store.submit_mcp_reply(task_id, **kwargs)

    def host_interject(self, meeting_id, **kwargs):
        return self.store.append_host_interject(meeting_id, **kwargs)

    def pause(self, meeting_id, **kwargs):
        return self.store.pause_meeting(meeting_id, **kwargs)

    def resume(self, meeting_id, **kwargs):
        return self.store.resume_meeting(meeting_id, **kwargs)

    def cancel(self, meeting_id, **kwargs):
        result = self.store.cancel_meeting(meeting_id, **kwargs)
        self._cancel_obsolete()
        return result

    def skip_task(self, task_id, **kwargs):
        result = self.store.skip_task(task_id, **kwargs)
        self._cancel_obsolete()
        return result

    def mark_copied(self, task_id, **kwargs):
        return self.store.mark_copied(task_id, **kwargs)

    def retry_task(self, task_id, **kwargs):
        return self.store.retry_task(task_id, **kwargs)

    def add_rounds(self, meeting_id, **kwargs):
        return self.store.add_rounds(meeting_id, **kwargs)

    def request_claude_review(self, meeting_id, **kwargs):
        return self.store.request_claude_review(meeting_id, **kwargs)

    def mark_ready_to_finalize(self, meeting_id, **kwargs):
        result = self.store.mark_ready_to_finalize(meeting_id, **kwargs)
        self._cancel_obsolete()
        return result

    def save_finalize_plan(self, meeting_id, **kwargs):
        return self.store.save_finalize_plan(meeting_id, **kwargs)

    def finalize(self, meeting_id, **kwargs):
        return self.store.finalize_meeting(meeting_id, **kwargs)

    def archive(self, meeting_id, **kwargs):
        return self.store.archive_meeting(meeting_id, **kwargs)
