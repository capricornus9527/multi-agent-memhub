"""串行协调 Markdown 发布、三方合并和未完成发布的恢复。"""
from base64 import b64encode
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import stat
import time
import uuid

from .db import file_lock
from .markdown import digest, fields, header, parse, relative_path, render, render_index
from .models import HubError, fault, now
from .service import _check_vid

_replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
_replace.argtypes = [wintypes.LPCWSTR] * 3 + [wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
_replace.restype = wintypes.BOOL
_IGNORE_ACL_ERRORS = 0x4  # 受限令牌无权复制 ACL 时，保留同目录临时文件继承的权限。


def _retry(operation, *args):
    for delay in (0.02, 0.05, 0.1, 0.2, 0.4, None):
        try:
            return operation(*args)
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def _read(path):
    try:
        return _retry(path.read_bytes)
    except FileNotFoundError:
        return None


def _replace_file(path, temp, recovery):
    args = str(path), str(temp), str(recovery)
    if _replace(*args, 0, None, None):
        return
    error = ctypes.get_last_error()
    if error == 5 and path.is_file() and temp.is_file() and not recovery.exists():
        if _replace(*args, _IGNORE_ACL_ERRORS, None, None):
            return
        error = ctypes.get_last_error()
    raise ctypes.WinError(error)


def _flush(temp, data):
    temp.parent.mkdir(parents=True, exist_ok=True)
    with temp.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def parse_conflict_snapshot(row, conflict, *, conn=None):
    """预览和裁决共用冻结时的可信基线，不能从文件头反推。"""
    base_vid = conflict["base_vid"]
    if type(base_vid) is not int or base_vid <= 0:
        return None, "缺少可信基线版本"
    if conn is not None and conn.execute("SELECT 1 FROM version WHERE mid=? AND vid=?",
                                         (row["mid"], base_vid)).fetchone() is None:
        return None, "基线版本不存在或不属于当前记忆"
    text = conflict["file_text"]
    if text is None or text == "":
        return None, "缺少文件快照或快照为空"
    if text.startswith("base64:"):
        return None, "文件快照不是 UTF-8 文本"
    try:
        return parse(text.encode("utf-8"), row, base_vid), None
    except (HubError, UnicodeError) as exc:
        return None, str(exc)


def _merge(base, db, file):
    conflicts = [k for k in base if file[k] != base[k] and db[k] not in (base[k], file[k])]
    return {k: db[k] if file[k] == base[k] else file[k] for k in base}, conflicts


_ROWS = """
SELECT m.mid, m.scope, m.kind, m.slot, v.vid, v.title, v.tags_json, v.body,
       s.base_vid, coalesce(s.header_vid,s.base_vid) header_vid,
       s.file_hash, c.id blocked, c.base_vid frozen_header, c.db_vid frozen_db,
       o.vid pending, i.mid recovering
FROM memory m JOIN current_version v USING(mid)
LEFT JOIN md_state s USING(mid)
LEFT JOIN md_conflict c ON c.mid=m.mid AND c.resolved_at IS NULL
LEFT JOIN md_outbox o ON o.mid=m.mid
LEFT JOIN md_intent i ON i.mid=m.mid
"""


class Sync:
    def __init__(self, hub):
        self.hub = hub
        self.db = hub.db
        self.views = hub.root / "views"
        self.lock = self.db.directory / "sync.lock"
        self.report = {"imported": 0, "new_conflicts": 0}

    def _safe(self, rel):
        path = self.views.parent
        for part in (self.views.name, *rel.parts):
            path /= part
            if path.is_symlink() or path.is_junction():
                raise HubError("INVALID_MD", f"拒绝链接或连接点 {rel}")
        return path

    def _row(self, mid):
        with self.db.read() as conn:
            return conn.execute(_ROWS + " WHERE m.mid=?", (mid,)).fetchone()

    def _conflict(self, row, raw, reason, disk_hash, published=None):
        # 已替换出的旧文件也必须先持久化，才可清理恢复槽。
        try:
            text = raw.decode()
        except UnicodeDecodeError:
            text = "base64:" + b64encode(raw).decode()
            reason += "（非 UTF-8，原字节以 Base64 保存）"
        # 冻结期间库可以继续演进。只接受曾经可信的整段受控头，不能信任文件自报的任意 vid。
        base = row["frozen_header"] or row["header_vid"]
        normalized = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        for candidate in (published, row["frozen_header"], row["header_vid"], row["frozen_db"], row["vid"]):
            if candidate and normalized.startswith(header(row, candidate)):
                base = candidate
                break
        with self.db.write() as conn:
            conn.execute("""UPDATE md_conflict SET resolved_at=?,resolution='replaced'
                            WHERE mid=? AND resolved_at IS NULL""", (now(), row["mid"]))
            conn.execute("""INSERT INTO md_conflict
                (mid,base_vid,db_vid,file_hash,file_text,reason,created_at)
                VALUES(?,?,?,?,?,?,?)""", (row["mid"], base, row["vid"], disk_hash, text, reason, now()))
        self.report["new_conflicts"] += 1
        fault("conflict_saved")

    def _remember(self, mid, vid, file_hash, header_vid=None, *, intent=None):
        with self.db.write() as conn:
            conn.execute("""INSERT INTO md_state(mid,base_vid,file_hash,header_vid) VALUES(?,?,?,?)
                    ON CONFLICT(mid) DO UPDATE SET base_vid=excluded.base_vid,
                    file_hash=excluded.file_hash, header_vid=excluded.header_vid""",
                         (mid, vid, file_hash, header_vid or vid))
            # 只确认本次发布的版本，不能误删并发写者刚排入的任务。
            conn.execute("DELETE FROM md_outbox WHERE mid=? AND vid=?", (mid, vid))
            if intent is not None:
                conn.execute("DELETE FROM md_intent WHERE mid=? AND nonce=?", (mid, intent["nonce"]))
                if intent["conflict_id"] is not None:
                    fault("resolving")
                    closed = conn.execute("""UPDATE md_conflict SET resolved_at=?,resolution=?
                        WHERE id=? AND mid=? AND resolved_at IS NULL""",
                        (now(), intent["resolution"], intent["conflict_id"], mid))
                    if closed.rowcount != 1:
                        raise HubError("MD_CONFLICT", "待裁决的冲突已改变")

    @staticmethod
    def _slots(path, nonce):
        if not re.fullmatch("[0-9a-f]{32}", nonce):
            raise HubError("INVALID_MD", "非法发布意图")
        slots = tuple(path.with_name(f".{path.stem}.{nonce}.{s}") for s in ("tmp", "recovery"))
        if any(p.is_symlink() or p.is_junction() for p in slots):
            raise HubError("INVALID_MD", "发布槽不能是链接")
        return slots

    def _finish(self, row, intent):
        path = self._safe(relative_path(row))
        temp, recovery = self._slots(path, intent["nonce"])
        old, disk = _read(recovery), _read(path)
        if old is not None and disk is None:
            # ReplaceFileW 可能在移动旧文件后失败。先还原，再按正常流程比较。
            _retry(os.rename, recovery, path)
            old, disk = None, old
        disk_hash = digest(disk)
        # 仅同一裁决意图可越过冻结。冲突事务可能已提交，而槽清理或意图删除又被中断。
        frozen = row["blocked"] != intent["conflict_id"]
        confirmed = False
        if frozen:
            pass
        elif old is not None and digest(old) != intent["old_hash"]:
            self._conflict(row, old, "替换时检测到人工保存，已保留原文", intent["new_hash"])
        elif disk_hash == intent["new_hash"]:
            confirmed = True
        elif disk_hash == intent["old_hash"] or disk is None:
            # 未发布或文件被删除。回收本次意图，保留原状态、待办和未决裁决。
            pass
        else:
            self._conflict(row, disk, "发布时目标文件发生改变", disk_hash, intent["vid"])
        for slot in (temp, recovery):
            _retry(slot.unlink, True)
        fault("slots_cleaned")
        if confirmed:
            self._remember(row["mid"], intent["vid"], disk_hash, intent=intent)
            return True
        with self.db.write() as conn:
            conn.execute("DELETE FROM md_intent WHERE mid=? AND nonce=?", (row["mid"], intent["nonce"]))
        return False

    def _publish(self, row, raw, *, conflict_id=None, resolution=None):
        path, data = self._safe(relative_path(row)), render(row)
        # 上次进程可能在 fsync 后、意图落库前退出。此处已持有同步锁，且无活动意图。
        for orphan in path.parent.glob(f".{path.stem}.*.tmp"):
            if re.fullmatch(rf"\.{path.stem}\.[0-9a-f]{{32}}\.tmp", orphan.name):
                orphan.unlink(missing_ok=True)
        nonce = uuid.uuid4().hex
        temp, recovery = self._slots(path, nonce)
        intent = dict(mid=row["mid"], vid=row["vid"], old_hash=digest(raw),
                      new_hash=digest(data), nonce=nonce, conflict_id=conflict_id, resolution=resolution)
        try:
            _flush(temp, data)
            with self.db.write() as conn:
                # 同步锁不阻止其他写者追加版本。裁决必须在登记意图的事务中核对待发布版本。
                if conflict_id is not None and conn.execute(
                        "SELECT 1 FROM current_version WHERE mid=? AND vid=?",
                        (row["mid"], row["vid"])).fetchone() is None:
                    raise HubError("VERSION_CONFLICT", "裁决期间数据库版本已更新，请重新核对")
                # 重建已删除的视图时也需要可重试的待办，不能覆盖并发提交的更新。
                conn.execute("INSERT INTO md_outbox(mid,vid) VALUES(?,?) ON CONFLICT(mid) DO NOTHING",
                             (row["mid"], row["vid"]))
                conn.execute("""INSERT INTO md_intent(mid,vid,old_hash,new_hash,nonce,conflict_id,resolution)
                    VALUES(:mid,:vid,:old_hash,:new_hash,:nonce,:conflict_id,:resolution)""", intent)
        except Exception:
            temp.unlink(missing_ok=True)
            raise
        fault("temp_written")
        fault("before_replace")
        if raw is None:
            try:
                _retry(os.rename, temp, path)
            except FileExistsError:
                return self._finish(row, intent)
        else:
            _retry(_replace_file, path, temp, recovery)
        fault("replaced")
        return self._finish(row, intent)

    def _recover(self, row):
        with self.db.read() as conn:
            intent = conn.execute("SELECT * FROM md_intent WHERE mid=?", (row["mid"],)).fetchone()
        return self._finish(row, intent)

    def _human(self, row, values):
        saved = self.hub.supersede(row["mid"], row["vid"], **values, actor="human",
                                   reason="Markdown 同步", sync=False)
        self.report["imported"] += 1
        latest = self._row(row["mid"])
        if latest["vid"] != saved["vid"]:
            raise HubError("VERSION_CONFLICT", "人工修改已入库，数据库又有新版本，请重新同步")
        return latest

    def _one(self, row, check):
        if row["blocked"] or row["recovering"]:
            return
        mid, vid = row["mid"], row["vid"]
        raw = _read(self._safe(relative_path(row)))
        if raw is not None:
            base_vid, file_hash = row["base_vid"], digest(raw)
            if file_hash == row["file_hash"] and base_vid == vid and not row["pending"]:
                return
            header_vid = row["header_vid"] or vid
            file, db = parse(raw, row, header_vid), fields(row)
            if base_vid is None and file != db:
                raise HubError("INVALID_MD", "缺少可信基线，保留原文件")
            if file == db:
                # 保留用户的 BOM、换行及原头。逻辑基线前移，受控头仍按上次见到的值校验。
                if not check:
                    self._remember(mid, vid, file_hash, header_vid)
                return
            if file != db:
                with self.db.read() as conn:
                    base = conn.execute("SELECT * FROM version WHERE mid=? AND vid=?",
                                        (mid, base_vid)).fetchone()
                if base is None:
                    raise HubError("INVALID_MD", "基线版本不存在")
                values, conflicts = _merge(fields(base), db, file)
                if conflicts:
                    if check:
                        self.report["new_conflicts"] += 1
                    else:
                        self._conflict(row, raw, "字段冲突 " + ", ".join(conflicts), file_hash)
                    return
                if values != db:
                    if check:
                        self.report["imported"] += 1
                    else:
                        row = self._human(row, values)
        if check or self._publish(row, raw):
            self.report["exported"] += 1

    def _index(self):
        with self.db.read() as conn:
            data = render_index(conn.execute("""SELECT m.mid,m.scope,m.kind,v.title
                FROM memory m JOIN current_version v USING(mid) ORDER BY m.scope,m.kind,m.mid"""))
        path = self._safe(Path("INDEX.md"))
        for orphan in path.parent.glob(".index-*.tmp"):
            if re.fullmatch(r"\.index-[0-9a-f]{32}\.tmp", orphan.name):
                orphan.unlink(missing_ok=True)
        previous = _read(path)
        if previous != data:
            temp = path.with_name(".index-" + uuid.uuid4().hex + ".tmp")
            try:
                _flush(temp, data)
                if previous is not None:
                    path.chmod(stat.S_IWRITE)
                _retry(os.replace, temp, path)
            finally:
                temp.unlink(missing_ok=True)
                if path.exists():
                    path.chmod(stat.S_IREAD)
        elif path.stat().st_mode & stat.S_IWRITE:
            path.chmod(stat.S_IREAD)

    def _error(self, item, exc):
        self.report["errors"].append({"item": item, "message": str(exc)})

    def _unknown(self, rows):
        known = {relative_path(row) for row in rows}
        if self.views.is_symlink() or self.views.is_junction():
            raise HubError("INVALID_MD", "views 不能是链接")
        for directory, names, files in self.views.walk():
            names[:] = [n for n in names if not (directory / n).is_junction()]
            for name in files:
                rel = (directory / name).relative_to(self.views)
                if rel.suffix.lower() == ".md" and rel != Path("INDEX.md") and rel not in known:
                    self._error(str(rel), "路径、记忆 ID 或类型未知，已忽略")

    def run(self, *, check=False, limit=None, mid=None):
        if limit is not None and (type(limit) is not int or limit < 1):
            raise HubError("INVALID_ARGUMENT", "limit 必须为正整数")
        with file_lock(self.lock):
            self.report = {"check": check, "imported": 0, "exported": 0, "new_conflicts": 0, "errors": []}
            sql, args = _ROWS, ()
            if mid is not None:
                sql, args = sql + " WHERE m.mid=?", (mid,)
            elif limit is not None:
                # 恢复和导出共用一个按 mid 去重的队列。同一条恢复后需要重发也只占一个名额。
                sql += """ WHERE i.mid IS NOT NULL OR (o.vid IS NOT NULL AND c.id IS NULL)
                           ORDER BY coalesce(o.failures,0), i.mid IS NULL, coalesce(i.vid,o.vid),m.mid LIMIT ?"""
                args = (limit,)
            with self.db.read() as conn:
                rows = conn.execute(sql, args).fetchall()
            for row in rows:
                try:
                    if row["recovering"] and not check:
                        confirmed = self._recover(row)
                        if confirmed and limit is not None:
                            continue
                        row = self._row(row["mid"])
                    self._one(row, check)
                except (HubError, OSError, UnicodeError) as exc:
                    self._error(row["mid"], exc)
                    if not check and limit is not None:
                        with self.db.write() as conn:
                            conn.execute("UPDATE md_outbox SET failures=failures+1 WHERE mid=? AND vid=?",
                                         (row["mid"], row["vid"]))
            try:
                if mid is None and limit is None:
                    self._unknown(rows)
                if not check:
                    self._index()
            except (HubError, OSError, UnicodeError) as exc:
                self._error("INDEX.md", exc)
            with self.db.read() as conn:
                for field, table in (("pending", "md_outbox"), ("conflicts", "md_conflict"),
                                     ("intents", "md_intent")):
                    query = f"SELECT count(*) FROM {table} WHERE (? IS NULL OR mid=?)"
                    if field == "conflicts":
                        query += " AND resolved_at IS NULL"
                    self.report[field] = conn.execute(query, (mid, mid)).fetchone()[0]
            return self.report

    def resolve(self, conflict_id, use, *, expected_vid=None):
        if type(conflict_id) is not int or not 0 < conflict_id < 2**63:
            raise HubError("INVALID_ARGUMENT", "冲突 ID 必须为正整数")
        if use not in ("db", "file"):
            raise HubError("INVALID_ARGUMENT", "use 必须为 db 或 file")
        with file_lock(self.lock):
            with self.db.read() as conn:
                conflict = conn.execute("SELECT * FROM md_conflict WHERE id=? AND resolved_at IS NULL",
                                        (conflict_id,)).fetchone()
                if conflict is None:
                    raise HubError("NOT_FOUND", "未找到待处理冲突")
                row = conn.execute(_ROWS + " WHERE m.mid=?", (conflict["mid"],)).fetchone()
                if expected_vid is not None:
                    _check_vid(expected_vid)
                    if expected_vid != row["vid"]:
                        raise HubError("VERSION_CONFLICT", f"当前 vid 为 {row['vid']}，请先重读")
                if row["recovering"]:
                    raise HubError("SYNC_PENDING", "存在未完成发布，请先运行 sync --apply")
                if use == "file":
                    values, error = parse_conflict_snapshot(row, conflict, conn=conn)
            raw = _read(self._safe(relative_path(row)))
            if raw is not None and digest(raw) != conflict["file_hash"]:
                self._conflict(row, raw, "冲突登记后文件再次改变", digest(raw))
                raise HubError("MD_CONFLICT", "文件再次改变，已冻结新快照，请重新检查冲突")
            if use == "file":
                # 普通冲突取文件，替换竞态取恢复槽中已保存的原文。
                if error is not None:
                    raise HubError("INVALID_MD", error)
                if values != fields(row):
                    row = self._human(row, values)
            if not self._publish(row, raw, conflict_id=conflict_id, resolution=use):
                raise HubError("MD_CONFLICT", "解决时又发生人工保存，请重新检查冲突")
            self._index()
            return {"id": conflict_id, "mid": row["mid"], "vid": row["vid"], "resolution": use}
