"""所有人工和自动写入共用的事务边界。"""
from contextlib import nullcontext
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import unicodedata
import uuid

from .config import ROOT, project_path
from .db import Database, file_lock, invalid_parents
from .local_state import LocalState
from .models import (KINDS, REQUIRED_SLOT, HubError, compact, expiration, fault, flag,
                     invalid, is_uuid4, line, now, validate_body, validate_tags, visibility_value, weight)


def _check_vid(vid):
    if type(vid) is not int or not 0 < vid < 2**63:
        invalid("expected_vid 必须为正整数")


def _check_mid(mid):
    if not isinstance(mid, str) or not re.fullmatch("[0-9a-f]{32}", mid):
        invalid("无效 mid")
    return mid


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            invalid(f"JSON 键重复 {key}")
        result[key] = value
    return result


class Service:
    def __init__(self, root=ROOT, *, initialize=True):
        self.root = project_path(root)
        self.db = Database(self.root)
        self.local_state = LocalState(self.root)
        self._device_id = None
        if initialize:
            self.db.initialize()
            self._device_id = self.local_state.read()["device_id"]

    @property
    def device_id(self):
        # 只读 Web 启动时不创建任何文件。
        if self._device_id is None:
            self._device_id = self.local_state.read()["device_id"]
        return self._device_id

    def record(self, scope, kind, title, body, *, slot=None, tags=None, importance=0.5,
               actor="user", reason="", expires_at=None, request_id=None, sync=True,
               visibility="shareable", pinned=0):
        return self._write("record", request_id=request_id, sync=sync, scope=scope, kind=kind,
                           title=title, body=body, slot=slot, tags=tags, importance=importance,
                           actor=actor, reason=reason, expires_at=expires_at,
                           visibility=visibility_value(visibility), pinned=flag(pinned, "pinned"))

    def supersede(self, mid, expected_vid, *, title=None, body=None, tags=None, actor="user",
                  reason="", importance=None, expires_at=None, request_id=None, sync=True,
                  expected_vuid=None):
        return self._write("supersede", request_id=request_id, sync=sync, mid=mid,
                           expected_vid=expected_vid, title=title, body=body, tags=tags,
                           actor=actor, reason=reason, importance=importance, expires_at=expires_at,
                           expected_vuid=expected_vuid)

    def handoff(self, scope, task, title, body, *, expected_vid=None, tags=None, actor="user",
                reason="", importance=None, expires_at=None, request_id=None, sync=True,
                expected_vuid=None, visibility=None, pinned=None):
        if expected_vid is None and expected_vuid is None:
            visibility = "shareable" if visibility is None else visibility
            pinned = 0 if pinned is None else pinned
        return self._write("handoff", request_id=request_id, sync=sync, scope=scope, task=task,
                           expected_vid=expected_vid, title=title, body=body, tags=tags,
                           actor=actor, reason=reason, importance=importance, expires_at=expires_at,
                           expected_vuid=expected_vuid,
                           visibility=visibility_value(visibility) if visibility is not None else None,
                           pinned=flag(pinned, "pinned") if pinned is not None else None)

    def _write(self, operation, *, request_id, sync, **payload):
        lock = nullcontext()
        if request_id is not None:
            request_id = line(request_id, "request_id")
            try:
                # 未用新增参数时保持 v3 request_log 的签名与重试语义。
                defaults = dict(expected_vuid=None, visibility="shareable", pinned=0)
                if operation == "handoff" and (payload["expected_vid"] is not None or payload["expected_vuid"] is not None):
                    defaults.update(visibility=None, pinned=None)
                params = {k: v for k, v in payload.items() if k not in defaults or v != defaults[k]}
                digest = hashlib.sha256(compact([operation, params]).encode()).hexdigest()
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

    def _append(self, conn, operation, *, title, body, tags, importance, actor, reason, expires_at,
                scope=None, kind=None, slot=None, task=None, mid=None, expected_vid=None,
                expected_vuid=None, visibility="shareable", pinned=0, archived_at=None):
        from .search import index_version

        created = now()
        parent_vuid = None
        continuing = expected_vid is not None or expected_vuid is not None
        if operation != "supersede":
            scope = line(scope, "scope")
        if operation == "handoff":
            slug = unicodedata.normalize("NFKC", line(task, "task", 200)).casefold()
            slug = re.sub(r"[\W_]+", "-", slug).strip("-")
            if not slug:
                invalid("task 需要字母、汉字或数字")
            kind, slot = "handoff", line("task:" + slug, "slot")
            if continuing:
                row = conn.execute("SELECT mid FROM memory WHERE scope=? AND kind=? AND slot=? "
                                   "AND archived_at IS NULL",
                                   (scope, kind, slot)).fetchone()
                if not row:
                    raise HubError("NOT_FOUND", "未找到交接任务")
                mid = row[0]

        if operation == "supersede" or continuing:
            if expected_vid is not None or expected_vuid is None:
                _check_vid(expected_vid)
            _check_mid(mid)
            old = conn.execute("SELECT * FROM current_version WHERE mid=?", (mid,)).fetchone()
            if old is None:
                raise HubError("NOT_FOUND", "记忆不存在")
            if ((expected_vid is not None and old["vid"] != expected_vid)
                    or (expected_vuid is not None and old["vuid"] != expected_vuid)):
                raise HubError("VERSION_CONFLICT", f"当前 vid 为 {old['vid']}，请先重读")
            expected_vid, parent_vuid = old["vid"], old["vuid"]
            if operation == "handoff" and (visibility is not None or pinned is not None):
                conn.execute("""UPDATE memory SET visibility=coalesce(?,visibility), pinned=coalesce(?,pinned),
                                meta_updated_at=?,meta_device=? WHERE mid=?""",
                             (visibility, pinned, created, self.device_id, mid))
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
            inserted = conn.execute("""
                INSERT INTO memory(mid,scope,kind,slot,created_at,archived_at,visibility,pinned,
                                   meta_updated_at,meta_device) VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope,kind,slot) WHERE archived_at IS NULL DO NOTHING
            """, (mid, scope, kind, slot, created, archived_at, visibility, pinned, created, self.device_id))
            if not inserted.rowcount:
                raise HubError("SLOT_CONFLICT", "槽位已占用，请按当前 vid 续写")
        if not isinstance(reason, str):
            invalid("reason 必须为文本")
        version = dict(mid=mid, rev=rev, supersedes=expected_vid, title=line(title, "title", 512),
                       body=validate_body(body), tags_json=compact(validate_tags(tags)),
                       importance=weight(importance), actor=line(actor, "actor"), reason=reason,
                       created_at=created, expires_at=expiration(expires_at), vuid=str(uuid.uuid4()),
                       parent_vuid=parent_vuid, origin_device=self.device_id)
        vid = conn.execute("""
            INSERT INTO version(mid,rev,supersedes,title,body,tags_json,importance,
                                actor,reason,created_at,expires_at,vuid,parent_vuid,origin_device)
            VALUES(:mid,:rev,:supersedes,:title,:body,:tags_json,:importance,
                   :actor,:reason,:created_at,:expires_at,:vuid,:parent_vuid,:origin_device)
            """, version).lastrowid
        fault("inserted")
        index_version(conn, dict(version, vid=vid), expected_vid)
        conn.execute("INSERT INTO md_outbox(mid,vid) VALUES(?,?) "
                     "ON CONFLICT(mid) DO UPDATE SET vid=excluded.vid,failures=0", (mid, vid))
        fault("indexed")
        return dict(mid=mid, vid=vid, rev=rev, vuid=version["vuid"], parent_vuid=parent_vuid,
                    origin_device=self.device_id, sync_status="pending")

    def set_archived(self, mid, archived):
        return self._metadata(mid, "archived_at", flag(archived, "archived"))

    def set_pinned(self, mid, pinned):
        return self._metadata(mid, "pinned", flag(pinned, "pinned"))

    def set_visibility(self, mid, visibility):
        return self._metadata(mid, "visibility", visibility_value(visibility))

    def _metadata(self, mid, column, value):
        from .sync import Sync

        _check_mid(mid)
        with self.db.write() as conn:
            stamp = now()
            if column == "archived_at":
                value = stamp if value else None
            try:
                row = conn.execute(f"""
                    UPDATE memory SET {column}=?,meta_updated_at=?,meta_device=? WHERE mid=?
                    RETURNING mid,archived_at,visibility,pinned,meta_updated_at,meta_device
                """, (value, stamp, self.device_id, mid)).fetchone()
            except sqlite3.IntegrityError as exc:
                if column == "archived_at" and exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise HubError("SLOT_CONFLICT", "无法恢复，活跃槽位已被占用") from exc
                raise
            if row is None:
                raise HubError("NOT_FOUND", "记忆不存在")
        # 元数据由检索时的 JOIN 读取。只刷新目录，不回写或覆盖 Markdown 手改。
        try:
            Sync(self).refresh_index()
        except (HubError, OSError, UnicodeError):
            logging.exception("元数据已提交，Markdown 目录待刷新")
            return dict(row, sync_status="pending")
        return dict(row, sync_status="synced")

    def export_jsonl(self, path):
        """本地迁移文件保留全部记忆的当前版，含私有、过期和归档项。"""
        path = project_path(Path(path))
        count = 0
        with self.db.read() as conn, path.open("x", encoding="utf-8", newline="\n") as stream:
            for row in conn.execute("""
                SELECT m.scope,m.kind,m.slot,m.created_at AS memory_created_at,
                       m.archived_at,m.visibility,m.pinned,m.meta_updated_at,m.meta_device,v.*
                FROM memory m JOIN current_version v USING(mid) ORDER BY v.vid
            """):
                item = dict(row)
                item["tags"] = json.loads(item.pop("tags_json"))
                stream.write(compact(item) + "\n")
                count += 1
        return {"exported": count, "path": str(path)}

    def import_jsonl(self, path):
        """整批提交。仅接收内容和治理字段，源库的标识和父链不参与本库写入。"""
        from .sync import Sync

        path = project_path(Path(path))
        mids, collisions = [], []
        with path.open("rb") as stream, self.db.write() as conn:
            for number, raw in enumerate(stream, 1):
                try:
                    item = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
                    if not isinstance(item, dict):
                        invalid("需要 JSON 对象")
                    params = dict(scope=item["scope"], kind=item["kind"], slot=item.get("slot"),
                                  title=item["title"], body=item["body"], tags=item.get("tags"),
                                  importance=item.get("importance", 0.5), actor=item.get("actor", "user"),
                                  reason=item.get("reason", ""), expires_at=item.get("expires_at"),
                                  archived_at=expiration(item.get("archived_at")),
                                  visibility=visibility_value(item.get("visibility", "shareable")),
                                  pinned=flag(item.get("pinned", 0), "pinned"))
                    try:
                        result = self._append(conn, "record", **params)
                    except HubError as exc:
                        if exc.code != "SLOT_CONFLICT":
                            raise
                        params["archived_at"] = now()
                        result = self._append(conn, "record", **params)
                        collisions.append(dict(line=number, mid=result["mid"], slot=params["slot"]))
                    mids.append(result["mid"])
                except (KeyError, ValueError, OverflowError, HubError) as exc:
                    if isinstance(exc, HubError) and exc.code != "INVALID_ARGUMENT":
                        raise
                    invalid(f"JSONL 第 {number} 行无效，{exc}")
        # 只发布本批记忆，避免顺带导入目标库其他文件的未提交手改。
        report = dict(imported=len(mids), slot_conflicts=collisions)
        if mids:
            try:
                report["sync"] = Sync(self).run(mids=mids)
            except (HubError, OSError, sqlite3.Error) as exc:
                report["sync"] = dict(pending=len(mids), errors=[str(exc)])
        return report

    def recall(self, scope, query="", **options):
        from .search import recall
        with self.db.read() as conn:
            return recall(conn, line(scope, "scope"), query, **options)

    def browse(self, *, scope=None, query="", kinds=None, limit=50, include_expired=False,
               include_archived=False):
        from .search import browse
        with self.db.read() as conn:
            return browse(conn, scope=scope, query=query, kinds=kinds, limit=limit,
                          include_expired=include_expired, include_archived=include_archived)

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
                SELECT m.scope, m.kind, m.slot, m.archived_at, m.visibility, m.pinned,
                       m.meta_updated_at, m.meta_device, v.*, n.vid AS superseded_by_vid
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
        from .search import index_differences
        with self.db.read() as conn:
            checks = [row[0] for row in conn.execute("PRAGMA integrity_check")]
            fk = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
            current = {r[0] for r in conn.execute("SELECT vid FROM current_version")}
            memories = conn.execute("SELECT count(*) FROM memory").fetchone()[0]
            versions = conn.execute("SELECT count(*) FROM version").fetchone()[0]
            diff, content = index_differences(conn, current)
            broken = invalid_parents(conn)
            bad_ids = sum(not is_uuid4(vuid) for vuid, in conn.execute("SELECT vuid FROM version"))
            state = conn.execute("SELECT int_val FROM hub_meta WHERE key='change_seq'").fetchone()
            seq = state[0] if state else None
            ok = (checks == ["ok"] and not fk and not broken and not bad_ids and len(current) == memories
                  and type(seq) is int and seq >= 0
                  and not any(diff.values()) and not any(content.values()))
            return dict(ok=ok, integrity_check=checks, foreign_key_check=fk, invalid_parents=broken,
                        invalid_vuids=bad_ids, change_seq=seq,
                        index_differences=diff, index_content_differences=content,
                        memories=memories, versions=versions, current=len(current))
