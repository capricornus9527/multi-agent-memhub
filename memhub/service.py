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
from .db import SCHEMA_VERSION, Database, file_lock, invalid_parents
from .local_state import LocalState
from .models import (KINDS, REQUIRED_SLOT, HubError, compact, expiration, fault, flag,
                     invalid, is_uuid4, line, now, validate_body, validate_tags, visibility_value, weight)
from .scope import is_reserved_scope, resolve_scope


def _alignment(resolution):
    return {"scope_alignment": resolution["alignment"]} if resolution["alignment"] else {}


def _check_vid(vid):
    if type(vid) is not int or not 0 < vid < 2**63:
        invalid("expected_vid 必须为正整数")


def _check_mid(mid):
    if not isinstance(mid, str) or not re.fullmatch("[0-9a-f]{32}", mid):
        invalid("无效 mid")
    return mid


def _handoff_slot(task):
    slug = unicodedata.normalize("NFKC", line(task, "task", 200)).casefold()
    slug = re.sub(r"[\W_]+", "-", slug).strip("-")
    if not slug:
        invalid("task 需要字母、汉字或数字")
    return line("task:" + slug, "slot")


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

    def record(self, scope=None, kind=None, title=None, body=None, *, slot=None, tags=None, importance=0.5,
               actor="user", reason="", expires_at=None, request_id=None, sync=True,
               visibility="shareable", pinned=0, force=False, workspace_path=None):
        if type(force) is not bool:
            invalid("force 必须为布尔值")
        return self._write("record", request_id=request_id, sync=sync, scope=scope, kind=kind,
                           force=force, workspace_path=workspace_path,
                           title=title, body=body, slot=slot, tags=tags, importance=importance,
                           actor=actor, reason=reason, expires_at=expires_at,
                           visibility=visibility_value(visibility), pinned=flag(pinned, "pinned"))

    def supersede(self, mid, expected_vid=None, *, title=None, body=None, tags=None, actor="user",
                  reason="", importance=None, expires_at=None, request_id=None, sync=True,
                  expected_vuid=None, workspace_path=None):
        return self._write("supersede", request_id=request_id, sync=sync, mid=mid,
                           expected_vid=expected_vid, title=title, body=body, tags=tags,
                           actor=actor, reason=reason, importance=importance, expires_at=expires_at,
                           expected_vuid=expected_vuid, workspace_path=workspace_path)

    def handoff(self, scope=None, task=None, title=None, body=None, *, expected_vid=None, tags=None, actor="user",
                reason="", importance=None, expires_at=None, request_id=None, sync=True,
                expected_vuid=None, visibility=None, pinned=None, workspace_path=None):
        if expected_vid is None and expected_vuid is None:
            visibility = "shareable" if visibility is None else visibility
            pinned = 0 if pinned is None else pinned
        return self._write("handoff", request_id=request_id, sync=sync, scope=scope, task=task,
                           expected_vid=expected_vid, title=title, body=body, tags=tags,
                           actor=actor, reason=reason, importance=importance, expires_at=expires_at,
                           expected_vuid=expected_vuid, workspace_path=workspace_path,
                           visibility=visibility_value(visibility) if visibility is not None else None,
                           pinned=flag(pinned, "pinned") if pinned is not None else None)

    def promote_memory(self, source_mid, expected_vuid, target_scope, *, kind=None, slot=None, title=None,
                       body=None, tags=None, importance=None, pinned=None, actor="user", reason=None,
                       archive_source=False, request_id=None, sync=True):
        item = dict(action="promote", source_mid=source_mid, expected_vuid=expected_vuid,
                    target_scope=target_scope, kind=kind, slot=slot, title=title, body=body,
                    tags=tags, importance=importance, pinned=pinned, actor=actor, reason=reason,
                    archive_source=archive_source)
        return self._write("promote", item=item, request_id=request_id, sync=sync)

    def preview_import(self, raw_payload, **options):
        from .importer import preview_import
        return preview_import(self.db, raw_payload, **options)

    def apply_import(self, items):
        from .importer import apply_import
        return apply_import(self, items)

    def _scope(self, conn, scope, workspace_path):
        state = self.local_state.read_readonly() if workspace_path is not None else {}
        return resolve_scope(conn, state, explicit_scope=scope, workspace_path=workspace_path)

    def _bind(self, resolution):
        if resolution["should_persist"]:
            self.local_state.record_scope_binding(resolution["workspace_dir"], resolution["scope"],
                                                  expected=resolution["binding_basis"])

    def _write(self, operation, *, request_id, sync, workspace_path=None, force=False, **payload):
        # 延迟初始化的实例也必须在写锁外取得设备身份。
        if self._device_id is None:
            self._device_id = self.local_state.read()["device_id"]
        lock = nullcontext()
        if request_id is not None:
            request_id = line(request_id, "request_id")
            try:
                # 未用新增参数时保持 v3 request_log 的签名与重试语义。
                defaults = dict(expected_vuid=None, visibility="shareable", pinned=0)
                if operation == "handoff" and (payload["expected_vid"] is not None or payload["expected_vuid"] is not None):
                    defaults.update(visibility=None, pinned=None)
                params = {k: v for k, v in payload.items() if k not in defaults or v != defaults[k]}
                # force 仅控制预检。工作区在隐式解析时才是写入目标的一部分。
                if operation in ("record", "handoff") and payload["scope"] is None:
                    params["workspace_path"] = workspace_path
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
                if operation in ("import", "promote"):
                    # 预览不参与写入决策。版本、可见性、占槽、源归档均在这一事务内处理。
                    from .importer import prepare_item
                    action, fields, archive_mid = prepare_item(conn, payload["item"], applying=True)
                    result = self._append(conn, action, **fields)
                    if action == "supersede":
                        conn.execute("""UPDATE memory SET visibility=:visibility,pinned=coalesce(:pinned,pinned),
                                        meta_updated_at=:stamp,meta_device=:device
                                        WHERE mid=:mid AND (visibility<>:visibility OR :pinned IS NOT NULL)""",
                                     dict(mid=result["mid"], visibility=fields["visibility"],
                                          pinned=fields.get("pinned"), stamp=now(), device=self.device_id))
                    if archive_mid:
                        stamp = now()
                        conn.execute("""UPDATE memory SET archived_at=?,meta_updated_at=?,meta_device=?
                                        WHERE mid=?""", (stamp, stamp, self.device_id, archive_mid))
                    result["visibility"] = fields["visibility"]
                    resolution = None
                else:
                    result, resolution = self._write_scoped(conn, operation, payload, workspace_path, force)
                if result.get("status") == "near_duplicate":
                    return result
                if request_id is not None:
                    conn.execute("INSERT INTO request_log VALUES(?,?,?,?)",
                                 (request_id, digest, compact(result), now()))
            fault("committed")
            try:
                if resolution:
                    self._bind(resolution)
            except (HubError, OSError):
                logging.exception("记忆已提交，工作区绑定待重试")
                result["binding_status"] = "pending"
            if sync:
                try:
                    report = self.sync(mid=result["mid"])
                    if not (report["pending"] or report["conflicts"] or report["errors"]):
                        result["sync_status"] = "synced"
                except Exception:
                    logging.exception("记忆已提交，Markdown 同步待重试")
            if request_id is not None and ("binding_status" in result or result["sync_status"] == "synced"):
                try:
                    with self.db.write() as conn:
                        conn.execute("UPDATE request_log SET result_json=? WHERE request_id=?",
                                     (compact(result), request_id))
                except (HubError, OSError, sqlite3.Error):
                    logging.exception("记忆已提交，未能更新请求回放状态")
            return result

    def _write_scoped(self, conn, operation, payload, workspace_path, force):
        if operation == "supersede":
            row = conn.execute("SELECT scope FROM memory WHERE mid=?", (_check_mid(payload["mid"]),)).fetchone()
            if row is None:
                raise HubError("NOT_FOUND", "记忆不存在")
            scope = row["scope"]
        else:
            scope = payload["scope"]
        resolution = self._scope(conn, scope, workspace_path)
        if operation != "supersede":
            payload["scope"] = line(resolution["scope"], "scope")
        result = self._append(conn, operation, check_duplicates=operation == "record" and not force, **payload)
        return result | _alignment(resolution), resolution

    def _append(self, conn, operation, *, title, body, tags, importance, actor, reason, expires_at,
                scope=None, kind=None, slot=None, task=None, mid=None, expected_vid=None,
                expected_vuid=None, visibility="shareable", pinned=0, archived_at=None, check_duplicates=False):
        from .search import find_near_duplicates, index_version

        created = now()
        parent_vuid = None
        if operation == "supersede" and expected_vid is None and expected_vuid is None:
            invalid("至少提供 expected_vid 或 expected_vuid")
        if expected_vid is not None:
            _check_vid(expected_vid)
        if expected_vuid is not None and not is_uuid4(expected_vuid):
            invalid("expected_vuid 必须是 UUID4")
        continuing = expected_vid is not None or expected_vuid is not None
        if operation != "supersede":
            scope = line(scope, "scope")
        if operation == "handoff":
            kind, slot = "handoff", _handoff_slot(task)
            if continuing:
                row = conn.execute("SELECT mid FROM memory WHERE scope=? AND kind=? AND slot=? "
                                   "AND archived_at IS NULL",
                                   (scope, kind, slot)).fetchone()
                if not row:
                    raise HubError("NOT_FOUND", "未找到交接任务")
                mid = row[0]

        if operation == "supersede" or continuing:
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
        if not isinstance(reason, str):
            invalid("reason 必须为文本")
        version = dict(mid=mid, rev=rev, supersedes=expected_vid, title=line(title, "title", 512),
                       body=validate_body(body), tags_json=compact(validate_tags(tags)),
                       importance=weight(importance), actor=line(actor, "actor"), reason=reason,
                       created_at=created, expires_at=expiration(expires_at), vuid=str(uuid.uuid4()),
                       parent_vuid=parent_vuid, origin_device=self.device_id)
        if rev == 1:
            if check_duplicates:
                candidates = find_near_duplicates(conn, scope, kind, version["title"], version["body"])
                if candidates:
                    return dict(status="near_duplicate", scope=scope, kind=kind, candidates=candidates,
                                hint="请核对已有记忆，确认新增可用 force=true 重试。")
            inserted = conn.execute("""
                INSERT INTO memory(mid,scope,kind,slot,created_at,archived_at,visibility,pinned,
                                   meta_updated_at,meta_device) VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope,kind,slot) WHERE archived_at IS NULL DO NOTHING
            """, (mid, scope, kind, slot, created, archived_at, visibility, pinned, created, self.device_id))
            if not inserted.rowcount:
                raise HubError("SLOT_CONFLICT", "槽位已占用，请按当前 vid 续写")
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
        device = self.device_id
        with self.db.write() as conn:
            stamp = now()
            if column == "archived_at":
                value = stamp if value else None
            try:
                row = conn.execute(f"""
                    UPDATE memory SET {column}=?,meta_updated_at=?,meta_device=? WHERE mid=?
                    RETURNING mid,archived_at,visibility,pinned,meta_updated_at,meta_device
                """, (value, stamp, device, mid)).fetchone()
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
        from .cloud import _aliases
        from .sync import Sync

        path = project_path(Path(path))
        mids, collisions = [], []
        with path.open("rb") as stream, self.db.write() as conn:
            aliases = _aliases(conn)
            for number, raw in enumerate(stream, 1):
                try:
                    item = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
                    if not isinstance(item, dict):
                        invalid("需要 JSON 对象")
                    scope = line(item["scope"], "scope")
                    params = dict(scope=aliases.get(scope, scope), kind=item["kind"], slot=item.get("slot"),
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

    def wakeup_card(self, **options):
        from .context_pack import build_wakeup_card
        return build_wakeup_card(self.db, self.local_state, **options)

    def user_card(self, **options):
        from .context_pack import build_user_card
        return build_user_card(self.db, **options)

    def context_pack(self, **options):
        from .context_pack import build_context_pack
        return build_context_pack(self.db, **options)

    def portfolio_ledger(self, **options):
        from .context_pack import build_portfolio_pack
        return build_portfolio_pack(self.db, **options)

    def distill_pack(self, **options):
        from .context_pack import build_distill_pack
        return build_distill_pack(self.db, **options)

    def airdrop_brief(self, target_dir, **options):
        from .context_pack import airdrop_active_brief
        return airdrop_active_brief(self.db, target_dir, **options)

    def recall(self, scope=None, query="", *, workspace_path=None, **options):
        from .search import recall
        with self.db.read_strict() as conn:
            resolution = self._scope(conn, scope, workspace_path)
            return recall(conn, resolution["scope"], query, extra_meta=_alignment(resolution), **options)

    def browse(self, *, scope=None, workspace_path=None, query="", kinds=None, actor=None, status=None, limit=50,
               include_expired=False, include_archived=False, reference_time=None, strict=True):
        from .search import browse
        with (self.db.read_strict() if strict else self.db.read()) as conn:
            state = self.local_state.read_readonly()
            scope = resolve_scope(conn, state, explicit_scope=scope, workspace_path=workspace_path)["scope"]
            if workspace_path is not None:
                scope = line(scope, "工作区作用域")
            return browse(conn, scope=scope, query=query, kinds=kinds, limit=limit,
                          actor=actor, status=status, reference_time=reference_time,
                          include_expired=include_expired, include_archived=include_archived)

    def timeline(self, *, mid=None, scope=None, kind=None, limit=50, workspace_path=None):
        if mid is not None and (scope is not None or kind is not None):
            invalid("指定 mid 或 scope 二者之一，kind 仅可配合 scope")
        if type(limit) is not int or not 1 <= limit <= 1000:
            invalid("limit 范围为 1..1000")
        with self.db.read_strict() as conn:
            if mid is not None:
                where, args = "m.mid=?", [_check_mid(mid)]
                row = conn.execute("SELECT scope FROM memory WHERE mid=?", args).fetchone()
                resolution = self._scope(conn, row["scope"] if row else None, workspace_path)
            else:
                resolution = self._scope(conn, scope, workspace_path)
                where, args = "m.scope=?", [line(resolution["scope"], "scope")]
                if kind is not None:
                    if kind not in KINDS:
                        invalid("未知的记忆类型")
                    where += " AND m.kind=?"
                    args.append(kind)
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
        return {"items": items, **_alignment(resolution)}

    def meta(self, *, scope=None, workspace_path=None):
        state = self.local_state.read_readonly()
        clock = now()
        with self.db.read_strict() as conn:
            stats = {r["scope"]: dict(r) for r in conn.execute("""
                SELECT m.scope, count(*) AS total,
                       sum(m.archived_at IS NULL AND (v.expires_at IS NULL OR v.expires_at>?)) AS active
                FROM memory m JOIN current_version v USING(mid) GROUP BY m.scope
            """, (clock,))}
            metadata = {r["scope"]: r for r in conn.execute("SELECT * FROM scope_meta")}
            hints = state["dir_hints"]
            scopes = []
            for name in sorted(stats.keys() | metadata.keys() | hints.keys()):
                info = metadata.get(name)
                scopes.append(dict(stats.get(name, dict(scope=name, total=0, active=0)),
                                   display_name=info["display_name"] if info else "",
                                   aliases=json.loads(info["aliases_json"]) if info else [],
                                   dir_hints=hints.get(name, [])))
            result = dict(schema_version=SCHEMA_VERSION, kinds=list(KINDS),
                          required_slot_kinds=sorted(REQUIRED_SLOT), scopes=scopes)
            if scope is None and workspace_path is None:
                return result
            resolution = resolve_scope(conn, state, explicit_scope=scope, workspace_path=workspace_path)
            resolution.pop("binding_basis", None)
            name = resolution["scope"]
            counts = dict.fromkeys(KINDS, 0)
            slots, handoffs = [], []
            for row in conn.execute("""
                SELECT m.mid,m.kind,m.slot,v.vid,v.vuid,v.title,v.expires_at
                FROM memory m JOIN current_version v USING(mid)
                WHERE m.scope=? AND m.archived_at IS NULL ORDER BY m.kind,m.slot
            """, (name,)):
                if row["slot"] is not None:
                    slots.append(dict(row))
                if row["expires_at"] is None or row["expires_at"] > clock:
                    counts[row["kind"]] += 1
                    if row["kind"] == "handoff":
                        handoffs.append(dict(row))
            return dict(result, resolved_scope=name, scope_resolution=resolution, kind_counts=counts,
                        active_handoffs=handoffs, slots=slots, **_alignment(resolution))

    def merge_scope(self, source_scope, target_scope, *, dry_run=False):
        from .cloud import _aliases
        from .sync import Sync

        source = line(source_scope, "source_scope")
        target = line(target_scope, "target_scope")
        if source == target or is_reserved_scope(source) or type(dry_run) is not bool:
            invalid("源作用域不能是保留名称或等于目标，dry_run 必须为布尔值")
        sync = Sync(self)

        def preview(conn):
            aliases = _aliases(conn)
            if source in aliases or (target in aliases and not is_reserved_scope(target)):
                invalid("请使用合并后的规范作用域名称")
            count = conn.execute("SELECT count(*) FROM memory WHERE scope=?", (source,)).fetchone()[0]
            if conn.execute("""
                    SELECT 1 FROM sync_conflict WHERE resolved_at IS NULL AND (
                        entity_key=:scope OR (CASE WHEN json_valid(entity_key)
                            THEN json_extract(entity_key,'$[0]') END)=:scope
                        OR json_extract(local_json,'$.memory.scope')=:scope
                        OR json_extract(remote_json,'$.memory.scope')=:scope)
                    LIMIT 1""", {"scope": source}).fetchone():
                error = HubError("CONFLICT_PENDING", "存在涉及该作用域的未决同步冲突，请先处理冲突")
                if not dry_run:
                    raise error
                return dict(dry_run=True, source_scope=source, target_scope=target,
                            move_count=count, conflicts=[error.as_dict()["error"]], can_merge=False)
            if not count and not conn.execute("SELECT 1 FROM scope_meta WHERE scope=?", (source,)).fetchone():
                state = self.local_state.read_readonly()
                if source not in state["path_to_scope"].values() and source not in state["dir_hints"]:
                    error = HubError("NOT_FOUND", "源作用域不存在")
                    if not dry_run:
                        raise error
                    return dict(dry_run=True, source_scope=source, target_scope=target,
                                move_count=0, conflicts=[error.as_dict()["error"]], can_merge=False)
            conflicts = [dict(r) for r in conn.execute("""
                SELECT 'SLOT_CONFLICT' AS code,a.kind,a.slot,a.mid AS source_mid,b.mid AS target_mid
                FROM memory a JOIN memory b ON a.kind=b.kind AND a.slot=b.slot
                WHERE a.scope=? AND b.scope=? AND a.archived_at IS NULL AND b.archived_at IS NULL
                ORDER BY a.kind,a.slot
            """, (source, target))]
            return dict(dry_run=dry_run, source_scope=source, target_scope=target,
                        move_count=count, conflicts=conflicts, can_merge=not conflicts)

        if dry_run:
            with self.db.read_strict() as conn:
                report = preview(conn)
                try:
                    sync.clean_before_replace(conn, scope=source, target=target)
                except HubError as exc:
                    report["can_merge"] = False
                    report["conflicts"].append(exc.as_dict()["error"])
                return report

        with file_lock(sync.lock):
            with self.db.read() as conn:
                old = sync.clean_before_replace(conn, scope=source, target=target)
            device = self.device_id
            with self.db.write() as conn:
                report = preview(conn)
                if report["conflicts"]:
                    raise HubError("SLOT_CONFLICT", "源和目标有相同的活跃槽位，请先处理冲突")
                stamp = now()
                mids = sync.queue_scope_move(conn, source, old)
                conn.execute("UPDATE memory SET scope=?,meta_updated_at=?,meta_device=? WHERE scope=?",
                             (target, stamp, device, source))
                names = {source}
                for row in conn.execute("SELECT aliases_json FROM scope_meta WHERE scope IN (?,?)",
                                        (source, target)):
                    names.update(json.loads(row[0]))
                names = {name for name in names if name != target and not is_reserved_scope(name)}
                conn.execute("DELETE FROM scope_meta WHERE scope=?", (source,))
                conn.execute("""
                    INSERT INTO scope_meta(scope,aliases_json,updated_at,updated_device) VALUES(?,?,?,?)
                    ON CONFLICT(scope) DO UPDATE SET aliases_json=excluded.aliases_json,
                        updated_at=excluded.updated_at, updated_device=excluded.updated_device
                """, (target, compact(sorted(names)), stamp, device))
            report["sync"] = sync.refresh_all_after_replace(mids=mids)
            try:
                self.local_state.remap_scope(source, target)
                report["local_state_status"] = "synced"
            except (HubError, OSError):
                logging.exception("作用域已合并，本机映射待重试")
                report["local_state_status"] = "pending"
            return report

    def sync(self, *, check=False, limit=None, mid=None, workspace_path=None):
        from .sync import Sync
        if mid is not None:
            _check_mid(mid)
        if limit is not None and (type(limit) is not int or limit < 1 or limit > 100000):
            invalid("同步条数须在 1..100000")
        if workspace_path is None:
            return Sync(self).run(check=check, limit=limit, mid=mid)
        with self.db.read_strict() as conn:
            row = conn.execute("SELECT scope FROM memory WHERE mid=?", (mid,)).fetchone() if mid else None
            resolution = self._scope(conn, row["scope"] if row else None, workspace_path)
        report = Sync(self).run(check=check, limit=limit, mid=mid)
        if not check and (report["imported"] or report["exported"]) and not report["errors"]:
            self._bind(resolution)
        return report | _alignment(resolution)

    def resolve(self, conflict_id, use, *, expected_vid=None):
        from .sync import Sync
        return Sync(self).resolve(conflict_id, use, expected_vid=expected_vid)

    def conflicts(self):
        with self.db.read_strict() as conn:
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
        with self.db.read_strict() as conn:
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
