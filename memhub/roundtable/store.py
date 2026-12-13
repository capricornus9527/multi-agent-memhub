"""独立 WAL、写入幂等与圆桌状态迁移。锁内只处理本库和纯内存计算。"""
from contextlib import closing, contextmanager
from functools import partial, wraps
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import uuid

from ..config import WAL_LIMIT, project_path
from ..db import Database, _setup, file_lock
from ..models import (KINDS, REQUIRED_SLOT, HubError, compact, expiration, flag, invalid,
                      is_uuid4, line, now, validate_body, validate_tags, visibility_value, weight)
from ..service import Service
from .protocol import build_turn_prompt, parse_reply, reject_prompt, resolve_web_attribution

ROUNDTABLE_SCHEMA_VERSION = 3

_AVATARS = json.loads((Path(__file__).parents[1] / "web_assets/rt_avatars.json").read_text("utf-8"))
_DEFAULT_NAMES = {s["seat_id"]: s["default_name"] for s in _AVATARS["seats"]}
_STYLES = tuple(s["id"] for s in _AVATARS["styles"])
_HOST_AVATARS = tuple(a["id"] for a in _AVATARS["host"]["avatars"])
_SKINS = {s["seat_id"]: tuple(k["id"] for k in s["skins"]) for s in _AVATARS["seats"] if s["skins"]}

_SCHEMA = """
CREATE TABLE rt_meeting(
    meeting_id TEXT PRIMARY KEY, title TEXT NOT NULL, topic TEXT NOT NULL, scope TEXT,
    effort TEXT NOT NULL CHECK(effort IN ('fast','balanced','deep')),
    max_rounds INTEGER NOT NULL CHECK(max_rounds BETWEEN 2 AND 8),
    current_round INTEGER NOT NULL CHECK(current_round BETWEEN 1 AND max_rounds),
    status TEXT NOT NULL CHECK(status IN ('active','paused','finalized','archived')),
    pause_reason TEXT CHECK(pause_reason IN ('manual','consensus','max_rounds','ready_to_finalize')),
    state_version INTEGER NOT NULL DEFAULT 1, generation_epoch INTEGER NOT NULL DEFAULT 0,
    last_interject_msg_id INTEGER NOT NULL DEFAULT 0,
    participants_snapshot_json TEXT NOT NULL, context_snapshot TEXT NOT NULL, source_change_seq INTEGER NOT NULL,
    final_summary TEXT, finalize_plan_json TEXT, linked_memory_ids_json TEXT, export_path TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finalized_at TEXT,
    CHECK((status='paused')=(pause_reason IS NOT NULL))
) STRICT;
CREATE TABLE rt_seat(
    seat_id TEXT PRIMARY KEY, adapter_type TEXT NOT NULL, display_name TEXT NOT NULL,
    avatar_key TEXT NOT NULL, accent_color TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    is_default_selected INTEGER NOT NULL CHECK(is_default_selected IN (0,1)), config_json TEXT NOT NULL,
    sort_order INTEGER NOT NULL, updated_at TEXT NOT NULL
) STRICT;
CREATE TABLE rt_task(
    task_id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL REFERENCES rt_meeting, round_no INTEGER NOT NULL,
    seat_id TEXT NOT NULL REFERENCES rt_seat,
    kind TEXT NOT NULL CHECK(kind IN ('auto_turn','web_relay','mcp_turn','claude_review','finalize')),
    attempt_no INTEGER NOT NULL DEFAULT 1, generation_epoch INTEGER NOT NULL,
    prompt_rev INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL CHECK(status IN ('pending','running','waiting_external','completed','failed',
                                          'skipped','cancel_requested','cancelled','interrupted')),
    stale INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0,1)), prompt_text TEXT NOT NULL DEFAULT '',
    error_text TEXT, result_msg_id INTEGER REFERENCES rt_message, started_at TEXT, finished_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(meeting_id,round_no,seat_id,kind)
) STRICT;
CREATE INDEX rt_pending ON rt_task(status,kind,created_at);
CREATE TABLE rt_message(
    msg_id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_id TEXT NOT NULL REFERENCES rt_meeting,
    task_id TEXT UNIQUE REFERENCES rt_task, round_no INTEGER NOT NULL, seat_id TEXT NOT NULL,
    sender_name TEXT NOT NULL, target_seat_id TEXT, target_label TEXT, summary TEXT NOT NULL, full_text TEXT NOT NULL,
    consensus INTEGER CHECK(consensus IN (0,1)), dissent_note TEXT,
    msg_type TEXT NOT NULL CHECK(msg_type IN ('speech','host_interject','system','error','review')),
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX rt_history ON rt_message(meeting_id,msg_id);
CREATE TABLE rt_idempotency(
    request_id TEXT PRIMARY KEY, op TEXT NOT NULL, args_hash TEXT NOT NULL,
    response_json TEXT NOT NULL, created_at TEXT NOT NULL
) STRICT;
"""
_SEATS = (
    ("antigravity", "mcp_agent", "Antigravity", "antigravity", "#457bc3", 1),
    ("codex", "codex_cli", "Codex", "codex", "#279483", 1),
    ("claude", "mcp_agent", "Claude", "claude", "#bf694c", 0),
    ("web_chatgpt", "web_relay", "ChatGPT", "chatgpt", "#288967", 0),
    ("web_gemini", "web_relay", "Gemini", "gemini", "#756ac9", 0),
)
_KINDS = {"codex_cli": "auto_turn", "openai_compat": "auto_turn",
          "mcp_agent": "mcp_turn", "web_relay": "web_relay"}
