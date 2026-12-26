"""创建日与标题整理。模型只提议主题，日期、锁与写回策略由本机控制。"""
from datetime import UTC, datetime, timedelta, timezone
import json
import re

from . import history_sources
from .archive import _SURFACES, _limit
from .archive_collectors import _codex_identity
from .config import checked_path
from .db import file_lock
from .models import HubError, compact, diagnostic_error, invalid, now
from .search import _tokens

_DATE = re.compile(r"^\d{4}[./-]\d{1,2}[./-]\d{1,2}[\s:：_-]*")
_GENERIC = re.compile(r"(帮我看看|继续|问题|新对话|未命名|新聊天|new (chat|thread)|untitled)[！!。？?]*", re.I)
_BEIJING = timezone(timedelta(hours=8))


def _topic(text):
    clean = re.sub(r"[\x00-\x1f\x7f-\x9f\ufffd\u200b\u202a-\u202e\ufeff]+|\?{3,}", " ", text)
    return _DATE.sub("", " ".join(clean.split()))


def _needs_summary(topic, messages):
    if not topic or _GENERIC.fullmatch(topic):
        return True
    if len(messages) < 2:
        return False
    words = set(_tokens(topic)[0])
    return not words.intersection(_tokens("\n".join(messages[-2:]))[0])


def _failed_writeback(error):
    if isinstance(error, HubError):
        # 先合并包括换行在内的空白，防止分行的 Bearer 凭据绕过脱敏。
        clean = re.sub(r"[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u206f]",
                       "", error.message)
        error = HubError(error.code, " ".join(clean.split())[:400] or "宿主写回失败")
    return "local_only:failed:" + diagnostic_error(error)["message"]


def _has_history(db):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE name='title_history'").fetchone() is not None


