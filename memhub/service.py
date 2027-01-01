"""所有人工和自动写入共用的事务边界。"""
from contextlib import ExitStack, contextmanager, nullcontext
from collections import OrderedDict
from functools import wraps
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import unicodedata
import uuid

from . import changes, ideas, lineage, receipts
from .eligibility import Eligibility, checked_sources
from .config import checked_path, overlaps, runtime
from .db import SCHEMA_VERSION, Database, file_lock, invalid_parents
from .local_state import LocalState, project_binding, project_stamp
from .models import (KINDS, LEVELS, REQUIRED_SLOT, STATES, HubError, compact, diagnostic_error, evidence_json, expiration, fault, flag,
                     invalid, is_uuid4, line, meta_revision, now, validate_body, validate_tags, visibility_value, weight)
from .scope import is_reserved_scope, project_path_key, resolve_scope, validate_project_path


def _read_attempts(query):
    """丢弃冲突的整轮结果，退出所有快照和下发锁后再取最新授权。仅用于只读入口。"""
    delays = (0, 0.01, 0.03, 0.09)
    for attempt, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        try:
            return query(attempt > 0)
        except HubError as exc:
            if exc.code not in ("VERSION_CONFLICT", "DB_BUSY") or attempt == len(delays) - 1:
                raise


def retry_read(query):
    @wraps(query)
    def read(*args, **kwargs):
        return _read_attempts(lambda _: query(*args, **kwargs))
    return read


def _alignment(resolution):
    return {"scope_alignment": resolution["alignment"]} if resolution["alignment"] else {}


def _progressive_recall(conn, scope, query, *, vuids, alternatives, mode, detail, extra_meta,
                        archived_scopes, exclude_vuids, allowed, partial_full, limit=10,
                        include_global=False, kinds=None, tags=None, include_superseded=False,
                        token_budget=4096, budget_mode="utf8_bytes", reference_time=None, variant="weighted"):
    """仅扩展当前版本。与普通召回共用资格谓词、词法检索、分组和最终预算。"""
    from . import search
    from .budget import _center, fold_text, pack, select_primary, validate_budget

    scope = line(scope, "scope")
    query = search.validated_query(query)
    validate_budget(token_budget, budget_mode)
    if detail not in ("full", "summary") or type(limit) is not int or not 1 <= limit <= 100:
        invalid("详情级别或召回条数无效")
    if type(include_global) is not bool or type(include_superseded) is not bool:
        invalid("include_global 与 include_superseded 必须是布尔值")
    if kinds is not None and (not isinstance(kinds, list) or len(kinds) > len(KINDS)
                              or any(k not in KINDS for k in kinds)):
        invalid("kinds 必须是有效的类型列表")
    if variant not in ("unicode61", "trigram", "rrf", "weighted"):
        invalid("未知的检索方式")
    if vuids is not None:
        if (not isinstance(vuids, list) or not 1 <= len(vuids) <= 5
                or any(not is_uuid4(v) or str(uuid.UUID(v)) != v.lower() for v in vuids)):
            invalid("vuids 需要 1..5 个 UUID4")
        if alternatives:
            invalid("精确展开不能与查询改写同时使用")
    if not isinstance(alternatives, list) or len(alternatives) > 2:
        invalid("alternatives 最多两条")
    rewrites = [search.validated_query(line(text, "alternatives", 96)) for text in alternatives]
    clock = now() if reference_time is None else expiration(reference_time)
    if not clock:
        invalid("评测参考时间不能为空")
    # 即使同时传入历史开关，也不能扩大精确展开或改写的读取资格。
    policy = search.INDEPENDENT_SQL if mode == "independent" else search.LOCAL_RECALL_SQL
    where, args = search._filters(conn, scope, include_global, kinds, validate_tags(tags), clock, policy, allowed)
    if exclude_vuids:
        where += " AND v.vuid NOT IN (SELECT value FROM json_each(?))"
        args.append(compact(exclude_vuids))
    if scope in archived_scopes:
        where += " AND m.scope<>?"
        args.append(scope)
    current = f"FROM memory m JOIN current_version v USING(mid) WHERE {where}"
    scores, levels, needles = {}, {}, []
    if vuids is not None:
        order = list(dict.fromkeys(v.lower() for v in vuids))
        hits = dict(conn.execute(f"SELECT v.vuid,v.vid {current} AND v.vuid IN (SELECT value FROM json_each(?))",
                                 (*args, compact(order))))
        for rank, vuid in enumerate(order):
            if vuid in hits:
                scores[hits[vuid]] = 1.0
                levels[hits[vuid]] = -rank
    else:
        # 按路内名次合并，同源改写只取最大贡献，避免重复投票。
        for text in dict.fromkeys([query, *rewrites]):
            if not text:
                continue
            primary = text == query
            count = limit if primary else 20
            found, tiers, terms = search._retrieve(conn, where, args, text, count, clock, variant)
            if primary and found:
                # 只复核已通过资格与词法过滤的候选。精确标题高于正文短语，保留槽位层级。
                folded = text.casefold()
                for vid, title in conn.execute("""SELECT vid,title FROM version
                        WHERE vid IN (SELECT value FROM json_each(?))""", (compact(list(found)),)):
                    if tiers.get(vid) == 3:
                        tiers[vid] = 4
                    elif fold_text(title) == folded:
                        tiers[vid] = 3
                levels.update(tiers)
            reserve = primary and bool(levels)
            ranked, _ = search._rank_groups(conn, found, {}, text, clock, len(found) if reserve else count,
                                             variant, mode, tiers)
            if reserve:
                ranked = select_primary(ranked, levels, count)
            for rank, (_, vid) in enumerate(ranked, 1):
                scores[vid] = max(scores.get(vid, 0), (1 if primary else .45) / (60 + rank))
            needles.extend(terms)
        # 静态约束与续作交接独立于文本命中，仍受相同过滤条件约束。
        guard = "m.constraint_level='redline'" if mode == "independent" else (
            f"({search._GUARD} OR (m.kind='decision' AND m.state='rejected'))")
        for vid, in conn.execute(f"""SELECT v.vid {current} AND {guard}
                ORDER BY (m.state='considering'),m.constraint_level DESC,v.importance DESC,m.mid DESC LIMIT ?""",
                                 (*args, limit)):
            scores.setdefault(vid, 0.0)
        if mode == "resume":
            for vid, in conn.execute(f"""SELECT v.vid {current} AND (m.kind='handoff' OR v.review_after<=?)
                    ORDER BY v.created_at DESC,v.vid DESC LIMIT ?""", (*args, clock, limit)):
                scores.setdefault(vid, 0.0)

    reserve = vuids is None and bool(levels)
    selection, reasons = search._rank_groups(conn, scores, {}, query or next(iter(rewrites), ""), clock,
                                              len(scores) if reserve else limit,
                                              "rrf", mode, levels)
    if reserve:
        selection = select_primary(selection, levels, limit)
    rows = search._items(conn, {vid: scores[vid] for _, vid in selection}, {})
    groups = [group for group, _ in selection]
    for row in rows:
        reason, due = reasons[row["vid"]]
        if vuids is not None and reason in ("全文命中", "活跃记忆"):
            reason = "指定版本"
        row.update(recall_reason=reason, review_due=due,
                   freshness="review_due" if due else "unchecked" if row["evidence"] else "current")
        if detail == "summary":
            start = max(0, _center(row["body"], needles) - 80)
            row["body"] = row["body"][start:start + 160]
            row["evidence_count"] = len(row.pop("evidence"))
            for key in ("origin_device", "parent_vuid", "archived_at", "superseded_by_vid"):
                row.pop(key)
    if "constraint" in groups:
        extra_meta = dict(extra_meta, pinned_heading=search.PINNED_HEADING)
    return pack(rows, needles, token_budget, budget_mode, extra_meta, groups=groups, partial_full=partial_full)


def _check_vid(vid):
    if type(vid) is not int or not 0 < vid < 2**63:
        invalid("expected_vid 必须为正整数")


def _check_mid(mid):
    if not isinstance(mid, str) or not re.fullmatch("[0-9a-f]{32}", mid):
        invalid("无效 mid")
    return mid


def _check_version(old, expected_vid, expected_vuid):
    if expected_vid is None and expected_vuid is None:
        invalid("至少提供 expected_vid 或 expected_vuid")
    if expected_vid is not None:
        _check_vid(expected_vid)
    if expected_vuid is not None and not is_uuid4(expected_vuid):
        invalid("expected_vuid 必须是 UUID4")
    if old is None:
        raise HubError("NOT_FOUND", "记忆不存在")
    if ((expected_vid is not None and old["vid"] != expected_vid)
            or (expected_vuid is not None and old["vuid"] != expected_vuid)):
        raise HubError("VERSION_CONFLICT", f"当前 vid 为 {old['vid']}，请先重读")


def _handoff_slot(task):
    slug = unicodedata.normalize("NFKC", line(task, "task", 200)).casefold()
    slug = re.sub(r"[\W_]+", "-", slug).strip("-")
    if not slug:
        invalid("task 需要字母、汉字或数字")
    return line("task:" + slug, "slot")


def _handoff_body(body, must_do, optional_suggestions):
    headings = ("## 必做事项", "## 可选建议（非承诺）")
    sections = {heading: [] for heading in headings}
    main = []
    section = main
    fence = None
    for raw in validate_body(body).split("\n"):
        # 仅接管同名二级章节，保留其他章节及代码示例中的标题。
        if fence:
            if re.fullmatch(rf" {{0,3}}{fence}{fence[0]}*\s*", raw):
                fence = None
        elif match := re.match(r" {0,3}(`{3,}|~{3,})", raw):
            fence = match[1]
        elif re.match(r" {0,3}#{1,2}(?:\s|$)", raw):
            section = sections.get(raw.strip(), main)
            if section is not main:
                continue
        section.append(raw)

    if fence is not None:
        raise HubError("INVALID_ARGUMENT", "正文存在未闭合代码块，无法自动拼接交接分栏")

    def retained(lines):
        start, end = 0, len(lines)
        while start < end and not lines[start].strip():
            start += 1
        while end > start and not lines[end - 1].strip():
            end -= 1
        return "\n".join(lines[start:end])

    blocks = [retained(main)]
    for heading, key, items in zip(headings, ("must_do", "optional_suggestions"), (must_do, optional_suggestions)):
        if items is None:
            content = retained(sections[heading])
        else:
            if not isinstance(items, list) or len(items) > 32:
                invalid(f"{key} 必须是最多 32 项的字符串数组")
            bullets = []
            for item in items:
                if not isinstance(item, str) or not item.strip():
                    invalid(f"{key} 条目必须是非空文本")
                bullets.append("- " + validate_body(item).strip().replace("\n", "\n    "))
            content = "\n".join(bullets)
        blocks.append(heading + ("\n" + content if content else ""))
    return "\n\n".join(block for block in blocks if block)


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            invalid(f"JSON 键重复 {key}")
        result[key] = value
    return result


