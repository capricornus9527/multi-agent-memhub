"""只有 Web 进程调用 start。MCP 复用同一批业务入口，不启动巡检。"""
import json
import logging
import threading
from time import monotonic

from ..models import HubError, invalid, line
from .adapters import get_adapter
from .protocol import build_context_snapshot, local_workspace, parse_gate_reply, parse_reply
from .store import EngineLease, context_revision


class RoundtableEngine:
    def __init__(self, hub, store, *, adapter_factory=None, poll_interval_s=1.0, shutdown_grace_s=2.0,
                 stop_event=None, clipboard_relay_factory=None):
        self.hub = hub
        self.store = store
        self.factory = adapter_factory or get_adapter
        self.interval = poll_interval_s
        self.grace = shutdown_grace_s
        self.lease = EngineLease(store.runtime)
        self._stop = stop_event or threading.Event()
        self._deadline = None
        self._guard = threading.Lock()
        self._workers = {}
        self._scheduler = None
        self.clipboard_relay = None
        self._relay_factory = clipboard_relay_factory
        self._relay_state = None
        self._relay_lock = threading.Lock()
        self._release_lock = threading.Lock()

    @property
    def is_leader(self):
        return self.lease.is_leader

    def attach_clipboard_relay(self, relay):
        """仅 Leader 挂载。relay.notify() 只唤醒监听线程，stop() 负责请求退出。"""
        with self._relay_lock:
            if not self.is_leader or self._stop.is_set():
                raise HubError("INVALID_STATE", "请在主管理台开启剪贴板接力")
            if self.clipboard_relay is not None and self.clipboard_relay is not relay:
                raise HubError("INVALID_STATE", "已挂载剪贴板接力")
            self.clipboard_relay = relay
            self._relay_state = None

    def _notify_relay(self, result=None, *, select=False):
        """建会和巡检时选择默认会议，监听线程回调只发通知，不等待自身。"""
        relay = self.clipboard_relay
        if relay is None or self._stop.is_set():
            return result
        try:
            if (select or result is None) and hasattr(relay, "enable_default"):
                relay.enable_default()
            mid = getattr(relay, "meeting_id", None)
            if result is None:
                if not mid:
                    self._relay_state = None
                    return
                state = (mid, self.store.state_version(mid))
            elif "meeting_id" in result and (not mid or mid == result["meeting_id"]):
                state = (result["meeting_id"], result["state_version"])
            else:
                return result
            with self._relay_lock:
                if not self._stop.is_set() and relay is self.clipboard_relay and state != self._relay_state:
                    relay.notify()
                    self._relay_state = state
        except Exception:
            # 业务已经提交。接力异常不能改写结果，也不记录异常中可能包含的剪贴板内容。
            logging.warning("剪贴板接力通知失败")
        return result

    def _release_lease(self):
        # 监听线程可能正在完成入群并回调通知。等待它退出时不能占用通知锁。
        with self._release_lock:
            with self._relay_lock:
                relay = self.clipboard_relay
                if relay is None:
                    self.lease.release()
                    return
                self._stop.set()
            stopped = relay.stop()
            if stopped is not False and hasattr(relay, "join"):
                relay.join()
            if stopped is False or (hasattr(relay, "is_alive") and relay.is_alive()):
                raise HubError("INVALID_STATE", "剪贴板监听尚未退出，保留主管理台租约")
            self.clipboard_relay = None
            self._relay_state = None
            self.lease.release()

    def start(self, *, wait_for_database=False):
        if self._scheduler and self._scheduler.is_alive():
            return self.is_leader
        self._stop.clear()
        self._deadline = None
        # 普通管理台冷启动有零落盘约束。在首次建库前只观察文件是否出现。
        lazy = wait_for_database and not self.store.path.exists()
        if not lazy and not self._elect():
            return False
        self._scheduler = threading.Thread(target=self._loop, name="Roundtable-scheduler", daemon=True)
        try:
            self._scheduler.start()
        except BaseException:
            self._scheduler = None
            self._release_lease()
            raise
        return self.is_leader

    def _elect(self):
        if not self.lease.try_acquire():
            return False
        if self._stop.is_set():
            self._release_lease()
            return False
        try:
            self.store.mark_orphaned_running_interrupted()
            if self._relay_factory is not None:
                self.attach_clipboard_relay(self._relay_factory(self))
        except BaseException:
            self._release_lease()
            raise
        return True

    def _loop(self):
        while not self._stop.is_set():
            try:
                if not self.is_leader and self.store.path.exists() and not self._elect():
                    return  # 已有 Leader，Follower 不扫描也不派单。
                if self.is_leader:
                    self._dispatch()
                    self._notify_relay()
            except Exception:
                logging.exception("圆桌巡检失败，下个周期重试")
            self._stop.wait(self.interval)
        self.request_stop()

    def _dispatch(self):
        running, pending = self.store.scheduler_state()
        if self._stop.is_set():
            return
        with self._guard:
            self._signal_cancelled(running)
            orphaned = running - self._workers.keys()
        for key in orphaned:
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
            with self._guard:
                self._workers[key] = (worker, cancel)
            try:
                if self._stop.is_set():
                    return
                worker.start()
            finally:
                if worker.ident is None:
                    with self._guard:
                        self._workers.pop(key, None)
                    self.store.interrupt_attempt(*key)

    def _run(self, key, task, cancel):
        task_id, epoch, attempt = key
        token = dict(generation_epoch=epoch, attempt_no=attempt)
        try:
            try:
                # 领取后、登记线程前可能已归档或取消，此时取消信号还找不到本次尝试。
                if cancel.is_set() or key not in self.store.scheduler_state()[0]:
                    return
                seat, meeting = task["seat"], task["meeting"]
                config = json.loads(seat["config_json"])
                adapter = self.factory(seat["adapter_type"], self.store.runtime, config)
                if self.factory is get_adapter:
                    # 适配器可能等待本机 CLI 串行锁或探测。实际调用前再审查冻结材料。
                    adapter.before_send = lambda: self.store.check_delivery(meeting)
                else:
                    self.store.check_delivery(meeting)
                if task["kind"] == "round_gate":
                    response = adapter.run_turn(prompt=task["prompt_text"], effort="fast",
                                                workspace_dir=None, cancel_event=cancel)
                    reply = parse_gate_reply(response.raw_text)
                    complete = self.store.complete_gate
                else:
                    options = dict(prompt=task["prompt_text"], effort=meeting["effort"], cancel_event=cancel,
                                   scope=meeting.get("scope"))
                    if workspace := local_workspace(meeting, seat):
                        options["workspace_dir"] = workspace
                    response = adapter.run_turn(**options)
                    seats = {s["seat_id"]: s for s in json.loads(meeting["participants_snapshot_json"])}
                    reply = parse_reply(response.raw_text, expected_task_id=task_id, known_seats=seats)
                    complete = self.store.complete_task_with_message
            except Exception as exc:
                if not cancel.is_set():
                    self._notify_relay(self.store.fail_task(task_id, **token, error_text=str(exc)))
            else:
                if not cancel.is_set():
                    self._notify_relay(complete(task_id, **token, reply=reply))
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

    def request_stop(self):
        if self._deadline is None:
            self._deadline = monotonic() + self.grace
        self._stop.set()

    def stop(self):
        self.request_stop()
        try:
            if self._scheduler and self._scheduler.ident is not None:
                self._scheduler.join(max(0, self._deadline - monotonic()))
            if not self.is_leader:
                return
            with self._guard:
                workers = list(self._workers.values())
            for worker, _ in workers:
                if worker.ident is not None:
                    worker.join(max(0, self._deadline - monotonic()))
            for worker, cancel in workers:
                if worker.ident is None or worker.is_alive():
                    cancel.set()
            self.store.mark_orphaned_running_interrupted()
        finally:
            self._release_lease()

    def wait_for_update(self, meeting_id, *, after_state_version, wait_s, heartbeat=True):
        if type(wait_s) not in (float, int) or not 0 <= wait_s <= 30:
            invalid("wait_s 应在 0..30 秒之间")
        started = monotonic()
        deadline = started + wait_s
        # MCP 入口在开始等待时已续租。引擎内只更新会议在线时间，不重新认领任务。
        next_heartbeat = started + 5
        while True:
            version = self.store.state_version(meeting_id)
            current = monotonic()
            left = deadline - current
            if version != after_state_version or left <= 0 or self._stop.is_set():
                return self.store.get_meeting(meeting_id)
            if heartbeat and current >= next_heartbeat:
                self.store.touch_mcp_heartbeat(meeting_id)
                next_heartbeat = current + 5
            self._stop.wait(min(1, left))

    def preview_context(self, scope=None, *, independent=False):
        if scope is not None:
            scope = line(scope, "scope")
        text, _ = build_context_snapshot(self.hub, scope, independent=independent)
        return dict(markdown=text, revision=context_revision(scope, text))

    def create_meeting(self, *, title, topic, seat_ids, request_id, scope=None, effort="balanced", max_rounds=5,
                       workspace_path=None, enable_round_gate=True, initiator="manual", coordinator=None,
                       gate_seat=None, include_context=True, expected_seat_modes=None, expected_context=None,
                       independent=False):
        if type(include_context) is not bool or type(independent) is not bool:
            invalid("include_context 和 independent 必须是布尔值")
        context, seq = (build_context_snapshot(self.hub, scope, independent=independent)
                        if include_context else ("", 0))
        # 默认启用时保持既有建会请求的幂等摘要。
        options = {} if enable_round_gate is True else {"enable_round_gate": enable_round_gate}
        if initiator != "manual":
            options["initiator"] = initiator
        if not include_context:
            options["include_context"] = False
        if independent:
            options["independent"] = True
        options.update({k: v for k, v in (("coordinator", coordinator), ("gate_seat", gate_seat),
                                          ("expected_context", expected_context),
                                          ("expected_seat_modes", expected_seat_modes)) if v is not None})
        result = self.store.create_meeting(title=title, topic=topic, seat_ids=seat_ids, scope=scope, effort=effort,
                                           max_rounds=max_rounds, context_snapshot=context, source_change_seq=seq,
                                           request_id=request_id, workspace_path=workspace_path, **options)
        return self._notify_relay(result, select=True)

    def ingest_web_reply(self, meeting_id, **kwargs):
        return self._notify_relay(self.store.ingest_web_reply(meeting_id, **kwargs))

    def submit_mcp_reply(self, task_id, **kwargs):
        return self._notify_relay(self.store.submit_mcp_reply(task_id, **kwargs))

    def host_interject(self, meeting_id, **kwargs):
        result = self.store.append_host_interject(meeting_id, **kwargs)
        self._cancel_obsolete()
        return self._notify_relay(result)

    def pause(self, meeting_id, **kwargs):
        return self._notify_relay(self.store.pause_meeting(meeting_id, **kwargs))

    def resume(self, meeting_id, **kwargs):
        return self._notify_relay(self.store.resume_meeting(meeting_id, **kwargs))

    def cancel(self, meeting_id, **kwargs):
        result = self.store.cancel_meeting(meeting_id, **kwargs)
        self._cancel_obsolete()
        return self._notify_relay(result)

    def skip_task(self, task_id, **kwargs):
        result = self.store.skip_task(task_id, **kwargs)
        self._cancel_obsolete()
        return self._notify_relay(result)

    def mark_copied(self, task_id, **kwargs):
        return self._notify_relay(self.store.mark_copied(task_id, **kwargs))

    def retry_task(self, task_id, **kwargs):
        return self._notify_relay(self.store.retry_task(task_id, **kwargs))

    def add_rounds(self, meeting_id, **kwargs):
        return self._notify_relay(self.store.add_rounds(meeting_id, **kwargs))

    def request_claude_review(self, meeting_id, **kwargs):
        return self._notify_relay(self.store.request_claude_review(meeting_id, **kwargs))

    def mark_ready_to_finalize(self, meeting_id, **kwargs):
        result = self.store.mark_ready_to_finalize(meeting_id, **kwargs)
        self._cancel_obsolete()
        return self._notify_relay(result)

    def save_finalize_plan(self, meeting_id, **kwargs):
        return self.store.save_finalize_plan(meeting_id, **kwargs)

    def finalize(self, meeting_id, **kwargs):
        return self.store.finalize_meeting(meeting_id, **kwargs)

    def archive(self, meeting_id, **kwargs):
        result = self.store.archive_meeting(meeting_id, **kwargs)
        self._cancel_obsolete()
        return self._notify_relay(result)
