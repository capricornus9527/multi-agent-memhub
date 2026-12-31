"""独立 WAL、写入幂等与圆桌状态迁移。锁内只处理本库和纯内存计算。"""
from contextlib import closing, contextmanager, nullcontext
from functools import partial, wraps
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from time import time
import uuid

from ..config import WAL_LIMIT, checked_path, data_path, runtime
from ..db import Database, _setup, check_database, file_lock
from ..models import (KINDS, REQUIRED_SLOT, HubError, compact, expiration, flag, invalid,
                      is_uuid4, line, now, validate_body, validate_tags, visibility_value, weight)
from ..receipts import confirmed_mid, lookup, request_digest, reservation as reserved_request
from ..service import Service
from .adapters import validate_adapter_config, validate_workspace_path
from .protocol import (WORK_WARNING, context_sources, build_gate_prompt, build_turn_prompt, parse_reply, reject_prompt,
                       delivery_prompt, local_workspace, redact_discussion, resolve_web_attribution)

ROUNDTABLE_SCHEMA_VERSION = 6

_AVATARS = json.loads((Path(__file__).parents[1] / "web_assets/rt_avatars.json").read_text("utf-8"))
_DEFAULT_NAMES = {s["seat_id"]: s["default_name"] for s in _AVATARS["seats"]}
_STYLES = tuple(s["id"] for s in _AVATARS["styles"])
_HOST_AVATARS = tuple(a["id"] for a in _AVATARS["host"]["avatars"])
_SKINS = {s["seat_id"]: tuple(k["id"] for k in s["skins"]) for s in _AVATARS["seats"] if s["skins"]}

_MEETING_SQL = """
CREATE TABLE {table}(
    meeting_id TEXT PRIMARY KEY, title TEXT NOT NULL, topic TEXT NOT NULL, scope TEXT,
    effort TEXT NOT NULL CHECK(effort IN ('fast','balanced','deep')),
    max_rounds INTEGER NOT NULL CHECK(max_rounds BETWEEN 2 AND 8),
    current_round INTEGER NOT NULL CHECK(current_round BETWEEN 1 AND max_rounds),
    status TEXT NOT NULL CHECK(status IN ('active','paused','finalized','archived')),
    pause_reason TEXT CHECK(pause_reason IN ('manual','consensus','max_rounds','ready_to_finalize',
                                            'need_host','gate_failed','empty_round')),
    state_version INTEGER NOT NULL DEFAULT 1, generation_epoch INTEGER NOT NULL DEFAULT 0,
    last_interject_msg_id INTEGER NOT NULL DEFAULT 0,
    participants_snapshot_json TEXT NOT NULL, context_snapshot TEXT NOT NULL, source_change_seq INTEGER NOT NULL,
    final_summary TEXT, finalize_plan_json TEXT, linked_memory_ids_json TEXT, export_path TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finalized_at TEXT, workspace_path TEXT,
    enable_round_gate INTEGER NOT NULL DEFAULT 1 CHECK(enable_round_gate IN (0,1)),
    gate_questions_json TEXT, dismissed_questions_json TEXT NOT NULL DEFAULT '[]',
    CHECK((status='paused')=(pause_reason IS NOT NULL))
) STRICT"""
_TASK_SQL = """
CREATE TABLE {table}(
    task_id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL REFERENCES rt_meeting, round_no INTEGER NOT NULL,
    seat_id TEXT NOT NULL REFERENCES rt_seat,
    kind TEXT NOT NULL CHECK(kind IN ('auto_turn','web_relay','mcp_turn','claude_review','round_gate','finalize')),
    attempt_no INTEGER NOT NULL DEFAULT 1, generation_epoch INTEGER NOT NULL,
    prompt_rev INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL CHECK(status IN ('pending','running','waiting_external','completed','failed',
                                          'skipped','cancel_requested','cancelled','interrupted')),
    stale INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0,1)), prompt_text TEXT NOT NULL DEFAULT '',
    error_text TEXT, result_msg_id INTEGER REFERENCES rt_message, started_at TEXT, finished_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(meeting_id,round_no,seat_id,kind)
) STRICT"""
_MESSAGE_SQL = """
CREATE TABLE {table}(
    msg_id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_id TEXT NOT NULL REFERENCES rt_meeting,
    task_id TEXT UNIQUE REFERENCES rt_task, round_no INTEGER NOT NULL, seat_id TEXT NOT NULL,
    sender_name TEXT NOT NULL, target_seat_id TEXT, target_label TEXT, summary TEXT NOT NULL, full_text TEXT NOT NULL,
    consensus INTEGER CHECK(consensus IN (0,1)), dissent_note TEXT,
    msg_type TEXT NOT NULL CHECK(msg_type IN ('speech','host_interject','system','error','review','gate_question')),
    created_at TEXT NOT NULL
) STRICT"""
_REBUILD = (
    ("rt_meeting", _MEETING_SQL, """meeting_id,title,topic,scope,effort,max_rounds,current_round,status,
        pause_reason,state_version,generation_epoch,last_interject_msg_id,participants_snapshot_json,
        context_snapshot,source_change_seq,final_summary,finalize_plan_json,linked_memory_ids_json,
        export_path,created_at,updated_at,finalized_at,workspace_path"""),
    ("rt_task", _TASK_SQL, """rowid,task_id,meeting_id,round_no,seat_id,kind,attempt_no,generation_epoch,
        prompt_rev,status,stale,prompt_text,error_text,result_msg_id,started_at,finished_at,created_at,updated_at"""),
    ("rt_message", _MESSAGE_SQL, """msg_id,meeting_id,task_id,round_no,seat_id,sender_name,target_seat_id,
        target_label,summary,full_text,consensus,dissent_note,msg_type,created_at"""),
)
_INDEXES = """
CREATE INDEX rt_pending ON rt_task(status,kind,created_at);
CREATE INDEX rt_history ON rt_message(meeting_id,msg_id);
"""
_PREFS_SQL = """CREATE TABLE IF NOT EXISTS rt_prefs(
    key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL) STRICT"""
_SCHEMA = """
CREATE TABLE rt_seat(
    seat_id TEXT PRIMARY KEY, adapter_type TEXT NOT NULL, display_name TEXT NOT NULL,
    avatar_key TEXT NOT NULL, accent_color TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    is_default_selected INTEGER NOT NULL CHECK(is_default_selected IN (0,1)), config_json TEXT NOT NULL,
    sort_order INTEGER NOT NULL, updated_at TEXT NOT NULL
) STRICT;
CREATE TABLE rt_idempotency(
    request_id TEXT PRIMARY KEY, op TEXT NOT NULL, args_hash TEXT NOT NULL,
    response_json TEXT NOT NULL, created_at TEXT NOT NULL
) STRICT;
"""
_SEATS = (
    ("antigravity", "agy_cli", "Antigravity", "antigravity", "#457bc3", 1, "{}"),
    ("codex", "codex_cli", "Codex", "codex", "#279483", 1, "{}"),
    ("claude", "agy_cli", "Claude", "claude", "#bf694c", 0, compact({"models": {
        "fast": "claude-sonnet-5-5-low", "balanced": "claude-sonnet-5-5-high", "deep": "claude-opus-5-5-medium"}})),
    ("web_chatgpt", "mcp_agent", "ChatGPT", "chatgpt", "#288967", 0, "{}"),
    ("web_gemini", "web_relay", "Gemini", "gemini", "#756ac9", 0, "{}"),
)
_KINDS = {"codex_cli": "auto_turn", "agy_cli": "auto_turn", "openai_compat": "auto_turn",
          "mcp_agent": "mcp_turn", "web_relay": "web_relay"}
GATE_ADAPTERS = ("codex_cli", "agy_cli")
_PENDING = """SELECT t.* FROM rt_task t JOIN rt_meeting m USING(meeting_id)
    WHERE t.status='pending' AND (
        (t.kind IN ('auto_turn','round_gate') AND m.status='active') OR
        (t.kind='claude_review' AND m.status IN ('active','paused') AND m.pause_reason IS NOT 'ready_to_finalize'))
    AND t.round_no=m.current_round AND t.generation_epoch=m.generation_epoch
    ORDER BY t.created_at,t.rowid LIMIT 1"""