_PENDING = """SELECT t.* FROM rt_task t JOIN rt_meeting m USING(meeting_id)
    WHERE t.status='pending' AND t.kind='auto_turn' AND m.status='active'
    AND t.round_no=m.current_round AND t.generation_epoch=m.generation_epoch
    ORDER BY t.created_at,t.rowid LIMIT 1"""


class EngineLease:
    def __init__(self, lock_path: Path):
        self.path = project_path(lock_path)
        self._lock = None

    @property
    def is_leader(self):
        return self._lock is not None

    def try_acquire(self):
        if self.is_leader:
            return True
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
            with self.path.open("rb", buffering=0) as f:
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


def _mutation(method=None, *, prepare=None):
    """把重放检查、业务写入、结果固化放在同一个事务内。快照不是调用方参数。"""
    if method is None:
        return partial(_mutation, prepare=prepare)

    @wraps(method)
    def write(self, *args, request_id, **kwargs):
        rid = line(request_id, "request_id")
        payload = {k: v for k, v in kwargs.items() if k not in ("context_snapshot", "source_change_seq")}
        encoded = json.dumps([args, payload], sort_keys=True, allow_nan=False, ensure_ascii=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()

        def replay(db):
            row = db.execute("SELECT * FROM rt_idempotency WHERE request_id=?", (rid,)).fetchone()
            if row:
                if row["op"] != method.__name__ or row["args_hash"] != digest:
                    raise HubError("IDEMPOTENCY_CONFLICT", "request_id 已用于其他操作或参数")
                return json.loads(row["response_json"])

        if prepare:
            if not self.path.is_file():
                raise HubError("NOT_FOUND", "会议不存在")
            # 已提交的重放不依赖主库当前可用性。锁内仍须防并发重放。
            with self.read() as db:
                if (cached := replay(db)) is not None:
                    return cached
            kwargs["snapshot"] = prepare(self, *args, **kwargs)
        with self._write() as db:
            if (cached := replay(db)) is not None:
                return cached
            result = method(self, db, *args, **kwargs)
            if result.get("status") != "needs_attribution":
                db.execute("INSERT INTO rt_idempotency VALUES(?,?,?,?,?)",
                           (rid, method.__name__, digest, compact(result), now()))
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


def _meeting(db, mid, *, mutable=False, expected_state_version=None):
    row = db.execute("SELECT * FROM rt_meeting WHERE meeting_id=?", (line(mid, "meeting_id"),)).fetchone()
    if not row:
        raise HubError("NOT_FOUND", "会议不存在")
    if expected_state_version is not None:
        if _integer(expected_state_version, "expected_state_version") != row["state_version"]:
            raise HubError("VERSION_CONFLICT", "会议已变化，请刷新后重试")
    if mutable:
        _check(row["status"] in ("active", "paused") and row["pause_reason"] != "ready_to_finalize")
    return dict(row)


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
    if version != ROUNDTABLE_SCHEMA_VERSION:
        raise HubError("SCHEMA_MISMATCH", "圆桌数据库未就绪")
    row = db.execute("SELECT value_json FROM rt_prefs WHERE key='appearance'").fetchone()
    return _appearance(json.loads(row[0]) if row else {})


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
                              "state_version", "generation_epoch", "last_interject_msg_id")}


