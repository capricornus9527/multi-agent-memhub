"""创建日与标题整理。模型只提议主题，日期、锁与写回策略由本机控制。"""
from datetime import UTC, datetime, timedelta, timezone
import json
import re

from . import history_sources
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

    def __init__(self, hub, *, executor=None, rpc=None):
        self.archive = hub.archive
        self.executor = executor
        self.rpc = rpc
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
            if row and self._allowed(db, row):
                return [dict(r) for r in db.execute("SELECT * FROM title_history WHERE cid=? ORDER BY id", (cid,))]
            return []

    def set_locked(self, cid, locked=True):
        if type(locked) is not bool:
            invalid("锁定状态应为布尔值")
        with self.archive._write() as db:
            if not db.execute("UPDATE conversations SET title_locked=? WHERE cid=?", (locked, cid)).rowcount:
                invalid("未知会话")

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

    def _apply(self, row, title, seq, action, *, allow_writeback=True):
        cid = row["cid"]
        lock = self.archive.path.with_name("archive-{}-{}.lock".format(row["platform"], row["surface"]))
        with file_lock(lock):
            with self.archive._write() as db:
                current = db.execute("SELECT * FROM conversations WHERE cid=?", (cid,)).fetchone()
                if not current or current != row or not self._allowed(db, current):
                    return None
                if current["title_locked"] and action != "undo":
                    return None
                db.execute("UPDATE conversations SET title_display=? WHERE cid=?", (title, cid))
                _retitle_index(db, cid, title)
                status = "pending" if row["platform"] == "codex" and allow_writeback else "local_only"
                hid = db.execute("""INSERT INTO title_history
                    (cid,previous,title,changed_at,action,writeback,last_seq) VALUES(?,?,?,?,?,?,?)""",
                    (cid, row["title_display"], title, now(), action, status, seq)).lastrowid
            # RPC 不占用副库写锁。中断时 pending 留作核验，避免盲目重放。
            if status == "pending":
                try:
                    self._codex(row, title)
                    status = "synced"
                except Exception as error:
                    status = "local_only:" + diagnostic_error(error)["message"]
                with self.archive._write() as db:
                    db.execute("UPDATE title_history SET writeback=? WHERE id=? AND cid=?", (status, hid, cid))
            return dict(cid=cid, title=title, writeback=status)

    def undo(self, cid):
        with self.archive._read() as db:
            row = db.execute("SELECT * FROM conversations WHERE cid=?", (cid,)).fetchone()
            last = db.execute("SELECT * FROM title_history WHERE cid=? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
            if not last or last["action"] == "undo" or row["title_display"] != last["title"]:
                return None
        return self._apply(row, last["previous"], last["last_seq"], "undo",
                           allow_writeback=last["writeback"] != "local_only")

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
                last = db.execute("SELECT * FROM title_history WHERE cid=? ORDER BY id DESC LIMIT 1",
                                  (cid,)).fetchone()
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