def _pending_scopes(conn):
    rows = conn.execute("""
        SELECT entity_key, CASE WHEN json_valid(entity_key) THEN json_extract(entity_key,'$[0]') END,
               json_extract(local_json,'$.memory.scope'), json_extract(remote_json,'$.memory.scope')
        FROM sync_conflict WHERE resolved_at IS NULL
    """)
    return {name for row in rows for name in row if isinstance(name, str)}


def _project_names(conn, snapshot):
    return snapshot["paths_by_scope"].keys() | {r[0] for r in conn.execute(
        "SELECT scope FROM memory UNION SELECT scope FROM scope_meta")}


def _require_project(conn, snapshot, scope):
    from .cloud import _aliases

    if is_reserved_scope(scope) or scope in _aliases(conn):
        raise HubError("CONFLICT", "请使用非保留的规范项目名称")
    if scope not in _project_names(conn, snapshot):
        raise HubError("NOT_FOUND", "项目不存在")


def _binding_check(conn, snapshot, scope, path, paths):
    if path is None:
        return None
    result = resolve_scope(conn, snapshot, explicit_scope=scope, workspace_path=path, binding_check=True, paths=paths)
    if result["alignment"]:
        raise HubError("CONFLICT", f"目录与 {result['alignment']['source']} 的项目归属冲突")
    if result["workspace_dir"] != path or snapshot["path_to_scope"].get(path) not in (None, scope):
        raise HubError("CONFLICT", "目录已变化或被其他项目占用")
    return result["binding_context"]


def _removal_blockers(conn):
    from .cloud import _aliases

    aliases = _aliases(conn)
    return aliases.keys() | set(aliases.values()) | _pending_scopes(conn)


def _can_remove(scope, has_memory, blockers):
    return not is_reserved_scope(scope) and not has_memory and scope not in blockers


def project_actors(conn, scope=None):
    """首页、按需状态和善后回执共用版本历史口径。"""
    sql = f"""
        SELECT m.scope, v.actor, CASE WHEN v.actor IN ('user','human') THEN 'human' ELSE 'agent' END AS kind,
               max(v.created_at) AS last_active_at
        FROM version v JOIN memory m USING(mid) WHERE {ideas.ordinary_sql()}
    """
    if scope is not None:
        sql += " AND m.scope=?"
    sql += " GROUP BY m.scope,v.actor ORDER BY last_active_at DESC,v.actor"
    actors = {}
    for row in conn.execute(sql, () if scope is None else (scope,)):
        item = dict(row)
        actors.setdefault(item.pop("scope"), []).append(item)
    return actors


def _removal_state(conn, scope):
    row = conn.execute("SELECT updated_at,updated_device FROM scope_meta WHERE scope=?", (scope,)).fetchone()
    has_memory = conn.execute("SELECT 1 FROM memory WHERE scope=? LIMIT 1", (scope,)).fetchone()
    return row, _can_remove(scope, has_memory, _removal_blockers(conn))