def _pause(m, reason):
    m.update(status="paused", pause_reason=reason)


def _check_review(db, m):
    _check(not db.execute("""SELECT 1 FROM rt_task WHERE meeting_id=? AND kind='claude_review'
        AND status='waiting_external'""", (m["meeting_id"],)).fetchone(), "请先处理待回复的独立冷审")


def _turn_prompt(db, m, t):
    rows = db.execute("""SELECT round_no,seat_id,sender_name,summary,full_text,msg_type FROM rt_message
        WHERE meeting_id=? AND msg_type IN ('speech','host_interject') ORDER BY msg_id""", (m["meeting_id"],))
    history, notes = [], []
    for row in rows:
        (notes if row["msg_type"] == "host_interject" else history).append(dict(row))
    participants = _participants(m)
    return build_turn_prompt(meeting=m, task=t, seat=_speaker(db, participants, t["seat_id"]),
                             participants={sid: s["display_name"] for sid, s in participants.items()},
                             host_name=_read_appearance(db)["host_name"],
                             prior_messages=history, host_notes=notes)


def _refresh_prompt(db, m, t):
    prompt = _turn_prompt(db, m, t)
    db.execute("UPDATE rt_task SET prompt_text=? WHERE task_id=?", (prompt, t["task_id"]))


def _new_task(db, m, seat_id, kind):
    stamp = now()
    task_id = "T" + uuid.uuid4().hex
    status = "pending" if kind == "auto_turn" else "waiting_external"
    db.execute("""INSERT INTO rt_task(task_id,meeting_id,round_no,seat_id,kind,generation_epoch,
                  status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
               (task_id, m["meeting_id"], m["current_round"], seat_id, kind, m["generation_epoch"],
                status, stamp, stamp))
    if kind != "finalize":
        _refresh_prompt(db, m, _task(db, task_id))
    return task_id


def _advance(db, m):
    """第一轮同时建槽。后续轮次自动席全部完成或跳过才开放外部席。"""
    if m["status"] != "active":
        return
    seats = _participants(m)
    key = (m["meeting_id"], m["current_round"])
    tasks = {t["seat_id"]: t for t in db.execute("""SELECT seat_id,status,kind FROM rt_task
        WHERE meeting_id=? AND round_no=? AND kind IN ('auto_turn','web_relay','mcp_turn')""", key)}
    done = ("completed", "skipped")
    waiting = False
    for seat_id, seat in seats.items():
        if _KINDS[seat["adapter_type"]] == "auto_turn":
            if seat_id not in tasks:
                _new_task(db, m, seat_id, "auto_turn")
                waiting = True
            elif tasks[seat_id]["status"] not in done:
                waiting = True
    if waiting and m["current_round"] > 1:
        return
    for seat_id, seat in seats.items():
        kind = _KINDS[seat["adapter_type"]]
        if kind != "auto_turn" and seat_id not in tasks:
            _new_task(db, m, seat_id, kind)
            waiting = True
    if waiting or any(t["status"] not in done for t in tasks.values()):
        return
    votes = db.execute("""SELECT count(*),sum(consensus IS 1) FROM rt_message
        WHERE meeting_id=? AND round_no=? AND msg_id>? AND msg_type='speech'""",
                       (*key, m["last_interject_msg_id"])).fetchone()
    if m["current_round"] >= 2 and votes[0] >= 2 and votes[0] == votes[1]:
        _pause(m, "consensus")
    elif m["current_round"] >= m["max_rounds"]:
        _pause(m, "max_rounds")
    else:
        m["current_round"] += 1
        _advance(db, m)


class RoundtableStore:
    def __init__(self, root: Path):
        self.root = project_path(root)
        self.directory = project_path(self.root / "data")
        self.path = project_path(self.directory / "roundtable.sqlite3")
        self.lock = project_path(self.directory / "roundtable.lock")
        for suffix in ("-wal", "-shm", "-journal"):
            project_path(str(self.path) + suffix)

    @contextmanager
    def _write(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock), closing(sqlite3.connect(self.path, autocommit=True)) as db:
            _setup(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    db.executescript(_SCHEMA)
                    db.executemany("INSERT INTO rt_seat VALUES(?,?,?,?,?,1,?,'{}',?,?)",
                                   [(*seat, i, now()) for i, seat in enumerate(_SEATS)])
                elif version == 1:
                    db.execute("ALTER TABLE rt_task ADD COLUMN prompt_rev INTEGER NOT NULL DEFAULT 1")
                    # 旧包只有裸任务号，升级后须重新复制。同步重建首轮冷审包。
                    rows = db.execute("""SELECT * FROM rt_task WHERE status='waiting_external'
                        AND kind IN ('web_relay','claude_review')""").fetchall()
                    meetings = {}
                    for t in rows:
                        mid = t["meeting_id"]
                        if mid not in meetings:
                            meetings[mid] = _meeting(db, mid)
                        _refresh_prompt(db, meetings[mid], dict(t))
                    for m in meetings.values():
                        _save(db, m)
                    db.execute("UPDATE rt_task SET stale=1 WHERE kind='web_relay' AND status='waiting_external'")
                elif version not in (2, ROUNDTABLE_SCHEMA_VERSION):
                    raise HubError("SCHEMA_MISMATCH", "不支持的圆桌数据库版本")
                if version < 3:
                    db.execute("""CREATE TABLE IF NOT EXISTS rt_prefs(
                        key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL) STRICT""")
                    db.execute(f"PRAGMA user_version={ROUNDTABLE_SCHEMA_VERSION}")
                yield db
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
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
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, autocommit=True)) as db:
            _setup(db, readonly=True)
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone()[0] not in (1, 2, ROUNDTABLE_SCHEMA_VERSION):
                raise HubError("SCHEMA_MISMATCH", "圆桌数据库未就绪")
            yield db

    def get_appearance(self):
        if not self.path.exists():
            return _appearance({})
        # 复用严格读的空闲库与活跃 WAL 两条路径。只用本实例的 path 和 read，避免 GET 新建边车。
        with Database.read_strict(self) as db:
            return _read_appearance(db)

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
                         accent_color=color, enabled=1, is_default_selected=selected, config_json="{}",
                         sort_order=i, updated_at=None)
                    for i, (sid, adapter, name, avatar, color, selected) in enumerate(_SEATS)]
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
        if not isinstance(config, dict) or config.keys() - {"explicit_bin", "timeout_s"}:
            invalid("仅允许本地非敏感席位配置")
        if "explicit_bin" in config:
            line(config["explicit_bin"], "explicit_bin", 1024)
        if "timeout_s" in config:
            _integer(config["timeout_s"], "timeout_s", 1, 3600)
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

    @_mutation
    def create_meeting(self, db, *, title, topic, seat_ids, scope=None, effort="balanced", max_rounds=5,
                       context_snapshot="", source_change_seq=0):
        title = line(title, "title")
        _text(topic, "topic")
        if scope is not None:
            scope = line(scope, "scope")
        _integer(max_rounds, "max_rounds", 2, 8)
        if effort not in ("fast", "balanced", "deep"):
            invalid("思考力度无效")
        seats = {r["seat_id"]: dict(r) for r in db.execute("SELECT * FROM rt_seat WHERE enabled=1")}
        if (not isinstance(seat_ids, list) or not seat_ids
                or any(not isinstance(s, str) or s not in seats for s in seat_ids)
                or len(set(seat_ids)) != len(seat_ids)):
            invalid("需要不重复且启用的席位")
        mid, stamp = uuid.uuid4().hex, now()
        db.execute("""INSERT INTO rt_meeting(meeting_id,title,topic,scope,effort,max_rounds,current_round,
            status,participants_snapshot_json,context_snapshot,source_change_seq,created_at,updated_at)
            VALUES(?,?,?,?,?,?,1,'active',?,?,?,?,?)""",
                   (mid, title, topic, scope, effort, max_rounds, compact([seats[s] for s in seat_ids]),
                    context_snapshot, source_change_seq, stamp, stamp))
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

    @staticmethod
    def _tasks(db, m, *, relay=False):
        if m["status"] in ("finalized", "archived"):
            return []
        condition = "kind='finalize'" if m["pause_reason"] == "ready_to_finalize" else "status NOT IN ('completed','skipped')"
        fields = "task_id,round_no,seat_id,kind,attempt_no,generation_epoch,status,error_text,updated_at"
        if db.execute("PRAGMA user_version").fetchone()[0] == 1:
            # 旧库首次写入前不展示无法校验的网页提示词。
            fields += ",1 AS prompt_rev,CASE WHEN kind='web_relay' THEN 1 ELSE stale END AS stale"
            relay = False
        else:
            fields += ",prompt_rev,stale"
        if relay:
            fields += ",CASE WHEN kind='web_relay' THEN prompt_text END AS prompt_text"
        return [dict(t) for t in db.execute(f"""SELECT {fields} FROM rt_task WHERE meeting_id=?
                AND {condition} AND NOT (kind='claude_review' AND status='cancelled' AND round_no<?)
                ORDER BY rowid""", (m["meeting_id"], m["current_round"]))]

    def poll_meeting(self, meeting_id, *, after_id=0, state_version=-1):
        _integer(after_id, "after_id")
        _integer(state_version, "state_version", -1)
        with self.read() as db:
            m = _meeting(db, meeting_id)
            messages = [dict(r) for r in db.execute(
                "SELECT * FROM rt_message WHERE meeting_id=? AND msg_id>? ORDER BY msg_id LIMIT 100",
                (meeting_id, after_id))]
            result = dict(state_version=m["state_version"], messages=messages)
            if state_version != m["state_version"]:
                tasks = self._tasks(db, m, relay=True)
                result.update(_state(m), active_tasks=tasks,
                              running_seat_ids=[t["seat_id"] for t in tasks if t["status"] == "running"])
            return result

    def read_detail(self, meeting_id, *, after_msg_id=0, limit=100, include_full=False, max_chars=24000,
                    for_task_id=None):
        _integer(after_msg_id, "after_msg_id")
        _integer(limit, "limit", 1, 500)
        _integer(max_chars, "max_chars", 1, 262144)
        if type(include_full) is not bool:
            invalid("include_full 需要布尔值")
        with self.read() as db:
            m = _meeting(db, meeting_id)
            extra = {}
            visibility = ""
            if for_task_id is not None:
                t = _task(db, for_task_id)
                _check(t["meeting_id"] == meeting_id and t["round_no"] == m["current_round"]
                       and t["generation_epoch"] == m["generation_epoch"] and t["status"] == "waiting_external"
                       and t["kind"] in ("mcp_turn", "claude_review"), "任务不是本会议当前待回复的窗口席位")
                extra["turn_prompt"] = t["prompt_text"] if "prompt_rev" in t else _turn_prompt(db, m, t)
                if t["round_no"] == 1:
                    visibility = " AND msg_type='host_interject'"
            recent = db.execute("SELECT max(round_no) FROM rt_message WHERE meeting_id=?" + visibility,
                                (meeting_id,)).fetchone()[0]
            rows = db.execute(f"""SELECT * FROM rt_message WHERE meeting_id=? AND msg_id>? {visibility}
                ORDER BY msg_id LIMIT ?""", (meeting_id, after_msg_id, limit + 1))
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
            return dict(meeting=m, active_tasks=self._tasks(db, m), messages=messages, has_more=more,
                        next_after_msg_id=messages[-1]["msg_id"] if messages else after_msg_id, **extra)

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
            _save(db, m)
            return dict(t, status="running", started_at=stamp, updated_at=stamp,
                        meeting=m, seat=_participants(m)[t["seat_id"]])

    def mark_orphaned_running_interrupted(self):
        with self._write() as db:
            stamp = now()
            rows = db.execute("""UPDATE rt_task SET status='interrupted',finished_at=?,updated_at=?
                WHERE status='running' RETURNING meeting_id""", (stamp, stamp)).fetchall()
            for mid in {r[0] for r in rows}:
                _save(db, _meeting(db, mid))
            return len(rows)

    def interrupt_attempt(self, task_id, generation_epoch, attempt_no):
        with self._write() as db:
            stamp = now()
            row = db.execute("""UPDATE rt_task SET status='interrupted',finished_at=?,updated_at=?
                WHERE task_id=? AND generation_epoch=? AND attempt_no=? AND status='running'
                RETURNING meeting_id""", (stamp, stamp, task_id, generation_epoch, attempt_no)).fetchone()
            if row:
                _save(db, _meeting(db, row[0]))

    @staticmethod
    def _finish(db, m, t, reply, status, error=None):
        stamp = now()
        updated = db.execute("""UPDATE rt_task SET status=?,error_text=?,finished_at=?,updated_at=?
            WHERE task_id=? AND status=? AND generation_epoch=? AND attempt_no=?""",
            (status, error, stamp, stamp, t["task_id"], t["status"], t["generation_epoch"], t["attempt_no"]))
        _check(updated.rowcount == 1, "任务已被其他操作处理")
        msg_id = None
        if reply is not None:
            review = t["kind"] == "claude_review"
            name = _speaker(db, _participants(m), t["seat_id"])["display_name"]
            msg_id = db.execute("""INSERT INTO rt_message(meeting_id,task_id,round_no,seat_id,sender_name,
                target_seat_id,target_label,summary,full_text,consensus,dissent_note,msg_type,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (m["meeting_id"], t["task_id"], t["round_no"], t["seat_id"], name, reply.get("target_seat_id"),
                 reply.get("target_label"), reply["summary"], reply["full_text"], reply.get("consensus"),
                 reply.get("dissent_note"), "review" if review else "speech", stamp)).lastrowid
            db.execute("UPDATE rt_task SET result_msg_id=? WHERE task_id=?", (msg_id, t["task_id"]))
        if t["kind"] != "claude_review" and status in ("completed", "skipped"):
            _advance(db, m)
        return dict(_save(db, m), msg_id=msg_id, task_id=t["task_id"])

    def _auto_result(self, task_id, generation_epoch, attempt_no, reply, error):
        with self._write() as db:
            t = _task(db, task_id)
            m = _meeting(db, t["meeting_id"])
            if (t["status"] != "running" or t["generation_epoch"] != generation_epoch
                    or m["generation_epoch"] != generation_epoch or t["attempt_no"] != attempt_no):
                return {"status": "discarded"}
            return self._finish(db, m, t, reply, "completed" if reply else "failed", error)

    def complete_task_with_message(self, task_id, *, generation_epoch, attempt_no, reply):
        return self._auto_result(task_id, generation_epoch, attempt_no, reply, None)

    def fail_task(self, task_id, *, generation_epoch, attempt_no, error_text):
        return self._auto_result(task_id, generation_epoch, attempt_no, None, error_text[:2000])

    @_mutation
    def submit_mcp_reply(self, db, task_id, *, generation_epoch, raw_text):
        t = _task(db, task_id)
        m = _meeting(db, t["meeting_id"], mutable=True)
        _integer(generation_epoch, "generation_epoch")
        _check(t["kind"] in ("mcp_turn", "claude_review") and t["status"] == "waiting_external",
               "目标不是待回复的窗口席位")
        if t["generation_epoch"] != generation_epoch or m["generation_epoch"] != generation_epoch:
            raise HubError("VERSION_CONFLICT", "任务代次已变化")
        reply = parse_reply(raw_text, expected_task_id=task_id, known_seats=_participants(m))
        return self._finish(db, m, t, reply, "completed")

    @_mutation
    def ingest_web_reply(self, db, meeting_id, *, raw_text, forced_seat_id=None, forced_task_id=None):
        m = _meeting(db, meeting_id, mutable=True)
        pending = [dict(t) for t in db.execute("""SELECT task_id,seat_id,kind,generation_epoch,attempt_no,
            prompt_rev,stale FROM rt_task WHERE meeting_id=?
            AND kind='web_relay' AND status='waiting_external' AND round_no=? AND generation_epoch=?""",
            (meeting_id, m["current_round"], m["generation_epoch"]))]
        result = resolve_web_attribution(raw_text, pending_web_tasks=pending, known_seats=_participants(m),
                                         forced_seat_id=forced_seat_id, forced_task_id=forced_task_id)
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
        _check(m["pause_reason"] in ("manual", "consensus"))
        if m["pause_reason"] == "consensus":
            _check(m["current_round"] < m["max_rounds"], "请先增加轮次")
            m["current_round"] += 1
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
        self._cancel_open(db, m)
        _pause(m, "manual")
        return _save(db, m)

    @_mutation
    def add_rounds(self, db, meeting_id, *, count=1, expected_state_version=None):
        m = _meeting(db, meeting_id, mutable=True, expected_state_version=expected_state_version)
        m["max_rounds"] = _integer(m["max_rounds"] + _integer(count, "count", 1, 6), "max_rounds", 2, 8)
        if m["pause_reason"] in ("max_rounds", "consensus"):
            _check_review(db, m)
            m.update(status="active", pause_reason=None, current_round=m["current_round"] + 1)
            _advance(db, m)
        return _save(db, m)

    @_mutation
    def skip_task(self, db, task_id, *, expected_state_version=None):
        t = _task(db, task_id)
        m = _meeting(db, t["meeting_id"], mutable=True, expected_state_version=expected_state_version)
        _check(t["status"] not in ("completed", "skipped") and t["kind"] != "finalize")
        return self._finish(db, m, t, None, "skipped")

    @_mutation
    def retry_task(self, db, task_id, *, expected_state_version=None):
        t = _task(db, task_id)
        m = _meeting(db, t["meeting_id"], mutable=True, expected_state_version=expected_state_version)
        _check(t["status"] in ("failed", "cancelled", "interrupted") and t["round_no"] == m["current_round"])
        if t["kind"] == "claude_review" and m["status"] == "active":
            _pause(m, "manual")
        status = "pending" if t["kind"] == "auto_turn" else "waiting_external"
        db.execute("""UPDATE rt_task SET status=?,generation_epoch=?,attempt_no=attempt_no+1,error_text=NULL,
            started_at=NULL,finished_at=NULL,updated_at=? WHERE task_id=?""",
                   (status, m["generation_epoch"], now(), task_id))
        _refresh_prompt(db, m, _task(db, task_id))
        return _save(db, m)

    @_mutation
    def mark_copied(self, db, task_id):
        t = _task(db, task_id)
        m = _meeting(db, t["meeting_id"], mutable=True)
        _check(t["status"] == "waiting_external" and t["kind"] == "web_relay")
        db.execute("UPDATE rt_task SET stale=0,updated_at=? WHERE task_id=?", (now(), task_id))
        return dict(_save(db, m), prompt_text=t["prompt_text"])

    @_mutation
    def append_host_interject(self, db, meeting_id, *, text):
        m = _meeting(db, meeting_id, mutable=True)
        _text(text, "text")
        reject_prompt(text)
        key = (meeting_id, m["current_round"])
        m["last_interject_msg_id"] = db.execute("""INSERT INTO rt_message(meeting_id,round_no,seat_id,
            sender_name,summary,full_text,msg_type,created_at) VALUES(?,?,'host',?,?,?,'host_interject',?)""",
            (*key, _read_appearance(db)["host_name"], text[:60], text, now())).lastrowid
        db.execute("""UPDATE rt_task SET stale=1,prompt_rev=prompt_rev+1,updated_at=? WHERE meeting_id=? AND round_no=?
            AND kind='web_relay' AND status NOT IN ('completed','skipped')""", (now(), *key))
        for t in db.execute("""SELECT * FROM rt_task WHERE meeting_id=? AND round_no=?
                AND status IN ('pending','waiting_external') AND kind!='finalize'""", key).fetchall():
            _refresh_prompt(db, m, dict(t))
        if m["pause_reason"] == "consensus":
            _pause(m, "manual")
        return dict(_save(db, m), msg_id=m["last_interject_msg_id"])

    @_mutation
    def request_claude_review(self, db, meeting_id):
        m = _meeting(db, meeting_id, mutable=True)
        _check(not db.execute("""SELECT 1 FROM rt_task WHERE meeting_id=? AND round_no=?
            AND kind='claude_review'""", (meeting_id, m["current_round"])).fetchone(), "本轮已申请冷审")
        if m["status"] == "active":
            _pause(m, "manual")
        task_id = _new_task(db, m, "claude", "claude_review")
        return dict(_save(db, m), task_id=task_id)

    @_mutation
    def mark_ready_to_finalize(self, db, meeting_id, *, expected_state_version=None):
        m = _meeting(db, meeting_id, mutable=True, expected_state_version=expected_state_version)
        self._cancel_open(db, m)
        _pause(m, "ready_to_finalize")
        task_id = _new_task(db, m, "antigravity", "finalize")
        return dict(_save(db, m), task_id=task_id)

    def _plan_receipts(self, meeting_id, **_):
        # 两个读快照依次关闭后，才进入 _mutation 的圆桌写锁。
        raw = self.get_meeting(meeting_id)["finalize_plan_json"]
        plan = json.loads(raw) if raw else []
        receipts = {}
        if plan:
            hub = Service(self.root, initialize=False)
            if hub.db.path.is_file():
                with hub.db.read() as db:
                    for item in plan:
                        rid = item["args"]["request_id"].strip()
                        row = db.execute("""SELECT r.payload_hash,v.mid FROM request_log r
                            JOIN version v ON v.vid=json_extract(r.result_json,'$.vid')
                            AND v.mid=json_extract(r.result_json,'$.mid') WHERE r.request_id=?""",
                                         (rid,)).fetchone()
                        if row and row["payload_hash"] == _memory_digest(item):
                            receipts[rid] = row["mid"]
        return raw, plan, receipts

    @_mutation(prepare=_plan_receipts)
    def save_finalize_plan(self, db, meeting_id, *, finalize_plan_json, snapshot):
        m = _meeting(db, meeting_id)
        _check(m["pause_reason"] == "ready_to_finalize", "请先结束讨论")
        old, plan, receipts = snapshot
        _check_plan_version(m, old)
        revised = _validate_plan(finalize_plan_json)
        for index, item in enumerate(plan):
            if item["args"]["request_id"].strip() in receipts:
                _check(index < len(revised) and json.dumps(item, sort_keys=True) ==
                       json.dumps(revised[index], sort_keys=True), "已成功写入的草稿项不能删除、移动或改写")
        m["finalize_plan_json"] = finalize_plan_json
        return _save(db, m)

    def _verify_finalization(self, meeting_id, *, linked_memory_ids, **_):
        if (not isinstance(linked_memory_ids, list)
                or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{32}", v) for v in linked_memory_ids)):
            invalid("linked_memory_ids 需要记忆 mid 列表")
        old, plan, receipts = self._plan_receipts(meeting_id)
        _check(old is not None, "请先保存收尾草稿")
        _check(len(receipts) == len(plan), "草稿尚未全部写入主库或回执原参不匹配")
        _check(set(linked_memory_ids) == set(receipts.values()), "关联记忆与主库回执不一致")
        return old

    @_mutation(prepare=_verify_finalization)
    def finalize_meeting(self, db, meeting_id, *, final_summary, linked_memory_ids, snapshot, export_path=None):
        m = _meeting(db, meeting_id)
        _check_plan_version(m, snapshot)
        _check(m["pause_reason"] == "ready_to_finalize", "请先结束讨论")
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
    def archive_meeting(self, db, meeting_id):
        m = _meeting(db, meeting_id)
        _check(m["status"] == "finalized", "请先完成收尾")
        m.update(status="archived")
        return _save(db, m)


def _check_plan_version(m, old):
    if m["finalize_plan_json"] != old:
        raise HubError("VERSION_CONFLICT", "核验回执期间收尾草稿已变化，请重新读取")


def _memory_digest(item):
    """与 Service.record/supersede 传给 _write 的字段顺序和缺省值保持一致。"""
    args = item["args"]
    op = item["tool"].removeprefix("memory_")
    if op == "record":
        payload = dict(scope=args.get("scope"), kind=args["kind"], title=args["title"], body=args["body"],
                       slot=args.get("slot"), tags=args.get("tags"), importance=args.get("importance", 0.5))
    else:
        payload = dict(mid=args["mid"], expected_vid=args.get("expected_vid"), title=args.get("title"),
                       body=args.get("body"), tags=args.get("tags"))
    payload.update(actor=args["actor"], reason=args.get("reason", ""))
    if op == "supersede":
        payload["importance"] = args.get("importance")
    payload["expires_at"] = args.get("expires_at")
    if op == "record":
        if args.get("visibility") == "private":
            payload["visibility"] = "private"
        if args.get("pinned"):
            payload["pinned"] = 1
        if payload["scope"] is None:
            payload["workspace_path"] = args.get("workspace_path")
    elif "expected_vuid" in args:
        payload["expected_vuid"] = args["expected_vuid"]
    return hashlib.sha256(compact([op, payload]).encode()).hexdigest()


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