class EngineLease:
    def __init__(self, root):
        self.path = data_path(runtime(root).user_root, "data", "roundtable_engine.lock")
        self._lock = None

    @property
    def is_leader(self):
        return self._lock is not None

    def try_acquire(self):
        if self.is_leader:
            return True
        checked_path(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Windows 字节锁会拒绝其他句柄读取被锁字节。预置一字节供只读在线探测。
        try:
            with self.path.open("xb") as f:
                f.write(b"1")
        except FileExistsError:
            pass
        lock = file_lock(self.path, timeout=0)
        try:
            lock.__enter__()
        except HubError as exc:
            if exc.code == "LOCK_TIMEOUT":
                return False
            raise
        self._lock = lock
        return True

    def online(self):
        if self.is_leader:
            return True
        try:
            with checked_path(self.path).open("rb", buffering=0) as f:
                f.read(1)
        except FileNotFoundError:
            return False
        except PermissionError:
            return True
        return False

    def release(self):
        if self._lock:
            lock, self._lock = self._lock, None
            lock.__exit__(None, None, None)


def _receipt(result):
    # 旧回执可能带提示正文或历史提问。回执仅证明动作已完成，不能重新授予材料。
    result.pop("prompt_text", None)
    if "gate_questions_json" in result:
        result["gate_questions_json"] = None
    if "dismissed_questions_json" in result:
        result["dismissed_questions_json"] = "[]"
    return result


def _mutation(method=None, *, prepare=None):
    """把重放检查、业务写入、结果固化放在同一个事务内。快照不是调用方参数。"""
    if method is None:
        return partial(_mutation, prepare=prepare)

    @wraps(method)
    def write(self, *args, request_id, **kwargs):
        rid = line(request_id, "request_id")
        # 未授权时沿用 v4 的建会参数摘要，保证旧请求仍能重放。
        if "workspace_path" in kwargs and kwargs["workspace_path"] in (None, ""):
            del kwargs["workspace_path"]
        payload = {k: v for k, v in kwargs.items() if k not in ("context_snapshot", "source_change_seq")}
        encoded = json.dumps([args, payload], sort_keys=True, allow_nan=False, ensure_ascii=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()

        def replay(db):
            row = db.execute("SELECT * FROM rt_idempotency WHERE request_id=?", (rid,)).fetchone()
            if row:
                if row["op"] != method.__name__ or row["args_hash"] != digest:
                    raise HubError("IDEMPOTENCY_CONFLICT", "request_id 已用于其他操作或参数")
                return _receipt(json.loads(row["response_json"]))

        if prepare and not self.path.is_file():
            raise HubError("NOT_FOUND", "会议不存在")
        if (prepare or "workspace_path" in kwargs) and self.path.is_file():
            # 已提交的重放不依赖主库当前可用性。锁内仍须防并发重放。
            with self.read() as db:
                if (cached := replay(db)) is not None:
                    return cached
        if "workspace_path" in kwargs:
            # 逐级检查真实目录可能涉及慢盘，不能占用圆桌写锁。
            kwargs["workspace_path"] = validate_workspace_path(kwargs["workspace_path"], self.runtime)
        if prepare:
            kwargs["snapshot"] = prepare(self, *args, **kwargs)
        if method.__name__ in ("save_finalize_plan", "archive_meeting"):
            kwargs["commit"] = (rid, digest)
        guard = (file_lock(self.directory / "finalize.lock")
                 if method.__name__ in ("save_finalize_plan", "finalize_meeting", "archive_meeting") else nullcontext())
        with guard, self._write() as db:
            if (cached := replay(db)) is not None:
                return cached
            result = _receipt(method(self, db, *args, **kwargs))
            if result.get("status") != "needs_attribution":
                # 令牌只返回给本次成功认领的主聊；回执重放不得再次授予执行权。
                receipt = {k: v for k, v in result.items() if k != "finalize_token"}
                db.execute("INSERT INTO rt_idempotency VALUES(?,?,?,?,?)",
                           (rid, method.__name__, digest, compact(receipt), now()))
            return result
    return write


def _check(condition, message="当前状态不允许此操作"):
    if not condition:
        raise HubError("INVALID_STATE", message)


def _text(value, key):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        invalid(f"{key} 需要非空文本")
    return value


def _integer(value, key, lo=0, hi=2**63 - 1):
    if type(value) is not int or not lo <= value <= hi:
        invalid(f"{key} 必须是 {lo}..{hi} 的整数")
    return value


def context_revision(scope, text):
    return hashlib.sha256(compact([scope, text]).encode()).hexdigest()


def _roles(db, mid):
    if db.execute("PRAGMA user_version").fetchone()[0] < 3:
        return {}
    row = db.execute("SELECT value_json FROM rt_prefs WHERE key=?", ("meeting_roles:" + mid,)).fetchone()
    return json.loads(row[0]) if row else {}


def _meeting(db, mid, *, mutable=False, expected_state_version=None):
    row = db.execute("SELECT * FROM rt_meeting WHERE meeting_id=?", (line(mid, "meeting_id"),)).fetchone()
    if not row:
        raise HubError("NOT_FOUND", "会议不存在")
    if expected_state_version is not None:
        if _integer(expected_state_version, "expected_state_version") != row["state_version"]:
            raise HubError("VERSION_CONFLICT", "会议已变化，请刷新后重试")
    if mutable:
        _check(row["status"] in ("active", "paused") and row["pause_reason"] != "ready_to_finalize")
    m = {"workspace_path": None, "enable_round_gate": 1, "gate_questions_json": None,
         "dismissed_questions_json": "[]", **row}
    roles = _roles(db, row["meeting_id"])
    # v6 及以前的旧会仍沿用原席位，不重派在途任务。
    m.update(initiator=roles.get("initiator", "manual"), coordinator=roles.get("coordinator"),
             gate_seat=roles.get("gate_seat", "antigravity" if m["enable_round_gate"] else None),
             include_context=roles.get("include_context", True))
    return m


def _task(db, task_id):
    row = db.execute("SELECT * FROM rt_task WHERE task_id=?", (line(task_id, "task_id"),)).fetchone()
    if not row:
        raise HubError("NOT_FOUND", "任务不存在")
    return dict(row)


def _participants(m):
    return {s["seat_id"]: s for s in json.loads(m["participants_snapshot_json"])}


def _nickname(value):
    if not isinstance(value, str) or value.splitlines() != [value]:
        invalid("昵称只能写一行")
    return line(value.strip(), "昵称", 24)


def _appearance(values):
    if not isinstance(values, dict) or values.keys() - {
            "avatar_style", "host_name", "host_avatar", "seat_names", "seat_skins"}:
        invalid("外观设置包含未知选项")
    host = _AVATARS["host"]
    style = values.get("avatar_style", "storybook")
    avatar = values.get("host_avatar", host["default_avatar"])
    if style not in _STYLES or avatar not in _HOST_AVATARS:
        invalid("请选择已有的画风和群主形象")
    names = values.get("seat_names", {})
    skins = values.get("seat_skins", {})
    if not isinstance(names, dict) or names.keys() - _DEFAULT_NAMES.keys():
        invalid("昵称中含有未知席位")
    if not isinstance(skins, dict) or any(v not in _SKINS.get(k, ()) for k, v in skins.items()):
        invalid("请选择该席位已有的皮肤")
    return dict(avatar_style=style, host_name=_nickname(values.get("host_name", host["default_name"])),
                host_avatar=avatar, seat_skins={k: skins.get(k, options[0]) for k, options in _SKINS.items()},
                seat_names=_DEFAULT_NAMES | {k: _nickname(v) for k, v in names.items()})


def _read_appearance(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version in (1, 2):
        return _appearance({})
    if not 3 <= version <= ROUNDTABLE_SCHEMA_VERSION:
        raise HubError("SCHEMA_MISMATCH", "圆桌数据库未就绪")
    row = db.execute("SELECT value_json FROM rt_prefs WHERE key='appearance'").fetchone()
    values = json.loads(row[0]) if row else {}
    # 仅回读时忽略已下架的选项，缺失字段沿用 _appearance 的默认值。
    if isinstance(values, dict):
        if values.get("avatar_style") not in _STYLES:
            values.pop("avatar_style", None)
        if values.get("host_avatar") not in _HOST_AVATARS:
            values.pop("host_avatar", None)
        if isinstance(names := values.get("seat_names"), dict):
            values["seat_names"] = {k: v for k, v in names.items() if k in _DEFAULT_NAMES}
    return _appearance(values)


def _speaker(db, participants, sid):
    if sid in participants:
        return participants[sid]
    # 独立冷审可以邀请未参会的 Claude，不把它加入参会快照。
    return dict(db.execute("SELECT seat_id,display_name FROM rt_seat WHERE seat_id=?", (sid,)).fetchone())


def _save(db, m):
    # 一个对外可见的原子迁移（含屏障新建的整批任务）只发布一个新版本。
    m["updated_at"] = now()
    changed = db.execute("""UPDATE rt_meeting SET state_version=state_version+1, status=:status,
        pause_reason=:pause_reason, current_round=:current_round, max_rounds=:max_rounds,
        generation_epoch=:generation_epoch, last_interject_msg_id=:last_interject_msg_id,
        enable_round_gate=:enable_round_gate, gate_questions_json=:gate_questions_json,
        dismissed_questions_json=:dismissed_questions_json,
        final_summary=:final_summary, finalize_plan_json=:finalize_plan_json,
        linked_memory_ids_json=:linked_memory_ids_json, export_path=:export_path,
        updated_at=:updated_at, finalized_at=:finalized_at
        WHERE meeting_id=:meeting_id AND state_version=:state_version""", m)
    if changed.rowcount != 1:
        raise HubError("VERSION_CONFLICT", "会议已变化")
    m["state_version"] += 1
    return _state(m)


def _state(m):
    return {k: m[k] for k in ("meeting_id", "status", "pause_reason", "current_round", "max_rounds",
                              "state_version", "generation_epoch", "last_interject_msg_id",
                              "initiator", "coordinator", "gate_seat", "include_context",
                              "enable_round_gate", "gate_questions_json", "dismissed_questions_json")}


def _pause(m, reason):
    m.update(status="paused", pause_reason=reason)


def _review_open(db, m):
    return db.execute("""SELECT 1 FROM rt_task WHERE meeting_id=? AND kind='claude_review'
        AND status NOT IN ('completed','skipped','cancelled')""", (m["meeting_id"],)).fetchone() is not None


def _check_review(db, m):
    _check(not _review_open(db, m), "请先完成或跳过独立冷审")


def _gate(db, m):
    return db.execute("""SELECT * FROM rt_task WHERE meeting_id=? AND round_no=? AND kind='round_gate'""",
                      (m["meeting_id"], m["current_round"])).fetchone()


def _gate_open(db, m):
    gate = _gate(db, m)
    return gate is not None and gate["status"] in ("pending", "running")


def _review_seat(db):
    # 冷审是独立邀请，使用当前通道，不依赖参会快照或默认勾选。
    return dict(db.execute("SELECT * FROM rt_seat WHERE seat_id='claude'").fetchone())


def _initial_status(db, kind):
    if kind == "claude_review":
        kind = _KINDS.get(_review_seat(db)["adapter_type"])
    return "pending" if kind in ("auto_turn", "round_gate") else "waiting_external"


def _visibility(round_no):
    if round_no is None:
        return "", ()
    return " AND (round_no < ? OR msg_type='host_interject')", (round_no,)


def _turn_prompt(db, m, t):
    if t["kind"] == "round_gate":
        rows = db.execute("""SELECT summary,dissent_note FROM rt_message WHERE meeting_id=?
            AND round_no=? AND msg_type='speech' ORDER BY msg_id""", (m["meeting_id"], t["round_no"]))
        note = db.execute("""SELECT full_text FROM rt_message WHERE meeting_id=? AND msg_id=?
            AND msg_type='host_interject'""", (m["meeting_id"], m["last_interject_msg_id"])).fetchone()
        return build_gate_prompt(meeting=m, messages=rows, last_interject=note[0] if note else None)
    hidden = t["round_no"] == 1 or t["kind"] != "claude_review"
    visibility, params = _visibility(t["round_no"] if hidden else None)
    rows = db.execute(f"""SELECT round_no,seat_id,sender_name,summary,full_text,msg_type FROM rt_message
        WHERE meeting_id=? AND msg_type IN ('speech','host_interject'){visibility} ORDER BY msg_id""",
        (m["meeting_id"], *params))
    history, notes = [], []
    for row in rows:
        (notes if row["msg_type"] == "host_interject" else history).append(dict(row))
    participants = _participants(m)
    seat = _speaker(db, participants, t["seat_id"])
    if t["kind"] == "web_relay":
        seat = dict(seat, adapter_type="web_relay")
    if t["kind"] == "claude_review":
        # 冷审可在重试时换通道。外部待办刷新提示词时也不能继承本机授权。
        channel = None if t["status"] == "waiting_external" else _review_seat(db)["adapter_type"]
        seat = dict(seat, adapter_type=channel)
    return build_turn_prompt(meeting=m, task=t, seat=seat,
                             participants={sid: s["display_name"] for sid, s in participants.items()},
                             host_name=_read_appearance(db)["host_name"],
                             prior_messages=history, host_notes=notes)


def _relay_blocked(db, m, t):
    # 首轮原生网页席独立破题，只有从 MCP 降级的槽位需要等其他 MCP。
    if t["round_no"] != 1 or _participants(m)[t["seat_id"]]["adapter_type"] == "web_relay":
        return False
    return db.execute("""SELECT 1 FROM rt_task WHERE meeting_id=? AND round_no=?
        AND kind='mcp_turn'
        AND status NOT IN ('completed','skipped')""", (m["meeting_id"], t["round_no"])).fetchone() is not None


def _refresh_prompt(db, m, t):
    blocked = t["kind"] == "web_relay" and _relay_blocked(db, m, t)
    prompt = "" if blocked else _turn_prompt(db, m, t)
    db.execute("UPDATE rt_task SET prompt_text=? WHERE task_id=?", (prompt, t["task_id"]))


def _new_task(db, m, seat_id, kind):
    stamp = now()
    task_id = "T" + uuid.uuid4().hex
    status = _initial_status(db, kind)
    db.execute("""INSERT INTO rt_task(task_id,meeting_id,round_no,seat_id,kind,generation_epoch,
                  status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
               (task_id, m["meeting_id"], m["current_round"], seat_id, kind, m["generation_epoch"],
                status, stamp, stamp))
    if kind != "finalize":
        _refresh_prompt(db, m, _task(db, task_id))
    return task_id


def _advance(db, m):
    """各席位同时建槽，等全部发言或跳过后再判断共识与统筹。"""
    if m["status"] != "active":
        return
    key = (m["meeting_id"], m["current_round"])
    tasks = {t["seat_id"]: dict(t) for t in db.execute("""SELECT * FROM rt_task
        WHERE meeting_id=? AND round_no=? AND kind IN ('auto_turn','web_relay','mcp_turn')""", key)}
    for sid, seat in _participants(m).items():
        if sid not in tasks:
            tasks[sid] = _task(db, _new_task(db, m, sid, _KINDS[seat["adapter_type"]]))
    for task in tasks.values():
        if task["kind"] == "web_relay" and task["status"] == "waiting_external" and not task["prompt_text"]:
            _refresh_prompt(db, m, task)
    if any(t["status"] not in ("completed", "skipped") for t in tasks.values()):
        return
    if not any(t["status"] == "completed" for t in tasks.values()):
        _pause(m, "empty_round")
        return
    votes = db.execute("""SELECT count(*),sum(consensus IS 1) FROM rt_message
        WHERE meeting_id=? AND round_no=? AND msg_id>? AND msg_type='speech'""",
                       (*key, m["last_interject_msg_id"])).fetchone()
    if m["current_round"] >= 2 and votes[0] >= 2 and votes[0] == votes[1]:
        _pause(m, "consensus")
    elif m["current_round"] >= m["max_rounds"]:
        _pause(m, "max_rounds")
    else:
        if m["enable_round_gate"]:
            gate = _gate(db, m)
            if gate is None:
                _check_review(db, m)
                if m["gate_seat"]:
                    _new_task(db, m, m["gate_seat"], "round_gate")
                else:
                    m["gate_questions_json"] = compact(["本轮发言已齐，请决定要补充什么，或跳过进入下一轮。"])
                    _pause(m, "need_host")
                return
            if gate["status"] not in ("completed", "skipped", "cancelled"):
                return
        _next_round(db, m)


def _next_round(db, m):
    _check(m["current_round"] < m["max_rounds"], "请先增加轮次")
    m.update(status="active", pause_reason=None, current_round=m["current_round"] + 1)
    _advance(db, m)


def _host_message(db, m, text):
    _text(text, "text")
    reject_prompt(text)
    m["last_interject_msg_id"] = db.execute("""INSERT INTO rt_message(meeting_id,round_no,seat_id,
        sender_name,summary,full_text,msg_type,created_at) VALUES(?,?,'host',?,?,?,'host_interject',?)""",
        (m["meeting_id"], m["current_round"], _read_appearance(db)["host_name"], text[:60], text, now())).lastrowid


@contextmanager
def _transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def _upgrade_to_v5(db, version):
    if version == 1:
        db.execute("ALTER TABLE rt_task ADD COLUMN prompt_rev INTEGER NOT NULL DEFAULT 1")
        rows = db.execute("""SELECT * FROM rt_task WHERE status='waiting_external'
            AND kind IN ('web_relay','claude_review')""").fetchall()
        for t in rows:
            _refresh_prompt(db, _meeting(db, t["meeting_id"]), dict(t))
        db.execute("UPDATE rt_task SET stale=1 WHERE kind='web_relay' AND status='waiting_external'")
        # 此时还没有 v6 列，不能调用 _save。
        db.executemany("UPDATE rt_meeting SET state_version=state_version+1,updated_at=? WHERE meeting_id=?",
                       [(now(), mid) for mid in {t["meeting_id"] for t in rows}])
    if version < 3:
        db.execute(_PREFS_SQL)
    if version < 4:
        db.executemany("""UPDATE rt_seat SET adapter_type=?,config_json=?,updated_at=?
            WHERE seat_id=? AND adapter_type='mcp_agent' AND config_json='{}'""",
            [(adapter, config, now(), sid) for sid, adapter, *_, config in _SEATS
             if sid in ("antigravity", "claude")])
    db.execute("ALTER TABLE rt_meeting ADD COLUMN workspace_path TEXT")
    db.execute("PRAGMA user_version=5")


def _foreign_keys(db, enabled):
    db.execute("PRAGMA foreign_keys = ON" if enabled else "PRAGMA foreign_keys = OFF")
    if db.execute("PRAGMA foreign_keys").fetchone()[0] != enabled:
        raise HubError("DB_MODE", "无法切换圆桌库外键检查")


def _rebuild_v6(db):
    # 新表的外键始终指向最终表名，避免循环引用被改写到临时表。
    seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name='rt_message'").fetchone()
    for name, sql, columns in _REBUILD:
        db.execute(sql.format(table=name + "_v6"))
        db.execute(f"INSERT INTO {name}_v6({columns}) SELECT {columns} FROM {name} ORDER BY rowid")
    for name, _, _ in _REBUILD:
        db.execute(f"DROP TABLE {name}")
        db.execute(f"ALTER TABLE {name}_v6 RENAME TO {name}")
    if seq:
        db.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='rt_message'", (seq[0],))
    db.execute("""UPDATE rt_seat SET adapter_type='mcp_agent',updated_at=?
                  WHERE seat_id='web_chatgpt' AND adapter_type='web_relay' AND config_json='{}'""", (now(),))
    for t in db.execute("""SELECT * FROM rt_task WHERE (kind='mcp_turn' AND status='waiting_external')
            OR (kind IN ('auto_turn','claude_review') AND status='pending')""").fetchall():
        _refresh_prompt(db, _meeting(db, t["meeting_id"]), dict(t))
    _upgrade_turns(db)


def _upgrade_turns(db):
    # 旧库可能还没建齐席位，或已经生成了含本轮发言的网页包。只重发有变化的包。
    for row in db.execute("""SELECT meeting_id FROM rt_meeting WHERE current_round>1
            AND status IN ('active','paused') AND pause_reason IS NOT 'ready_to_finalize'""").fetchall():
        m = _meeting(db, row["meeting_id"])
        key = (m["meeting_id"], m["current_round"])
        tasks = db.execute("""SELECT * FROM rt_task WHERE meeting_id=? AND round_no=?
            AND kind IN ('mcp_turn','auto_turn','web_relay')""", key).fetchall()
        seated = {t["seat_id"] for t in tasks}
        changed = False
        if m["status"] == "active":
            for sid, seat in _participants(m).items():
                if sid not in seated and seat["adapter_type"] in ("mcp_agent", "web_relay"):
                    _new_task(db, m, sid, _KINDS[seat["adapter_type"]])
                    changed = True
        for row in tasks:
            if row["kind"] != "web_relay" or row["status"] != "waiting_external":
                continue
            t = dict(row)
            if t["prompt_text"]:
                if t["prompt_text"] == _turn_prompt(db, m, t):
                    continue
                t["prompt_rev"] += 1
                db.execute("UPDATE rt_task SET stale=1,prompt_rev=?,updated_at=? WHERE task_id=?",
                           (t["prompt_rev"], now(), t["task_id"]))
            _refresh_prompt(db, m, t)
            changed = True
        if changed:
            _save(db, m)


def check_roundtable_tables(db, version):
    """迁出预检和写时升级共用实际重建投影，防止错标版本丢弃未复制的字段。"""
    tables = {r[0] for r in db.execute("SELECT name FROM pragma_table_list WHERE schema='main' AND type='table'")}
    for name, _, columns in _REBUILD:
        expected = {field.strip() for field in columns.split(",")} - {"rowid"}
        if version < 2:
            expected.discard("prompt_rev")
        if version < 5:
            expected.discard("workspace_path")
        if version >= 6 and name == "rt_meeting":
            expected.update(("enable_round_gate", "gate_questions_json", "dismissed_questions_json"))
        actual = {r[0] for r in db.execute("SELECT name FROM pragma_table_xinfo(?)", (name,))}
        if name not in tables or not expected <= actual or (version < 6 and actual != expected):
            raise HubError("SCHEMA_MISMATCH", f"{name} 字段与圆桌版本不符，已停止升级")


def _upgrade(db, version):
    if version:
        check_roundtable_tables(db, version)
    if 0 < version < 5:
        with _transaction(db):
            _upgrade_to_v5(db, version)
    try:
        _foreign_keys(db, False)
        with _transaction(db):
            if version:
                _rebuild_v6(db)
            else:
                db.executescript(_SCHEMA)
                db.execute(_PREFS_SQL)
                for name, sql, _ in _REBUILD:
                    db.execute(sql.format(table=name))
                db.executemany("INSERT INTO rt_seat VALUES(?,?,?,?,?,1,?,?,?,?)",
                               [(*seat, i, now()) for i, seat in enumerate(_SEATS)])
            db.executescript(_INDEXES)
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise HubError("SCHEMA_MISMATCH", "圆桌库迁移外键检查失败")
            db.execute(f"PRAGMA user_version = {ROUNDTABLE_SCHEMA_VERSION}")
    finally:
        _foreign_keys(db, True)


def _heartbeat_path(directory, meeting_id):
    # 调用者必须已在只读快照中验证该会议存在。
    if not isinstance(meeting_id, str) or not re.fullmatch("[0-9a-f]{32}", meeting_id):
        return None
    return data_path(directory, "rt_mcp_hb", meeting_id + ".json")


def _heartbeat_data(path):
    try:
        data = json.loads(path.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _claim_key(task):
    return f"{task['task_id']}#{task['generation_epoch']}.{task['attempt_no']}.{task['prompt_rev']}"


def _write_heartbeat(directory, mid, task=None, *, claim=True):
    try:
        path = _heartbeat_path(directory, mid)
        if path is None:
            return
        path.parent.mkdir(exist_ok=True)
        # 只互斥心跳的读改写，避免另一进程普通续租抹去刚写入的认领。
        with file_lock(path.with_suffix(".lock"), timeout=0.2):
            data = _heartbeat_data(path)
            data["last_seen_at"] = time()
            if task is not None:
                seen = data.get("seen")
                if not isinstance(seen, dict):
                    seen = {}
                seen[_claim_key(task)] = data["last_seen_at"]
                data["seen"] = seen
            if task is not None and claim:
                claims = data.get("claims")
                if not isinstance(claims, dict):
                    claims = {}
                claimed = claims.setdefault(_claim_key(task), data["last_seen_at"])
                data.update(claims=claims, claimed_at=claimed, task_id=task["task_id"],
                            generation_epoch=task["generation_epoch"], attempt_no=task["attempt_no"],
                            prompt_rev=task["prompt_rev"], seat_id=task["seat_id"])
            temp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
            handle = temp.open("x", encoding="utf-8")
            try:
                with handle:
                    handle.write(compact(data))
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError, HubError):
        pass  # 心跳不可用时继续提供正常的只读视图。


def _mcp_health(db, directory, m):
    if m["status"] != "active":
        return None
    tasks = db.execute("""SELECT task_id,seat_id,kind,status,generation_epoch,attempt_no,prompt_rev FROM rt_task
        WHERE meeting_id=? AND round_no=? AND kind IN ('auto_turn','mcp_turn')
        AND status NOT IN ('completed','skipped') ORDER BY seat_id='web_chatgpt' DESC,rowid""",
        (m["meeting_id"], m["current_round"])).fetchall()
    if m["current_round"] == 1 and any(t["kind"] == "auto_turn" for t in tasks):
        return None
    pending = [t for t in tasks if t["status"] == "waiting_external"
               and t["generation_epoch"] == m["generation_epoch"]]
    if not pending:
        return None
    try:
        path = _heartbeat_path(directory, m["meeting_id"])
        data = _heartbeat_data(path) if path else {}
    except (OSError, RuntimeError, HubError):
        data = {}
    current = time()
    seen = data.get("seen")
    claims = data.get("claims")
    offline = None
    for task in pending:
        last = seen.get(_claim_key(task)) if isinstance(seen, dict) else None
        if offline is None and (type(last) not in (int, float) or current - last > 40):
            offline = task
        claimed = claims.get(_claim_key(task)) if isinstance(claims, dict) else None
        if all(data.get(k) == task[k] for k in ("task_id", "generation_epoch", "attempt_no", "prompt_rev")):
            claimed = data.get("claimed_at")
        if type(claimed) in (int, float) and current - claimed > 150:
            status, suffix = "thinking_timeout", "思考超时"
            break
    else:
        task = offline or pending[0]
        status, suffix = ("offline", "暂未连线") if offline else ("online", "")
    sid = task["seat_id"]
    label = "ChatGPT Work" if sid == "web_chatgpt" else _participants(m)[sid]["display_name"]
    return dict(status=status, message=f"{label} {suffix}" if suffix else "", task_id=task["task_id"], seat_id=sid)


class RoundtableStore:
    def __init__(self, root):
        self.runtime = runtime(root)
        self.root = self.runtime.user_root
        self.directory = data_path(self.root, "data")
        self.path = self.directory / "roundtable.sqlite3"
        self.lock = data_path(self.directory, "roundtable.lock")
        check_database(self.path)

    @contextmanager
    def _write(self):
        check_database(self.path)
        self.directory.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock), closing(sqlite3.connect(self.path, autocommit=True)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= ROUNDTABLE_SCHEMA_VERSION:
                raise HubError("SCHEMA_MISMATCH", "不支持的圆桌数据库版本")
            _setup(db)
            if version < ROUNDTABLE_SCHEMA_VERSION:
                _upgrade(db, version)
            with _transaction(db):
                yield db
            try:
                wal = self.path.with_name(self.path.name + "-wal")
                if wal.exists() and wal.stat().st_size >= WAL_LIMIT:
                    db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
            except (OSError, sqlite3.Error):
                logging.exception("圆桌 WAL 检查点推迟至下次写入")

    def ensure_ready(self):
        with self._write():
            pass

    @contextmanager
    def read(self):
        check_database(self.path)
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, autocommit=True)) as db:
            _setup(db, readonly=True)
            db.execute("BEGIN")
            if not 1 <= db.execute("PRAGMA user_version").fetchone()[0] <= ROUNDTABLE_SCHEMA_VERSION:
                raise HubError("SCHEMA_MISMATCH", "圆桌数据库未就绪")
            yield db

    def get_appearance(self):
        if not self.path.exists():
            return _appearance({})
        # 避免空闲库 GET 新建边车。圆桌版本由 _read_appearance 校验。
        with Database.strict_snapshot(self.path, self.read) as db:
            return _read_appearance(db)

    def default_relay_meeting(self, current):
        """保留正在接力的活跃会议，空闲时优先选择最近建会的网页待办。"""
        with self.read() as db:
            if current and db.execute("SELECT 1 FROM rt_meeting WHERE meeting_id=? AND status='active'",
                                      (current,)).fetchone():
                return current
            row = db.execute("""SELECT m.meeting_id FROM rt_meeting m
                WHERE m.status='active' AND NOT EXISTS (
                    SELECT 1 FROM rt_prefs WHERE key='clipboard_off:' || m.meeting_id)
                AND EXISTS (SELECT 1 FROM rt_task t WHERE t.meeting_id=m.meeting_id
                    AND t.round_no=m.current_round AND t.generation_epoch=m.generation_epoch
                    AND t.kind='web_relay' AND t.status='waiting_external' AND t.prompt_text<>'')
                ORDER BY m.rowid DESC LIMIT 1""").fetchone()
            return row[0] if row else None

    def set_relay_enabled(self, meeting_id, enabled):
        key = "clipboard_off:" + meeting_id
        with self._write() as db:
            if enabled:
                db.execute("DELETE FROM rt_prefs WHERE key=?", (key,))
            else:
                db.execute("INSERT OR IGNORE INTO rt_prefs VALUES(?,'true',?)", (key, now()))

    def save_appearance(self, values):
        appearance = _appearance(values)
        with self._write() as db:
            stamp = now()
            db.execute("""INSERT INTO rt_prefs VALUES('appearance',?,?) ON CONFLICT(key) DO UPDATE SET
                          value_json=excluded.value_json, updated_at=excluded.updated_at""",
                       (compact(appearance), stamp))
            for sid, *_ in _SEATS:
                db.execute("""UPDATE rt_seat SET display_name=?, avatar_key=coalesce(?,avatar_key), updated_at=?
                              WHERE seat_id=?""",
                           (appearance["seat_names"][sid], appearance["seat_skins"].get(sid), stamp, sid))
            return dict(appearance=appearance, seats=self._seats(db))

    @staticmethod
    def _seats(db):
        return [dict(r) for r in db.execute("SELECT * FROM rt_seat ORDER BY sort_order,seat_id")]

    def list_seats(self):
        if not self.path.exists():
            return [dict(seat_id=sid, adapter_type=adapter, display_name=name, avatar_key=avatar,
                         accent_color=color, enabled=1, is_default_selected=selected, config_json=config,
                         sort_order=i, updated_at=None)
                    for i, (sid, adapter, name, avatar, color, selected, config) in enumerate(_SEATS)]
        with self.read() as db:
            return self._seats(db)

    def upsert_seat(self, seat):
        sid = line(seat.get("seat_id"), "seat_id", 64)
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", sid) or seat.get("adapter_type") not in _KINDS:
            invalid("席位编号或通道无效")
        config = seat.get("config", {})
        if "config_json" in seat:
            try:
                config = json.loads(seat["config_json"])
            except (TypeError, ValueError):
                invalid("席位配置无效")
        validate_adapter_config(seat["adapter_type"], config)
        values = (sid, seat["adapter_type"], line(seat.get("display_name"), "display_name"),
                  line(seat.get("avatar_key", sid), "avatar_key"), line(seat.get("accent_color", "#777"), "颜色"),
                  flag(seat.get("enabled", True), "enabled"), flag(seat.get("is_default_selected", False), "默认"),
                  compact(config), _integer(seat.get("sort_order", 100), "顺序"), now())
        with self._write() as db:
            db.execute("""INSERT INTO rt_seat VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(seat_id)
                DO UPDATE SET adapter_type=excluded.adapter_type,display_name=excluded.display_name,
                avatar_key=excluded.avatar_key,accent_color=excluded.accent_color,enabled=excluded.enabled,
                is_default_selected=excluded.is_default_selected,config_json=excluded.config_json,
                sort_order=excluded.sort_order,updated_at=excluded.updated_at""", values)
            return dict(db.execute("SELECT * FROM rt_seat WHERE seat_id=?", (sid,)).fetchone())

    def set_seat_mode(self, seat_id, adapter_type):
        if seat_id != "web_chatgpt" or adapter_type not in ("mcp_agent", "web_relay"):
            invalid("仅支持 ChatGPT 在桌面 Work 和网页中转之间切换")
        with self._write() as db:
            row = db.execute("""UPDATE rt_seat SET adapter_type=?,updated_at=? WHERE seat_id=?
                AND adapter_type IN ('mcp_agent','web_relay') RETURNING *""", (adapter_type, now(), seat_id)).fetchone()
            _check(row, "当前席位通道不支持切换")
            return dict(row)

    @_mutation
    def create_meeting(self, db, *, title, topic, seat_ids, scope=None, effort="balanced", max_rounds=5,
                       context_snapshot="", source_change_seq=0, workspace_path=None, enable_round_gate=True,
                       expected_seat_modes=None, initiator="manual", coordinator=None, gate_seat=None,
                       include_context=True, expected_context=None, independent=False):
        title = line(title, "title")
        _text(topic, "topic")
        if scope is not None:
            scope = line(scope, "scope")
        if expected_context is not None and expected_context != context_revision(scope, context_snapshot):
            raise HubError("VERSION_CONFLICT", "共享背景已变化，请核对后再建会")
        if not include_context and context_snapshot:
            invalid("不附背景的会议不能写入共享材料")
        if independent and context_snapshot:
            from ..context_pack import INDEPENDENT_HEADING
            if context_snapshot.partition("\n")[0] != INDEPENDENT_HEADING:
                invalid("独立探索需要白纸冷审材料")
        _integer(max_rounds, "max_rounds", 2, 8)
        if effort not in ("fast", "balanced", "deep"):
            invalid("思考力度无效")
        seats = {r["seat_id"]: dict(r) for r in db.execute(
            "SELECT * FROM rt_seat WHERE enabled=1 ORDER BY sort_order,seat_id")}
        if (not isinstance(seat_ids, list) or not seat_ids
                or any(not isinstance(s, str) or s not in seats for s in seat_ids)
                or len(set(seat_ids)) != len(seat_ids)):
            invalid("需要不重复且启用的席位")
        if expected_seat_modes is not None:
            if not isinstance(expected_seat_modes, dict) or any(
                    sid not in seat_ids or not isinstance(mode, str) or mode not in _KINDS
                    for sid, mode in expected_seat_modes.items()):
                invalid("席位通道预期须与参会名单对应")
            if any(seats[sid]["adapter_type"] != mode for sid, mode in expected_seat_modes.items()):
                raise HubError("VERSION_CONFLICT", "席位通道已变化，请核对后再建会")
        if coordinator is not None:
            coordinator = line(coordinator, "coordinator", 64)
            if coordinator not in seats:
                invalid("请选择已启用的统筹席")
        if gate_seat is not None:
            gate_seat = line(gate_seat, "gate_seat", 64)
        capable = {sid for sid, s in seats.items() if s["adapter_type"] in GATE_ADAPTERS}
        if gate_seat not in (None, "manual") and (not enable_round_gate or gate_seat not in capable):
            invalid("请选择已启用且支持轮末提问的席位")
        if not enable_round_gate or gate_seat == "manual":
            gate_seat = None
        elif gate_seat is None:
            defaults = [sid for sid, seat in seats.items() if seat["is_default_selected"]]
            origin = None if initiator in ("manual", "mcp") else initiator
            gate_seat = next((sid for sid in (origin, coordinator, *defaults, *seat_ids) if sid in capable), None)
        mid, stamp = uuid.uuid4().hex, now()
        roles = dict(initiator=initiator, coordinator=coordinator, gate_seat=gate_seat,
                     include_context=include_context, gate=seats.get(gate_seat))
        db.execute("INSERT INTO rt_prefs VALUES(?,?,?)", ("meeting_roles:" + mid, compact(roles), stamp))
        db.execute("""INSERT INTO rt_meeting(meeting_id,title,topic,scope,effort,max_rounds,current_round,
            status,participants_snapshot_json,context_snapshot,source_change_seq,created_at,updated_at,workspace_path,
            enable_round_gate) VALUES(?,?,?,?,?,?,1,'active',?,?,?,?,?,?,?)""",
                   (mid, title, topic, scope, effort, max_rounds, compact([seats[s] for s in seat_ids]),
                    context_snapshot, source_change_seq, stamp, stamp, workspace_path,
                    flag(enable_round_gate, "enable_round_gate")))
        m = _meeting(db, mid)
        _advance(db, m)
        return _state(m)

    def list_meetings(self, limit=50):
        _integer(limit, "limit", 1, 500)
        if not self.path.exists():
            return []
        with self.read() as db:
            return [dict(r) for r in db.execute("""SELECT meeting_id,title,scope,effort,status,pause_reason,
                current_round,max_rounds,state_version,updated_at FROM rt_meeting ORDER BY updated_at DESC LIMIT ?""",
                                                (limit,))]

    def state_version(self, meeting_id):
        with self.read() as db:
            row = db.execute("SELECT state_version FROM rt_meeting WHERE meeting_id=?",
                             (line(meeting_id, "meeting_id"),)).fetchone()
            if not row:
                raise HubError("NOT_FOUND", "会议不存在")
            return row[0]

    def get_meeting(self, meeting_id):
        with self.read() as db:
            return _meeting(db, meeting_id)

    def _deliverable(self, meeting):
        frozen = meeting["context_snapshot"]
        if not frozen:
            return True
        try:
            hub = Service(self.runtime, initialize=False)
            with hub.db.read_strict() as db:
                context_sources(hub, db, meeting)
            return True
        except (HubError, OSError, sqlite3.Error):
            return False

    def check_delivery(self, meeting):
        """旧提示还会引用先前讨论，不能从缓存里单独删除已撤回的条目。"""
        _check(self._deliverable(meeting), "圆桌材料已变化或失去共享授权，请重新选材建会")

    def touch_mcp_heartbeat(self, meeting_id, *, for_task_id=None, for_seat_id=None, claim=False):
        """长轮询续租。只读核验归属，不在等待循环内开始计时认领。"""
        if not isinstance(meeting_id, str) or not re.fullmatch("[0-9a-f]{32}", meeting_id):
            return
        try:
            with self.read() as db:
                meeting = _meeting(db, meeting_id)
                waiting = [t for t in self._tasks(db, meeting)
                           if t["kind"] == "mcp_turn" and t["status"] == "waiting_external"
                           and (not for_task_id or t["task_id"] == for_task_id)
                           and (not for_seat_id or t["seat_id"] == for_seat_id)]
                if not waiting and (for_task_id or for_seat_id):
                    return
        except (OSError, sqlite3.Error, HubError):
            return
        task = waiting[0] if (for_task_id or for_seat_id) and len(waiting) == 1 else None
        _write_heartbeat(self.directory, meeting_id, task, claim=claim)

    @staticmethod
    def _tasks(db, m, *, relay=False):
        if m["status"] in ("finalized", "archived"):
            return []
        condition = "kind='finalize'" if m["pause_reason"] == "ready_to_finalize" else "status NOT IN ('completed','skipped')"
        fields = "task_id,round_no,seat_id,kind,attempt_no,generation_epoch,status,error_text,updated_at"
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 1:
            # 旧库首次写入前不展示无法校验的网页提示词。
            fields += ",1 AS prompt_rev,CASE WHEN kind='web_relay' THEN 1 ELSE stale END AS stale"
            relay = False
        else:
            fields += ",prompt_rev,stale"
        if relay:
            fields += ",CASE WHEN kind='web_relay' THEN prompt_text END AS prompt_text"
        tasks = [dict(t) for t in db.execute(f"""SELECT {fields} FROM rt_task WHERE meeting_id=?
                AND {condition} AND NOT (kind IN ('claude_review','round_gate') AND status='cancelled' AND round_no<?)
                ORDER BY rowid""", (m["meeting_id"], m["current_round"]))]
        if version < 6 and relay and m["current_round"] > 1:
            for task in tasks:
                if task["kind"] == "web_relay":
                    task.update(prompt_text="", stale=1)
        if relay:
            for task in tasks:
                if task.get("prompt_text"):
                    task["prompt_text"] = delivery_prompt(task["prompt_text"])
        return tasks

    def poll_meeting(self, meeting_id, *, after_id=0, state_version=-1):
        _integer(after_id, "after_id")
        _integer(state_version, "state_version", -1)
        with self.read() as db:
            m = _meeting(db, meeting_id)
            messages = [dict(r) for r in db.execute(
                "SELECT * FROM rt_message WHERE meeting_id=? AND msg_id>? ORDER BY msg_id LIMIT 100",
                (meeting_id, after_id))]
            result = dict(state_version=m["state_version"], messages=messages,
                          mcp_health=_mcp_health(db, self.directory, m))
            if state_version != m["state_version"]:
                tasks = self._tasks(db, m, relay=True)
                result.update(_state(m), active_tasks=tasks,
                              running_seat_ids=[t["seat_id"] for t in tasks if t["status"] == "running"])
        # 本机管理台仍可暂停、终止和接替收尾，不再提供失效的转发正文。
        if not self._deliverable(m):
            for task in result.get("active_tasks", ()):
                if "prompt_text" in task:
                    task["prompt_text"] = ""
            result["delivery_blocked"] = True
        return result

    def read_detail(self, meeting_id, *, after_msg_id=0, limit=100, include_full=False, max_chars=24000,
                    for_task_id=None, for_seat_id=None, readonly=False):
        _integer(after_msg_id, "after_msg_id")
        _integer(limit, "limit", 1, 500)
        _integer(max_chars, "max_chars", 1, 262144)
        if type(include_full) is not bool:
            invalid("include_full 需要布尔值")
        with self.read() as db:
            m = _meeting(db, meeting_id)
            extra = {}
            cutoff = None
            if for_seat_id is not None:
                _check(line(for_seat_id, "for_seat_id") in _participants(m), "席位未参加本会议")
                cutoff = m["current_round"]
            if for_task_id is not None:
                t = _task(db, for_task_id)
                _check(t["meeting_id"] == meeting_id and t["round_no"] == m["current_round"]
                       and t["generation_epoch"] == m["generation_epoch"] and t["status"] == "waiting_external"
                       and t["kind"] in ("mcp_turn", "claude_review"), "任务不是本会议当前待回复的窗口席位")
                _check(for_seat_id is None or (t["seat_id"] == for_seat_id and t["kind"] == "mcp_turn"))
                if t["kind"] == "mcp_turn" or t["round_no"] == 1:
                    cutoff = t["round_no"]
                legacy = db.execute("PRAGMA user_version").fetchone()[0] < 6
                prompt = _turn_prompt(db, m, t) if legacy else t["prompt_text"]
                if t["kind"] == "mcp_turn" and t["seat_id"] == "web_chatgpt":
                    prompt = "".join(line_ for line_ in prompt.splitlines(keepends=True)
                                     if line_.rstrip("\r\n") != WORK_WARNING)
                extra["turn_prompt"] = delivery_prompt(prompt)
            visibility, params = _visibility(cutoff)
            tasks = self._tasks(db, m)
            if cutoff is not None:
                # 任务错误也可能引用本轮发言。
                for task in tasks:
                    if task["round_no"] >= cutoff:
                        task["error_text"] = None
            recent = db.execute("SELECT max(round_no) FROM rt_message WHERE meeting_id=?" + visibility,
                                (meeting_id, *params)).fetchone()[0]
            rows = db.execute(f"""SELECT * FROM rt_message WHERE meeting_id=? AND msg_id>? {visibility}
                ORDER BY msg_id LIMIT ?""", (meeting_id, after_msg_id, *params, limit + 1))
            messages, more = [], False
            for row in rows:
                if len(messages) == limit:
                    more = True
                    break
                msg = dict(row)
                body = msg.pop("full_text")
                if include_full or msg["round_no"] == recent:
                    if len(body) > max_chars:
                        extra["next_body_chars"] = len(body)
                        more = True
                        break
                    msg["full_text"] = body
                    max_chars -= len(body)
                messages.append(msg)
            result = dict(meeting=m, active_tasks=tasks, messages=messages, has_more=more,
                          next_after_msg_id=messages[-1]["msg_id"] if messages else after_msg_id, **extra)
        if readonly or for_task_id is not None or for_seat_id is not None:
            self.check_delivery(m)
            result["messages"] = redact_discussion(messages)
            result["active_tasks"] = redact_discussion(tasks)
            # 席位不需要本机通道配置、导出位置、收尾计划和被忽略问题的原文。
            result["meeting"] = redact_discussion({key: m[key] for key in (
                "meeting_id", "title", "topic", "scope", "effort", "max_rounds", "current_round", "status",
                "pause_reason", "state_version", "generation_epoch", "coordinator", "gate_seat",
                "enable_round_gate", "created_at", "updated_at")})
        elif not self._deliverable(m):
            # 仅授权主聊与本机管理台可查看原计划、核对已完成项并恢复收尾。
            m["context_snapshot"] = ""
            result["delivery_blocked"] = True
        if not readonly and for_task_id is not None and t["kind"] == "mcp_turn":
            _write_heartbeat(self.directory, meeting_id, t)
        return result

    def scheduler_state(self):
        """空闲巡检全程只读。跨进程取消也通过 running 集合传达。"""
        with self.read() as db:
            running = {tuple(r) for r in db.execute("""SELECT task_id,generation_epoch,attempt_no
                FROM rt_task WHERE status='running'""")}
            return running, db.execute(_PENDING).fetchone() is not None

    def claim_next_pending_auto_task(self):
        with self._write() as db:
            row = db.execute(_PENDING).fetchone()
            if row is None:
                return None
            t = dict(row)
            m = _meeting(db, t["meeting_id"])
            stamp = now()
            db.execute("""UPDATE rt_task SET status='running',started_at=?,updated_at=?
                          WHERE task_id=? AND status='pending'""", (stamp, stamp, t["task_id"]))
            if t["kind"] == "round_gate":
                live = db.execute("SELECT * FROM rt_seat WHERE seat_id=? AND enabled=1", (t["seat_id"],)).fetchone()
                seat = _roles(db, m["meeting_id"]).get("gate") or (dict(live) if live else None)
                if (not live or live["adapter_type"] not in GATE_ADAPTERS
                        or live["adapter_type"] != seat["adapter_type"] or seat["seat_id"] != t["seat_id"]):
                    db.execute("UPDATE rt_task SET status='failed',finished_at=?,error_text=? WHERE task_id=?",
                               (stamp, "提问席已停用或通道改变，请人工判断", t["task_id"]))
                    _pause(m, "gate_failed")
                    _save(db, m)
                    return None
                m = dict(m, effort="fast", workspace_path=None)
            elif t["kind"] == "claude_review":
                seat = _review_seat(db)
            else:
                seat = _participants(m)[t["seat_id"]]
            _save(db, m)
            t["prompt_text"] = delivery_prompt(t["prompt_text"], local=bool(local_workspace(m, seat)))
            return dict(t, status="running", started_at=stamp, updated_at=stamp,
                        meeting=m, seat=seat)

    def _interrupt(self, target=None):
        with self._write() as db:
            if target is None:
                _upgrade_turns(db)
            stamp = now()
            condition = " AND task_id=? AND generation_epoch=? AND attempt_no=?" if target else ""
            rows = db.execute(f"""UPDATE rt_task SET status='interrupted',finished_at=?,updated_at=?
                WHERE status='running'{condition} RETURNING meeting_id,kind""", (stamp, stamp, *(target or ()))).fetchall()
            interrupted_gates = {mid for mid, kind in rows if kind == "round_gate"}
            for mid in {r["meeting_id"] for r in rows}:
                m = _meeting(db, mid)
                if mid in interrupted_gates:
                    m["generation_epoch"] += 1
                    _pause(m, "gate_failed")
                _save(db, m)
            return len(rows)

    def mark_orphaned_running_interrupted(self):
        return self._interrupt()

    def interrupt_attempt(self, task_id, generation_epoch, attempt_no):
        self._interrupt((task_id, generation_epoch, attempt_no))

    @staticmethod
    def _finish(db, m, t, reply, status, error=None):
        stamp = now()
        updated = db.execute("""UPDATE rt_task SET status=?,error_text=?,finished_at=?,updated_at=?
            WHERE task_id=? AND status=? AND generation_epoch=? AND attempt_no=?""",
            (status, error, stamp, stamp, t["task_id"], t["status"], t["generation_epoch"], t["attempt_no"]))
        _check(updated.rowcount == 1, "任务已被其他操作处理")
        msg_id = None
        if reply is not None:
            msg_type = {"claude_review": "review", "round_gate": "gate_question"}.get(t["kind"], "speech")
            name = _speaker(db, _participants(m), t["seat_id"])["display_name"]
            msg_id = db.execute("""INSERT INTO rt_message(meeting_id,task_id,round_no,seat_id,sender_name,
                target_seat_id,target_label,summary,full_text,consensus,dissent_note,msg_type,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (m["meeting_id"], t["task_id"], t["round_no"], t["seat_id"], name, reply.get("target_seat_id"),
                 reply.get("target_label"), reply["summary"], reply["full_text"], reply.get("consensus"),
                 reply.get("dissent_note"), msg_type, stamp)).lastrowid
            db.execute("UPDATE rt_task SET result_msg_id=? WHERE task_id=?", (msg_id, t["task_id"]))
        if t["kind"] != "claude_review" and status in ("completed", "skipped"):
            _advance(db, m)
        return dict(_save(db, m), msg_id=msg_id, task_id=t["task_id"])

    def _auto_result(self, task_id, generation_epoch, attempt_no, reply, error, *, gate=False):
        with self._write() as db:
            t = _task(db, task_id)
            m = _meeting(db, t["meeting_id"])
            if (t["status"] != "running" or t["round_no"] != m["current_round"]
                    or t["generation_epoch"] != generation_epoch
                    or m["generation_epoch"] != generation_epoch or t["attempt_no"] != attempt_no):
                return {"status": "discarded"}
            if gate:
                _check(t["kind"] == "round_gate")
                questions = reply.get("questions") if isinstance(reply, dict) else None
                if (not isinstance(questions, list) or len(questions) > 3
                        or reply.get("need_host") is not bool(questions)):
                    invalid("统筹结果与问题不匹配")
                message = None
                if questions:
                    body = "\n".join(_text(q, "Q") for q in questions)
                    message = dict(summary=body[:512], full_text=body)
                    m["gate_questions_json"] = compact(questions)
                    if m["status"] == "active":
                        _pause(m, "need_host")
                return self._finish(db, m, t, message, "completed")
            if t["kind"] == "round_gate":
                # 通用发言接口不能把统筹结果写成参会票。
                _pause(m, "gate_failed")
                return self._finish(db, m, t, None, "failed", error or "需要专用统筹结果")
            return self._finish(db, m, t, reply, "completed" if reply else "failed", error)

    def complete_gate(self, task_id, *, generation_epoch, attempt_no, reply):
        return self._auto_result(task_id, generation_epoch, attempt_no, reply, None, gate=True)

    def complete_task_with_message(self, task_id, *, generation_epoch, attempt_no, reply):
        return self._auto_result(task_id, generation_epoch, attempt_no, reply, None)

    def fail_task(self, task_id, *, generation_epoch, attempt_no, error_text):
        return self._auto_result(task_id, generation_epoch, attempt_no, None, error_text[:2000])

    @_mutation
    def submit_mcp_reply(self, db, task_id, *, generation_epoch, raw_text, attempt_no=None, prompt_rev=None,
                         invitation=None):
        t = _task(db, task_id)
        m = _meeting(db, t["meeting_id"], mutable=True)
        _integer(generation_epoch, "generation_epoch")
        _check(t["kind"] in ("mcp_turn", "claude_review") and t["status"] == "waiting_external",
               "目标不是待回复的窗口席位")
        if (t["generation_epoch"] != generation_epoch or m["generation_epoch"] != generation_epoch
                or t["round_no"] != m["current_round"] or type(attempt_no) is not int
                or type(prompt_rev) is not int or (t["attempt_no"], t["prompt_rev"]) != (attempt_no, prompt_rev)):
            raise HubError("VERSION_CONFLICT", "任务修订已变化或不完整，请重新领取提示")
        if invitation is not None:
            _check(m["status"] == "active" and t["kind"] == "mcp_turn"
                   and t["meeting_id"] == invitation["meeting_id"] and t["seat_id"] == invitation["seat_id"]
                   and time() < invitation["expires"], "参会许可已失效")
        reply = parse_reply(raw_text, expected_task_id=task_id, known_seats=_participants(m))
        return self._finish(db, m, t, reply, "completed")

    @_mutation
    def ingest_web_reply(self, db, meeting_id, *, raw_text, forced_seat_id=None, forced_task_id=None,
                         forced_receipt=None, require_active=False):
        m = _meeting(db, meeting_id, mutable=True)
        if require_active:
            _check(m["status"] == "active", "自动回贴只允许在讨论中进行")
        pending = [dict(t) for t in db.execute("""SELECT task_id,seat_id,kind,generation_epoch,attempt_no,
            prompt_rev,stale FROM rt_task WHERE meeting_id=?
            AND kind='web_relay' AND status='waiting_external' AND prompt_text<>'' AND round_no=? AND generation_epoch=?""",
            (meeting_id, m["current_round"], m["generation_epoch"]))]
        result = resolve_web_attribution(raw_text, pending_web_tasks=pending, known_seats=_participants(m),
                                         forced_seat_id=forced_seat_id, forced_task_id=forced_task_id,
                                         forced_receipt=forced_receipt, require_receipt=require_active)
        if result["status"] == "needs_attribution":
            return result
        return self._finish(db, m, _task(db, result["task_id"]), result["reply"], "completed")

    @_mutation
    def pause_meeting(self, db, meeting_id):
        m = _meeting(db, meeting_id, mutable=True)
        _check(m["status"] == "active")
        _pause(m, "manual")
        return _save(db, m)

    @_mutation
    def resume_meeting(self, db, meeting_id):
        m = _meeting(db, meeting_id, mutable=True)
        _check_review(db, m)
        _check(m["pause_reason"] in ("manual", "consensus", "empty_round"))
        if m["gate_questions_json"]:
            _pause(m, "need_host")
        elif m["pause_reason"] in ("consensus", "empty_round"):
            _next_round(db, m)
        else:
            m.update(status="active", pause_reason=None)
            _advance(db, m)
        return _save(db, m)

    @staticmethod
    def _cancel_open(db, m):
        m["generation_epoch"] += 1
        stamp = now()
        db.execute("""UPDATE rt_task SET status='cancelled',updated_at=?,finished_at=?
            WHERE meeting_id=? AND status NOT IN ('completed','skipped','cancelled')""",
                   (stamp, stamp, m["meeting_id"]))

    @_mutation
    def cancel_meeting(self, db, meeting_id, *, expected_state_version=None):
        m = _meeting(db, meeting_id, mutable=True, expected_state_version=expected_state_version)
        reason = m["pause_reason"]
        if reason in ("need_host", "gate_failed", "empty_round"):
            if not _review_open(db, m):
                return _state(m)
        else:
            reason = "gate_failed" if _gate_open(db, m) else "manual"
        self._cancel_open(db, m)
        _pause(m, reason)
        return _save(db, m)

    @_mutation
    def answer_gate(self, db, meeting_id, *, expected_state_version, text):
        m = _meeting(db, meeting_id, mutable=True,
                     expected_state_version=_integer(expected_state_version, "expected_state_version"))
        _check_review(db, m)
        if m["pause_reason"] == "gate_failed":
            self._cancel_open(db, m)
        else:
            _check(m["pause_reason"] == "need_host" and m["gate_questions_json"])
        _host_message(db, m, text)
        m["gate_questions_json"] = None
        _next_round(db, m)
        return dict(_save(db, m), msg_id=m["last_interject_msg_id"])

    @_mutation
    def skip_gate(self, db, meeting_id, *, expected_state_version):
        m = _meeting(db, meeting_id, mutable=True,
                     expected_state_version=_integer(expected_state_version, "expected_state_version"))
        _check_review(db, m)
        gate = _gate(db, m)
        _check(m["pause_reason"] in ("need_host", "gate_failed") or gate and gate["status"] in ("pending", "running"))
        if m["gate_questions_json"]:
            dismissed = json.loads(m["dismissed_questions_json"]) + json.loads(m["gate_questions_json"])
            m["dismissed_questions_json"] = compact(list(dict.fromkeys(dismissed))[-20:])
            m["gate_questions_json"] = None
        if gate and gate["status"] != "completed":
            self._cancel_open(db, m)
        _next_round(db, m)
        return _save(db, m)

    @_mutation
    def add_rounds(self, db, meeting_id, *, count=1, expected_state_version=None):
        m = _meeting(db, meeting_id, mutable=True, expected_state_version=expected_state_version)
        m["max_rounds"] = _integer(m["max_rounds"] + _integer(count, "count", 1, 6), "max_rounds", 2, 8)
        if m["pause_reason"] in ("max_rounds", "consensus", "empty_round"):
            _check_review(db, m)
            _next_round(db, m)
        return _save(db, m)

    @_mutation
    def skip_task(self, db, task_id, *, expected_state_version=None):
        t = _task(db, task_id)
        m = _meeting(db, t["meeting_id"], mutable=True, expected_state_version=expected_state_version)
        _check(t["status"] not in ("completed", "skipped") and t["kind"] not in ("finalize", "round_gate"))
        return self._finish(db, m, t, None, "skipped")

    @_mutation
    def retry_task(self, db, task_id, *, expected_state_version=None):
        t = _task(db, task_id)
        m = _meeting(db, t["meeting_id"], mutable=True, expected_state_version=expected_state_version)
        _check(t["status"] in ("failed", "cancelled", "interrupted") and t["round_no"] == m["current_round"])
        if t["kind"] == "claude_review":
            _check(not _gate_open(db, m), "请先完成或跳过轮末统筹")
            if m["status"] == "active":
                _pause(m, "manual")
        elif t["kind"] == "round_gate":
            _check_review(db, m)
            _check(m["pause_reason"] == "gate_failed")
            m.update(status="active", pause_reason=None)
        status = _initial_status(db, t["kind"])
        db.execute("""UPDATE rt_task SET status=?,generation_epoch=?,attempt_no=attempt_no+1,error_text=NULL,
            started_at=NULL,finished_at=NULL,updated_at=? WHERE task_id=?""",
                   (status, m["generation_epoch"], now(), task_id))
        _refresh_prompt(db, m, _task(db, task_id))
        return _save(db, m)

    @_mutation
    def fallback_web(self, db, task_id, *, expected_state_version):
        t = _task(db, task_id)
        m = _meeting(db, t["meeting_id"], mutable=True,
                     expected_state_version=_integer(expected_state_version, "expected_state_version"))
        _check(t["kind"] == "mcp_turn" and t["status"] == "waiting_external"
               and t["round_no"] == m["current_round"] and t["generation_epoch"] == m["generation_epoch"])
        db.execute("""UPDATE rt_task SET kind='web_relay',attempt_no=attempt_no+1,prompt_rev=prompt_rev+1,
            prompt_text='',stale=0,updated_at=? WHERE task_id=?""", (now(), task_id))
        if m["status"] == "active":
            _advance(db, m)
        else:
            _refresh_prompt(db, m, _task(db, task_id))
        return dict(_save(db, m), task_id=task_id)

    @staticmethod
    def _web_target(db, task_id, *, expected_epoch=None, expected_attempt=None, expected_rev=None,
                    require_active=False):
        t = _task(db, task_id)
        m = _meeting(db, t["meeting_id"], mutable=True)
        if require_active:
            _check(m["status"] == "active", "会议已暂停，无法自动确认复制")
        _check(t["status"] == "waiting_external" and t["kind"] == "web_relay" and t["prompt_text"])
        token = (expected_epoch, expected_attempt, expected_rev)
        # _mutation 在此之前已查过旧回执。只有新提交必须证明复制了哪个修订。
        if not all(type(value) is int for value in token):
            invalid("复制前须提供完整的任务修订")
        if token != (t["generation_epoch"], t["attempt_no"], t["prompt_rev"]):
            raise HubError("VERSION_CONFLICT", "网页提示词已变化，请重新复制")
        return m, t

    def web_prompt(self, task_id, **conditions):
        with self.read() as db:
            meeting, task = self._web_target(db, task_id, **conditions)
        self.check_delivery(meeting)
        return delivery_prompt(task["prompt_text"])

    @_mutation(prepare=web_prompt)
    def mark_copied(self, db, task_id, *, snapshot, **conditions):
        m, t = self._web_target(db, task_id, **conditions)
        _check(snapshot == delivery_prompt(t["prompt_text"]), "网页提示词已变化，请重新复制")
        db.execute("UPDATE rt_task SET stale=0,updated_at=? WHERE task_id=?", (now(), task_id))
        return _save(db, m)

    @_mutation
    def append_host_interject(self, db, meeting_id, *, text):
        m = _meeting(db, meeting_id, mutable=True)
        _host_message(db, m, text)
        if _gate_open(db, m):
            self._cancel_open(db, m)
            if m["status"] == "active":
                _next_round(db, m)
            return dict(_save(db, m), msg_id=m["last_interject_msg_id"])
        key = (meeting_id, m["current_round"])
        db.execute("""UPDATE rt_task SET stale=1,prompt_rev=prompt_rev+1,updated_at=? WHERE meeting_id=? AND round_no=?
            AND kind IN ('web_relay','mcp_turn','claude_review') AND prompt_text<>''
            AND status NOT IN ('completed','skipped','cancelled')""", (now(), *key))
        for t in db.execute("""SELECT * FROM rt_task WHERE meeting_id=? AND round_no=?
                AND status IN ('pending','waiting_external') AND kind!='finalize'
                AND NOT (kind='web_relay' AND prompt_text='')""", key).fetchall():
            _refresh_prompt(db, m, dict(t))
        if m["pause_reason"] == "consensus":
            _pause(m, "manual")
        return dict(_save(db, m), msg_id=m["last_interject_msg_id"])

    @_mutation
    def request_claude_review(self, db, meeting_id):
        m = _meeting(db, meeting_id, mutable=True)
        _check(not _gate_open(db, m), "请先完成或跳过轮末统筹")
        _check(not db.execute("""SELECT 1 FROM rt_task WHERE meeting_id=? AND round_no=?
            AND kind='claude_review'""", (meeting_id, m["current_round"])).fetchone(), "本轮已申请冷审")
        if m["status"] == "active":
            _pause(m, "manual")
        task_id = _new_task(db, m, "claude", "claude_review")
        task = _task(db, task_id)
        return dict(_save(db, m), task_id=task_id, attempt_no=task["attempt_no"], prompt_rev=task["prompt_rev"])

    @_mutation
    def mark_ready_to_finalize(self, db, meeting_id, *, expected_state_version=None):
        m = _meeting(db, meeting_id, mutable=True, expected_state_version=expected_state_version)
        self._cancel_open(db, m)
        m["gate_questions_json"] = None
        _pause(m, "ready_to_finalize")
        seat = db.execute("""SELECT seat_id FROM rt_seat ORDER BY
            seat_id IS ? DESC, seat_id IS ? DESC, seat_id IS ? DESC, enabled DESC, sort_order LIMIT 1""",
            (m["coordinator"], m["initiator"], next(iter(_participants(m))))).fetchone()
        task_id = _new_task(db, m, seat[0], "finalize")
        return dict(_save(db, m), task_id=task_id)

    def _plan_receipts(self, meeting_id, *, takeover=False, **_):
        # 两个读快照依次关闭后，才进入 _mutation 的圆桌写锁。
        with self.read() as db:
            meeting = _meeting(db, meeting_id)
            claim = _claim(db, meeting["meeting_id"])
        raw = meeting["finalize_plan_json"]
        plan = _validate_plan(raw) if raw else []
        receipts = {}
        if plan:
            hub = Service(self.runtime, initialize=False)
            if hub.db.path.is_file():
                with hub.db.read() as db:
                    legacy_tail = False
                    for item in plan:
                        args = item["args"]
                        rid = args["request_id"].strip()
                        digest = request_digest(item["tool"].removeprefix("memory_"), args, args.get("workspace_path"))
                        if mid := confirmed_mid(db, rid, digest):
                            if legacy_tail:
                                raise HubError("RECEIPT_UNVERIFIED", "旧计划回执不连续，请核对原写入结果")
                            receipts[rid] = mid
                        elif not claim:
                            # 旧 v6 没有预留。只有已核实连续前缀、其余请求未被占用的原计划可显式接替。
                            if not takeover or not receipts or db.execute("""SELECT 1 FROM request_log
                                    WHERE request_id=? AND payload_hash!='reserved'""", (rid,)).fetchone():
                                raise HubError("RECEIPT_UNVERIFIED", "旧计划缺少可核实的执行依据")
                            legacy_tail = True
                        elif not reserved_request(db, rid):
                            raise HubError("RECEIPT_UNVERIFIED", "收尾项未找到可信回执或原预留，请先核对原写入结果")
                    if legacy_tail and (data_path(hub.db.directory, "backups/hub.sqlite3.pre_pull.bak").exists()
                                        or db.execute("SELECT 1 FROM hub_meta WHERE key='pending_pull'").fetchone()):
                        raise HubError("RECEIPT_UNVERIFIED", "原主库可能已经替换，请先核对恢复点中的回执")
            else:
                raise HubError("RECEIPT_UNVERIFIED", "主库不可用，无法核对收尾项")
        return (raw, meeting["state_version"], claim), plan, receipts

    @_mutation(prepare=_plan_receipts)
    def save_finalize_plan(self, db, meeting_id, *, finalize_plan_json, snapshot, commit,
                           expected_state_version=None, finalize_token=None, takeover=False):
        m = _meeting(db, meeting_id, expected_state_version=expected_state_version)
        _check(m["pause_reason"] == "ready_to_finalize", "请先结束讨论")
        meeting_id = m["meeting_id"]
        old, plan, receipts = snapshot
        claim = _check_plan_version(db, m, old)
        revised = _validate_plan(finalize_plan_json)
        if type(takeover) is not bool:
            invalid("takeover 须为布尔值")
        if old[0] is not None:
            _check(expected_state_version is not None, "改计划或接替前请核对最新会议版本")
            if takeover:
                _check(finalize_token is None and revised == plan, "接替时须保留原计划，认领后再修改")
            else:
                _authorize_claim(claim, m, finalize_token)
        else:
            _check(not takeover and finalize_token is None, "首次保存无需接替或令牌")
        flight = claim.get("writing")
        for index, item in enumerate(plan):
            key = item["args"]["request_id"].strip()
            if key in receipts or key == flight:
                _check(index < len(revised) and json.dumps(item, sort_keys=True) ==
                       json.dumps(revised[index], sort_keys=True), "已写入或在途的草稿项不能删除、移动或改写")
        m["finalize_plan_json"] = finalize_plan_json
        result = _save(db, m)
        token = uuid.uuid4().hex
        owner = dict(version=m["state_version"], token=hashlib.sha256(token.encode()).hexdigest(),
                     require_token=bool(revised) or old[0] is not None,
                     writing=flight if flight not in receipts else None)
        _save_claim(db, meeting_id, owner)
        pending = [item["args"]["request_id"].strip() for item in revised
                   if item["args"]["request_id"].strip() not in receipts]
        if pending:
            _reserve(self, db, meeting_id, pending, commit)
        return dict(result, finalize_token=token, completed=receipts, pending=pending)

    def _verify_finalization(self, meeting_id, *, linked_memory_ids, **_):
        if (not isinstance(linked_memory_ids, list)
                or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{32}", v) for v in linked_memory_ids)):
            invalid("linked_memory_ids 需要记忆 mid 列表")
        old, plan, receipts = self._plan_receipts(meeting_id)
        _check(old[0] is not None, "请先保存收尾草稿")
        _check(len(receipts) == len(plan), "草稿尚未全部写入主库或回执原参不匹配")
        _check(set(linked_memory_ids) == set(receipts.values()), "关联记忆与主库回执不一致")
        return old

    @_mutation(prepare=_verify_finalization)
    def finalize_meeting(self, db, meeting_id, *, final_summary, linked_memory_ids, snapshot, export_path=None,
                         finalize_token=None, expected_state_version=None):
        m = _meeting(db, meeting_id, expected_state_version=expected_state_version)
        claim = _check_plan_version(db, m, snapshot)
        _check(m["pause_reason"] == "ready_to_finalize", "请先结束讨论")
        if claim.get("require_token") or linked_memory_ids or finalize_token is not None:
            _authorize_claim(claim, m, finalize_token)
        _text(final_summary, "final_summary")
        if export_path is not None:
            line(export_path, "export_path", 4096)
        stamp = now()
        m.update(status="finalized", pause_reason=None, finalized_at=stamp, final_summary=final_summary,
                 linked_memory_ids_json=compact(linked_memory_ids), export_path=export_path)
        db.execute("""UPDATE rt_task SET status='completed',finished_at=?,updated_at=?
            WHERE meeting_id=? AND kind='finalize'""", (stamp, stamp, meeting_id))
        return _save(db, m)

    @_mutation
    def archive_meeting(self, db, meeting_id, *, commit, expected_state_version=None):
        m = _meeting(db, meeting_id, expected_state_version=expected_state_version)
        _check(m["status"] in ("finalized", "paused") or _gate_open(db, m), "请先暂停或定案")
        if m["pause_reason"] == "ready_to_finalize" and m["finalize_plan_json"]:
            _check(expected_state_version is not None, "终止收尾前请先确认当前会议版本")
            claim = _claim(db, m["meeting_id"])
            _check(not claim.get("writing"), "仍有在途项，请先核对或接替")
            if not claim:
                keys = [i["args"]["request_id"].strip() for i in _validate_plan(m["finalize_plan_json"])]
                if keys:
                    _reserve(self, db, m["meeting_id"], keys, commit, closing=True)
        self._cancel_open(db, m)
        m.update(status="archived", pause_reason=None, gate_questions_json=None)
        return _save(db, m)


def _claim(db, meeting_id):
    if db.execute("PRAGMA user_version").fetchone()[0] < 3:
        return {}
    row = db.execute("SELECT value_json FROM rt_prefs WHERE key=?", ("finalize:" + meeting_id,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save_claim(db, meeting_id, claim):
    db.execute("INSERT OR REPLACE INTO rt_prefs VALUES(?,?,?)", ("finalize:" + meeting_id, compact(claim), now()))


def _authorize_claim(claim, meeting, token):
    if (not isinstance(token, str) or claim.get("token") != hashlib.sha256(token.encode()).hexdigest()
            or claim.get("version") != meeting["state_version"] or meeting["pause_reason"] != "ready_to_finalize"):
        raise HubError("FORBIDDEN", "收尾执行资格缺失或已过期，请核对当前主聊与计划")


def _check_plan_version(db, m, old):
    claim = _claim(db, m["meeting_id"])
    if (m["finalize_plan_json"], m["state_version"], claim) != old:
        raise HubError("VERSION_CONFLICT", "核验回执期间收尾草稿已变化，请重新读取")
    return claim


def _issued(db, reservation):
    # 主库先预留，圆桌事务提交才生效。保存中断留下的无主预留不可永久占用普通请求。
    return db.execute("""SELECT 1 FROM rt_idempotency WHERE op IN ('save_finalize_plan','archive_meeting')
        AND request_id=? AND args_hash=?""", (reservation["save_id"], reservation["signature"])).fetchone()


def _reserve(store, db, meeting_id, pending, commit, *, closing=False):
    hub = Service(store.runtime, initialize=False)
    _check(hub.db.path.is_file(), "主库未就绪，无法预留收尾请求")
    marker = compact(dict(_reserved=meeting_id, save_id=commit[0], signature=commit[1]))
    with hub.db.write() as live:
        for rid in pending:
            row = live.execute("SELECT payload_hash,result_json FROM request_log WHERE request_id=?", (rid,)).fetchone()
            if row:
                if row["payload_hash"] != "reserved":
                    if closing:
                        continue  # 保留原回执，禁止终止时覆盖已写结果。
                    raise HubError("IDEMPOTENCY_CONFLICT", "草稿请求标识已被其他操作使用")
                previous = json.loads(row["result_json"])
                if _issued(db, previous):
                    _check(previous["_reserved"] == meeting_id, "草稿请求已被另一会议预留")
                    continue
            live.execute("INSERT OR REPLACE INTO request_log VALUES(?,'reserved',?,?)", (rid, marker, now()))


def _approved_sources(db, plan):
    """只认同一计划中已落库的续写回执。未执行的预留不能证明背景版本推进。"""
    for item in plan:
        if item["tool"] != "memory_supersede":
            continue
        args = item["args"]
        key = args["request_id"].strip()
        if not reserved_request(db, key):
            saved = lookup(db, key, request_digest("supersede", args, args.get("workspace_path")))
            if saved and saved.get("_effects"):
                yield {(ref["mid"], ref["vuid"]) for ref in saved["_effects"]}


@contextmanager
def claim_memory(hub, rid, digest, force, token):
    """调用方持有请求锁。圆桌认领、主库提交、释放在途标记依次完成，最后才允许视图同步。"""
    with file_lock(hub.db.directory / "finalize.lock"):
        with hub.db.read_strict() as live:
            row = reserved_request(live, rid)
            if not row and token is not None:
                _check(lookup(live, rid, digest) is not None, "没有匹配该请求的收尾计划")
        if not row:
            with hub.db.write() as live:
                yield live, None
            return
        reservation = json.loads(row[0])
        meeting_id = reservation["_reserved"]
        store = RoundtableStore(hub.runtime)
        _check(store.path.is_file(), "收尾计划暂不可用")
        with store._write() as db:
            issued = _issued(db, reservation)
            if issued:
                m = _meeting(db, meeting_id)
                claim = _claim(db, meeting_id)
                _authorize_claim(claim, m, token)
                plan = _validate_plan(m["finalize_plan_json"])
                item = next((i for i in plan if i["args"]["request_id"].strip() == rid), None)
                _check(item is not None and claim.get("writing") in (None, rid), "请求已撤回或仍有未核实的在途项")
                args = item["args"]
                expected = request_digest(item["tool"].removeprefix("memory_"), args, args.get("workspace_path"))
                if digest != expected or force != args.get("force", False):
                    raise HubError("IDEMPOTENCY_CONFLICT", "执行参数与收尾计划不一致")
                claim.update(writing=rid, attempt=uuid.uuid4().hex)
                _save_claim(db, meeting_id, claim)
            else:
                _meeting(db, meeting_id)
                _check(token is None, "计划尚未成功保存")
        try:
            # 非空计划与无主预留均需在写入时替换预留回执，只有前者可能引用背景。
            with hub.db.write() as live:
                yield live, context_sources(hub, live, m, _approved_sources(live, plan)) if issued else ()
        finally:
            if issued:
                with store._write() as db:
                    _save_claim(db, meeting_id, dict(claim, writing=None))


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        invalid("收尾草稿不能有重复字段")
    return result


def _validate_plan(raw):
    """草稿原样保存，只有席位自身可在另一次 MCP 调用中重放。"""
    try:
        plan = json.loads(_text(raw, "finalize_plan_json"), object_pairs_hook=_unique)
        compact(plan).encode("utf-8")
    except (ValueError, RecursionError):
        invalid("收尾草稿需要有效 JSON")
    if not isinstance(plan, list):
        invalid("收尾草稿需要数组")
    seen = set()
    common = {"request_id", "actor", "title", "body", "tags", "importance", "reason", "expires_at", "workspace_path"}
    for item in plan:
        if (not isinstance(item, dict) or set(item) != {"tool", "args"}
                or not isinstance(item["args"], dict) or item["tool"] not in ("memory_record", "memory_supersede")):
            invalid("每项须指定 memory_record 或 memory_supersede 及其 args")
        args = item["args"]
        rid = line(args.get("request_id"), "request_id")
        # MCP 缺省 actor 取决于窗口，而主库会把 actor 纳入幂等签名。
        line(args.get("actor"), "actor")
        if rid in seen:
            invalid("草稿中的 request_id 不能重复")
        seen.add(rid)
        if item["tool"] == "memory_record":
            fields = {"scope", "kind", "slot", "visibility", "pinned", "force"}
            if (not {"kind", "title", "body"} <= args.keys() or args["kind"] not in KINDS
                    or not ("scope" in args or "workspace_path" in args)):
                invalid("新增记忆缺少作用域、类型、标题或正文")
            if args["kind"] in REQUIRED_SLOT:
                line(args.get("slot"), "slot")
            visibility_value(args.get("visibility", "shareable"))
            for key in ("force", "pinned"):
                if key in args and type(args[key]) is not bool:
                    invalid(f"{key} 必须是布尔值")
        else:
            fields = {"mid", "expected_vid", "expected_vuid"}
            if (not isinstance(args.get("mid"), str) or not re.fullmatch("[0-9a-f]{32}", args["mid"])
                    or not ("expected_vid" in args or "expected_vuid" in args)):
                invalid("更新记忆缺少 mid 或期望版本")
            if "expected_vid" in args:
                _integer(args["expected_vid"], "expected_vid", 1)
            if "expected_vuid" in args:
                vuid = args["expected_vuid"]
                if not is_uuid4(vuid) or str(uuid.UUID(vuid)) != vuid.lower():
                    invalid("expected_vuid 无效")
        if args.keys() - common - fields:
            invalid("草稿含未知参数")
        for key in args.keys() - {"tags", "importance", "pinned", "force", "expected_vid"}:
            if not isinstance(args[key], str):
                invalid(f"{key} 必须是文本")
            if key in ("title", "actor", "scope", "workspace_path", "slot"):
                line(args[key], key, {"title": 512, "workspace_path": 1024}.get(key, 256))
        validate_body(args.get("body", ""))
        if "tags" in args and not isinstance(args["tags"], list):
            invalid("tags 需要列表")
        validate_tags(args.get("tags"))
        weight(args.get("importance", 0.5))
        expiration(args.get("expires_at"))
    return plan