def _latest(db, cid):
    return db.execute("SELECT * FROM title_history WHERE cid=? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()


def reconcile_host_title(db, cid, title):
    """宿主原题变化时在采集事务内核对写回。返回是否保留本地展示名。"""
    last = _latest(db, cid) if _has_history(db) else None
    if not last or last["writeback"] not in ("queued_host", "pending"):
        return False
    if title == last["previous"]:
        return True
    matched = title == last["title"]
    if last["writeback"] == "queued_host":
        db.execute("UPDATE title_history SET writeback=? WHERE id=?",
                   ("synced" if matched else "cancelled", last["id"]))
    return matched


def _retitle_index(db, cid, title):
    for chapter in db.execute("SELECT * FROM chapters WHERE cid=?", (cid,)):
        turns = db.execute("SELECT text_body FROM turns WHERE cid=? AND seq BETWEEN ? AND ? ORDER BY seq",
                           (cid, chapter["start_seq"], chapter["end_seq"]))
        body = "\n".join([title, *(t[0] for t in turns), *json.loads(chapter["keywords_json"])])
        chid = chapter["chid"]
        db.execute("UPDATE archive_fts_terms SET terms=?, singles=?, identifiers=? WHERE rowid=?",
                   (*(" ".join(v) for v in _tokens(body)), chid))
        db.execute("UPDATE archive_fts_tri SET body=? WHERE rowid=?", (body.casefold(), chid))


class TitlePatrol:
    """executor 接收 title、messages 字典并返回短主题字符串。rpc 接收 method 和 params。"""

    def __init__(self, hub, *, executor=None, rpc=None, initialize=True):
        self.archive = hub.archive
        self.executor = executor
        self.rpc = rpc
        if not initialize or not hub._writable:
            return
        with self.archive._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS title_history(
                id INTEGER PRIMARY KEY, cid TEXT REFERENCES conversations ON DELETE CASCADE,
                previous TEXT NOT NULL, title TEXT NOT NULL, changed_at TEXT NOT NULL,
                action TEXT NOT NULL, writeback TEXT NOT NULL, last_seq INTEGER NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS title_by_chat ON title_history(cid,id)")

    def _allowed(self, db, row):
        grant = self.archive.grants().get(row["platform"])
        if not grant or row["origin_kind"] != "user" or row["status"] not in ("active", "archived"):
            return False
        if db.execute("SELECT 1 FROM tombstones WHERE target_key=?", (row["cid"],)).fetchone():
            return False
        if row["platform"] == "chatgpt":
            return True
        key = "source:{}:{}".format(row["platform"], row["surface"])
        return bool(db.execute("SELECT 1 FROM archive_meta WHERE key=? AND value=?",
                               (key, compact([grant, row["account_sig"]]))).fetchone())

    def history(self, cid):
        with self.archive._read() as db:
            row = db.execute("SELECT * FROM conversations WHERE cid=?", (cid,)).fetchone()
            if row and self._allowed(db, row) and _has_history(db):
                return [dict(r) for r in db.execute("SELECT * FROM title_history WHERE cid=? ORDER BY id", (cid,))]
            return []

    def _writeback_surface(self, db, surface):
        # 必须按授权来源计数，另一来源即使没有待办也不能让旧客户端混领。
        grant = self.archive.grants().get("antigravity")
        if not grant:
            return None
        active = []
        for source in _SURFACES["antigravity"]:
            row = db.execute("SELECT value FROM archive_meta WHERE key=?", ("source:antigravity:" + source,)).fetchone()
            if row:
                identity = json.loads(row[0])
                if isinstance(identity, list) and len(identity) == 2 and identity[0] == grant and identity[1]:
                    active.append(source)
        if surface is not None:
            return surface if surface in active else None
        return active[0] if len(active) == 1 else None

    def pending_writebacks(self, platform=None, surface=None, limit=10):
        _limit(limit)
        if platform not in (None, "antigravity") or not self.archive.path.exists():
            return []
        with self.archive._read() as db:
            surface = self._writeback_surface(db, surface)
            if not surface or not _has_history(db):
                return []
            rows = db.execute("""SELECT c.*, h.id AS hid, h.previous, h.title, h.action, h.changed_at
                FROM title_history h JOIN conversations c ON c.cid=h.cid
                WHERE h.writeback='queued_host' AND c.platform='antigravity' AND c.surface=?
                  AND c.title_locked=0 AND c.title_display=h.title
                  AND h.id=(SELECT max(id) FROM title_history WHERE cid=c.cid)
                ORDER BY h.id""", (surface,))
            jobs = []
            for row in rows:
                if self._allowed(db, row):
                    jobs.append(dict(hid=row["hid"], cid=row["cid"], platform=row["platform"], surface=surface,
                                     conversation_id=row["external_id"], previous=row["previous"],
                                     title=row["title"], action=row["action"], changed_at=row["changed_at"]))
                    if len(jobs) == limit:
                        break
            return jobs

    def ack_writeback(self, cid, hid, status="synced", reason="", *, platform="antigravity", surface=None):
        if not isinstance(cid, str) or not re.fullmatch("[0-9a-f]{64}", cid):
            invalid("请指定有效的会话 cid")
        if type(hid) is not int or hid < 1:
            invalid("请指定有效的标题记录 hid")
        if status not in ("synced", "skipped", "failed") or not isinstance(reason, str):
            invalid("回执应为 synced、skipped 或 failed，原因须为文本")
        if not self.archive.path.exists():
            raise HubError("NOT_FOUND", "无可用档案")
        with self.archive._write() as db:
            row = db.execute("SELECT * FROM conversations WHERE cid=?", (cid,)).fetchone()
            surface = self._writeback_surface(db, surface)
            if not surface:
                raise HubError("FORBIDDEN", "请核对来源授权并显式指定 --host-surface desktop 或 cli")
            if (not row or platform != "antigravity" or row["platform"] != platform
                    or row["surface"] != surface or not self._allowed(db, row)):
                raise HubError("FORBIDDEN", "会话不可用或未获授权")
            last = _latest(db, cid) if _has_history(db) else None
            if not last or last["id"] != hid or last["title"] != row["title_display"]:
                raise HubError("VERSION_CONFLICT", "标题记录已变化，请重新读取待写回列表")
            current = last["writeback"]
            if current != "queued_host":
                return dict(cid=cid, hid=last["id"], writeback=current, updated=False)
            if row["title_locked"]:
                raise HubError("FORBIDDEN", "标题已锁定")
            value = "synced"
            if status == "skipped":
                value = "local_only:skipped"
            elif status == "failed":
                value = _failed_writeback(HubError("CLI_ERROR", reason))
            db.execute("UPDATE title_history SET writeback=? WHERE id=?", (value, last["id"]))
            return dict(cid=cid, hid=last["id"], writeback=value, updated=True)

    def set_locked(self, cid, locked=True):
        if type(locked) is not bool:
            invalid("锁定状态应为布尔值")
        with self.archive._write() as db:
            if not db.execute("UPDATE conversations SET title_locked=? WHERE cid=?", (locked, cid)).rowcount:
                invalid("未知会话")
            if locked:
                db.execute("UPDATE title_history SET writeback='cancelled' WHERE cid=? AND writeback='queued_host'",
                           (cid,))

    def _codex(self, row, title):
        method = "thread/name/set"
        params = dict(threadId=row["external_id"], name=title)
        if self.rpc is not None:
            result = self.rpc(method, params)
            if result is False or isinstance(result, dict) and "error" in result:
                raise HubError("CLI_ERROR", "宿主拒绝更新会话标题")
            return
        hub = self.archive.hub
        runtime = hub.runtime
        path = checked_path(runtime.external(history_sources.default_profile(runtime, "codex")))
        binary = history_sources.executable(runtime, "codex")
        with history_sources.open_source("codex", path, runtime.user_root, binary=binary,
                                         isolated=runtime.isolated, scratch_root=hub.db.directory) as client:
            if _codex_identity(client) != (row["account_sig"], True):
                raise HubError("FORBIDDEN", "无法确认来源账号")
            client._call(method, params)

    def _apply(self, row, title, seq, action, *, allow_writeback=True, expected_hid=None):
        cid = row["cid"]
        lock = self.archive.path.with_name("archive-{}-{}.lock".format(row["platform"], row["surface"]))
        with file_lock(lock):
            with self.archive._write() as db:
                current = db.execute("SELECT * FROM conversations WHERE cid=?", (cid,)).fetchone()
                if not current or not self._allowed(db, current):
                    return None
                if action == "undo":
                    # 在同一个写事务里核对界面版本、最新回执和撤回目标。
                    last = _latest(db, cid)
                    if expected_hid is not None and (not last or last["id"] != expected_hid):
                        raise HubError("VERSION_CONFLICT", "标题记录已更新，请刷新后重新确认撤回")
                    if not last or last["action"] == "undo" or current["title_display"] != last["title"]:
                        return None
                    row = current
                    title, seq = last["previous"], last["last_seq"]
                    allow_writeback = last["writeback"] == "synced" or (
                        row["platform"] == "codex" and last["writeback"] == "pending")
                elif current != row or current["title_locked"]:
                    return None
                previous = row["title_display"]
                if action != "undo" and row["platform"] == "antigravity" and allow_writeback:
                    last = _latest(db, cid)
                    if last and last["writeback"] == "queued_host" and last["title"] == previous:
                        # 连续未回执的改名合并为一次宿主变更，撤回也回到同一个起点。
                        previous = last["previous"]
                db.execute("""UPDATE title_history SET writeback=? WHERE cid=? AND writeback='queued_host'""",
                           ("cancelled" if action == "undo" else "superseded", cid))
                db.execute("UPDATE conversations SET title_display=? WHERE cid=?", (title, cid))
                _retitle_index(db, cid, title)
                status = "local_only"
                if allow_writeback:
                    status = {"codex": "pending", "antigravity": "queued_host"}.get(row["platform"], status)
                hid = db.execute("""INSERT INTO title_history
                    (cid,previous,title,changed_at,action,writeback,last_seq) VALUES(?,?,?,?,?,?,?)""",
                    (cid, previous, title, now(), action, status, seq)).lastrowid
            # RPC 不占用副库写锁。中断时 pending 留作核验，避免盲目重放。
            if status == "pending":
                try:
                    self._codex(row, title)
                    status = "synced"
                except Exception as error:
                    status = _failed_writeback(error)
                with self.archive._write() as db:
                    db.execute("UPDATE title_history SET writeback=? WHERE id=? AND cid=?", (status, hid, cid))
            return dict(cid=cid, title=title, writeback=status)

    def undo(self, cid, expected_hid=None):
        if expected_hid is not None and (type(expected_hid) is not int or expected_hid < 1):
            invalid("expected_hid 必须为正整数")
        with self.archive._read() as db:
            row = db.execute("SELECT * FROM conversations WHERE cid=?", (cid,)).fetchone()
        if not row:
            return None
        return self._apply(row, None, None, "undo", expected_hid=expected_hid)

    def run(self, *, hours=24, at=None):
        clock = at or datetime.now(UTC)
        changes, failures = [], []
        with self.archive._read() as db:
            rows = db.execute("""SELECT * FROM conversations WHERE title_locked=0 AND origin_kind='user'
                                 AND status IN ('active','archived') ORDER BY updated_at DESC""").fetchall()
        for row in rows:
            if json.loads(row["meta_json"]).get("created_unknown"):
                continue
            cid = row["cid"]
            with self.archive._read() as db:
                if not self._allowed(db, row):
                    continue
                tail = db.execute("""SELECT seq,substr(text_body,1,500) FROM turns
                    WHERE cid=? AND role='user' ORDER BY seq DESC LIMIT 4""", (cid,)).fetchall()
                seq = tail[0][0] if tail else 0
                last = _latest(db, cid)
                if last and last["title"] == row["title_display"] and seq <= last["last_seq"]:
                    continue
            created = datetime.fromisoformat(row["created_at"]).astimezone(_BEIJING)
            if created.timestamp() <= 0:
                continue
            topic = _topic(row["title_display"])
            messages = [t[1] for t in reversed(tail)]
            age = clock - datetime.fromisoformat(row["updated_at"])
            in_window = timedelta() <= age <= timedelta(hours=hours)
            if self.executor and messages and in_window and _needs_summary(topic, messages):
                try:
                    suggested = _topic(self.executor(dict(title=topic, messages=messages)))
                    if 0 < len(suggested) <= 80:
                        topic = suggested
                except Exception as error:
                    detail = diagnostic_error(error)
                    failures.append(dict(cid=cid, error=detail["message"], code=detail["code"]))
            title = f"{created.year}.{created.month}.{created.day}{topic or '未命名'}"
            if title != row["title_display"]:
                change = self._apply(row, title, seq, "normalize", allow_writeback=in_window)
                if change:
                    changes.append(change)
        return dict(changes=changes, failures=failures)
