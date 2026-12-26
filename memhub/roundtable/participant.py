"""独立参会连接。受信宿主提供的连接和账号标识不接受工具参数覆盖。"""
from hashlib import sha256
import hmac
import os
import re
import secrets
from time import time
import uuid

from ..config import data_path
from ..coordination import read_state, save_state
from ..db import file_lock
from ..models import HubError, compact, invalid, line
from .store import RoundtableStore, _meeting, _participants

_SEAT = "web_chatgpt"


def _identity(hub):
    ids = [os.getenv(key) for key in ("MEMHUB_WORK_CONNECTION_ID", "MEMHUB_WORK_ACCOUNT_ID")]
    device = hub.local_state.read_readonly().get("device_id")
    if not all(isinstance(v, str) and v.strip() for v in (*ids, device)):
        raise HubError("FORBIDDEN", "缺少可核验的本机连接、个人账号或设备，请使用手动参会")
    return sha256(compact([device, *ids]).encode()).hexdigest()


def _path(hub):
    return data_path(hub.db.directory, "session_grants.json")


def authorize(hub, operation, meeting_id, *, confirm=False, minutes=120):
    if confirm is not True or operation not in ("invite", "revoke"):
        invalid("参会授权变更须在本机明确确认")
    meeting_id = line(meeting_id, "meeting_id")
    if not re.fullmatch(r"[0-9a-f]{32}", meeting_id):
        invalid("会议标识格式不正确")
    path = _path(hub)
    with file_lock(path.with_suffix(".lock")):
        grants = read_state(path) or {}
        if operation == "revoke":
            grants.pop(meeting_id, None)
        else:
            if type(minutes) is not int or not 1 <= minutes <= 1440:
                invalid("请指定 1 到 1440 分钟的参会期限")
            store = RoundtableStore(hub.runtime)
            with store.read() as db:
                meeting = _meeting(db, meeting_id, mutable=True)
                seat = _participants(meeting).get(_SEAT)
                if not seat or seat["adapter_type"] != "mcp_agent":
                    invalid("该会议未邀请 Work 窗口席位")
            grants[meeting_id] = dict(owner=_identity(hub), expires=time() + minutes * 60,
                                      issued=uuid.uuid4().hex)
        save_state(path, grants)
    return dict(meeting_id=meeting_id, invited=operation == "invite")


class Participant:
    def __init__(self, hub):
        self.hub = hub
        self.store = RoundtableStore(hub.runtime)
        self.owner = _identity(hub)
        self.key = secrets.token_bytes(32)

    def _grant(self, meeting_id):
        entry = (read_state(_path(self.hub)) or {}).get(meeting_id)
        if (not isinstance(entry, dict) or entry.get("owner") != self.owner or self.owner != _identity(self.hub)
                or type(entry.get("expires")) not in (float, int) or entry["expires"] <= time()):
            raise HubError("FORBIDDEN", "未获本场参会许可或许可已失效")
        return entry

    def _task(self, mid):
        with self.store.read() as db:
            meeting = _meeting(db, mid)
            if meeting["status"] in ("finalized", "archived") or meeting["pause_reason"] == "ready_to_finalize":
                raise HubError("FORBIDDEN", "会议已结束")
            if meeting["status"] != "active":
                return None
            rows = db.execute("""SELECT task_id,generation_epoch,attempt_no,prompt_rev FROM rt_task
                WHERE meeting_id=? AND seat_id=? AND round_no=? AND generation_epoch=?
                AND kind='mcp_turn' AND status='waiting_external'""",
                (mid, _SEAT, meeting["current_round"], meeting["generation_epoch"])).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def _permit(self, mid, grant, task):
        return hmac.digest(self.key, compact([mid, _SEAT, grant, task]).encode(), "sha256").hex()

    def work_read(self, meeting_id):
        with file_lock(_path(self.hub).with_suffix(".lock")):
            grant = self._grant(meeting_id)
            task = self._task(meeting_id)
            if not task:
                return dict(status="waiting")
            detail = self.store.read_detail(meeting_id, for_task_id=task["task_id"], for_seat_id=_SEAT,
                                            readonly=True)
            if self._task(meeting_id) != task or self._grant(meeting_id) != grant:
                raise HubError("VERSION_CONFLICT", "任务已变化，请重新领取")
            self.store.touch_mcp_heartbeat(meeting_id, for_task_id=task["task_id"], claim=True)
            return dict(status="ready", round=detail["meeting"]["current_round"],
                        prompt=detail["turn_prompt"], permit=self._permit(meeting_id, grant, task))

    def work_post(self, meeting_id, permit, raw_text):
        with file_lock(_path(self.hub).with_suffix(".lock")):
            grant = self._grant(meeting_id)
            task = self._task(meeting_id)
            if not task or not hmac.compare_digest(self._permit(meeting_id, grant, task), permit):
                raise HubError("VERSION_CONFLICT", "任务或连接已变化，请重新领取")
            result = self.store.submit_mcp_reply(
                **task, raw_text=raw_text, request_id="work-" + sha256(permit.encode()).hexdigest(),
                invitation=dict(meeting_id=meeting_id, seat_id=_SEAT, expires=grant["expires"]))
            return dict(status="accepted", msg_id=result["msg_id"])
