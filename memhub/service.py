"""所有人工和自动写入共用的事务边界。"""
from contextlib import nullcontext
import hashlib
import json
import logging
import re
import unicodedata
import uuid

from .config import ROOT, project_path
from .db import Database, file_lock
from .models import (KINDS, REQUIRED_SLOT, HubError, compact, expiration, fault,
                     invalid, line, now, validate_body, validate_tags, weight)


def _check_vid(vid):
    if type(vid) is not int or not 0 < vid < 2**63:
        invalid("expected_vid 必须为正整数")


def _check_mid(mid):
    if not isinstance(mid, str) or not re.fullmatch("[0-9a-f]{32}", mid):
        invalid("无效 mid")
    return mid


class Service:
    def __init__(self, root=ROOT, *, initialize=True):
        self.root = project_path(root)
        self.db = Database(self.root)
        if initialize:
            self.db.initialize()

    def record(self, scope, kind, title, body, *, slot=None, tags=None, importance=0.5,
               actor="user", reason="", expires_at=None, request_id=None, sync=True):
        return self._write("record", request_id=request_id, sync=sync, scope=scope, kind=kind,
                           title=title, body=body, slot=slot, tags=tags, importance=importance,
                           actor=actor, reason=reason, expires_at=expires_at)

    def supersede(self, mid, expected_vid, *, title=None, body=None, tags=None, actor="user",
                  reason="", importance=None, expires_at=None, request_id=None, sync=True):
        return self._write("supersede", request_id=request_id, sync=sync, mid=mid,
                           expected_vid=expected_vid, title=title, body=body, tags=tags,
                           actor=actor, reason=reason, importance=importance, expires_at=expires_at)

    def handoff(self, scope, task, title, body, *, expected_vid=None, tags=None, actor="user",
                reason="", importance=None, expires_at=None, request_id=None, sync=True):
        return self._write("handoff", request_id=request_id, sync=sync, scope=scope, task=task,
                           expected_vid=expected_vid, title=title, body=body, tags=tags,
                           actor=actor, reason=reason, importance=importance, expires_at=expires_at)

    def _write(self, operation, *, request_id, sync, **payload):
        lock = nullcontext()
        if request_id is not None:
            request_id = line(request_id, "request_id")
            try:
                digest = hashlib.sha256(compact([operation, payload]).encode()).hexdigest()
            except (TypeError, ValueError):
                invalid("参数必须可编码为 JSON")
            # 同一请求的并发调用等待首次同步结果。锁不占用 SQLite 写者。
            offset = int(hashlib.sha256(request_id.encode()).hexdigest()[:6], 16)
            lock = file_lock(self.db.directory / "request.lock", offset=offset)
        with lock:
            with self.db.write() as conn:
                if request_id is not None:
                    replay = conn.execute("SELECT payload_hash,result_json FROM request_log "
                                          "WHERE request_id=?", (request_id,)).fetchone()
                    if replay:
                        if replay[0] != digest:
                            raise HubError("IDEMPOTENCY_CONFLICT", "request_id 已用于其他参数")
                        return json.loads(replay[1])
                result = self._append(conn, operation, **payload)
                if request_id is not None:
                    conn.execute("INSERT INTO request_log VALUES(?,?,?,?)",
                                 (request_id, digest, compact(result), now()))
            fault("committed")
            if sync:
                try:
                    report = self.sync(mid=result["mid"])
                    if not (report["pending"] or report["conflicts"] or report["errors"]):
                        done = dict(result, sync_status="synced")
                        if request_id is not None:
                            with self.db.write() as conn:
                                conn.execute("UPDATE request_log SET result_json=? WHERE request_id=?",
                                             (compact(done), request_id))
                        return done
                except Exception:
                    logging.exception("记忆已提交，Markdown 同步待重试")
            return result

    @staticmethod
    def _append(conn, operation, *, title, body, tags, importance, actor, reason, expires_at,
                scope=None, kind=None, slot=None, task=None, mid=None, expected_vid=None):
        from .search import index_version

        created = now()
        if operation != "supersede":
            scope = line(scope, "scope")
        if operation == "handoff":
            slug = unicodedata.normalize("NFKC", line(task, "task", 200)).casefold()
            slug = re.sub(r"[\W_]+", "-", slug).strip("-")
            if not slug:
                invalid("task 需要字母、汉字或数字")
            kind, slot = "handoff", line("task:" + slug, "slot")
            if expected_vid is not None:
                row = conn.execute("SELECT mid FROM memory WHERE scope=? AND kind=? AND slot=?",
                                   (scope, kind, slot)).fetchone()
                if not row:
                    raise HubError("NOT_FOUND", "未找到交接任务")
                mid = row[0]

        if operation == "supersede" or expected_vid is not None:
            _check_vid(expected_vid)
            _check_mid(mid)
            old = conn.execute("SELECT * FROM current_version WHERE mid=?", (mid,)).fetchone()
            if old is None:
                raise HubError("NOT_FOUND", "记忆不存在")
            if old["vid"] != expected_vid:
                raise HubError("VERSION_CONFLICT", f"当前 vid 为 {old['vid']}，请先重读")
            rev = old["rev"] + 1
            if title is None:
                title = old["title"]
            if body is None:
                body = old["body"]
            if tags is None:
                tags = json.loads(old["tags_json"])
            if importance is None:
                importance = old["importance"]
            if expires_at is None:
                expires_at = old["expires_at"]
        else:
            if kind not in KINDS:
                invalid("未知的记忆类型")
            if slot is not None or kind in REQUIRED_SLOT:
                slot = line(slot, "slot")
            rev, mid = 1, uuid.uuid4().hex
            if importance is None and operation == "handoff":
                importance = 0.5
            inserted = conn.execute(
                "INSERT INTO memory VALUES(?,?,?,?,?) ON CONFLICT(scope,kind,slot) DO NOTHING",
                (mid, scope, kind, slot, created))
            if not inserted.rowcount:
                raise HubError("SLOT_CONFLICT", "槽位已占用，请按当前 vid 续写")
        if not isinstance(reason, str):
            invalid("reason 必须为文本")
        version = dict(mid=mid, rev=rev, supersedes=expected_vid, title=line(title, "title", 512),
                       body=validate_body(body), tags_json=compact(validate_tags(tags)),
                       importance=weight(importance), actor=line(actor, "actor"), reason=reason,
                       created_at=created, expires_at=expiration(expires_at))
        vid = conn.execute("""
            INSERT INTO version(mid,rev,supersedes,title,body,tags_json,importance,
                                actor,reason,created_at,expires_at)
            VALUES(:mid,:rev,:supersedes,:title,:body,:tags_json,:importance,
                   :actor,:reason,:created_at,:expires_at)
            """, version).lastrowid
        fault("inserted")
        index_version(conn, dict(version, vid=vid), expected_vid)
        conn.execute("INSERT INTO md_outbox(mid,vid) VALUES(?,?) "
                     "ON CONFLICT(mid) DO UPDATE SET vid=excluded.vid,failures=0", (mid, vid))
        fault("indexed")
        return dict(mid=mid, vid=vid, rev=rev, sync_status="pending")

    def recall(self, scope, query="", **options):
        from .search import recall
        with self.db.read() as conn:
            return recall(conn, line(scope, "scope"), query, **options)

    def browse(self, *, scope=None, query="", kinds=None, limit=50, include_expired=False):
        from .search import browse
        with self.db.read() as conn:
            return browse(conn, scope=scope, query=query, kinds=kinds, limit=limit,
                          include_expired=include_expired)

    def timeline(self, *, mid=None, scope=None, kind=None, limit=50):
        if (mid is None) == (scope is None) or (mid is not None and kind is not None):
            invalid("指定 mid 或 scope 二者之一，kind 仅可配合 scope")
        if type(limit) is not int or not 1 <= limit <= 1000:
            invalid("limit 范围为 1..1000")
        if mid is not None:
            where, args = "m.mid=?", [_check_mid(mid)]
        else:
            where, args = "m.scope=?", [line(scope, "scope")]
            if kind is not None:
                if kind not in KINDS:
                    invalid("未知的记忆类型")
                where += " AND m.kind=?"
                args.append(kind)
        with self.db.read() as conn:
            items = []
            for row in conn.execute(f"""
                SELECT m.scope, m.kind, m.slot, v.*, n.vid AS superseded_by_vid
                FROM version v JOIN memory m ON m.mid=v.mid
                LEFT JOIN version n ON n.supersedes=v.vid WHERE {where}
                ORDER BY v.vid DESC LIMIT ?
                """, (*args, limit)):
                item = dict(row)
                item["tags"] = json.loads(item.pop("tags_json"))
                item["is_superseded"] = row["superseded_by_vid"] is not None
                items.append(item)
        return {"items": items}

    def sync(self, *, check=False, limit=None, mid=None):
        from .sync import Sync
        if mid is not None:
            _check_mid(mid)
        if limit is not None and (type(limit) is not int or limit < 1 or limit > 100000):
            invalid("同步条数须在 1..100000")
        return Sync(self).run(check=check, limit=limit, mid=mid)

    def resolve(self, conflict_id, use, *, expected_vid=None):
        from .sync import Sync
        return Sync(self).resolve(conflict_id, use, expected_vid=expected_vid)

    def conflicts(self):
        with self.db.read() as conn:
            return {"items": [dict(r) for r in conn.execute(
                "SELECT * FROM md_conflict WHERE resolved_at IS NULL ORDER BY id")]}

    def rebuild_index(self):
        from .search import index_version
        with self.db.write() as conn:
            conn.execute("DELETE FROM fts_terms")
            conn.execute("DELETE FROM fts_tri")
            count = 0
            for row in conn.execute("SELECT * FROM current_version"):
                index_version(conn, row)
                count += 1
        return {"indexed": count}

    def verify(self):
        from .search import index_text
        with self.db.read() as conn:
            checks = [row[0] for row in conn.execute("PRAGMA integrity_check")]
            fk = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
            current = {r[0] for r in conn.execute("SELECT vid FROM current_version")}
            memories = conn.execute("SELECT count(*) FROM memory").fetchone()[0]
            versions = conn.execute("SELECT count(*) FROM version").fetchone()[0]
            diff = {table: len(current ^ {r[0] for r in conn.execute(f"SELECT rowid FROM {table}")})
                    for table in ("fts_terms", "fts_tri")}
            content = dict(fts_terms=0, fts_tri=0)
            for row in conn.execute("""
                SELECT v.title,v.body,v.tags_json,t.rowid AS term_id,t.terms,t.singles,t.identifiers,
                       g.rowid AS tri_id,g.raw
                FROM current_version v LEFT JOIN fts_terms t ON t.rowid=v.vid
                LEFT JOIN fts_tri g ON g.rowid=v.vid
            """):
                terms, raw = index_text(row)
                if row["term_id"] is not None and (row["terms"], row["singles"], row["identifiers"]) != terms:
                    content["fts_terms"] += 1
                if row["tri_id"] is not None and row["raw"] != raw:
                    content["fts_tri"] += 1
            broken = conn.execute("""
                SELECT count(*) FROM version v LEFT JOIN version p ON p.vid=v.supersedes
                WHERE v.rev>1 AND (p.mid IS NULL OR p.mid<>v.mid OR p.rev+1<>v.rev)
            """).fetchone()[0]
            ok = (checks == ["ok"] and not fk and not broken and len(current) == memories
                  and not any(diff.values()) and not any(content.values()))
            return dict(ok=ok, integrity_check=checks, foreign_key_check=fk, invalid_parents=broken,
                        index_differences=diff, index_content_differences=content,
                        memories=memories, versions=versions, current=len(current))