class Service:
    def __init__(self, root=None, *, initialize=True, writable=None):
        self.runtime = runtime(root)
        self.root = self.runtime.user_root
        self.db = Database(self.runtime)
        self.local_state = LocalState(self.root, paths=self.runtime)
        self._device_id = None
        self._writable = initialize if writable is None else bool(writable)
        self._sessions = OrderedDict()
        self._pending_sessions = {}
        self._session_lock = threading.Lock()
        self._steward_lock = threading.Lock()
        self.platform_probes = {}
        if initialize:
            from .installation import create_layout, read_layout, upgrade_installed

            layout = read_layout(self.root)
            needs_upgrade = False
            if layout and layout.get("has_main", True):
                if not self.db.path.is_file() or not self.db.path.stat().st_size:
                    raise HubError("RECOVERY_REQUIRED", "缺少现有主库，不能重新初始化")
                # 直接嵌入 Service 的宿主也必须走同一独占升级入口。
                with self.db.inspect_schema() as conn:
                    needs_upgrade = (conn.execute("PRAGMA user_version").fetchone()[0] in (4, 5)
                                     or layout.get("schema_version") != SCHEMA_VERSION)
            if needs_upgrade:
                upgrade_installed(self.runtime)
            else:
                self.db.initialize()
            if not layout or not layout.get("has_main", True):
                from .coordination import save_state, schema_declaration
                from .installation import layout_path

                with file_lock(self.db.lock):
                    layout = read_layout(self.root)
                    if not layout:
                        create_layout(self.root)
                    elif not layout.get("has_main", True):
                        save_state(layout_path(self.root), dict(layout, has_main=True, **schema_declaration()))
            self._device_id = self.local_state.read()["device_id"]

    @property
    def archive(self):
        from .archive import Archive
        if not hasattr(self, "_conversation_archive"):
            self._conversation_archive = Archive(self)
        return self._conversation_archive

    def backup_machine(self, cloud_dir, passphrase=None):
        from .archive_backup import backup_machine
        return backup_machine(self, cloud_dir, passphrase)

    def verify_recovery(self, cloud_dir, passphrase_or_code, *, expected_clock=0, device_id=None):
        from .archive_backup import verify_recovery
        return verify_recovery(cloud_dir, passphrase_or_code, hub=self, expected_clock=expected_clock,
                               device_id=device_id)

    def restore_machine(self, cloud_dir, passphrase_or_code, *, target_root=None, expected_clock=0, device_id=None):
        from .archive_backup import restore_machine
        return restore_machine(cloud_dir, passphrase_or_code, target_root=target_root or self.root,
                               hub=self, expected_clock=expected_clock, device_id=device_id)

    def mcp_matrix(self):
        from .platform_sync import mcp_matrix
        return mcp_matrix(self)

    def platform_overview(self):
        from .platforms import platform_overview
        return platform_overview(self)

    def probe_platform(self, platform_id, *, refresh=False):
        from .platforms import probe_platform
        return probe_platform(self, platform_id, refresh=refresh)

    def set_mcp_enabled(self, host_id, server, enabled, *, authorized=False):
        from .platform_sync import set_mcp_enabled
        return set_mcp_enabled(self, host_id, server, enabled, authorized=authorized)

    def sync_mcp(self, source, target, servers, *, authorized=False):
        from .platform_sync import sync_mcp
        return sync_mcp(self, source, target, servers, authorized=authorized)

    def migration_preview(self, source, target, *, servers=None):
        from .platform_sync import migration_preview
        return migration_preview(self, source, target, servers=servers)

    def apply_migration(self, source, target, *, authorized=False, servers=None, revision=None):
        from .platform_sync import apply_migration
        return apply_migration(self, source, target, authorized=authorized, servers=servers, revision=revision)

    def undo_migration(self, op_id):
        from .platform_sync import undo_migration
        return undo_migration(self, op_id)

    @property
    def device_id(self):
        # 只读 Web 启动时不创建任何文件。
        if self._device_id is None:
            self._device_id = self.local_state.read()["device_id"]
        return self._device_id

    def idea_save(self, body, *, request_id=None, title=None, tags=None, scope=None, mid=None, expected_vuid=None,
                  expected_meta=None, evidence=None, _tool="manual", _report_duplicate=False):
        if request_id is None and _tool == "manual":
            request_id = uuid.uuid4().hex
        return self._write("idea", request_id=line(request_id, "request_id"), sync=False,
                           action="create" if mid is None else "revise", mid=mid, title=title, body=body,
                           tags=tags, scope=scope, tool=_tool, expected_vuid=expected_vuid, expected_meta=expected_meta,
                           evidence=evidence, _report_duplicate=_report_duplicate)

    def idea_manage(self, mid, action, *, request_id, expected_vuid, expected_meta, kind=None, _tool="manual"):
        if action not in ("archive", "restore", "defer", "undo", "adopt"):
            invalid("未知灵感操作")
        return self._write("idea", request_id=line(request_id, "request_id"), sync=False, mid=mid,
                           action=action, kind=kind, tool=_tool, expected_vuid=expected_vuid, expected_meta=expected_meta)

    @retry_read
    def idea_search(self, query="", **options):
        with self.db.read_strict() as conn, checked_sources(self, conn):
            return ideas.search(self, conn, query, **options)

    @retry_read
    def idea_detail(self, mid, **options):
        with self.db.read_strict() as conn, checked_sources(self, conn):
            return ideas.detail(self, conn, mid, **options)

    def record(self, scope=None, kind=None, title=None, body=None, *, slot=None, tags=None, importance=0.5,
               actor="user", reason="", expires_at=None, request_id=None, sync=True,
               visibility="shareable", pinned=0, force=False, workspace_path=None, finalize_token=None,
               constraint_level=None, state=None, review_after=None, evidence=None,
               occurred_at=None, effective_at=None, backfilled=False):
        if type(force) is not bool:
            invalid("force 必须为布尔值")
        return self._write("record", request_id=request_id, sync=sync, scope=scope, kind=kind,
                           force=force, workspace_path=workspace_path, finalize_token=finalize_token,
                           title=title, body=body, slot=slot, tags=tags, importance=importance,
                           actor=actor, reason=reason, expires_at=expires_at,
                           visibility=visibility_value(visibility), pinned=flag(pinned, "pinned"),
                           constraint_level=constraint_level, state=state, review_after=review_after, evidence=evidence,
                           occurred_at=occurred_at, effective_at=effective_at, backfilled=backfilled)

    def supersede(self, mid, expected_vid=None, *, title=None, body=None, tags=None, actor="user",
                  reason="", importance=None, expires_at=None, request_id=None, sync=True,
                  expected_vuid=None, workspace_path=None, pinned=None, visibility=None, expected_meta=None,
                  finalize_token=None, _required_edges=None, constraint_level=None, state=None,
                  review_after=None, evidence=None,
                  occurred_at=None, effective_at=None, backfilled=False, _restore=None, _undo=False):
        if pinned is not None and type(pinned) is not bool:
            invalid("pinned 必须为布尔值")
        if visibility is not None:
            visibility_value(visibility)
        return self._write("supersede", request_id=request_id, sync=sync, mid=mid, _required_edges=_required_edges,
                           _restore=_restore, _undo=_undo, expected_vid=expected_vid, title=title, body=body, tags=tags,
                           actor=actor, reason=reason, importance=importance, expires_at=expires_at,
                           expected_vuid=expected_vuid, workspace_path=workspace_path,
                           pinned=pinned, visibility=visibility, expected_meta=expected_meta, finalize_token=finalize_token,
                           constraint_level=constraint_level, state=state, review_after=review_after, evidence=evidence,
                           occurred_at=occurred_at, effective_at=effective_at, backfilled=backfilled)

    def handoff(self, scope=None, task=None, title=None, body=None, *, expected_vid=None, tags=None, actor="user",
                reason="", importance=None, expires_at=None, request_id=None, sync=True,
                expected_vuid=None, visibility=None, pinned=None, workspace_path=None,
                must_do=None, optional_suggestions=None, constraint_level=None, state=None,
                review_after=None, evidence=None,
                occurred_at=None, effective_at=None, backfilled=False):
        if expected_vid is None and expected_vuid is None:
            visibility = "shareable" if visibility is None else visibility
            pinned = 0 if pinned is None else pinned
        return self._write("handoff", request_id=request_id, sync=sync, scope=scope, task=task,
                           must_do=must_do, optional_suggestions=optional_suggestions,
                           expected_vid=expected_vid, title=title, body=body, tags=tags,
                           actor=actor, reason=reason, importance=importance, expires_at=expires_at,
                           expected_vuid=expected_vuid, workspace_path=workspace_path,
                           visibility=visibility_value(visibility) if visibility is not None else None,
                           pinned=flag(pinned, "pinned") if pinned is not None else None,
                           constraint_level=constraint_level, state=state, review_after=review_after, evidence=evidence,
                           occurred_at=occurred_at, effective_at=effective_at, backfilled=backfilled)

    def promote_memory(self, source_mid, expected_vuid, target_scope, *, kind=None, slot=None, title=None,
                       body=None, tags=None, importance=None, pinned=None, actor="user", reason=None,
                       archive_source=False, request_id=None, sync=True, expected_visibility=None, expected_meta=None):
        item = dict(action="promote", source_mid=source_mid, expected_vuid=expected_vuid,
                    target_scope=target_scope, kind=kind, slot=slot, title=title, body=body,
                    tags=tags, importance=importance, pinned=pinned, actor=actor, reason=reason,
                    archive_source=archive_source)
        if expected_visibility is not None:
            item["expected_visibility"] = visibility_value(expected_visibility)
        if expected_meta is not None:
            item["expected_meta"] = expected_meta
        return self._write("promote", item=item, request_id=request_id, sync=sync)

    def move_scope(self, source_mid, expected_vuid, target_scope, *, kind=None, slot=None, title=None,
                   body=None, tags=None, importance=None, pinned=None, actor="human", reason=None,
                   archive_source=True, request_id=None, sync=True, expected_visibility=None, expected_meta=None):
        if pinned is not None and type(pinned) is not bool:
            invalid("pinned 必须为布尔值")
        item = dict(action="move_scope", source_mid=source_mid, expected_vuid=expected_vuid,
                    target_scope=target_scope, kind=kind, slot=slot, title=title, body=body,
                    tags=tags, importance=importance, pinned=pinned, actor=actor, reason=reason,
                    archive_source=archive_source)
        if expected_visibility is not None:
            item["expected_visibility"] = visibility_value(expected_visibility)
        if expected_meta is not None:
            item["expected_meta"] = expected_meta
        return self._write("move_scope", item=item, request_id=request_id, sync=sync)

    def preview_import(self, raw_payload, **options):
        from .importer import preview_import
        return preview_import(self.db, raw_payload, **options)

    def apply_import(self, items, *, request_id=None):
        from .importer import apply_import
        return apply_import(self, items, request_id=request_id)

    def _scope(self, conn, scope, workspace_path):
        state = self.local_state.read_readonly() if workspace_path is not None else {}
        return resolve_scope(conn, state, explicit_scope=scope, workspace_path=workspace_path, paths=self.runtime)

    def _bind(self, resolution):
        if resolution["should_persist"]:
            self.local_state.record_scope_binding(resolution["workspace_dir"], resolution["scope"],
                                                  expected=resolution["binding_basis"])

    @contextmanager
    def _request_writer(self, key, digest, force, token, retractions):
        # 普通记忆无需启动圆桌或等待它的锁。只有命中预留时才退出主库事务，再按收尾顺序取锁。
        if token is None:
            with self.db.write() as conn:
                ordinary = key is None or not receipts.reservation(conn, key)
                if ordinary:
                    yield conn, None
            if ordinary:
                self._publish_retractions(retractions)
                return
        from .roundtable.store import claim_memory
        with claim_memory(self, key, digest, force, token) as writer:
            yield writer
        self._publish_retractions(retractions)

    def _publish_retractions(self, retractions):
        if retractions and self.archive.path.exists():
            # 主库事务已提交。副库的一次事务发布本次纠错涉及的全部指纹。
            archive = self.archive
            with archive._write() as db:
                for target, fingerprint, reason in retractions:
                    archive._stone(db, "retracted_belief", target, fingerprint, reason)

    @staticmethod
    def _before_retraction(conn, mid):
        return conn.execute("""SELECT m.slot,m.archived_at,v.vuid,v.title,v.body FROM memory m
            JOIN current_version v USING(mid) WHERE mid=?""", (mid,)).fetchone()

    @staticmethod
    def _retractions(conn, operation, mid, old):
        from .archive import RETRACTED_DERIVATION, RETRACTED_VERSION, _hash

        target = old["slot"] or mid
        fingerprint = _hash(old["body"])
        derived = (target, fingerprint, RETRACTED_DERIVATION)
        if operation == "archive":
            # 归档可撤销。保留对旧会话线索的撤回，恢复时仍可展示主库正文。
            return [derived] if not old["archived_at"] else []
        new = conn.execute("""SELECT v.title,v.body,m.state FROM current_version v
            JOIN memory m USING(mid) WHERE mid=?""", (mid,)).fetchone()
        if (old["title"], old["body"]) != (new["title"], new["body"]) or new["state"] in ("rejected", "deferred"):
            return [derived, (old["vuid"], fingerprint, RETRACTED_VERSION)]
        return []

    def _write(self, operation, *, request_id, sync, workspace_path=None, force=False, expected_meta=None,
               finalize_token=None, _required_edges=None, _restore=None, _undo=False, _report_duplicate=False, **payload):
        if operation == "idea" and not self._writable:
            raise HubError("FORBIDDEN", "当前服务为只读")
        # 延迟初始化的实例也必须在写锁外取得设备身份。
        if self._device_id is None:
            self._device_id = self.local_state.read()["device_id"]
        lock = nullcontext()
        digest = None
        if finalize_token is not None and request_id is None:
            invalid("执行收尾计划需要原请求标识")
        if request_id is not None:
            request_id = line(request_id, "request_id")
            # 取回请求仍按原摘要回放，快照和原版本的稳定标识已包含在 reason 中。
            digest = receipts.request_digest(operation, payload, workspace_path, expected_meta=expected_meta)
            # 同一请求的并发调用等待首次同步结果。锁不占用 SQLite 写者。
            offset = int(hashlib.sha256(request_id.encode()).hexdigest()[:6], 16)
            lock = file_lock(self.db.directory / "request.lock", offset=offset)
        with lock:
            # 与拉取、改计划、接替互斥到主库提交为止。视图同步绝不占用收尾锁。
            retractions = []
            with self._request_writer(request_id, digest, force, finalize_token, retractions) as (conn, sources):
                if request_id is not None and sources is None:
                    saved = receipts.lookup(conn, request_id, digest)
                    if saved is not None:
                        if operation == "idea":
                            return ideas.replay(conn, saved, _report_duplicate)
                        result = receipts.replay(conn, saved)
                        retractions.extend(saved.get("_retractions", ()))
                        if workspace_path and (saved.get("_alignment") or saved.get("scope_alignment")):
                            current = conn.execute("""SELECT scope FROM memory WHERE mid=?
                                AND archived_at IS NULL AND visibility='shareable'""", (result["mid"],)).fetchone()
                            if current:
                                result.update(_alignment(self._scope(conn, current[0], workspace_path)))
                        return result
                if operation == "idea":
                    result = ideas.apply(self, conn, expected_meta=expected_meta, **payload)
                    receipts.save(conn, request_id, digest, result)
                    return result
                if expected_meta is not None:
                    current = conn.execute("SELECT * FROM memory WHERE mid=?", (_check_mid(payload["mid"]),)).fetchone()
                    if not current or meta_revision(current) != expected_meta:
                        raise HubError("VERSION_CONFLICT", "记忆范围或属性已变更，请刷新后重新确认")
                if _required_edges and not _required_edges <= lineage.source_edges(conn, payload["mid"]):
                    raise HubError("VERSION_CONFLICT", "派生来源已变化，请先核对快照")
                index_only = False
                effects = None
                old = None
                if operation == "supersede" or (operation == "archive" and payload["archived"]):
                    old = self._before_retraction(conn, payload["mid"])
                if operation == "archive":
                    result, index_only = self._archive(conn, workspace_path=workspace_path, undo=_undo, **payload)
                    resolution = None
                elif operation in ("import", "promote", "move_scope"):
                    # 预览不参与写入决策。版本、可见性、占槽、源归档均在这一事务内处理。
                    from .importer import prepare_item
                    report = dict(warnings=[])
                    action, fields, archive_mid = prepare_item(conn, payload["item"], applying=True, report=report)
                    if payload["item"]["action"] in ("promote", "move_scope"):
                        gate = Eligibility(self, conn)
                        source_mid = report["current_mid"]
                        if source_mid in gate.invalid or source_mid in gate.pending:
                            raise HubError("CONFLICT_PENDING", "来源已被取代或有待核冲突，请先查看历史")
                    # 导入会补齐继承的可见性，不能把它误作显式调权并推进元数据时钟。
                    if action == "supersede":
                        old = self._before_retraction(conn, fields["mid"])
                        if fields["visibility"] == report["current_visibility"]:
                            del fields["visibility"]
                    source = None
                    if payload["item"]["action"] in ("promote", "move_scope"):
                        source = dict(source_mid=report["current_mid"], source_vuid=report["current_vuid"])
                    result = self._append(conn, action, change_operation=operation, source=source, **fields)
                    effects = []
                    if payload["item"]["action"] in ("promote", "move_scope"):
                        effects.append(dict(mid=report["current_mid"], vuid=report["current_vuid"]))
                        lineage.link(conn, result["mid"], **effects[-1])
                    if archive_mid:
                        stamp = now()
                        origin = changes.snapshot(conn, archive_mid)
                        archived = conn.execute("""UPDATE memory SET archived_at=?,meta_updated_at=?,meta_device=?
                                                   WHERE mid=? AND archived_at IS NULL""",
                                                (stamp, stamp, self.device_id, archive_mid))
                        if not archived.rowcount:
                            raise HubError("VERSION_CONFLICT", "源记忆归档未完成，请刷新后重试")
                        changes.save(conn, archive_mid, origin, operation, self.device_id, stamp=stamp,
                                     source=dict(source_mid=result["mid"], source_vuid=result["vuid"]))
                        effects[-1].update(archived_at=stamp, meta_updated_at=stamp, meta_device=self.device_id)
                    result["visibility"] = report["effective_visibility"]
                    resolution = None
                else:
                    if _undo:
                        payload["change_operation"] = "undo"
                    if _restore is not None:
                        ref, rows = _restore
                        changes.merge(conn, rows)
                        payload.update(change_operation="restore", source=ref)
                    result, resolution = self._write_scoped(conn, operation, payload, workspace_path, force)
                if result.get("status") == "near_duplicate":
                    return result
                if old is not None:
                    retractions.extend(self._retractions(conn, operation, result["mid"], old))
                if request_id is not None:
                    if sources is not None:
                        effects = []
                        for mid, vuid in sources:
                            lineage.link(conn, result["mid"], mid, vuid)
                            # 背景按实际使用的快照记账。计划自身续写时保留新版本回执。
                            effects.append(dict(mid=mid, vuid=result["vuid"] if mid == result["mid"] else vuid))
                        conn.execute("DELETE FROM request_log WHERE request_id=? AND payload_hash='reserved'", (request_id,))
                    saved = result | {"_retractions": retractions} if retractions else result
                    receipts.save(conn, request_id, digest, saved, effects=effects)
            fault("committed")
            try:
                if resolution:
                    self._bind(resolution)
            except (HubError, OSError):
                logging.exception("记忆已提交，工作区绑定待重试")
                result["binding_status"] = "pending"
            if sync:
                self._sync_result(result, index_only=index_only)
            if request_id is not None and ("binding_status" in result or result["sync_status"] == "synced"):
                try:
                    with self.db.write() as conn:
                        # 同步期间云盘可能重排 vid，不能把旧版号或待核状态整份覆盖。
                        updates = {k: result[k] for k in ("binding_status", "sync_status") if k in result}
                        row = conn.execute("""UPDATE request_log SET result_json=json_patch(result_json,?)
                            WHERE request_id=? AND payload_hash=? AND json_extract(result_json,'$._unverified') IS NULL
                            RETURNING json_extract(result_json,'$.vid')""",
                                           (compact(updates), request_id, digest)).fetchone()
                        if row:
                            result["vid"] = row[0]
                except (HubError, OSError, sqlite3.Error):
                    logging.exception("记忆已提交，未能更新请求回放状态")
            return result

    def _sync_result(self, result, *, index_only=False):
        from .sync import Sync

        try:
            if index_only:
                Sync(self).refresh_index()
            else:
                report = self.sync(mid=result["mid"])
                if report["pending"] or report["conflicts"] or report["errors"]:
                    return
            result["sync_status"] = "synced"
        except Exception:
            logging.exception("记忆已提交，Markdown 同步待重试")

    def _write_scoped(self, conn, operation, payload, workspace_path, force):
        if operation == "supersede":
            row = conn.execute("SELECT scope FROM memory WHERE mid=?", (_check_mid(payload["mid"]),)).fetchone()
            if row is None:
                raise HubError("NOT_FOUND", "记忆不存在")
            scope = row["scope"]
        else:
            scope = payload["scope"]
        state = self.local_state.project_snapshot() if operation == "handoff" or workspace_path is not None else {}
        resolution = resolve_scope(conn, state, explicit_scope=scope, workspace_path=workspace_path, paths=self.runtime)
        if operation != "supersede":
            payload["scope"] = line(resolution["scope"], "scope")
        result = self._append(conn, operation, check_duplicates=operation == "record" and not force, **payload)
        if operation == "handoff" and resolution["scope"] in state["archived_scopes"]:
            result["scope_archived"] = True
        return result | _alignment(resolution), resolution

    def _append(self, conn, operation, *, title, body, tags, importance, actor, reason, expires_at,
                scope=None, kind=None, slot=None, task=None, mid=None, expected_vid=None,
                expected_vuid=None, visibility=None, pinned=None, archived_at=None, check_duplicates=False,
                must_do=None, optional_suggestions=None, constraint_level=None, state=None,
                review_after=None, evidence=None,
                occurred_at=None, effective_at=None, backfilled=False,
                change_operation=None, source=None, before_archive=None, log_change=True):
        from .search import find_near_duplicates, index_version

        created = now()
        if constraint_level is not None and constraint_level not in LEVELS:
            invalid("未知的 constraint_level")
        if state is not None and state not in STATES:
            invalid("未知的 state")
        if constraint_level is not None:
            pinned = int(constraint_level != "none")
        evidence_raw = evidence_json(evidence) if evidence is not None else None
        before = None
        parent_vuid = None
        continuing = expected_vid is not None or expected_vuid is not None
        if operation != "supersede":
            scope = line(scope, "scope")
        if operation == "handoff":
            kind, slot = "handoff", _handoff_slot(task)
            if continuing:
                row = conn.execute("SELECT mid FROM memory WHERE scope=? AND kind=? AND slot=? "
                                   "AND archived_at IS NULL",
                                   (scope, kind, slot)).fetchone()
                mid = row[0] if row else None

        if operation == "supersede" or continuing:
            if operation == "supersede":
                _check_mid(mid)
            old = conn.execute("SELECT v.*,m.visibility,m.pinned,m.constraint_level,m.state "
                               "FROM current_version v JOIN memory m USING(mid) "
                               "WHERE mid=?", (mid,)).fetchone()
            _check_version(old, expected_vid, expected_vuid)
            before = before_archive or changes.snapshot(conn, mid)
            if not (source and "idea" in source):
                ideas.guard(before["slot"])
            expected_vid, parent_vuid = old["vid"], old["vuid"]
            if old["visibility"] == "private" and visibility == "shareable":
                invalid("续写不能将 private 放宽为 shareable")
            if constraint_level is None and pinned is not None:
                if old["constraint_level"] == "redline":
                    pinned = None
                else:
                    constraint_level = "core" if pinned else "none"
            if visibility is not None or pinned is not None or state is not None:
                conn.execute("""UPDATE memory SET visibility=coalesce(?,visibility), pinned=coalesce(?,pinned),
                                constraint_level=coalesce(?,constraint_level),state=coalesce(?,state),
                                meta_updated_at=?,meta_device=? WHERE mid=?""",
                             (visibility, pinned, constraint_level, state, created, self.device_id, mid))
                if visibility == "private" and old["visibility"] != "private":
                    lineage.propagate(conn, self.device_id)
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
            if review_after is None:
                review_after = old["review_after"]
            if evidence_raw is None:
                evidence_raw = old["evidence_json"]
        else:
            if kind not in KINDS:
                invalid("未知的记忆类型")
            if slot is not None or kind in REQUIRED_SLOT:
                slot = line(slot, "slot")
                if change_operation != "idea_create":
                    ideas.guard(slot)
            rev, mid = 1, uuid.uuid4().hex
            if importance is None and operation == "handoff":
                importance = 0.5
        if not isinstance(reason, str):
            invalid("reason 必须为文本")
        if operation == "handoff" and (must_do is not None or optional_suggestions is not None):
            if continuing and body == "":
                body = old["body"]
            body = _handoff_body(body, must_do, optional_suggestions)
        if operation == "supersede" and pinned is not None and pinned != old["pinned"]:
            marker = "[高权重共识：置顶]" if pinned else "[高权重共识：取消置顶]"
            reason = f"{reason} {marker}" if reason else marker
        version = dict(mid=mid, rev=rev, supersedes=expected_vid, title=line(title, "title", 512),
                       body=validate_body(body), tags_json=compact(validate_tags(tags)),
                       importance=weight(importance), actor=line(actor, "actor"), reason=reason,
                       created_at=created, expires_at=expiration(expires_at), vuid=str(uuid.uuid4()),
                       parent_vuid=parent_vuid, origin_device=self.device_id,
                       review_after=expiration(review_after, "review_after"), evidence_json=evidence_raw or "[]")
        if (rev > 1 and not effective_at and (state is None or state == old["state"])
                and all(version[k] == old[k] for k in ("title", "body", "evidence_json"))):
            # 整理标签、权重、复查期或权限不意味着再次作出决定。
            effective_at = conn.execute(f"SELECT {changes.effective_at_sql()} FROM version v WHERE v.vid=?",
                                        (expected_vid,)).fetchone()[0]
        if rev == 1:
            if check_duplicates:
                candidates = find_near_duplicates(conn, scope, kind, version["title"], version["body"])
                if candidates:
                    return dict(status="near_duplicate", scope=scope, kind=kind, candidates=candidates,
                                hint="请核对已有记忆，确认新增可用 force=true 重试。")
            inserted = conn.execute("""
                INSERT INTO memory(mid,scope,kind,slot,created_at,archived_at,visibility,pinned,
                                   meta_updated_at,meta_device,constraint_level,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope,kind,slot) WHERE archived_at IS NULL DO NOTHING
            """, (mid, scope, kind, slot, created, archived_at, visibility, pinned, created, self.device_id,
                  constraint_level or ("core" if pinned else "none"), state or "active"))
            if not inserted.rowcount:
                raise HubError("SLOT_CONFLICT", "槽位已占用，请按当前 vid 续写")
        vid = conn.execute("""
            INSERT INTO version(mid,rev,supersedes,title,body,tags_json,importance,
                                actor,reason,created_at,expires_at,vuid,parent_vuid,origin_device,review_after,evidence_json)
            VALUES(:mid,:rev,:supersedes,:title,:body,:tags_json,:importance,
                   :actor,:reason,:created_at,:expires_at,:vuid,:parent_vuid,:origin_device,:review_after,:evidence_json)
            """, version).lastrowid
        if log_change:
            changes.save(conn, mid, before, change_operation or operation, self.device_id, stamp=created, source=source,
                         version=True, occurred_at=occurred_at, effective_at=effective_at, backfilled=backfilled)
        fault("inserted")
        index_version(conn, dict(version, vid=vid), expected_vid)
        if source and "idea" in source:
            return dict(mid=mid, vuid=version["vuid"])
        conn.execute("INSERT INTO md_outbox(mid,vid) VALUES(?,?) "
                     "ON CONFLICT(mid) DO UPDATE SET vid=excluded.vid,failures=0", (mid, vid))
        fault("indexed")
        return dict(mid=mid, vid=vid, rev=rev, vuid=version["vuid"], parent_vuid=parent_vuid,
                    origin_device=self.device_id, sync_status="pending")

    def archive_memory(self, mid, archived, *, expected_vid=None, expected_vuid=None, actor="agent",
                       reason="", workspace_path=None, request_id=None, sync=True, expected_meta=None, _undo=False):
        _check_mid(mid)
        if type(archived) is not bool:
            invalid("archived 必须为布尔值")
        actor = line(actor, "actor")
        if not isinstance(reason, str):
            invalid("reason 必须为文本")
        return self._write("archive", request_id=request_id, sync=sync, workspace_path=workspace_path,
                           mid=mid, archived=archived, expected_vid=expected_vid, expected_vuid=expected_vuid,
                           actor=actor, reason=reason, expected_meta=expected_meta, _undo=_undo)

    def _archive(self, conn, *, mid, archived, expected_vid, expected_vuid, actor, reason, workspace_path, undo):
        old = conn.execute("""SELECT m.slot,m.scope,m.archived_at,m.meta_updated_at,m.meta_device,m.visibility,
                              m.constraint_level,m.state,
                              v.vid,v.vuid,v.rev,v.parent_vuid,v.origin_device
                              FROM memory m JOIN current_version v USING(mid) WHERE mid=?""", (mid,)).fetchone()
        _check_version(old, expected_vid, expected_vuid)
        ideas.guard(old["slot"])
        resolution = self._scope(conn, old["scope"], workspace_path)
        changed = (old["archived_at"] is not None) != archived
        result = dict(old, mid=mid, sync_status="pending", **_alignment(resolution))
        result.pop("slot")
        if result.pop("visibility") == "private":
            result.pop("scope")
            result.pop("scope_alignment", None)
        if changed:
            before = changes.snapshot(conn, mid)
            operation = "undo" if undo else "archive" if archived else "unarchive"
            stamp = now()
            result.update(archived_at=stamp if archived else None, meta_updated_at=stamp, meta_device=self.device_id)
            try:
                conn.execute("""UPDATE memory SET archived_at=:archived_at,meta_updated_at=:meta_updated_at,
                                meta_device=:meta_device WHERE mid=:mid""", result)
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise HubError("SLOT_CONFLICT", "无法恢复，活跃槽位已被占用") from exc
                raise
            if reason.strip():
                result.update(self._append(conn, "supersede", mid=mid, expected_vid=old["vid"],
                                           title=None, body=None, tags=None, importance=None,
                                           expires_at=None, actor=actor, reason=reason,
                                           before_archive=before, change_operation=operation))
            else:
                changes.save(conn, mid, before, operation, self.device_id, stamp=stamp)
        # 无 request_id 的重试也要消费上次同步失败的待办。
        pending = conn.execute("SELECT 1 FROM md_outbox WHERE mid=?", (mid,)).fetchone()
        return result, pending is None

    def set_archived(self, mid, archived):
        return self._metadata(mid, "archived_at", flag(archived, "archived"))

    def set_pinned(self, mid, pinned):
        return self._metadata(mid, "pinned", flag(pinned, "pinned"))

    def set_visibility(self, mid, visibility, *, expected_vuid=None, expected_meta=None):
        visibility = visibility_value(visibility)
        if visibility == "shareable" or expected_meta is not None or expected_vuid is not None:
            if not is_uuid4(expected_vuid) or not isinstance(expected_meta, str) or not expected_meta:
                invalid("更改共享需要当前正文和元数据修订，请刷新后确认")
        return self._metadata(mid, "visibility", visibility, expected_vuid, expected_meta)

    def _metadata(self, mid, column, value, expected_vuid=None, expected_meta=None):
        from .sync import Sync

        _check_mid(mid)
        device = self.device_id
        with self.db.write() as conn:
            before = changes.snapshot(conn, mid)
            if before:
                ideas.guard(before["slot"])
            if expected_vuid is not None:
                _check_version(before, None, expected_vuid)
                if meta_revision(before) != expected_meta:
                    raise HubError("VERSION_CONFLICT", "可见性或其他属性已变更，请刷新后重新确认")
                if column == "visibility" and value == "shareable":
                    lineage.check_share(conn, mid)
            stamp = now()
            if column == "archived_at":
                value = stamp if value else None
            try:
                assignment = f"{column}=:value"
                if column == "pinned":
                    assignment = """pinned=CASE WHEN constraint_level='redline' THEN 1 ELSE :value END,
                        constraint_level=CASE WHEN constraint_level='redline' THEN 'redline'
                                              WHEN :value THEN 'core' ELSE 'none' END"""
                row = conn.execute(f"""
                    UPDATE memory SET {assignment},meta_updated_at=:stamp,meta_device=:device WHERE mid=:mid
                    RETURNING mid,archived_at,visibility,pinned,meta_updated_at,meta_device,constraint_level,state
                """, dict(value=value, stamp=stamp, device=device, mid=mid)).fetchone()
            except sqlite3.IntegrityError as exc:
                if column == "archived_at" and exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise HubError("SLOT_CONFLICT", "无法恢复，活跃槽位已被占用") from exc
                raise
            if row is None:
                raise HubError("NOT_FOUND", "记忆不存在")
            operation = ("archive" if value else "unarchive") if column == "archived_at" else "update_meta"
            changes.save(conn, mid, before, operation, device, stamp=stamp)
            if column == "visibility" and value == "private":
                lineage.propagate(conn, self.device_id)
        # 元数据由检索时的 JOIN 读取。只刷新目录，不回写或覆盖 Markdown 手改。
        try:
            Sync(self).refresh_index()
        except (HubError, OSError, UnicodeError):
            logging.exception("元数据已提交，Markdown 目录待刷新")
            return dict(row, sync_status="pending")
        return dict(row, sync_status="synced")

    def _transfer_file(self, path):
        path = checked_path(self.runtime.external(path))
        if (not self.runtime.isolated and not path.is_relative_to(self.root)
                or overlaps(path, self.runtime.install_root)
                or any(path.is_relative_to(self.root / name) for name in ("data", "views", "integrations"))):
            invalid("本机迁移文件须在用户目录内，不能写入程序或活数据区")
        return path

    def export_jsonl(self, path):
        """本地迁移保留私有、过期及归档项，排除已清除、被取代和未裁决的依据。"""
        path = self._transfer_file(path)
        count = 0
        with self.db.read() as conn, path.open("x", encoding="utf-8", newline="\n") as stream:
            gate = Eligibility(self, conn)
            for row in conn.execute(f"""
                SELECT m.scope,m.kind,m.slot,m.created_at AS memory_created_at,
                       m.archived_at,m.visibility,m.pinned,m.meta_updated_at,m.meta_device,m.constraint_level,m.state,v.*
                FROM memory m JOIN current_version v USING(mid) WHERE {gate.visible} ORDER BY v.vid
            """):
                if row["mid"] in gate.pending or row["mid"] in gate.invalid:
                    continue
                item = dict(row)
                item["tags"] = json.loads(item.pop("tags_json"))
                item["evidence"] = json.loads(item.pop("evidence_json"))
                stream.write(compact(item) + "\n")
                count += 1
        return {"exported": count, "path": str(path)}

    def import_jsonl(self, path, *, request_id=None):
        """整批提交。为新记录独立分配标识，旧标识仅用于核对本机来源与共享限制。"""
        from .catalog import open_file
        from .cloud import _aliases
        from .sync import Sync

        path = self._transfer_file(path)
        mids, collisions, effects = [], [], []
        with open_file(path) as stream, self.db.write() as conn:
            if request_id is not None:
                request_id = line(request_id, "request_id")
                digest = receipts.request_digest("import_jsonl", {"sha256": hashlib.file_digest(stream, "sha256").hexdigest()})
                stream.seek(0)
                saved = receipts.lookup(conn, request_id, digest)
                if saved is not None:
                    # 回放只报告本批结果，不返回旧槽位名称或同步异常中的路径。
                    return dict(imported=saved["imported"], slot_conflicts=[
                        dict(line=row["line"], mid=row["mid"]) for row in saved["slot_conflicts"]])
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
                                  constraint_level=item.get("constraint_level"), state=item.get("state"),
                                  review_after=item.get("review_after"), evidence=item.get("evidence"),
                                  archived_at=expiration(item.get("archived_at")),
                                  visibility=visibility_value(item.get("visibility", "shareable")),
                                  pinned=flag(item.get("pinned", 0), "pinned"))
                    source = lineage.import_source(conn, item)
                    if source == "private":
                        params["visibility"] = "private"
                    if source is not None:
                        # 导出后即使正文没变，本机也可能已将来源改为待验证或否决。
                        head = conn.execute("""SELECT m.slot,m.state, m.constraint_level, v.review_after, v.expires_at
                                FROM memory m JOIN current_version v USING(mid) WHERE m.mid=?""",
                                            (item["mid"],)).fetchone()
                        if head:
                            ideas.guard(head["slot"])
                            if head["state"] not in ("active", "implemented") and params["state"] in (
                                    None, "active", "implemented"):
                                params["state"] = head["state"]
                            if head["constraint_level"] == "redline":
                                params["constraint_level"] = "redline"
                            for field in ("review_after", "expires_at"):
                                if head[field]:
                                    params[field] = min(head[field], expiration(params[field], field) or head[field])
                    try:
                        result = self._append(conn, "record", change_operation="import", **params)
                    except HubError as exc:
                        if exc.code != "SLOT_CONFLICT":
                            raise
                        params["archived_at"] = now()
                        result = self._append(conn, "record", change_operation="import", **params)
                        collisions.append(dict(line=number, mid=result["mid"], slot=params["slot"]))
                    if source is not None:
                        lineage.link(conn, result["mid"], item["mid"], item["vuid"])
                    mids.append(result["mid"])
                    if request_id is not None:
                        effect = dict(mid=result["mid"], vuid=result["vuid"])
                        if params["archived_at"] is not None:
                            effect.update(conn.execute("""SELECT archived_at,meta_updated_at,meta_device
                                FROM memory WHERE mid=?""", (result["mid"],)).fetchone())
                        effects.append(effect)
                except (KeyError, ValueError, OverflowError, HubError) as exc:
                    if isinstance(exc, HubError) and exc.code != "INVALID_ARGUMENT":
                        raise
                    invalid(f"JSONL 第 {number} 行无效，{exc}")
            if request_id is not None:
                receipts.save(conn, request_id, digest, dict(imported=len(mids), slot_conflicts=collisions),
                              effects=effects)
        # 只发布本批记忆，避免顺带导入目标库其他文件的未提交手改。
        report = dict(imported=len(mids), slot_conflicts=collisions)
        if mids:
            try:
                report["sync"] = Sync(self).run(mids=mids)
            except (HubError, OSError, sqlite3.Error) as exc:
                report["sync"] = dict(pending=len(mids), errors=[str(exc)])
        return report

    @retry_read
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

    @retry_read
    def recall(self, scope=None, query="", *, workspace_path=None, mode="normal", detail="full",
               vuids=None, alternatives=None,
               session_id=None, actor_instance=None, track_usage=True, _agent=None, **options):
        from .search import recall
        from .briefing import delivery, delivered, revalidate, revisions, suggestion
        if type(track_usage) is not bool:
            invalid("track_usage 必须为布尔值")
        if alternatives is not None and not isinstance(alternatives, list):
            invalid("alternatives 必须为列表")
        if vuids is not None or alternatives:
            recall = _progressive_recall
            options.update(vuids=vuids, alternatives=alternatives or [])
        instance = _agent if actor_instance is None else line(actor_instance, "actor_instance")
        # 先通过 read_strict 的退出校验，再提交本轮下发记录。
        with ExitStack() as stack:
            with self.db.read_strict() as conn, checked_sources(self, conn):
                state = self.local_state.project_snapshot()
                resolution = resolve_scope(conn, state, explicit_scope=scope, workspace_path=workspace_path,
                                           paths=self.runtime)
                if (vuids is not None or alternatives) and resolution["alignment"]:
                    raise HubError("FORBIDDEN", "请先核对工作区与作用域绑定")
                receipt = stack.enter_context(delivery(self, instance, session_id, resolution["scope"], mode))
                revalidate(receipt, revisions(conn, receipt.get("revisions")))
                seen = [v for key in ("seen", "handoffs") for v in receipt.get(key, ()) if isinstance(v, str)]
                partial = None
                if detail == "full" and session_id is not None:
                    partial = dict(receipt.get("partial_full", {}))
                    seen = sorted(set(seen).difference(receipt.get("summary_only", ()), partial))
                gate = Eligibility(self, conn, resolution["scope"], clock=expiration(options.get("reference_time")))
                archived = resolution["scope"] in state["archived_scopes"]
                extra = _alignment(resolution)
                if mode != "independent" and not archived:
                    extra.update(gate.notice)
                if vuids is not None and detail == "full":
                    seen = [v for v in seen if v not in receipt.get("brief_only", ())]
                budget = options.get("token_budget", 4096)
                if not archived and vuids is None and isinstance(query, str) and type(budget) is int and budget >= 1024:
                    hint = suggestion(self, resolution["scope"], query, mode, receipt)
                    if hint and len(compact(hint).encode()) <= budget // 3:
                        extra["dormant"] = hint
                # 有活跃交接时仅空结果需要接力提示，其余提示一并参与正文预算分配。
                empty_hint = None
                if not archived and vuids is None and _agent and mode != "independent":
                    empty_hint = self._relay_hint(conn, resolution, extra, _agent)
                result = recall(conn, resolution["scope"], query, extra_meta=extra,
                                archived_scopes=state["archived_scopes"], mode=mode, detail=detail,
                                exclude_vuids=seen, allowed=gate.sql + (" AND m.scope='global'" if archived else ""),
                                partial_full=partial, **options)
                if empty_hint and not result["items"]:
                    from .budget import account
                    candidate = account(dict(result, relay_hint=empty_hint))
                    if candidate["used_budget"] <= budget:
                        result = candidate
                if partial is not None:
                    receipt["partial_full"] = partial
                current = revisions(conn, [item["vuid"] for item in result["items"]]) if session_id else {}
                delivered(receipt, result, detail=detail, current=current)
        if (self._writable and track_usage and mode != "independent"
                and options.get("reference_time") is None and result["items"]):
            # 查询连接已经关闭，统计失败不影响召回，也不把旧版本的命中记到新版本。
            try:
                with self.db.write(timeout=0.1) as conn:
                    stamp = now()
                    conn.executemany("""INSERT INTO memory_usage(mid,last_recalled_at,recall_count)
                        SELECT mid,?,1 FROM current_version WHERE vuid=?
                        ON CONFLICT(mid) DO UPDATE SET last_recalled_at=excluded.last_recalled_at,
                                                      recall_count=recall_count+1""",
                        ((stamp, item["vuid"]) for item in result["items"] if not item["is_superseded"]))
            except (HubError, OSError, sqlite3.Error):
                logging.warning("已跳过本次召回热度统计")
        return result

    @retry_read
    def browse(self, *, scope=None, workspace_path=None, query="", kinds=None, actor=None, status=None, limit=50,
               include_expired=False, include_archived=False, include_archived_scopes: bool | None = None,
               reference_time=None, strict=True):
        from .search import browse
        with (self.db.read_strict() if strict else self.db.read()) as conn, checked_sources(self, conn):
            state = self.local_state.project_snapshot()
            scope = resolve_scope(conn, state, explicit_scope=scope, workspace_path=workspace_path,
                                  paths=self.runtime)["scope"]
            if workspace_path is not None:
                scope = line(scope, "工作区作用域")
            gate = Eligibility(self, conn, scope or ..., clock=expiration(reference_time))
            return browse(conn, allowed=gate.browse_sql(status),
                          scope=scope, query=query, kinds=kinds, limit=limit,
                          actor=actor, status=status, reference_time=reference_time,
                          include_archived_scopes=include_archived_scopes, archived_scopes=state["archived_scopes"],
                          include_expired=include_expired, include_archived=include_archived)

    def timeline(self, *, mid=None, scope=None, kind=None, limit=50, workspace_path=None):
        if mid is not None and (scope is not None or kind is not None):
            invalid("指定 mid 或 scope 二者之一，kind 仅可配合 scope")
        if type(limit) is not int or not 1 <= limit <= 1000:
            invalid("limit 范围为 1..1000")
        return _read_attempts(lambda retrying: self._timeline(mid, scope, kind, limit, workspace_path, retrying))

    def _timeline(self, mid, scope, kind, limit, workspace_path, retrying):
        with self.db.read_strict() as conn, checked_sources(self, conn):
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
            from .search import OUTBOUND_SQL
            gate = Eligibility(self, conn, resolution["scope"])
            # 主动回看可核查历史。自动重查不能借历史权限投递刚被撤回或归档的内容。
            if retrying:
                if resolution["scope"] in self.local_state.project_snapshot()["archived_scopes"]:
                    return {"items": [], **_alignment(resolution)}
                where += f" AND m.archived_at IS NULL AND {gate.visible}"
            items = []
            histories = {}
            for row in conn.execute(f"""
                SELECT m.scope, m.kind, m.slot, m.archived_at, m.visibility, m.pinned,
                       m.meta_updated_at, m.meta_device, m.constraint_level, m.state, v.*, n.vid AS superseded_by_vid,
                       ({gate.sql} AND {OUTBOUND_SQL}) AS usable
                FROM version v JOIN memory m ON m.mid=v.mid
                LEFT JOIN version n ON n.supersedes=v.vid WHERE {where} AND {gate.history}
                ORDER BY v.vid DESC LIMIT ?
                """, (*args, limit)):
                item = dict(row)
                item["meta_revision"] = meta_revision(row)
                item["eligibility"] = gate.status(row)
                item.pop("usable")
                if row["superseded_by_vid"] is None and row["mid"] in gate.corrections:
                    item["corrections"] = gate.corrections[row["mid"]]
                item["evidence"] = json.loads(item.pop("evidence_json"))
                item["tags"] = json.loads(item.pop("tags_json"))
                item["is_superseded"] = row["superseded_by_vid"] is not None
                if row["mid"] not in histories:
                    histories[row["mid"]] = changes.history(conn, row["mid"])
                item.update(histories[row["mid"]][row["vuid"]], current_state=row["state"])
                if item["is_superseded"]:
                    item.pop("state")
                items.append(item)
        return {"items": items, **gate.notice, **_alignment(resolution)}

    def _relay_binding(self, scope, old_path=None):
        from .history import History
        try:
            History(self).binding_changed(scope, old_path)
        except (HubError, OSError, sqlite3.Error):
            logging.warning("项目绑定已提交，接力状态待重新核验")

    def create_project(self, display_name, workspace_path=None):
        from .cloud import _aliases

        name = line(display_name, "display_name")
        if is_reserved_scope(name):
            invalid("项目不能使用保留作用域名称")
        path = validate_project_path(workspace_path, paths=self.runtime) if workspace_path is not None else None
        device = self.device_id
        snapshot = self.local_state.project_snapshot()
        with self.db.write() as conn:
            used = _project_names(conn, snapshot) | _aliases(conn).keys()
            scope = name
            number = 1
            while scope in used:
                number += 1
                suffix = f"-{number}"
                scope = name[:256 - len(suffix)] + suffix
            context = _binding_check(conn, snapshot, scope, path, self.runtime)
            stamp = project_stamp(snapshot)
            conn.execute("INSERT INTO scope_meta(scope,display_name,updated_at,updated_device) VALUES(?,?,?,?)",
                         (scope, name, stamp, device))
        receipt = dict(scope=scope, workspace_path=path, updated_at=stamp, updated_device=device)
        try:
            applied = self.local_state.change_project_binding(scope, snapshot, path=path, context=context,
                                                              created_at=stamp)
        except (HubError, OSError):
            applied = False
        if applied and path:
            self._relay_binding(scope)
        return dict(scope=scope, receipt=receipt, status="ok" if applied else "pending")

    def update_project_prefs(self, scope, **changes):
        scope = line(scope, "scope")
        snapshot = self.local_state.project_snapshot()
        with self.db.read() as conn:
            _require_project(conn, snapshot, scope)
        return self.local_state.update_project_prefs(scope, **changes)

    def archive_project(self, scope):
        """归档只改变本机偏好，回执包含历史参与者和归档前的全部绑定。"""
        scope = line(scope, "scope")
        state = self.local_state.project_snapshot()
        with self.db.read_strict() as conn:
            _require_project(conn, state, scope)
            name = conn.execute("SELECT display_name FROM scope_meta WHERE scope=?", (scope,)).fetchone()
            actors = project_actors(conn, scope).get(scope, [])
        paths = project_binding(state, scope)["paths"]
        result = self.local_state.update_project_prefs(scope, archived=True)
        return dict(result, former_name=(name and name[0]) or scope, old_paths=paths, new_paths=paths.copy(),
                    actors=actors)

    def _active_sql(self, conn):
        from .search import active_sql
        return active_sql(Eligibility(self, conn).sql)

    def active_handoffs(self, scope):
        """恢复弹窗读取整个项目的当前交接，不受首页分页限制。"""
        scope = line(scope, "scope")
        state = self.local_state.project_snapshot()
        with self.db.read_strict() as conn:
            scope = resolve_scope(conn, state, explicit_scope=scope, workspace_path=None)["scope"]
            archived = scope in state["archived_scopes"]
            return [dict(row, scope_archived=archived) for row in conn.execute(f"""
                SELECT m.mid,m.scope,m.slot,v.title,v.vuid,v.created_at
                FROM memory m JOIN current_version v USING(mid)
                WHERE m.scope=? AND m.kind='handoff' AND {self._active_sql(conn)}
                ORDER BY v.created_at DESC,v.vid DESC
            """, (scope, now()))]

    def undo_project_archive(self, scope, *, expected_archived_at):
        """即时撤销只比较本机凭证，绝不修改交接。"""
        line(expected_archived_at, "expected_archived_at")
        return self.local_state.update_project_prefs(scope, archived=False,
                                                     expected_archived_at=expected_archived_at)

    def restore_project(self, scope, *, expected_archived_at, archive_handoffs=None):
        """pending 后仅携带原 expected_archived_at 重试，不再提交交接名单。"""
        from .sync import Sync

        scope = line(scope, "scope")
        line(expected_archived_at, "expected_archived_at")
        if is_reserved_scope(scope):
            invalid("保留作用域不能恢复归档")
        if archive_handoffs is not None and not isinstance(archive_handoffs, list):
            invalid("archive_handoffs 必须为列表")
        selected = {}
        for item in archive_handoffs or ():
            if (not isinstance(item, dict) or item.keys() != {"mid", "expected_vuid"}
                    or not is_uuid4(item["expected_vuid"])):
                invalid("每项须提供 mid 和 expected_vuid")
            mid = _check_mid(item["mid"])
            if mid in selected:
                invalid("重复的交接 mid")
            selected[mid] = item["expected_vuid"]

        archived, skipped = [], []
        result = dict(scope=scope, archived_handoffs=archived, skipped_handoffs=skipped)
        if selected:
            device = self.device_id
            with self.db.write() as conn:
                # 等到写锁后再取无锁快照，拒绝排队期间已失效的归档凭证。
                state = self.local_state.project_snapshot()
                if state["project_prefs"].get(scope, {}).get("archived_at") != expected_archived_at:
                    return dict(result, status="skipped", skipped_handoffs=list(selected))
                _require_project(conn, state, scope)
                stamp = now()
                for mid, vuid in selected.items():
                    before = changes.snapshot(conn, mid)
                    changed = conn.execute("""
                        UPDATE memory SET archived_at=?,meta_updated_at=?,meta_device=?
                        WHERE mid=? AND scope=? AND kind='handoff' AND archived_at IS NULL
                          AND EXISTS (SELECT 1 FROM current_version v WHERE v.mid=memory.mid AND v.vuid=?)
                    """, (stamp, stamp, device, mid, scope, vuid))
                    if changed.rowcount:
                        changes.save(conn, mid, before, "archive", device, stamp=stamp)
                    (archived if changed.rowcount else skipped).append(mid)
            if archived:
                try:
                    Sync(self).refresh_index()
                    result["sync_status"] = "synced"
                except (HubError, OSError, UnicodeError, sqlite3.Error):
                    logging.exception("交接已收起，Markdown 目录待刷新")
                    result["sync_status"] = "pending"

        try:
            local = self.undo_project_archive(scope, expected_archived_at=expected_archived_at)
        except (HubError, OSError):
            local = None
        if local is None or (archived and local["status"] != "ok"):
            return dict(result, status="pending", archived_at=expected_archived_at)
        return result | local

    def rebind_project(self, scope, old_path, workspace_path):
        """old_path 为空表示增绑，workspace_path 为空表示仅解绑指定路径。"""
        scope = line(scope, "scope")
        old = project_path_key(old_path) if old_path is not None else None
        path = validate_project_path(workspace_path, paths=self.runtime) if workspace_path is not None else None
        if not old and not path:
            invalid("须指定旧路径或新路径")
        snapshot = self.local_state.project_snapshot()
        if old and old not in project_binding(snapshot, scope)["paths"]:
            raise HubError("CONFLICT", "旧目录已不属于此项目")
        with self.db.read() as conn:
            _require_project(conn, snapshot, scope)
            context = _binding_check(conn, snapshot, scope, path, self.runtime)
        if not self.local_state.change_project_binding(scope, snapshot, old_path=old, path=path, context=context):
            raise HubError("CONFLICT", "目录归属或配置已变化")
        if scope in snapshot["primary_workspace"] and snapshot["primary_workspace"][scope] == old:
            self._relay_binding(scope, old)
        return dict(status="ok", scope=scope)

    def unbind_project(self, scope):
        scope = line(scope, "scope")
        snapshot = self.local_state.project_snapshot()
        with self.db.read() as conn:
            _require_project(conn, snapshot, scope)
        if not self.local_state.change_project_binding(scope, snapshot, unbind_all=True):
            raise HubError("CONFLICT", "项目目录绑定已变化")
        if primary := snapshot["primary_workspace"].get(scope):
            self._relay_binding(scope, primary)
        return dict(status="ok", scope=scope)

    def can_remove(self, scope):
        scope = line(scope, "scope")
        snapshot = self.local_state.project_snapshot()
        with self.db.write() as conn:
            row, allowed = _removal_state(conn, scope)
            return allowed and (row is not None or scope in snapshot["paths_by_scope"])

    def remove_project(self, scope, *, receipt=None):
        """手动移出不传凭证。批量撤销逐项调用，任何过期凭证都不能退化为手动移出。"""
        scope = line(scope, "scope")
        snapshot = self.local_state.project_snapshot()
        binding = project_binding(snapshot, scope)
        with self.db.write() as conn:
            row, allowed = _removal_state(conn, scope)
            if receipt is not None:
                path = binding["workspace_path"]
                if (not allowed or not row or (binding["paths"] and not path)
                        or receipt != dict(scope=scope, workspace_path=path, **row)):
                    return dict(scope=scope, status="skipped")
            elif not allowed:
                raise HubError("CONFLICT", "保留作用域、含记忆、有效别名或未决冲突的项目不能移出")
            elif not row and scope not in snapshot["paths_by_scope"]:
                return dict(scope=scope, status="skipped")
            conn.execute("DELETE FROM scope_meta WHERE scope=?", (scope,))
        try:
            applied = self.local_state.change_project_binding(scope, snapshot, remove=True)
        except (HubError, OSError):
            applied = False
        return dict(scope=scope, status="ok" if applied else "pending")

    def _relay_hint(self, conn, resolution, result, agent):
        workspace, scope = resolution["workspace_dir"], resolution["scope"]
        if not agent or not workspace or not scope:
            return
        from .history import History
        hint = History(self).hint(workspace, scope, agent)
        if not hint["available"]:
            return
        if "active_handoffs" not in result:
            if conn.execute(f"""SELECT 1 FROM memory m JOIN current_version v USING(mid)
                    WHERE m.scope=? AND m.kind='handoff' AND {self._active_sql(conn)}
                    LIMIT 1""", (scope, now())).fetchone():
                return hint
        elif result["active_handoffs"]:
            return
        result["relay_hint"] = hint

    def _compact_meta(self, conn, state, scope, workspace_path, agent, clock):

        resolution = resolve_scope(conn, state, explicit_scope=scope, workspace_path=workspace_path, paths=self.runtime)
        resolution.pop("binding_basis", None)
        name = resolution["scope"]
        result = dict(schema_version=SCHEMA_VERSION, resolved_scope=name, scope_resolution=resolution,
                      active_handoffs=[], constraints=[], pending_changes=[],
                      relay_hint=dict(available=False, sources=[]), **_alignment(resolution))
        if not name or name in state["archived_scopes"]:
            return result
        from .search import LOCAL_SQL
        gate = Eligibility(self, conn, name)
        allowed = gate.sql
        result.update(gate.notice)
        rows = conn.execute(f"""SELECT m.mid,m.kind,m.slot,m.constraint_level,m.state,v.vid,v.vuid,v.title,
                v.review_after,v.expires_at,v.created_at
            FROM memory m JOIN current_version v USING(mid)
            WHERE m.scope=? AND m.archived_at IS NULL AND (v.expires_at IS NULL OR v.expires_at>?)
              AND {LOCAL_SQL} AND {allowed} AND (m.kind<>'handoff' OR m.state IN ('active','implemented'))
              AND (m.kind='handoff' OR m.constraint_level<>'none' OR v.review_after<=?)
            ORDER BY m.constraint_level DESC,v.created_at DESC,v.vid DESC""", (name, clock, clock))
        for row in rows:
            item = dict(row, scope_archived=name in state["archived_scopes"])
            if row["kind"] == "handoff" and len(result["active_handoffs"]) < 5:
                result["active_handoffs"].append(item)
            if row["constraint_level"] != "none":
                result["constraints"].append(item)
            if row["review_after"] and row["review_after"] <= clock and len(result["pending_changes"]) < 10:
                result["pending_changes"].append(dict(mid=row["mid"], vuid=row["vuid"], review_due=True))
        self._relay_hint(conn, resolution, result, agent)
        return result

    def patrol_upsert_task(self, **fields):
        from .patrols import upsert_task
        return upsert_task(self, **fields)

    def patrol_manage(self, action, *, task_id=None, changes=None):
        from .patrols import manage
        return manage(self, action, task_id=task_id, changes=changes)

    def rule_propose_or_apply(self, **fields):
        from .rules_writer import propose_or_apply
        if not self._writable:
            raise HubError("FORBIDDEN", "只读模式不能修改规则")
        return propose_or_apply(self, **fields)

    def refresh_timeline(self, *, cancel_event=None):
        from .steward import builtin_config, builtin_result
        if not self._writable or not builtin_config(self)["timeline"]["enabled"]:
            return
        try:
            report = self.archive.refresh() if cancel_event is None else self.archive.refresh(cancel_event=cancel_event)
        except Exception as exc:
            builtin_result(self, "timeline", error=diagnostic_error(exc)["message"], backlog=1)
            raise
        if report["status"] != "cancelled":
            failures = report["failures"]
            reason = "；".join(f"{row['platform']}/{row['surface']}：{row['reason']}" for row in failures)
            builtin_result(self, "timeline", error=reason or None, backlog=len(failures), failures=failures,
                           runtime_state=report["status"])
        return report

    def steward_tick(self, *, cancel_event=None):
        """后台空闲节拍，与手动请求共用同一入口。"""
        if not self._writable:
            raise HubError("FORBIDDEN", "只读模式不能执行后台任务")
        if not self._steward_lock.acquire(blocking=False):
            return dict(status="waiting")
        try:
            return self._steward_tick(cancel_event or threading.Event())
        finally:
            self._steward_lock.release()

    def _steward_tick(self, cancel_event):
        from . import prompts, steward
        from .briefing import render_l0_pointer
        from .dreaming import Dreaming
        from .patrols import manage
        config = steward.builtin_config(self)
        report = {}
        if not cancel_event.is_set() and config["timeline"]["enabled"] and self.archive.grants():
            try:
                report["timeline"] = self.refresh_timeline(cancel_event=cancel_event)
            except (HubError, OSError, sqlite3.Error) as exc:
                report["timeline"] = diagnostic_error(exc)
        live = config["live_brief_sync"]
        if not cancel_event.is_set() and live["enabled"]:
            failures = []
            report["live_brief_sync"] = {}
            for host in live["hosts"]:
                if cancel_event.is_set():
                    return report
                if prompts.resolve_host_layout(host).rules_file is None:
                    report["live_brief_sync"][host] = "skipped_unsupported"
                    continue
                try:
                    result = self.rule_propose_or_apply(host_id=host, zone="l0", change="routine",
                        content=render_l0_pointer(self), reason="同步活跃简报导航", automatic=True)
                    report["live_brief_sync"][host] = result["status"]
                    if result["status"] == "proposed":
                        failures.append(f"{host} 等待确认")
                except (HubError, OSError, sqlite3.Error) as exc:
                    failures.append(f"{host} {exc}")
            steward.builtin_result(self, "live_brief_sync", error="，".join(failures) or None,
                                   backlog=len(failures))
        if not cancel_event.is_set() and config["dreaming"]["enabled"]:
            from .coordination import read_state
            dream = Dreaming(self, executor=steward.dream_executor(self, cancel_event=cancel_event))
            failure = None
            try:
                state = dream.backfill(idle=lambda: not cancel_event.is_set() and steward.is_idle(self))
            except Exception as exc:
                state = read_state(dream.path) or {}
                failure = diagnostic_error(exc)
                state = dict(state, failure=failure)
            steward.dreaming_result(self, failure=failure if "current_error" not in state else None)
            report["dreaming"] = state
        if not cancel_event.is_set():
            report["custom_patrols"] = manage(self, "tick", cancel_event=cancel_event)
        return report

    @retry_read
    def brief(self, scope=None, **options):
        from .briefing import build_brief
        if options.get("_agent") and "tier" not in options:
            from .steward import builtin_config
            live = builtin_config(self)["live_brief_sync"]
            if live["enabled"] and options["_agent"] in live["hosts"]:
                options["tier"] = live["tier"]
        return build_brief(self, scope, **options)

    def _pending_changes(self, scope):
        from . import external_agent, patrols, rules_writer, steward

        scopes = {"global", scope}
        result = external_agent.pending_attention(self, scopes)
        result.extend(steward.pending_attention(self, scopes))
        result.extend(dict(source="patrol", proposal_id=item["entry_id"], reason="本地巡查提醒待确认")
                      for item in patrols.manage(self, "list")["proposals"]
                      if item.get("entry_id") and item.get("scope") in scopes | {None})
        bindings = self.local_state.project_snapshot()["path_to_scope"]
        result.extend(dict(source="rules", proposal_id=item["op_id"], reason="规则变更待确认")
                      for item in rules_writer.proposals(self)
                      if not item["workspace_path"] or bindings.get(project_path_key(item["workspace_path"])) == scope)
        return result

    def meta(self, *, scope=None, workspace_path=None, detail="full", _agent=None,
             mode="normal", tier="compact", session_id=None, query="", actor_instance=None):
        if detail not in ("compact", "full"):
            invalid("未知的 meta detail")
        if detail == "compact":
            from .briefing import pending_once
            from .budget import account

            overview = self._meta_snapshot(scope, workspace_path, _agent if mode != "independent" else None, detail)
            if self._writable or mode != "normal" or session_id is not None:
                brief = self.brief(scope, workspace_path=workspace_path, mode=mode, tier=tier,
                                   session_id=session_id, query=query, actor_instance=actor_instance, _agent=_agent)
                versions = {item["vuid"] for item in brief["items"]}
                for field in ("active_handoffs", "constraints", "pending_changes"):
                    overview[field] = [r for r in overview[field] if r["vuid"] in versions]
                overview["brief"] = brief
            if mode == "independent":
                overview.pop("unresolved_notice", None)
            pending = overview["pending_changes"]
            if mode != "independent":
                pending = self._pending_changes(overview["resolved_scope"]) + pending
            overview["pending_changes"] = pending_once(self, f"local-meta/{_agent or 'local'}", session_id, pending,
                                                       persist=self._writable)
            return account(overview)
        if mode != "normal" or session_id is not None or query:
            invalid("唤醒参数须配合 detail=compact")
        return self._meta_snapshot(scope, workspace_path, _agent, detail)

    @retry_read
    def _meta_snapshot(self, scope, workspace_path, _agent, detail):
        with self.db.read_strict() as conn, checked_sources(self, conn):
            state = self.local_state.project_snapshot()
            clock = now()
            if detail == "compact":
                return self._compact_meta(conn, state, scope, workspace_path, _agent, clock)
            from .search import active_sql
            gate = Eligibility(self, conn)
            active = active_sql(gate.sql)
            stats = {r["scope"]: dict(r) for r in conn.execute(f"""
                SELECT m.scope, count(*) AS total, sum({active}) AS active
                FROM memory m JOIN current_version v USING(mid) WHERE {gate.visible} GROUP BY m.scope
            """, (clock,))}
            metadata = {r["scope"]: r for r in conn.execute("SELECT * FROM scope_meta")}
            hints = state["dir_hints"]
            scopes = []
            blockers = _removal_blockers(conn)
            for name in sorted(stats.keys() | metadata.keys() | state["paths_by_scope"].keys()):
                info = metadata.get(name)
                scopes.append(dict(stats.get(name, dict(scope=name, total=0, active=0)),
                                   display_name=info["display_name"] if info else "",
                                   aliases=json.loads(info["aliases_json"]) if info else [],
                                   dir_hints=list(hints.get(name, ())),
                                   can_remove=_can_remove(name, name in stats, blockers),
                                   **project_binding(state, name)))
            result = dict(schema_version=SCHEMA_VERSION, kinds=list(KINDS),
                          required_slot_kinds=sorted(REQUIRED_SLOT), scopes=scopes)
            if scope is None and workspace_path is None:
                return result
            resolution = resolve_scope(conn, state, explicit_scope=scope, workspace_path=workspace_path, paths=self.runtime)
            resolution.pop("binding_basis", None)
            name = resolution["scope"]
            counts = dict.fromkeys(KINDS, 0)
            slots, handoffs = [], []
            for record in conn.execute(f"""
                SELECT m.mid,m.kind,m.slot,v.vid,v.vuid,v.title,v.expires_at,({active}) AS active
                FROM memory m JOIN current_version v USING(mid)
                WHERE m.scope=? AND m.archived_at IS NULL AND {gate.sql} ORDER BY m.kind,m.slot
            """, (clock, None if name in state["archived_scopes"] else name)):
                row = dict(record)
                valid = row.pop("active")
                if row["slot"] is not None:
                    slots.append(row)
                if valid:
                    counts[row["kind"]] += 1
                    if row["kind"] == "handoff":
                        handoffs.append(dict(row, scope_archived=name in state["archived_scopes"]))
            result.update(Eligibility(self, conn, name).notice)
            result.update(resolved_scope=name, scope_resolution=resolution, kind_counts=counts,
                          active_handoffs=handoffs, slots=slots, **_alignment(resolution))
            self._relay_hint(conn, resolution, result, _agent)
            return result

    def merge_scope(self, source_scope, target_scope, *, dry_run=False):
        from .cloud import _aliases
        from .sync import Sync

        source = line(source_scope, "source_scope")
        target = line(target_scope, "target_scope")
        if source == target or is_reserved_scope(source) or type(dry_run) is not bool:
            invalid("源作用域不能是保留名称或等于目标，dry_run 必须为布尔值")
        sync = Sync(self)
        device = None if dry_run else self.device_id
        state = self.local_state.project_snapshot()

        def preview(conn):
            aliases = _aliases(conn)
            if source in aliases or (target in aliases and not is_reserved_scope(target)):
                invalid("请使用合并后的规范作用域名称")
            count = conn.execute("SELECT count(*) FROM memory WHERE scope=?", (source,)).fetchone()[0]
            if conn.execute(f"SELECT 1 FROM memory m WHERE scope=? AND NOT {ideas.ordinary_sql()}", (source,)).fetchone():
                raise HubError("FORBIDDEN", "含灵感的项目不能通过合并迁移原件")
            if source in _pending_scopes(conn):
                error = HubError("CONFLICT_PENDING", "存在涉及该作用域的未决同步冲突，请先处理冲突")
                if not dry_run:
                    raise error
                return dict(dry_run=True, source_scope=source, target_scope=target,
                            move_count=count, conflicts=[error.as_dict()["error"]], can_merge=False)
            if not count and not conn.execute("SELECT 1 FROM scope_meta WHERE scope=?", (source,)).fetchone():
                if source not in state["paths_by_scope"]:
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
            with self.db.write() as conn:
                report = preview(conn)
                if report["conflicts"]:
                    raise HubError("SLOT_CONFLICT", "源和目标有相同的活跃槽位，请先处理冲突")
                stamp = now()
                mids = sync.queue_scope_move(conn, source, old)
                before = [changes.snapshot(conn, r[0]) for r in conn.execute(
                    "SELECT mid FROM memory WHERE scope=?", (source,))]
                conn.execute("UPDATE memory SET scope=?,meta_updated_at=?,meta_device=? WHERE scope=?",
                             (target, stamp, device, source))
                for row in before:
                    changes.save(conn, row["mid"], row, "merge_scope", device, stamp=stamp)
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
            conn.execute("DELETE FROM dedup_index")
            count = 0
            for row in conn.execute("SELECT * FROM current_version"):
                index_version(conn, row)
                count += 1
        return {"indexed": count}

    def verify(self):
        from .search import dedup_differences, index_differences
        with self.db.read_strict() as conn:
            checks = [row[0] for row in conn.execute("PRAGMA integrity_check")]
            fk = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
            current = {r[0] for r in conn.execute("SELECT vid FROM current_version")}
            memories = conn.execute("SELECT count(*) FROM memory").fetchone()[0]
            versions = conn.execute("SELECT count(*) FROM version").fetchone()[0]
            diff, content = index_differences(conn, current)
            content["dedup_index"] = dedup_differences(conn)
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
