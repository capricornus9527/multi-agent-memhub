"""仅监听本机的忆桥管理台。启动令牌只用于换取端口独立的会话。"""
from collections import Counter, defaultdict
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
import difflib
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import select
import socket
import sqlite3
import stat
import sys
import threading
from traceback import walk_tb
from time import monotonic
from unicodedata import normalize
from urllib.parse import parse_qsl

from . import external_agent, launcher, platforms, portable, prompts, tunnel_manager
from .catalog import Catalog
from .cloud import Cloud, RESOLUTIONS, _ancestors, backup_schedule as _backup_schedule, snapshot_compatible
from .config import checked_path, data_path, ensure_pet_importable, pet_component_status, test_host
from .coordination import read_state, save_state
from .context_pack import prepare_outbound, redact_outbound_text, web_brief
from .db import SCHEMA_VERSION, file_lock
from .inbox import apply_inbox_moves, confirmed_digest, inbox_history, scan_desktop_inbox, undo_inbox_batch
from .local_state import project_binding, project_stamp
from .markdown import relative_path
from .models import HubError, compact, diagnostic_error, invalid, is_uuid4, line, now, validate_body, validate_tags
from .roundtable import web_api as rt_api
from .roundtable.clipboard_relay import ClipboardRelay
from .roundtable.engine import RoundtableEngine
from .roundtable.store import RoundtableStore
from .scope import (display_workspace_path, is_reserved_scope, normalize_workspace_path,
                    project_path_key, validate_project_path)
from .service import _can_remove, _project_names, _removal_blockers, _require_project, project_actors, retry_read
from .sync import parse_conflict_snapshot

_ASSETS = Path(__file__).with_name("web_assets")
_TYPES = {"app.css": "text/css; charset=utf-8", "app.js": "text/javascript; charset=utf-8",
          "icon.ico": "image/x-icon", **rt_api.STATIC_TYPES}
_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
_STATUS = {
    "INVALID_ARGUMENT": 400, "FORBIDDEN": 403, "NOT_FOUND": 404, "METHOD_NOT_ALLOWED": 405,
    "LENGTH_REQUIRED": 411, "PAYLOAD_TOO_LARGE": 413, "UNSUPPORTED_MEDIA_TYPE": 415,
    "INVALID_MD": 422, "LOCK_TIMEOUT": 503, "DB_BUSY": 503, "STOPPING": 503,
    "VERSION_CONFLICT": 409, "MD_CONFLICT": 409, "SLOT_CONFLICT": 409,
    "NEAR_DUPLICATE": 409, "CONFLICT": 409, "IO_ERROR": 503,
    "IDEMPOTENCY_CONFLICT": 409, "RECEIPT_UNVERIFIED": 409, "SYNC_PENDING": 409, "CONFLICT_PENDING": 409,
    "DIRTY_VIEWS": 409, "OPEN_CONFLICTS": 409, "CLOUD_CONFLICT_COPY": 409,
    "NOT_CONFIGURED": 409, "PUSH_PENDING": 409, "SCHEMA_MISMATCH": 409,
    "SNAPSHOT_RECLAIMED": 410, "RETENTION_BLOCKED": 409,
    "INVALID_STATE": 409, "INVALID_SNAPSHOT": 422, "CLOUD_SYNCING": 503, "CLOUD_IO_ERROR": 503,
    "MULTIPLE_HEADS": 409, "DEVICE_RETIRED": 409,
    "RECOVERY_REQUIRED": 409, "PET_BROKEN": 409, "PET_INCOMPATIBLE": 409, "PET_RESTART_REQUIRED": 409,
    "RULE_CONFLICT": 409, "CLI_REVERIFY_REQUIRED": 409, "NOT_ENABLED": 404,
    "UNAVAILABLE": 503, "CLI_ERROR": 502, "CANCELLED": 499, "TIMEOUT": 504,
    "UPDATE_PAGE_LIMIT": 409, "PET_SCAN_LIMIT": 409,
    "UPDATE_CONNECTION": 503, "UPDATE_TIMEOUT": 504, "UPDATE_HTTP": 502,
    "PET_BUSY": 503, "PET_BUILTIN": 409, "PET_HEALTH": 409,
    "UPDATE_CHECKSUM": 422, "UPDATE_EXTRACT": 422, "UPDATE_SWITCH": 503,
}


def _log_failure(operation, exc):
    # 仅记录异常类型与项目内代码位置。异常正文、请求内容和本机绝对路径均不进入日志。
    frames = [(Path(frame.f_code.co_filename).name, lineno) for frame, lineno in walk_tb(exc.__traceback__)
              if frame.f_globals.get("__name__", "").startswith(("memhub.", "addons."))]
    logging.getLogger(__name__).warning("%s失败 [%s] %s", operation, type(exc).__name__,
                                       " → ".join(f"{name}:{line}" for name, line in frames[-8:]))


_IMPORT_ROUTES = {"import_preview", "import_apply"}
_PACK_FLAGS = {"include_global", "include_user_card", "include_portfolio", "independent"}
_READ_PARAMS = {
    "wakeup": {"scope"},
    "context_pack": {"scope", "preset", "playbook"} | _PACK_FLAGS,
    "user_card": {"habits"},
    "portfolio": {"scope"},
    "distill": {"scope", "limit"},
}
_LOCAL_PARAMS = {
    "config_diff": set(),
    "config_brief": {"asset_id"},
    "catalog_sources": set(),
    "catalog_search": {"q", "source_type", "source_id", "limit"},
    "inbox_scan": set(),
    "inbox_history": {"limit"},
}
_UI_THEMES = ("auto", "light", "dark")
_V12_PARAMS = {
    "idea_search": {"query", "scope", "tags", "state", "source", "since", "until", "offset", "limit"},
    "idea_detail": {"vuid", "offset", "limit", "original"},
    "conversation_archive": {"action", "q", "scope", "platform", "date_from", "date_to",
                             "include_deleted", "limit", "offset", "cid", "chapter_seq", "around_turn",
                             "text_offset", "max_bytes", "revision"},
    "about_me": {"mid", "cid"},
    "steward": {"action", "platform", "source_identity", "task_id", "cid", "op_id"},
    "platform_migrate": {"source", "target"},
    "archive_backup": {"cloud_dir"},
    "project_rules": {"scope"},
}


def _ui_prefs_defaults():
    return dict(theme="auto", close_action="tray", custom_prompts=[], prompt_usage={}, hidden_prompts=[])


def _validate_ui_prefs(data):
    if not isinstance(data, dict) or data.keys() - (_ui_prefs_defaults().keys() | {"prompt_descriptions"}):
        invalid("界面偏好格式无效")
    theme = data.get("theme", "auto")
    if theme not in _UI_THEMES:
        invalid("theme 必须为 auto、light 或 dark")
    close_action = data.get("close_action", "tray")
    if close_action not in ("tray", "exit"):
        invalid("close_action 必须为 tray 或 exit")
    prompts = data.get("custom_prompts", [])
    if not isinstance(prompts, list) or len(prompts) > 30:
        invalid("custom_prompts 最多 30 条")
    cleaned_prompts = []
    seen_ids = set()
    for item in prompts:
        if not isinstance(item, dict) or item.keys() - {"id", "title", "desc", "template", "category"}:
            invalid("自定义口令字段无效")
        pid = line(item.get("id"), "id", 64)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", pid) or pid in seen_ids:
            invalid("自定义口令 ID 格式无效或重复")
        seen_ids.add(pid)
        title = line(item.get("title"), "title", 80)
        desc = item.get("desc", "")
        if not isinstance(desc, str) or len(desc) > 200 or "\0" in desc:
            invalid("口令说明不能超过 200 字")
        template = item.get("template")
        if not isinstance(template, str) or not 1 <= len(template.strip()) <= 4000 or "\0" in template:
            invalid("口令正文须为 1..4000 字")
        cat = item.get("category", "常用")
        if not isinstance(cat, str) or len(cat) > 40 or "\0" in cat:
            invalid("口令分类不能超过 40 字")
        cleaned_prompts.append(dict(id=pid, title=title, desc=desc.strip(), template=template, category=cat.strip() or "常用"))
    usage = data.get("prompt_usage", {})
    if not isinstance(usage, dict) or len(usage) > 100:
        invalid("prompt_usage 格式无效")
    cleaned_usage = {}
    for pid, meta in usage.items():
        if not isinstance(pid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", pid) or not isinstance(meta, dict):
            invalid("prompt_usage 条目无效")
        if meta.keys() - {"count", "last_used_at"}:
            invalid("prompt_usage 字段无效")
        cnt = meta.get("count", 0)
        last = meta.get("last_used_at", "")
        if type(cnt) is not int or not 0 <= cnt <= 1_000_000 or not isinstance(last, str) or len(last) > 64:
            invalid("prompt_usage 计数或时间无效")
        cleaned_usage[pid] = dict(count=cnt, last_used_at=last)
    hidden = data.get("hidden_prompts", [])
    if not isinstance(hidden, list) or len(hidden) > 50 or not all(
            isinstance(x, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", x) for x in hidden):
        invalid("hidden_prompts 格式无效")
    descriptions = data.get("prompt_descriptions", {})
    if not isinstance(descriptions, dict):
        invalid("prompt_descriptions 格式无效")
    cleaned_descriptions = {}
    for slot, description in descriptions.items():
        slot = line(slot, "slot")
        if not slot.startswith("prompt.") or not isinstance(description, str) or len(description) > 200:
            invalid("口令说明格式无效或超过 200 字")
        cleaned_descriptions[slot] = line(description, "口令说明", 200) if description.strip() else ""
    cleaned = dict(theme=theme, close_action=close_action, custom_prompts=cleaned_prompts, prompt_usage=cleaned_usage,
                   hidden_prompts=list(dict.fromkeys(hidden)))
    if cleaned_descriptions:
        cleaned["prompt_descriptions"] = cleaned_descriptions
    return cleaned


def _read_ui_prefs(root):
    path = data_path(root, "data", "ui_prefs.json")
    try:
        raw = path.read_bytes()
        saved = _validate_ui_prefs(json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique))
    except FileNotFoundError:
        return dict(_ui_prefs_defaults(), revision="missing")
    except (OSError, ValueError, RecursionError, HubError) as exc:
        raise HubError("INVALID_STATE", "界面偏好无法读取，原文件已保留。请在用户目录修复或恢复 data/ui_prefs.json 后重新读取。") from exc
    return dict(saved, revision=sha256(raw).hexdigest())


def _change_ui_pref(current, body):
    revision, field = body["revision"], body.get("field")
    keys = {"theme": {"expected", "value"}, "close_action": {"expected", "value"}, "hidden_prompts": {"expected", "value"},
            "prompt": {"id", "expected", "value"}, "usage": {"id"},
            "prompt_descriptions": {"id", "expected", "value"}}
    if (not isinstance(revision, str) or not re.fullmatch("missing|[0-9a-f]{64}", revision)
            or not isinstance(field, str) or field not in keys
            or body.keys() != keys[field] | {"field", "revision"}):
        invalid("须指定有效的偏好修订、修改目标和对应参数")
    existing = current.pop("revision")
    if existing != revision and "missing" in (existing, revision):
        raise HubError("VERSION_CONFLICT", "偏好文件已新建或移走，请刷新后再保存")
    # 文件中其他项目可并发变化。可编辑字段只与打开编辑器时的目标值比较。
    pid, expected, value = body.get("id"), body.get("expected"), body.get("value")
    if field in ("prompt", "usage") and (not isinstance(pid, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,64}", pid)):
        invalid("口令 ID 格式无效")
    if field == "usage":
        usage = current["prompt_usage"]
        usage[pid] = dict(count=usage.get(pid, {}).get("count", 0) + 1, last_used_at=now())
    elif field == "hidden_prompts":
        before, after = (_validate_ui_prefs({field: ids})[field] for ids in (expected, value))
        current[field] = [k for k in current[field] if k not in before or k in after]
        current[field].extend(k for k in after if k not in before and k not in current[field])
    elif field == "prompt_descriptions":
        slot = line(pid, "slot")
        descriptions = current.setdefault(field, {})
        if descriptions.get(slot) != expected:
            raise HubError("VERSION_CONFLICT", "口令说明已在另一窗口修改，请核对后再保存")
        descriptions[slot] = value
    elif field in ("theme", "close_action"):
        if current[field] != expected:
            label = "主题" if field == "theme" else "窗口关闭行为"
            raise HubError("VERSION_CONFLICT", f"{label}已在另一窗口修改，请核对后重新选择")
        current[field] = value
    else:
        prompts = current["custom_prompts"]
        old = next((p for p in prompts if p["id"] == pid), None)
        if old != expected:
            raise HubError("VERSION_CONFLICT", "这条口令已在另一窗口修改，请核对后再保存")
        if old is not None:
            prompts.remove(old)
        if value is not None:
            if not isinstance(value, dict) or value.get("id") != pid:
                invalid("口令与修改目标不匹配")
            prompts.append(value)
    return _validate_ui_prefs(current)


def _save_ui_prefs(root, body):
    legacy = _validate_ui_prefs(body) if "revision" not in body else None
    data_dir = data_path(root, "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_path(data_dir, "ui_prefs.lock")
    with file_lock(lock_path):
        target = data_path(data_dir, "ui_prefs.json")
        current = _read_ui_prefs(root)
        if legacy is not None and current["revision"] != "missing":
            raise HubError("VERSION_CONFLICT", "旧版窗口不能覆盖已有偏好，请刷新页面")
        cleaned = legacy if legacy is not None else _change_ui_pref(current, body)
        platforms._atomic_write(target, compact(cleaned) + "\n", "utf-8")
        return _read_ui_prefs(root)


def _paths(hub, item):
    path = relative_path(item)
    item.update(md_rel_path=path.as_posix(), md_abs_path=str(hub.root / "views" / path))


def _diff(old, new, source, target):
    def lines(item):
        result = [item["title"], "标签 " + ", ".join(item["tags"])]
        if "importance" in old and "importance" in new:
            result.extend([f"权重 {item['importance']}", f"有效期 {item['expires_at'] or '长期'}"])
        return [*result, "", *item["body"].split("\n")]

    return "\n".join(difflib.unified_diff(lines(old), lines(new), source, target, lineterm=""))


def _project_rows(hub, conn, local):
    from .eligibility import Eligibility
    from .search import active_sql
    gate = Eligibility(hub, conn)
    counts = {r["scope"]: r for r in conn.execute(f"""
        SELECT scope, count(*) AS count, sum(active) AS active_count,
               sum(active AND kind='handoff') AS active_handoff_count
        FROM (
            SELECT m.scope, m.kind, ({active_sql(gate.sql)}) AS active
            FROM memory m JOIN current_version v USING(mid) WHERE {gate.visible}
        ) GROUP BY scope
    """, (now(),))}
    metadata = {r["scope"]: r for r in conn.execute("SELECT * FROM scope_meta")}
    actors = project_actors(conn)
    blockers = _removal_blockers(conn)
    scopes = []
    for name in sorted(counts.keys() | metadata.keys() | local["paths_by_scope"].keys()):
        info = metadata.get(name)
        prefs = local["project_prefs"].get(name, {})
        item = dict(counts.get(name, dict(scope=name, count=0, active_count=0, active_handoff_count=0)),
                    display_name=info["display_name"] if info else "",
                    aliases=json.loads(info["aliases_json"]) if info else [],
                    archived_at=prefs.get("archived_at"), pinned=prefs.get("pinned", False),
                    origin_dir_name=prefs.get("origin_dir_name", ""), actors=actors.get(name, []),
                    can_remove=_can_remove(name, name in counts, blockers), **project_binding(local, name))
        if name in local["archived_scopes"]:
            item["active_count"] = 0
        if item["workspace_path"] is None:
            del item["workspace_path"]  # 保持圆桌预填契约
        scopes.append(item)
    return scopes


@retry_read
def _overview(server):
    from .eligibility import Eligibility, checked_sources
    hub = server.hub
    with hub.db.read_strict() as conn, checked_sources(hub, conn):
        local = hub.local_state.project_snapshot()
        visible = Eligibility(hub, conn).visible
        source = f"FROM memory m JOIN current_version v USING(mid) WHERE {visible}"
        actors = [r[0] for r in conn.execute(f"SELECT DISTINCT actor {source} ORDER BY actor")]
        scopes = _project_rows(hub, conn, local)
        kinds = dict(conn.execute(f"SELECT kind, count(*) {source} GROUP BY kind"))
        versions, conflicts, pending, sync_conflicts = conn.execute("""
            SELECT (SELECT count(*) FROM version),
                   (SELECT count(*) FROM md_conflict WHERE resolved_at IS NULL),
                   (SELECT count(*) FROM md_outbox),
                   (SELECT count(*) FROM sync_conflict WHERE resolved_at IS NULL)
        """).fetchone()
    active_handoffs = sum(s["active_handoff_count"] for s in scopes if s["archived_at"] is None)
    pet = server.pet_status()
    return dict(memories=sum(kinds.values()), versions=versions, scopes=scopes, kinds=kinds, actors=actors,
                conflicts=conflicts, pending=pending, views_dir=str(hub.root / "views"),
                open_sync_conflicts=sync_conflicts, active_handoff_count=active_handoffs,
                pet_installed=pet["installed"], pet_component=pet, app_mode=server.auto_exit,
                writable=bool(hub._writable), csrf_token=server.csrf_token)


def _read_ideas(hub, mid, args):
    for name in ("offset", "limit"):
        if name in args:
            args[name] = _query_int(args, name)
    if mid is not None:
        original = args.pop("original", "0")
        if original not in ("0", "1"):
            invalid("original 须为 0 或 1")
        item = hub.idea_detail(mid, original=original == "1", **args)
        if item["visibility"] == "shareable" and item["vuid"] == item["current_vuid"]:
            from .external_ideas import _category
            preview = external_agent.preview(hub, external_agent.WEB)
            allowed = preview["ideas"].get(_category(item["scope"]), {}).get("read")
            item["visible_to"] = "个人网页可回读此待验证版本" if allowed else "当前仅本机可读"
        return item
    if "tags" in args:
        args["tags"] = args["tags"].split(",")
    return hub.idea_search(**args)


def _write_idea(hub, route, body):
    if not hub._writable:
        raise HubError("FORBIDDEN", "当前服务为只读")
    version = {"mid", "expected_vuid", "expected_meta"}
    line(body.get("request_id"), "request_id")
    if route == "idea_save":
        editing = bool(body.keys() & version)
        required = {"body", "request_id"} | (version if editing else set())
        optional = {"title", "tags"} if editing else {"title", "tags", "scope"}
        if body.keys() - optional != required:
            invalid("记灵感须提供正文，修订还需原件编号和当前正文、元数据修订")
        if body.get("scope") == "":
            body.pop("scope")
        if editing:
            line(body["mid"], "mid")
        return hub.idea_save(**body, _tool="web_ui")
    required = version | {"action", "request_id"}
    if body.get("action") == "adopt":
        required.add("kind")
    if body.keys() != required:
        invalid("请指定灵感操作和当前修订，采纳时还需指定正式记录类型")
    return hub.idea_manage(**body, _tool="web_ui")


def _memories(hub, args):
    if args.keys() - {"scope", "kind", "query", "limit", "include_expired", "include_archived_scopes",
                      "actor", "status", "offset"}:
        invalid("未知筛选项")
    if "status" in args and "include_expired" in args:
        invalid("status 与 include_expired 不能同时使用")
    limit, expired = args.get("limit", "50"), args.get("include_expired", "0")
    if not re.fullmatch("[0-9]{1,3}", limit) or expired not in ("0", "1"):
        invalid("limit 须为 1..100，include_expired 须为 0 或 1")
    archived = args.get("include_archived_scopes")
    if archived not in (None, "0", "1", "false", "true"):
        invalid("include_archived_scopes 必须为 0、1、false 或 true")
    filters = dict(scope=args.get("scope"), query=args.get("query", ""),
                   include_archived_scopes=None if archived is None else archived in ("1", "true"),
                   actor=args.get("actor"), status=args.get("status"),
                   kinds=[args["kind"]] if "kind" in args else None,
                   limit=int(limit), include_expired=expired == "1")
    offset = _query_int(args, "offset", 0)
    data = _memory_page(hub, offset, **filters) if offset else hub.browse(strict=True, **filters)
    for item in data["items"]:
        _paths(hub, item)
    return data


@retry_read
def _memory_page(hub, offset, *, scope, query, kinds, actor, status, limit,
                 include_expired, include_archived_scopes):
    """给管理台提供深页查询，沿用记忆库的排序、检索与可见范围。"""
    from .models import KINDS, expiration, meta_revision
    from .scope import resolve_scope
    from .search import _queries, _ranked
    from .eligibility import Eligibility, checked_sources

    if not 1 <= limit <= 100 or len(query) > 512 or "\0" in query:
        invalid("limit 须为 1..100，query 最长 512 字且不能含有 NUL")
    if kinds and kinds[0] not in KINDS:
        invalid("未知的记忆类型")
    if status not in (None, "active", "with_expired", "archived", "recent_7d", "recent_activity"):
        invalid("未知的浏览状态")
    clock = now()
    query = normalize("NFKC", query).strip()
    with hub.db.read_strict() as db, checked_sources(hub, db):
        projects = hub.local_state.project_snapshot()
        scope = resolve_scope(db, projects, explicit_scope=scope, workspace_path=None,
                              paths=hub.runtime)["scope"]
        if include_archived_scopes is None:
            include_archived_scopes = bool(query) or scope is not None
        archived = projects["archived_scopes"]
        gate = Eligibility(hub, db, scope or ...)
        where = [gate.browse_sql(status),
                 "m.scope NOT IN (SELECT value FROM json_each(?))"]
        params = [json.dumps([] if include_archived_scopes else list(archived))]
        if status == "archived":
            where.append("m.archived_at IS NOT NULL")
        elif status != "recent_activity":
            where.append("m.archived_at IS NULL")
        if status not in ("with_expired", "archived", "recent_activity") and (status or not include_expired):
            where.append("(v.expires_at IS NULL OR v.expires_at > ?)")
            params.append(clock)
        order = "m.pinned DESC, v.created_at DESC, v.vid DESC"
        if status in ("recent_7d", "recent_activity"):
            cutoff = expiration((datetime.fromisoformat(clock) - timedelta(days=7)).isoformat())
            if status == "recent_activity":
                where.append("(v.created_at >= ? OR coalesce(m.meta_updated_at, '') >= ?)")
                params.extend((cutoff, cutoff))
                order = "max(v.created_at, coalesce(m.meta_updated_at, '')) DESC, v.vid DESC"
            else:
                where.append("v.created_at >= ?")
                params.append(cutoff)
        for column, value in (("m.scope", scope), ("v.actor", actor), ("m.kind", kinds[0] if kinds else None)):
            if value is not None:
                where.append(column + "=?")
                params.append(line(value, column))
        terms, tri, identifiers, _ = _queries(query)
        if query and status == "recent_activity":
            routes = []
            for table, match in (("fts_terms", terms), ("fts_tri", tri)):
                if match:
                    routes.append(f"SELECT rowid FROM {table} WHERE {table} MATCH ?")
                    params.append(match)
            where.append("v.vid IN (" + " UNION ".join(routes) + ")")
        predicate = " AND ".join(where)
        if query and status != "recent_activity":
            scores = _ranked(db, predicate, params, "rrf", terms, tri, identifiers, None, clock)
            total = len(scores)
            top = sorted(scores, key=lambda vid: (scores[vid], vid), reverse=True)[offset:offset + limit]
        else:
            source = f"FROM current_version v JOIN memory m USING(mid) WHERE {predicate}"
            total = db.execute(f"SELECT count(*) {source}", params).fetchone()[0]
            top = [row[0] for row in db.execute(f"SELECT v.vid {source} ORDER BY {order} LIMIT ? OFFSET ?",
                                                [*params, limit, offset])]
        items = []
        for row in db.execute("""
            SELECT m.mid,v.vid,v.rev,m.scope,m.kind,m.slot,v.title,v.body,v.tags_json,
                   v.importance,v.actor,v.reason,v.created_at,v.expires_at,
                   v.vuid,v.parent_vuid,v.origin_device,m.archived_at,m.visibility,m.pinned,
                   m.meta_updated_at,m.meta_device,m.constraint_level,m.state,v.review_after,v.evidence_json
            FROM json_each(?) page JOIN version v ON v.vid=page.value JOIN memory m ON m.mid=v.mid
            ORDER BY page.key
        """, (json.dumps(top),)):
            item = dict(row)
            item["meta_revision"] = meta_revision(row)
            item["evidence"] = json.loads(item.pop("evidence_json"))
            item["scope_archived"] = item["scope"] in archived
            item["tags"] = json.loads(item.pop("tags_json"))
            items.append(item)
    return dict(items=items, total_matched=total)


def _read_pack(hub, route, args):
    if args.keys() - _READ_PARAMS[route]:
        invalid("未知的查询参数")
    if route == "wakeup":
        return hub.wakeup_card(**args)
    # 唤醒卡在聚合时读取本机映射。其余出口只校验本机状态，不分配设备标识。
    hub.local_state.read_readonly()
    if route == "user_card":
        if args and args["habits"] != "1":
            invalid("habits 只接受 1")
        return hub.user_card(include_habits=bool(args))
    if route == "portfolio":
        return hub.portfolio_ledger(**args)
    if route == "distill":
        if "limit" in args:
            if not re.fullmatch("[0-9]{1,3}", args["limit"]):
                invalid("limit 必须是 1..100 的整数")
            args["limit"] = int(args["limit"])
        return hub.distill_pack(**args)
    for name in _PACK_FLAGS & args.keys():
        if args[name] not in ("0", "1", "false", "true"):
            invalid(f"{name} 必须为 0、1、false 或 true")
        args[name] = args[name] in ("1", "true")
    if "playbook" in args:
        args["playbooks"] = args.pop("playbook")
    # 本机显式查阅归档项目保留标注，复制、空投和圆桌取材仍按当前权限重新筛选。
    return hub.context_pack(_local_preview=True, **args)


# Skill 标识和辅助文件名在生成工单前已折叠大小写。
_CONFIG_CREDENTIAL = re.compile(
    r"(?:sk-|AIza|gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA|glpat-)[a-z0-9_-]{8,}"
    r"|eyJ[\w-]*\.[a-z0-9_-]+\.[a-z0-9_-]+", re.IGNORECASE)


def _config_label(value):
    if _CONFIG_CREDENTIAL.search(value) or portable.scan_secret_hits(value.encode())[0]:
        return "[已脱敏]"
    return value


def _portable_summary(root, configured):
    summary = dict(file_count=0, secret_hit_count=0, secret_hits=[], warning_count=0)
    if not configured:
        return summary
    try:
        plan = portable.collect_portable_plan(root)
    except (HubError, OSError, ValueError):
        # 离线宿主会阻断冷备清点，仍保留治理侧的逐端诊断。未知数量不能报成零。
        return dict(file_count=None, secret_hit_count=None, secret_hits=[], warning_count=1,
                    message="冷备清点失败，请检查宿主目录、权限和文件限制。")
    summary["file_count"] = plan["file_count"]
    for row in plan["skipped"]:
        if "hits" not in row:
            summary["warning_count"] += 1
            continue
        # 文件名本身也可能含凭据，只保留宿主和固定入口。
        host, entry, *_ = row["path"].split("/")
        path = f"{host}/{entry}" + ("" if entry == "AGENTS.md" else "/…")
        summary["secret_hits"].append(dict(path=path, hits=row["hits"]))
        summary["secret_hit_count"] += sum(row["hits"].values())
    return summary


def _brief_sources_checked(root, assets):
    # 局部 diff 可能剪掉私钥头尾。只放行整份源文件通过冷备扫描的正文。
    sources = set()
    for key, item in assets.items():
        for host, entry in item["hosts"].items():
            if entry.get("shared") is not None:
                main = prompts.resolve_host_layout(host).rules_file if key == "global_rules" else f"{key}/SKILL.md"
                sources.add((f"{host}/{main}".casefold(), entry.get("raw_sha256", entry.get("sha256"))))
        for name, change in item.get("file_diffs", {}).items():
            if change["diffs"]:
                sources.update((f"{host}/{key}/{name}".casefold(), digest)
                               for host, digest in change.get("raw_hashes", change["hashes"]).items() if digest)
    if not sources:
        return True
    plan = portable.collect_portable_plan(root)
    return sources.issubset((row["path"].casefold(), row["sha256"]) for row in plan["files"])


def _config_brief(root, report, asset_id):
    fp = report["drift_fp"]
    result = dict(asset_id=asset_id, drift_fp=fp, brief_markdown="", affected_count=0)
    if not report["host_roots"]:
        return dict(result, message="尚未配置宿主目录。")
    if not fp:
        return dict(result, message="当前没有可对齐的漂移。")
    brief = prompts.build_alignment_brief(root, asset_id=asset_id)
    if not brief["assets"]:
        return dict(result, message="所选资产没有可对齐的漂移。")
    result["affected_count"] = len(brief["assets"])
    markdown = brief["brief_markdown"]
    # 工单还包含共同祖先及辅助文件差异，不能只信任当前宿主的冷备过滤。
    if _config_label(markdown) != markdown or not _brief_sources_checked(root, brief["assets"]):
        return dict(result, message="工单含疑似密钥或源文件未通过扫描，已隐藏正文。请在本机核查。")
    return dict(result, brief_markdown=markdown)


def _config_diff(root, route, asset_id=None):
    if asset_id is not None:
        if _config_label(asset_id) != asset_id:
            invalid("资产标识含疑似密钥")
        asset_id = prompts.normalize_override_asset_id(asset_id)
    try:
        # 直接取与漂移提醒相同的指纹，不推进基线，也不经由写入回执的 watcher。
        report = prompts.evaluate_prompts(root)
        roots = {host: _config_label(path) for host, path in report["host_roots"].items()}
        if any(_config_label(host) != host for host in roots):
            invalid("宿主标识含疑似密钥")
        if route == "config_brief":
            return _config_brief(root, report, asset_id)
        assets = []
        for item in report["assets"].values():
            hosts = {host: {k: entry[k] for k in ("status", "sha256", "chars") if k in entry}
                     for host, entry in item["hosts"].items()}
            assets.append(dict(asset_id=_config_label(item["asset_id"]), status=item["status"],
                               warnings=item["warnings"], hosts=hosts))
        return dict(configured=bool(roots), host_roots=roots, host_count=len(roots),
                    unavailable_hosts=report["unavailable_hosts"], drift_fp=report["drift_fp"],
                    has_drift=bool(report["drift_fp"]), assets=assets,
                    portable=_portable_summary(root, bool(roots)), command="hub.py prompts brief")
    except HubError as exc:
        raise HubError("INVALID_STATE", "无法读取配置差异，请检查宿主配置和治理基线。") from exc
    except (OSError, ValueError) as exc:
        raise HubError("IO_ERROR", "配置差异读取失败，请检查文件权限与编码。") from exc


def _read_local(server, route, args):
    if args.keys() - _LOCAL_PARAMS[route]:
        invalid("未知的查询参数")
    if "limit" in args:
        if not re.fullmatch("[0-9]{1,3}", args["limit"]):
            invalid("limit 必须是 1..500 的整数")
        args["limit"] = int(args["limit"])
    root = server.hub.runtime
    if route in ("config_diff", "config_brief"):
        return _config_diff(root, route, **args)
    if route == "catalog_sources":
        return Catalog(root).list_sources()
    if route == "catalog_search":
        result = Catalog(root).search(args.pop("q", ""), **args)
        for item in result["items"]:
            item["revision"] = item["version"]
        return result
    if route == "inbox_history":
        return inbox_history(root, **args)
    data = scan_desktop_inbox(root, desktop_dir=server.desktop_dir)
    # 保留原始整数给 API 客户端。浏览器用十进制文本回传，避免纳秒值经 Number 舍入。
    for item in data["items"]:
        item["mtime_ns_text"] = str(item["mtime_ns"])
    return data


def _timeline(hub, mid):
    data = hub.timeline(mid=mid, limit=1000)
    items = data["items"]
    if not items:
        raise HubError("NOT_FOUND", "记忆不存在")
    for item in items:
        _paths(hub, item)
        item["diff"] = ""
    for new, old in zip(items, items[1:]):
        new["diff"] = _diff(old, new, f"v{old['vid']}", f"v{new['vid']}")
    return data


def _conflicts(hub):
    # 在同一快照里取冻结记录和当前版本。磁盘上的编辑可能已再次变化。
    from .ideas import is_slot, ordinary_sql
    with hub.db.read_strict() as conn:
        pending = [dict(row) for row in conn.execute(f"""
            SELECT o.*, m.scope, m.kind, v.title FROM md_outbox o
            JOIN memory m USING(mid) JOIN version v ON v.vid=o.vid WHERE {ordinary_sql('m')} ORDER BY o.vid
        """)]
        items = []
        for record in conn.execute("SELECT * FROM md_conflict WHERE resolved_at IS NULL ORDER BY id"):
            conflict = dict(record)
            memory = dict(conn.execute("SELECT * FROM memory WHERE mid=?", (record["mid"],)).fetchone())
            if is_slot(memory["slot"]):
                continue
            _paths(hub, memory)
            current = dict(conn.execute("SELECT * FROM current_version WHERE mid=?",
                                        (record["mid"],)).fetchone())
            current["tags"] = json.loads(current.pop("tags_json"))
            values, error = parse_conflict_snapshot(memory, conflict, conn=conn)
            diff = _diff(current, values, f"v{current['vid']}", "Markdown") if values else ""
            items.append(dict(id=record["id"], memory=memory, current=current, conflict=conflict,
                              base_vid=record["base_vid"], db_advanced=current["vid"] != record["db_vid"],
                              can_use_file=values is not None, file_fields=values, file_parse_error=error,
                              file_text=record["file_text"], diff=diff))
    return dict(items=items, pending=pending)


def _cloud_status(state):
    # 仅比较小清单中的父链。快进后本机可能尚未推送，以同步基准为准。
    snapshots = {m["snapshot_id"]: m for m in state["snapshots"]}
    base = state["base_snapshot_id"]
    known = _ancestors(snapshots, base, *(state["pending_merge_parents"] or []))
    candidates = set(state["remote_candidates"])
    remote = []
    for device, head in state["heads"].items():
        if device == state["device_id"]:
            continue
        sid = head["snapshot_id"]
        m = snapshots[sid]
        pending = sid in candidates
        branched = pending and (state["dirty"] or (base and base not in _ancestors(snapshots, sid)))
        remote.append(dict(head, needs_pull=pending, included=sid in known, diverged=bool(branched),
                           has_open_conflicts=m["has_open_conflicts"], schema_version=m["schema_version"],
                           compatible=snapshot_compatible(m, snapshots)))
    state["remote_heads"] = sorted(remote, key=lambda h: h["created_at"], reverse=True)
    return state


def _cloud_conflicts(cloud):
    from .ideas import is_slot

    def tip(raw):
        payload = json.loads(raw)
        memory, versions = payload["memory"], payload["versions"]
        version = versions[-1]
        return dict(mid=memory["mid"], scope=memory["scope"], slot=memory["slot"], kind=memory["kind"],
                    visibility=memory["visibility"], pinned=memory["pinned"], archived_at=memory["archived_at"],
                    vuid=version["vuid"], rev=version["rev"], actor=version["actor"],
                    title=version["title"], body=version["body"], tags=json.loads(version["tags_json"]),
                    importance=version["importance"], expires_at=version["expires_at"],
                    created_at=version["created_at"], origin_device=version["origin_device"])

    items = cloud.conflicts()["items"]
    for item in items:
        item["local"] = tip(item.pop("local_json"))
        item["remote"] = tip(item.pop("remote_json"))
        if any(is_slot(item[side]["slot"]) for side in ("local", "remote")):
            # 保留裁决入口及并发凭据，不把灵感原文放进普通冲突对照页。
            receipt = {k: item[k] for k in ("id", "current_vuid", "fingerprint") if k in item}
            item.clear()
            item.update(receipt, idea=True)
            continue
        item["diff"] = _diff(item["current"], item["local"], "当前主链" if item["db_advanced"] else "远端", "本地")
    return {"items": items}


def _cloud_request(hub, route, key=None, body=None):
    cloud = Cloud(hub)
    try:
        if route == "cloud_status":
            with hub.db.read_strict() as conn:
                return _cloud_status(cloud.status(connection=conn))
        if route == "cloud_conflicts":
            return _cloud_conflicts(cloud)
        if route == "cloud_history":
            from .cloud_history import history
            if body.keys() - {"snapshot_id", "mid", "limit", "offset"} or None in body.values():
                invalid("快照回看仅接受快照、记忆和分页参数")
            result = history(cloud, **body)
            result["total_matched"] = result.pop("total")
            return result
        if route == "cloud_restore":
            from .cloud_history import restore
            if body.keys() != {"snapshot_id", "mid", "vuid", "expected_vuid", "expected_meta", "expected_sha256", "confirm"}:
                invalid("请先对照旧版与当前内容，再明确确认取回")
            return restore(cloud, **body)
        if route == "cloud_config":
            if set(body) != {"cloud_dir"}:
                invalid("须提供 cloud_dir")
            path = Path(line(body["cloud_dir"], "cloud_dir", 4096))
            if not path.is_absolute() or path == Path(path.anchor) or path.is_reserved():
                invalid("请选择云盘中的专用子目录，使用绝对路径")
            return _cloud_status(cloud.config(path))
        if route == "cloud_push":
            if body:
                invalid("推送不接受额外参数")
            return cloud.push()
        if route == "cloud_pull":
            if (body.keys() - {"snapshot_id", "device_id", "confirm_checkpoint"}
                    or any(not is_uuid4(body[k]) for k in ("snapshot_id", "device_id") if k in body)
                    or "confirm_checkpoint" in body and (not isinstance(body["confirm_checkpoint"], str)
                        or not re.fullmatch("[0-9a-f]{64}", body["confirm_checkpoint"]))):
                invalid("请核对快照、设备和检查点确认凭据")
            return cloud.pull(**body)
        if route == "cloud_resolve":
            resolution = body.get("resolution")
            if resolution not in RESOLUTIONS or len(key) > 19:
                invalid("冲突 ID 或裁决方式无效")
            allowed = {"resolution", "fingerprint", "expected_vuid"}
            if "expected_vuid" in body and not is_uuid4(body["expected_vuid"]):
                invalid("expected_vuid 必须为 UUID4")
            if "fingerprint" in body and (not isinstance(body["fingerprint"], str)
                                          or not re.fullmatch("[0-9a-f]{64}", body["fingerprint"])):
                invalid("冲突指纹无效")
            if resolution == "merged":
                allowed.update(("title", "body", "tags", "primary_mid"))
                validate_body(body.get("body"))
                if "title" in body:
                    line(body["title"], "title", 512)
                if "tags" in body:
                    if not isinstance(body["tags"], list):
                        invalid("tags 必须是列表")
                    validate_tags(body["tags"])
                if "primary_mid" in body and (not isinstance(body["primary_mid"], str)
                                              or not re.fullmatch("[0-9a-f]{32}", body["primary_mid"])):
                    invalid("主记忆 ID 无效")
            if body.keys() - allowed:
                invalid("未知的裁决字段")
            return cloud.resolve(int(key), **body)
    except OSError as exc:
        raise HubError("CLOUD_IO_ERROR", "无法读写云盘或本地文件，请检查目录和访问权限") from exc
    raise HubError("NOT_FOUND", "未知云盘操作")


def _markdown_path(hub, mid):
    from .ideas import ordinary_sql
    if not re.fullmatch("[0-9a-f]{32}", mid):
        invalid("无效 mid")
    with hub.db.read_strict() as conn:
        row = conn.execute(f"SELECT mid, scope, kind FROM memory m WHERE mid=? AND {ordinary_sql('m')}",
                           (mid,)).fetchone()
    if row is None:
        raise HubError("NOT_FOUND", "记忆不存在")
    root = hub.root / "views"
    relative = relative_path(row)
    denied = HubError("FORBIDDEN", "仅允许打开 views 内未重定向的普通 Markdown 文件")
    if relative.anchor or ".." in relative.parts or relative.suffix.lower() != ".md":
        raise denied
    try:
        # 先逐级检查原路径，不能让 realpath 抹去重定向的证据。
        target = root / relative
        component = hub.root
        for part in (root.name, *relative.parts):
            component /= part
            info = component.lstat()
            expected = stat.S_ISREG if component == target else stat.S_ISDIR
            if (not expected(info.st_mode) or component.is_symlink() or os.path.isjunction(component)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or component == target and info.st_nlink != 1):
                raise denied
        base = Path(os.path.realpath(root, strict=True))
        resolved = Path(os.path.realpath(target, strict=True))
        if not resolved.is_relative_to(base) or resolved.suffix.lower() != ".md":
            raise denied
        return resolved
    except FileNotFoundError as exc:
        raise HubError("NOT_FOUND", "Markdown 文件不存在，请先同步视图") from exc
    except (OSError, ValueError) as exc:
        raise denied from exc


def _project_status(hub, body):
    if body.keys() - {"scope"}:
        invalid("状态查询只接受 scope")
    scope = line(body["scope"], "scope") if "scope" in body else None
    state = hub.local_state.project_snapshot()
    with hub.db.read_strict() as conn:
        if scope is not None:
            _require_project(conn, state, scope)
            names = [scope]
        else:
            names = sorted(s for s in _project_names(conn, state) if not is_reserved_scope(s))
        actors = project_actors(conn, scope)
    scopes = []
    for name in names:
        paths = []
        for path in state["paths_by_scope"].get(name, ()):
            online = normalize_workspace_path(path, paths=hub.runtime) is not None
            paths.append(dict(path=path, status="ok" if online else "missing",
                              display_path=display_workspace_path(path) if online else path))
        status = "missing" if any(p["status"] == "missing" for p in paths) else "ok" if paths else "unbound"
        scopes.append(dict(scope=name, status=status, paths=paths, actors=actors.get(name, [])))
    result = dict(scopes=scopes)
    if scope is not None:
        result["active_handoffs"] = hub.active_handoffs(scope)
    return result


def _rename_project(hub, scope, display_name):
    name = line(display_name, "display_name")
    device = hub.device_id
    state = hub.local_state.project_snapshot()
    with hub.db.write() as conn:
        _require_project(conn, state, scope)
        row = conn.execute("SELECT updated_at FROM scope_meta WHERE scope=?", (scope,)).fetchone()
        stamp = project_stamp({"_project_clock": row[0] if row else None})
        conn.execute("""
            INSERT INTO scope_meta(scope, display_name, updated_at, updated_device) VALUES(?,?,?,?)
            ON CONFLICT(scope) DO UPDATE SET display_name=excluded.display_name,
                updated_at=excluded.updated_at, updated_device=excluded.updated_device
        """, (scope, name, stamp, device))
    return dict(status="ok", scope=scope, display_name=name)


def _rebind_project(hub, scope, old_path, new_path):
    before = hub.local_state.project_snapshot()
    with hub.db.read_strict() as conn:
        name = conn.execute("SELECT display_name FROM scope_meta WHERE scope=?", (scope,)).fetchone()
        actors = project_actors(conn, scope).get(scope, [])
    result = hub.rebind_project(scope, old_path, new_path)
    after = hub.local_state.project_snapshot()
    return dict(result, former_name=(name and name[0]) or scope, actors=actors,
                old_paths=project_binding(before, scope)["paths"], new_paths=project_binding(after, scope)["paths"])


def _update_project(hub, body):
    scope = line(body.get("scope"), "scope")
    fields = body.keys() - {"scope"}
    switches = fields & {"pinned", "unbind", "unbind_all", "archive", "undo_archive", "restore"}
    if any(type(body[k]) is not bool for k in switches):
        invalid("项目开关必须为布尔值")
    if fields == {"display_name"}:
        return _rename_project(hub, scope, body["display_name"])
    if fields == {"pinned"}:
        return hub.update_project_prefs(scope, pinned=body["pinned"])
    if fields in ({"new_path"}, {"old_path", "new_path"}):
        if any(not isinstance(body[k], str) for k in fields):
            invalid("重绑路径必须是字符串")
        return _rebind_project(hub, scope, body.get("old_path"), body["new_path"])
    if fields == {"unbind", "old_path"} and body["unbind"]:
        return hub.rebind_project(scope, body["old_path"], None)
    if fields == {"unbind_all"} and body["unbind_all"]:
        return hub.unbind_project(scope)
    if fields == {"archive"} and body["archive"]:
        return hub.archive_project(scope)
    if fields == {"undo_archive", "expected_archived_at"} and body["undo_archive"]:
        return hub.undo_project_archive(scope, expected_archived_at=body["expected_archived_at"])
    if fields - {"archive_handoffs"} == {"restore", "expected_archived_at"} and body["restore"]:
        if "archive_handoffs" in body and not isinstance(body["archive_handoffs"], list):
            invalid("archive_handoffs 必须是列表")
        return hub.restore_project(scope, expected_archived_at=body["expected_archived_at"],
                                   archive_handoffs=body.get("archive_handoffs"))
    invalid("请明确指定一项项目更新操作")


def _remove_projects(hub, body):
    if body.keys() == {"scope"}:
        return hub.remove_project(body["scope"])
    if body.keys() != {"receipts"} or not isinstance(body["receipts"], list):
        invalid("移出须提供 scope 或批量创建凭证 receipts")
    for item in body["receipts"]:
        if not isinstance(item, dict) or item.keys() != {"scope", "workspace_path", "updated_at", "updated_device"}:
            invalid("创建凭证字段无效")
        for field in ("scope", "updated_at", "updated_device"):
            line(item[field], field)
        if item["workspace_path"] is not None:
            project_path_key(item["workspace_path"])
    results = []
    for item in body["receipts"]:
        try:
            result = hub.remove_project(item["scope"], receipt=item)
        except HubError as exc:
            result = dict(scope=item["scope"], status="skipped", code=exc.code, message=exc.message)
        except OSError:
            result = dict(scope=item["scope"], status="skipped", code="IO_ERROR", message="无法核验移出凭证")
        if result["status"] == "ok":
            result["status"] = "removed"
        results.append(result)
    return dict(results=results)


def _scan_roots(paths, values):
    if not isinstance(values, list):
        invalid("scan_roots 必须为目录列表")
    roots = list(dict.fromkeys(project_path_key(path) for path in values))
    for root in roots:
        paths.external(root)
    return roots


def _scan_root(root, found):
    count = 0
    report = dict(path=root, display_path=root, status="ok", truncated=False)
    try:
        validate_project_path(root)
        report["display_path"] = display_workspace_path(root)
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    if (entry.is_symlink() or os.path.isjunction(entry.path)
                            or not entry.is_dir(follow_symlinks=False)):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    if count == 500:
                        return dict(report, truncated=True)
                    path = project_path_key(entry.path)
                    found[path] = dict(path=path, display_path=os.path.join(report["display_path"], entry.name),
                                       name=entry.name, folder_name=entry.name, mtime=info.st_mtime)
                    count += 1
                except (OSError, HubError):
                    continue
    except (OSError, HubError):
        return dict(report, status="missing")
    return report


def _unbound_matches(hub, state):
    matches = {}
    with hub.db.read_strict() as conn:
        projects = _project_rows(hub, conn, state)
    for p in projects:
        if p["paths"] or p["archived_at"] or is_reserved_scope(p["scope"]):
            continue
        match = dict(scope=p["scope"], display_name=p["display_name"] or p["scope"],
                     memory_count=p["count"], active_handoff_count=p["active_handoff_count"],
                     reason="unbound_match")
        for name in {p[k].casefold() for k in ("display_name", "scope", "origin_dir_name") if p[k]}:
            matches.setdefault(name, []).append(match)
    return matches


def _scan_dirs(hub, body):
    if body.keys() - {"scan_roots"}:
        invalid("扫描只接受 scan_roots")
    state = hub.local_state.project_snapshot()
    roots = _scan_roots(hub.runtime, body.get("scan_roots", list(state["scan_roots"])))
    found = {}
    reports = [_scan_root(root, found) for root in roots]
    for path in state["ignored_dirs"]:
        found.pop(path, None)
    for paths in state["paths_by_scope"].values():
        for path in paths:
            found.pop(path, None)

    # 先按失联的具体旧路径匹配，只有找不到末级同名目录才回退到原目录名。
    names = {row["name"].casefold() for row in found.values()}
    matches = {}
    for scope, paths in state["paths_by_scope"].items():
        if is_reserved_scope(scope):
            continue
        origin = state["project_prefs"].get(scope, {}).get("origin_dir_name", "").casefold()
        for path in paths:
            name = Path(path).name.casefold()
            if name not in names:
                name = origin
            if name in names and not normalize_workspace_path(path, paths=hub.runtime):
                matches.setdefault(name, []).append(dict(scope=scope, old_path=path))

    unbound = _unbound_matches(hub, state)
    links, moved, untracked = [], [], []
    for row in sorted(found.values(), key=lambda r: (-r["mtime"], r["path"])):
        name = row["name"].casefold()
        candidates = matches.get(name)
        if name in unbound:
            links.append(dict(row, matches=unbound[name], ambiguous=len(unbound[name]) > 1))
        if candidates:
            moved.append(dict(row, candidates=candidates, ambiguous=len(candidates) > 1, selected=False))
        elif name not in unbound:
            untracked.append(row)
    return dict(roots=reports, link_candidates=links, moved_candidates=moved, untracked_dirs=untracked,
                ignored_display_paths={p: display_workspace_path(str(hub.runtime.external(p)))
                                       for p in state["ignored_dirs"]},
                ignored_dirs=list(state["ignored_dirs"]))


def _organize_batch(hub, action, items):
    if not isinstance(items, list):
        invalid("items 必须为列表")
    adding = action == "batch_add"
    linking = action == "link_existing"
    # 先校验整批结构和规范路径，不能让同批第一个项目抢占重复目标。
    targets = []
    for item in items:
        if not isinstance(item, dict):
            invalid("目录项必须为对象")
        if adding:
            if item.keys() - {"display_name"} != {"workspace_path"}:
                invalid("批量添加须指定 workspace_path，可选 display_name")
            if "display_name" in item:
                line(item["display_name"], "display_name")
            target = item["workspace_path"]
        elif linking:
            if item.keys() != {"scope", "new_path"} or not isinstance(item["new_path"], str):
                invalid("批量关联须指定 scope 和 new_path")
            line(item["scope"], "scope")
            target = item["new_path"]
        else:
            if item.keys() != {"scope", "old_path", "new_path"}:
                invalid("批量重绑须指定 scope、old_path 和 new_path")
            line(item["scope"], "scope")
            project_path_key(item["old_path"])
            target = item["new_path"]
        try:
            targets.append(project_path_key(target))
        except HubError:
            if not linking:
                raise
            targets.append(None)

    counts = Counter(targets)
    # 扫描结果可能已过时，旧客户端也不能从批量添加入口误建同名空项目。
    unbound = _unbound_matches(hub, hub.local_state.project_snapshot()) if adding else {}
    results, receipts = [], {}
    for item, target in zip(items, targets):
        result = dict(path=target, status="skipped")
        results.append(result)
        if not adding:
            scope = item["scope"].strip()
            result["scope"] = scope
        if target is None:
            result.update(code="INVALID_ARGUMENT", message="请选择有效的绝对目录，不能选择根目录")
            continue
        if counts[target] > 1:
            result.update(code="CONFLICT", message="同批目标路径重复")
            continue
        try:
            # 不信任上次扫描。先在锁外验证可访问性，服务层随后复核归属和落盘时的路径。
            validate_project_path(target, paths=hub.runtime)
            with os.scandir(target):
                pass
            if adding:
                if Path(target).name.casefold() in unbound:
                    raise HubError("CONFLICT", "已有同名项目未关联目录，请重新扫描后关联")
                name = item.get("display_name", Path(item["workspace_path"]).name)
                result.update(hub.create_project(name, target))
                continue
            if linking:
                if scope in hub.local_state.project_snapshot()["archived_scopes"]:
                    raise HubError("CONFLICT", "项目已归档，请先恢复使用")
                result.update(hub.rebind_project(scope, None, target))
                continue
            move = _rebind_project(hub, scope, item["old_path"], target)
            result["status"] = "ok"
            if scope not in receipts:
                receipts[scope] = {k: move[k] for k in ("scope", "former_name", "old_paths", "actors")}
            receipts[scope]["new_paths"] = move["new_paths"]
            if action == "rebind_and_archive":
                result["status"] = "pending"  # 已完成重绑，失败时只需补归档
                result.update(hub.update_project_prefs(scope, archived=True))
        except HubError as exc:
            result.update(code=exc.code, message=exc.message)
        except OSError:
            result.update(code="IO_ERROR", message="无法访问目录或更新本机状态")
    totals = Counter(r["status"] for r in results)
    data = dict(results=results, summary={k: totals[k] for k in ("ok", "skipped", "pending")})
    if receipts:
        data["receipt"] = dict(projects=list(receipts.values()))
    return data


def _organize(hub, body):
    action = body.get("action")
    if action == "save_scan_roots" and body.keys() == {"action", "scan_roots"}:
        roots = _scan_roots(hub.runtime, body["scan_roots"])
        hub.local_state.edit_projects(lambda state: state.update(scan_roots=roots))
        return dict(status="ok", scan_roots=roots)
    if action in ("ignore_dir", "unignore_dir") and body.keys() == {"action", "path"}:
        path = project_path_key(body["path"])
        hub.runtime.external(path)

        def edit(state):
            ignored = state["ignored_dirs"]
            if action == "ignore_dir" and path not in ignored:
                ignored.append(path)
            elif action == "unignore_dir" and path in ignored:
                ignored.remove(path)

        hub.local_state.edit_projects(edit)
        return dict(status="ok", path=path)
    if (action in ("batch_add", "link_existing", "rebind_only", "rebind_and_archive")
            and body.keys() == {"action", "items"}):
        return _organize_batch(hub, action, body["items"])
    invalid("目录整理操作或参数无效")


def _projects(hub, route, body):
    if route == "project_create":
        if body.keys() - {"workspace_path"} != {"display_name"}:
            invalid("须提供 display_name，可选 workspace_path")
        result = hub.create_project(**body)
        state = hub.local_state.project_snapshot()
        with hub.db.read_strict() as conn:
            result["project"] = next((p for p in _project_rows(hub, conn, state) if p["scope"] == result["scope"]), None)
        return result
    if route == "project_update":
        return _update_project(hub, body)
    if route == "project_remove":
        return _remove_projects(hub, body)
    if route == "project_status":
        return _project_status(hub, body)
    if route == "project_scan":
        return _scan_dirs(hub, body)
    if route == "project_organize":
        return _organize(hub, body)
    raise HubError("NOT_FOUND", "未知项目操作")


def _pick_directory(server, body):
    if body.keys() - {"initial_dir", "title"}:
        invalid("选择文件夹只接受 initial_dir 和 title")
    title = line(body.get("title", "选择文件夹"), "title")
    initial = body.get("initial_dir", "")
    if not isinstance(initial, str) or "\0" in initial:
        invalid("initial_dir 必须为有效路径字符串")
    path = server.directory_picker(initial_dir=initial or None, title=title)
    if path is None:
        return dict(cancelled=True, path=None)
    key = validate_project_path(path, paths=server.hub.runtime)
    display = display_workspace_path(path)
    return dict(cancelled=False, path=display, display_path=display, normalized_path=key)


_RELAY_DIRECTIONS = (
    dict(source="codex", reader="antigravity", label="Codex → Antigravity", hosts=["Codex 桌面", "Codex CLI"]),
    dict(source="antigravity", reader="codex", label="Antigravity → Codex", hosts=["Antigravity 桌面", "agy CLI"]),
)


def _query_int(args, name, default=None):
    value = args.pop(name, None)
    if value is None:
        return default
    if not re.fullmatch(r"[0-9]{1,9}", value):
        invalid("无效数字参数 " + name)
    return int(value)


def _archive_view(hub, args):
    from .archive import _activity_range, _chat_rows, _limit
    archive = hub.archive
    action = args.pop("action", "list")
    deleted = args.pop("include_deleted", "false")
    if deleted not in ("true", "false"):
        invalid("include_deleted 须为布尔值")
    include = deleted == "true"
    if action == "chapter":
        seq = _query_int(args, "chapter_seq")
        turn = _query_int(args, "around_turn")
        page = {key: _query_int(args, key) for key in ("offset", "text_offset", "max_bytes") if key in args}
        page["limit"] = _query_int(args, "limit", 50)
        page["revision"] = args.pop("revision", None)
        if args.keys() != {"cid"}:
            invalid("请指定档案编号")
        return archive.conversation_chapter(line(args["cid"], "cid"), seq, around_turn=turn,
                                            include_deleted=include, **page)
    limit = _limit(_query_int(args, "limit", 30))
    offset = _query_int(args, "offset", 0)
    if action == "recent" and args.keys() <= {"scope", "platform", "date_from", "date_to"} and not include and not offset:
        return archive.recent_chats(**args, include_unscoped=not args.get("scope"), limit=limit)
    if action not in ("list", "search") or args.keys() - {"q", "scope", "platform", "date_from", "date_to"}:
        invalid("未知档案查询或筛选条件")
    query = args.pop("q", "").strip()
    scope = args.get("scope")
    where, values = archive._filter(scope, args.get("platform"), include, include_unscoped=not scope or scope == "global")
    bounds = _activity_range(args.get("date_from"), args.get("date_to"))
    if query or action == "search":
        items = _archive_search_page(archive, query, where, values, bounds, limit, offset)
        return dict(items=items[:limit], has_more=len(items) > limit, grants=sorted(archive.grants()))
    items = []
    if archive.path.exists():
        with archive._read() as db:
            items = list(_chat_rows(db, where, values, bounds, limit=limit + 1, offset=offset))
    return dict(items=items[:limit], has_more=len(items) > limit, grants=sorted(archive.grants()))


def _archive_search_page(archive, query, where, values, bounds, limit, offset):
    from . import archive_index
    from .archive import _COLUMNS, _chapter_activity, _public

    query, terms, tri = archive_index.archive_queries(line(query, "query", 512))
    where, values = _chapter_activity(where, values, bounds)
    if not archive.path.exists():
        return []
    scores, hits = defaultdict(float), {}
    columns = "h.chid,c.scope,c.cwd,c.title_display"
    with archive._read() as db:
        for table, match in (("archive_fts_terms", terms), ("archive_fts_tri", tri)):
            if not match:
                continue
            rows = db.execute(f"""SELECT {columns} FROM {table}
                JOIN chapters h ON h.chid={table}.rowid JOIN conversations c ON c.cid=h.cid
                WHERE {table} MATCH ? AND {where}
                ORDER BY bm25({table}),h.started_at DESC,h.chid""", [match, *values])
            for rank, row in enumerate(rows, 1):
                scores[row["chid"]] += 1 / (60 + rank)
                hits[row["chid"]] = row
        # Web 分页不截断候选池。-1 使 SQLite LIMIT 不设上限。
        extra = columns + ",h.generated_by,h.keywords_json,h.summary"
        for rank, row in enumerate(archive_index.extra_hits(db, extra, where, values, query, -1), 1):
            scores.setdefault(row["chid"], 1 / (60 + rank))
            hits.setdefault(row["chid"], row)
        ranked = sorted(scores, key=scores.get, reverse=True)
        counts = Counter()

        def project_rank(chid):
            item = hits[chid]
            key = item["scope"] or item["cwd"] or re.sub(r"[\W\d_]+", "", item["title_display"].casefold())[:8]
            counts[key] += 1
            return counts[key]

        # 项目间轮取，完整排序后再切页。后续页沿用同一排序，避免候选池扩大导致重复。
        ranked.sort(key=project_rank)
        page = []
        for chid in ranked:
            row = db.execute(f"""SELECT {_COLUMNS},h.chid,h.seq AS chapter_seq,h.heading,
                h.start_seq,h.end_seq,h.started_at,h.ended_at,h.generated_by,h.keywords_json,h.summary
                FROM chapters h JOIN conversations c ON c.cid=h.cid WHERE h.chid=?""", (chid,)).fetchone()
            basis = archive_index.match_basis(db, row, query, bounds)
            if not basis:
                continue
            if offset:
                offset -= 1
                continue
            item = _public(row)
            for field in ("generated_by", "keywords_json", "summary"):
                del item[field]
            page.append(dict(item, score=scores[chid], **basis))
            if len(page) > limit:
                break
        return page


def _project_rules(hub, args):
    from .rules_writer import _read, _target
    scope = line(args.get("scope"), "scope")
    state = hub.local_state.project_snapshot()
    with hub.db.read_strict() as conn:
        _require_project(conn, state, scope)
    items = []
    for workspace in project_binding(state, scope)["paths"]:
        try:
            path = _target(hub, None, workspace)
            if hub.local_state.project_snapshot()["path_to_scope"].get(workspace) != scope:
                raise HubError("CONFLICT", "项目绑定已变化")
            text = _read(path).decode("utf-8-sig")
        except FileNotFoundError:
            continue
        except (HubError, OSError, UnicodeError):
            items.append(dict(workspace=workspace, status="unavailable"))
        else:
            items.append(dict(workspace=workspace, status="ok", text=text))
    return dict(items=items)


def _about_view(hub, args):
    from .about_me import build_about_me
    if args and (len(args) != 1 or not next(iter(args.values()))):
        invalid("请指定一个摘要来源")
    report = build_about_me(hub)
    if not args:
        return report
    key, value = next(iter(args.items()))
    if not any(ref.get(key) == value for section in report["sections"] for ref in section["sources"]):
        raise HubError("NOT_FOUND", "该来源已不在当前摘要中")
    if key == "cid":
        return hub.archive.conversation_chapter(value)
    return _timeline(hub, value)


def _scheduled_backup(hub):
    from .archive_backup import _root
    path = _backup_schedule(hub)
    if not path.exists():
        return
    with file_lock(path.with_suffix(".lock"), timeout=0):
        schedule = read_state(path) or {}
        if not schedule.get("enabled"):
            return
        stamp = now()
        if datetime.fromisoformat(stamp) - datetime.fromisoformat(schedule["checked"]) < timedelta(hours=1):
            return
        try:
            root = _root(hub, schedule["directory"])
            if not (root / "manifest.enc").is_file():
                raise OSError("备份目录离线或清单缺失")
            hub.backup_machine(str(root.parent))
        except (OSError, HubError, ValueError, KeyError, sqlite3.Error):
            schedule.update(failed=True)
        else:
            schedule.update(failed=False, last_success=stamp)
        save_state(path, dict(schedule, checked=stamp))


def _backup_status(hub, args):
    from . import archive_backup, retention
    pending = read_state(data_path(hub.db.directory, "pending_rebind.json"))
    configured = hub.local_state.read_readonly().get("cloud_dir")
    schedule = read_state(_backup_schedule(hub)) or {}
    directory = args.get("cloud_dir") or schedule.get("directory") or configured
    state = dict(configured=bool(directory), directory=directory, pending_rebind=pending,
                 automatic=schedule, legacy_directory=configured,
                 key_configured=False, backed_up=False, clock=0, retention=None)
    if directory:
        root = archive_backup._root(hub, directory)
        has_key = (root / "key_check.json").is_file()
        state.update(key_configured=has_key,
                     backed_up=(root / "manifest.enc").is_file(),
                     clock=archive_backup._high_water(hub, root)[1] if has_key else 0,
                     retention=retention.run(Cloud(hub)) if directory == configured else None)
    return state


def _confirmed(hub, body, *, required=True):
    if not hub._writable:
        raise HubError("FORBIDDEN", "当前服务为只读")
    if (required or "confirm" in body) and body.get("confirm") is not True:
        invalid("请确认本机操作")
    return {key: value for key, value in body.items() if key not in ("action", "confirm")}


def _external_available_scopes(hub):
    from .cloud import _aliases

    local = hub.local_state.project_snapshot()
    with hub.db.read_strict() as conn:
        names = _project_names(conn, local) - local["archived_scopes"] - _aliases(conn).keys()
    return ["global", *(name for name in sorted(names) if not is_reserved_scope(name)
                       and not PureWindowsPath(name).anchor and not redact_outbound_text(name)[1])]


def _external_overview(hub):
    # 不把内部绑定信息随管理台概览下发给浏览器。
    fields = {"agent_id", "display_name", "provider_family", "transport", "enabled", "account_label",
              "capabilities", "allowed_scopes", "approval_mode", "scope_state", "policy_version",
              "auth_generation", "ideas", "project_policies"}
    agents = {key: {k: v for k, v in agent.items() if k in fields}
              for key, agent in external_agent.get_agents(hub).items()}
    return dict(external_agents=agents,
                external_previews={key: external_agent.preview(hub, key) for key in agents},
                external_status=external_agent.coordinator_check(hub, advance_watermark=False, persist=False))


def _external_platform_write(server, body):
    hub = server.hub
    params = _confirmed(hub, body)
    action = body.get("action")
    if action == "configure" and "agent_id" in params and params.keys() <= {
            "agent_id", "enabled", "allowed_scopes", "account_label", "capabilities", "approval_mode",
            "ideas", "project_policies", "expected_generation"}:
        agent = external_agent.save_agent(hub, params.pop("agent_id"), params)
        if agent["agent_id"] == tunnel_manager.AGENT:
            server.tunnel.refresh()
        overview = _external_overview(hub)
        return dict(agent=overview["external_agents"][agent["agent_id"]],
                    preview=overview["external_previews"][agent["agent_id"]], **overview)
    if action == "preview" and params.keys() == {"agent_id"}:
        return external_agent.preview(hub, **params)
    if action == "prompt" and params.keys() == {"agent_id"}:
        return external_agent.build_access_prompt(hub, **params)
    if action == "check" and params.keys() <= {"agent_id"}:
        return external_agent.coordinator_check(hub, **params, advance_watermark=True, persist=True)
    if action == "dot_wrapper" and params == {"agent_id": "dot"}:
        return {"path": str(external_agent.write_dot_wrapper(hub))}
    invalid("未知外部助手操作或配置字段")


def _tunnel_write(server, body):
    params = _confirmed(server.hub, body)
    action = body.get("action")
    if action == "path" and params.keys() == {"path"}:
        return server.tunnel.set_path(**params)
    if action == "save_credentials" and params.keys() == {"tunnel_id", "runtime_key"}:
        return server.tunnel.save_credentials(**params)
    if action == "clear_credentials" and not params:
        return server.tunnel.clear_credentials()
    if action == "import_credentials" and not params:
        return server.tunnel.import_credentials()
    if action == "download" and not params:
        return server.tunnel.download()
    if action == "doctor" and not params:
        return server.tunnel.doctor()
    invalid("未知隧道操作或配置字段")


def _external_steward_write(server, body):
    hub = server.hub
    params = _confirmed(hub, body)
    action = body["action"]
    field = "entry_id" if action == "external_undo" else "proposal_id"
    identifier = params.get(field)
    if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
        invalid(f"{field} 必须是有效的外部提案标识")
    if action == "external_accept" and params.keys() == {"proposal_id", "proposal_rev"}:
        return external_agent.resolve_proposal(hub, "accept", **params)
    if action == "external_ignore" and params.keys() == {"proposal_id", "proposal_rev"}:
        return external_agent.resolve_proposal(hub, "ignore", **params)
    if action == "external_refine" and params.keys() == {"proposal_id"}:
        return external_agent.refine_proposal(hub, **params, executor=getattr(server, "steward_executor", None))
    if action == "external_undo" and params.keys() == {"entry_id"}:
        return external_agent.undo_proposal(hub, **params)
    invalid("未知外部提案操作或参数")


def _archive_write(hub, body):
    from .archive import _SURFACES
    archive = hub.archive
    action = body.get("action")
    args = _confirmed(hub, body, required=action != "sync")
    if action == "sync" and not args:
        report = archive.refresh()
        return dict(report, status="synced" if report["status"] == "ok" else report["status"])
    if action == "authorize" and args.keys() == {"platform", "enabled"}:
        if not isinstance(args["platform"], str) or args["platform"] not in _SURFACES or type(args["enabled"]) is not bool:
            invalid("请选择有效平台与采集开关")
        return archive.authorize(**args)
    if action == "import" and args.keys() == {"path"}:
        try:
            return archive.import_chatgpt_export(line(args["path"], "path", 4096))
        except (OSError, ValueError) as exc:
            raise HubError("INVALID_ARGUMENT", "无法读取 ChatGPT 导出包") from exc
    if action in ("exclude", "purge") and args.keys() == {"cid"}:
        cid = line(args["cid"], "cid")
        archive.conversation_chapter(cid, include_deleted=True)
        if action == "exclude":
            archive.record_tombstone("hidden_session", cid, reason="user")
        else:
            archive.purge_conversations(cid)
        return dict(status=action, cid=cid)
    invalid("未知档案操作或参数")


def _platform_write(hub, route, body):
    args = _confirmed(hub, body)
    action = body.get("action")
    if action == "undo" and args.keys() == {"op_id"}:
        return hub.undo_migration(args["op_id"])
    if route == "platform_matrix":
        if action == "toggle" and args.keys() == {"host_id", "server", "enabled"}:
            return hub.set_mcp_enabled(**args, authorized=True)
        if action == "sync" and args.keys() == {"source", "target", "servers"}:
            return hub.sync_mcp(**args, authorized=True)
    elif {"source", "target"} <= args.keys():
        if action in ("preview", "export") and args.keys() <= {"source", "target", "servers"}:
            return hub.migration_preview(**args)
        if (action == "apply" and "revision" in args and args.keys() <= {"source", "target", "revision", "servers"}):
            line(args["revision"], "revision")
            return hub.apply_migration(**args, authorized=True)
    invalid("未知平台操作或参数")


def _platform_roots(hub, body):
    args = _confirmed(hub, body)
    required = {"platform_id", "expected_path"}
    action = body.get("action")
    if not ((action == "set" and args.keys() == required | {"path"})
            or (action == "remove" and args.keys() == required)):
        invalid("请选择登记、修改或解除，并提供当前目录")
    host = platforms.validate_platform_id(args["platform_id"])
    if host not in platforms.PLATFORM_CAPABILITIES and host not in platforms._read(hub.root):
        invalid("平台尚未登记")
    expected = args["expected_path"]
    if expected is not None and not isinstance(expected, str):
        invalid("当前目录须为路径或 null")
    if action == "set":
        return prompts.set_host_root(hub.runtime, host, args["path"], expected_path=expected)
    return prompts.remove_host_root(hub.runtime, host, expected_path=expected)


def _backup_write(hub, body):
    from . import retention
    args = _confirmed(hub, body)
    action = body.get("action")
    cloud = Cloud(hub)
    if action == "pause_auto" and not args:
        path = _backup_schedule(hub)
        with file_lock(path.with_suffix(".lock")):
            save_state(path, dict(read_state(path) or {}, enabled=False))
        return dict(status="paused")
    if action in ("retention_enable", "retention_disable") and not args:
        if action == "retention_enable" and not retention.run(cloud)["verified_recovery"]:
            raise HubError("RETENTION_BLOCKED", "请先通过当前云盘的沙箱恢复演练")
        return retention.run(cloud, "configure" if action == "retention_enable" else "disable", confirm=True)
    if action == "rebind" and args.keys() == {"old_path", "workspace_path"}:
        path = data_path(hub.db.directory, "pending_rebind.json")
        old = line(args["old_path"], "old_path", 4096)
        workspace = str(validate_project_path(args["workspace_path"], paths=hub.runtime))
        with file_lock(path.with_suffix(".lock")):
            pending = read_state(path) or {}
            if not (scope := pending.get("path_to_scope", {}).get(old)):
                raise HubError("NOT_FOUND", "该旧目录没有待重绑的项目")
            current = hub.local_state.project_snapshot()
            if current["path_to_scope"].get(project_path_key(workspace)) != scope:
                _rebind_project(hub, scope, None, workspace)
            del pending["path_to_scope"][old]
            if not pending["path_to_scope"]:
                pending["status"] = "complete"
            save_state(path, pending)
        return dict(status=pending["status"], scope=scope, pending_rebind=pending)
    if action not in ("start_auto", "set_key", "backup", "verify", "restore"):
        invalid("未知换机备份操作")
    allowed = {"cloud_dir", "secret", "target_root"}
    if action in ("verify", "restore"):
        allowed.add("expected_clock")
    if args.keys() - allowed or ("target_root" in args) != (action == "restore"):
        invalid("换机备份参数无效")
    expected_clock = args.get("expected_clock", 0)
    if type(expected_clock) is not int or expected_clock < 0:
        invalid("expected_clock 必须为非负整数")
    default = (read_state(_backup_schedule(hub)) or {}).get("directory")
    directory = args.get("cloud_dir", default or hub.local_state.read_readonly().get("cloud_dir"))
    if not directory:
        raise HubError("NOT_CONFIGURED", "请先选择备份目录")
    directory = line(directory, "cloud_dir", 4096)
    secret = args.get("secret")
    if (secret is not None or action != "backup") and (
            not isinstance(secret, str) or not secret.strip() or len(secret.encode("utf-8")) > 1024):
        invalid("请输入换机口令或离线恢复码")
    try:
        if action == "start_auto":
            path = _backup_schedule(hub)
            with file_lock(path.with_suffix(".lock")):
                folder = cloud._directory(dict(cloud_dir=directory))
                report = hub.backup_machine(str(folder), secret)
                stamp = now()
                try:
                    save_state(path, dict(enabled=True, directory=str(folder), checked=stamp, last_success=stamp))
                except (OSError, HubError):
                    # 首次生成的离线恢复码只能返回一次。
                    report["schedule_error"] = True
                return report
        if action in ("backup", "set_key"):
            return hub.backup_machine(directory, secret)
        if action == "verify":
            return hub.verify_recovery(directory, secret, expected_clock=expected_clock)
        target = checked_path(hub.runtime.external(line(args["target_root"], "target_root", 4096)))
        return hub.restore_machine(directory, secret, target_root=target, expected_clock=expected_clock)
    except (OSError, ValueError, KeyError) as exc:
        raise HubError("INVALID_ARGUMENT", "换机备份操作失败，请核对恢复密钥、目录和备份完整性") from exc


def _steward_view(hub, args):
    from . import model_catalog, patrols, rules_writer, steward
    from .dreaming import Dreaming
    action = args.pop("action", None)
    if action == "recommend" and not args:
        return steward.recommend(hub)
    if action == "models" and "platform" in args and args.keys() <= {"platform", "source_identity"}:
        return model_catalog.discover(hub, **args)
    if action == "patrol_logs" and args.keys() <= {"task_id"}:
        return patrols.manage(hub, "logs", **args)
    if action == "title_history" and args.keys() == {"cid"}:
        cid = args["cid"]
        hub.archive.conversation_chapter(cid)
        with hub.archive._read() as db:
            row = db.execute("SELECT title_locked,title_display FROM conversations WHERE cid=?", (cid,)).fetchone()
            existing = db.execute("SELECT 1 FROM sqlite_schema WHERE name='title_history'").fetchone()
            items = [dict(row) for row in db.execute(
                "SELECT * FROM title_history WHERE cid=? ORDER BY id DESC", (cid,))] if existing else []
        title = row["title_display"] if row else None
        can_undo = bool(items and items[0]["action"] != "undo" and items[0]["title"] == title)
        return dict(items=items, locked=bool(row and row["title_locked"]), title=title, can_undo=can_undo)
    if action == "rule_preview" and args.keys() == {"op_id"}:
        for item in rules_writer.proposals(hub):
            if item["op_id"] == args["op_id"]:
                return item
        raise HubError("NOT_FOUND", "规则提案已处理或不存在")
    if action is not None or args:
        invalid("未知管家查询")
    data = steward.run(hub, "status")
    dreaming = data["builtin"]["dreaming"]
    dreaming["progress"] = Dreaming(hub).progress()
    if "pending" in dreaming["progress"]:
        dreaming["backlog"] = dreaming["progress"]["pending"]
    data.update(rule_policy=rules_writer.policy(hub), rule_proposals=rules_writer.proposals(hub),
                rule_journal=rules_writer.journal(hub)[:20], patrol_proposals=patrols.manage(hub, "list")["proposals"],
                external_proposals=[dict(item, review_reasons=external_agent.proposal_review_reasons(item))
                                    for item in external_agent.list_proposals(hub)],
                external_recent=external_agent.list_recent(hub)[:20])
    data["hosts"] = [{"id": k, "name": v["name"], "models": k in model_catalog.PLATFORMS}
                     for k, v in (platforms._HOST_DEFAULTS | platforms._read(hub.root)).items()]
    return data


def _skill_write(hub, route, key, body):
    from . import skills, steward

    if route == "skill_match":
        if body.keys() != {"scope", "task_family", "environment"} or not isinstance(body["environment"], dict):
            invalid("预览需要项目、任务族和环境")
        return dict(items=skills.preview(hub, **body))
    params = _confirmed(hub, body)
    if "action" in body:
        invalid("请使用指定的候选操作")
    if route == "skills":
        required = {"scope", "title", "task_family", "environment", "body", "sources", "generator"}
        if params.keys() - {"risk", "review_after"} != required:
            invalid("请检查项目、来源、任务族和候选内容")
        return steward.skill_candidate(hub, **params)
    if route == "skill_edit" and params.keys() == {"revision", "body"}:
        return skills.edit(hub, key, **params)
    if params.keys() == {"revision"}:
        if route == "skill_approve":
            return skills.approve(hub, key, confirm=True, **params)
        if route in ("skill_reject", "skill_withdraw"):
            return skills.dismiss(hub, key, action=route.removeprefix("skill_"), **params)
    invalid("只接受当前修订和操作所需字段")


def _write(server, route, key, body):
    if route in ("idea_save", "idea_manage"):
        return _write_idea(server.hub, route, body)
    if route == "skills" or route.startswith("skill_"):
        return _skill_write(server.hub, route, key, body)
    if route == "conversation_archive":
        return _archive_write(server.hub, body)
    if route in ("platform_matrix", "platform_migrate"):
        return _platform_write(server.hub, route, body)
    if route == "platform_connect":
        from .platform_sync import connect_platform
        params = _confirmed(server.hub, body)
        action = body.get("action")
        if ((action in ("preview", "verify") and params.keys() == {"host"})
                or (action == "apply" and params.keys() == {"host", "revision"})):
            return connect_platform(server.hub, platforms.validate_platform_id(params["host"]), action,
                                    revision=params.get("revision"), confirm=True)
        invalid("请先预览，再确认接入配置")
    if route == "platform_roots":
        return _platform_roots(server.hub, body)
    if route == "platform_external":
        return _external_platform_write(server, body)
    if route == "platform_tunnel":
        return _tunnel_write(server, body)
    if route == "tray_startup":
        params = _confirmed(server.hub, body)
        if body.get("action") != "set" or params.keys() != {"enabled"}:
            invalid("请指定开机自启状态")
        return server.tray_startup.set(**params)
    if route == "platform_probe":
        if "platform_id" not in body or body.keys() - {"platform_id", "refresh"}:
            invalid("请选择一个平台核验")
        refresh = body.get("refresh", False)
        if type(refresh) is not bool:
            invalid("refresh 须为布尔值")
        hub = server.hub
        report = hub.probe_platform(body["platform_id"], refresh=refresh)
        if report["cli"]["status"] == "available":
            from . import history_sources, steward
            platform = report["id"]
            if refresh and platform in history_sources.CLI_CACHE_PLATFORMS:
                history_sources.executable(hub.runtime, platform, refresh=True)
            steward.clear_platform_quota_errors(hub, platform)
        return report
    if route == "archive_backup":
        return _backup_write(server.hub, body)
    if route == "steward":
        from . import model_catalog, patrols, rules_writer, steward
        action = body.get("action")
        if not isinstance(action, str) or body.get("confirm") is not True:
            invalid("请确认管家操作")
        if action.startswith("external_"):
            return _external_steward_write(server, body)
        params = {k: v for k, v in body.items() if k not in ("action", "confirm")}
        hub = server.hub
        if action in ("dreaming_pause", "dreaming_resume", "dreaming_retry_failed") and not params:
            from .dreaming import Dreaming
            _confirmed(hub, body)
            dream = Dreaming(hub)
            if action == "dreaming_retry_failed":
                result = dream.retry_failed()
                steward.dreaming_result(hub)
                return result
            return dream.pause() if action == "dreaming_pause" else dream.resume()
        if action in ("title_lock", "title_undo"):
            from .title_patrol import TitlePatrol
            _confirmed(hub, body)
            if params.keys() != ({"cid", "locked"} if action == "title_lock" else {"cid", "expected_hid"}):
                invalid("请指定档案及操作，撤回须提供当前标题记录 expected_hid")
            if action == "title_undo" and params["expected_hid"] is None:
                invalid("expected_hid 必须为正整数")
            hub.archive.conversation_chapter(params["cid"])
            titles = TitlePatrol(hub)
            return titles.set_locked(**params) if action == "title_lock" else titles.undo(**params)
        if action == "enable_standard" and params.keys() == {"platform"}:
            return steward.enable_standard(hub, platform=params["platform"], confirm=True)
        if action == "configure_groups" and params and params.keys() <= {"builtin", "models"}:
            return steward.configure_groups(hub, **params)
        if (action == "discover" and "platform" in params
                and params.keys() <= {"platform", "custom_id", "refresh", "source_identity"}):
            return model_catalog.discover(hub, **params)
        if action == "probe_model" and "level" in params and params.keys() <= {"level", "refresh", "platform"}:
            return steward.probe_model(hub, **params)
        if action == "patrol_dismiss" and params.keys() == {"entry_id"}:
            return patrols.manage(hub, "dismiss", **params)
        if action in ("patrol_list", "patrol_logs", "patrol_delete", "patrol_run", "patrol_configure"):
            if params.keys() - {"task_id", "changes"}:
                invalid("巡查配置字段无效")
            return hub.patrol_manage(action.removeprefix("patrol_"), **params)
        if action == "rule_policy" and params.keys() == {"policy"}:
            return rules_writer.set_policy(hub, params["policy"])
        if action == "rule_journal" and not params:
            return dict(items=rules_writer.journal(hub))
        decisions = {"rule_confirm": rules_writer.confirm, "rule_reject": rules_writer.reject,
                     "rule_undo": rules_writer.undo}
        if action in decisions and params.keys() == {"op_id"}:
            return decisions[action](hub, params["op_id"])
        fields = {"configure": {"host", "scopes", "policy"}, "policy": {"policy"}, "disable": {"host"},
                  "idle": set(), "patrol": set(), "accept": {"entry_id", "proposal_rev"},
                  **dict.fromkeys(("ignore", "refine", "undo"), {"entry_id"})}
        if (not isinstance(action, str) or action not in fields
                or body.keys() != fields[action] | {"action", "confirm"} or body["confirm"] is not True):
            invalid("请确认整理操作与所选范围")
        if action == "undo":
            _confirmed(hub, body)
        result = steward.run(hub, executor=getattr(server, "steward_executor", None), **body)
        if action == "idle" and hub._writable:
            result["background"] = hub.steward_tick()
        return result
    if route == "pet_component":
        options = _confirmed(server.hub, body)
        action = body.get("action")
        if action == "install_local" and options.keys() in ({"path"}, {"path", "sha256"}):
            return server.manage_pet(action, path=options["path"], sha256_digest=options.get("sha256"))
        if action == "install_online" and options.keys() in (set(), {"version"}):
            return server.manage_pet(action, **options)
        if action in ("check", "uninstall") and not options:
            return server.manage_pet(action)
        invalid("桌宠组件操作或参数无效")
    if route == "pet":
        from addons.pet.web_api import write
        return write(server.hub.root, body)
    if route == "pick_directory":
        return _pick_directory(server, body)
    if route.startswith("rt_"):
        result = rt_api.write(server, "rt_create" if route == "rt_meetings" else route, key, body)
        if route == "rt_task_action" and body.get("action") == "copied":
            relay = server.roundtable.clipboard_relay
            if relay is not None and server.roundtable.is_leader:
                relay.select_copied(result["meeting_id"], (key, body.get("expected_epoch"),
                                    body.get("expected_attempt"), body.get("expected_rev")))
        return result
    hub = server.hub
    if route == "check_receipt":
        from .receipts import verify_version
        if body.keys() != {"request_id", "vuid"} or not is_uuid4(body["vuid"]):
            invalid("须同时提供请求编号和版本标识")
        with hub.db.read_strict() as conn:
            return verify_version(conn, line(body["request_id"], "request_id"), body["vuid"])
    if route in ("private_draft", "promote", "move-scope") and "body" in body:
        from .skills import forbid_export
        forbid_export(hub, body["body"])
    if route == "private_draft":
        fields = {"scope", "kind", "slot", "title", "body", "source", "request_id", "confirm"}
        if (body.keys() - {"force"} != fields or body["confirm"] is not True
                or "force" in body and (body["force"] is not True or body["kind"] not in ("fact", "pitfall"))):
            invalid("请在本机核对草稿、来源与去向后再保存")
        args = dict(scope=line(body["scope"], "scope"), title=body["title"], body=body["body"],
                    reason="本机核对来源：" + line(body["source"], "source"), actor="human",
                    request_id=line(body["request_id"], "request_id"), visibility="private")
        if body["kind"] == "handoff":
            return hub.handoff(task=line(body["slot"], "task"), **args)
        return hub.record(kind=body["kind"], slot=body["slot"] or None, force=body.get("force", False), **args)
    if route in ("relay_configure", "relay_refresh"):
        from .history import History
        if "scope" in body:
            line(body["scope"], "scope")
        if route == "relay_configure" and body.keys() - {"scope"} == {"enabled"}:
            return History(hub).configure(**body)
        if (route == "relay_refresh" and body.keys() == {"scope", "force"}
                and type(body["force"]) is bool):
            return History(hub).refresh(**body)
        invalid("请核对接力开关或核验范围")
    if route == "relay_check":
        from .history import History
        if (body.keys() - {"confirm"} != {"workspace_path", "source", "reader"} or body.get("confirm", True) is not True
                or not any(d["source"] == body["source"] and d["reader"] == body["reader"]
                           for d in _RELAY_DIRECTIONS)):
            invalid("请确认本次核对的项目与接力方向")
        result = History(hub).relay(workspace_path=line(body["workspace_path"], "workspace_path"),
                                    reader=body["reader"], source=body["source"])
        return dict(status=result["status"], checked=now())
    if route == "web_brief":
        if body.keys() - {"scope", "expected", "confirm"} != {"purpose", "recipient"}:
            invalid("请选择简报用途和接收平台")
        return web_brief(hub.db, **body)
    if route == "prepare_pack":
        return prepare_outbound(hub.db, body, custom=lambda: _read_ui_prefs(hub.root)["custom_prompts"],
                                desktop=lambda: _read_local(server, "inbox_scan", {}))
    if route.startswith("project_"):
        return _projects(hub, route, body)
    if route == "catalog_sources":
        if body.keys() - {"path", "api_url", "label", "mode"} != {"source_type"}:
            invalid("须指定来源类型、路径或本机 API 地址，可选 label 和目录授权 mode")
        return Catalog(hub.runtime).add_source(**body)
    if route in ("catalog_remove", "catalog_scan"):
        catalog = Catalog(hub.runtime, http_opener=server.catalog_http_opener)
        if route == "catalog_remove":
            if body or not is_uuid4(key):
                invalid("须指定有效的来源 ID，不接受额外参数")
            return catalog.remove_source(key)
        if body.keys() - {"source_id", "rebuild"}:
            invalid("扫描仅接受 source_id 与 rebuild")
        return catalog.scan(**body)
    if route == "catalog_open":
        if (body.keys() - {"id", "mode", "expected_source_id", "expected_version", "expected_path"} or "id" not in body
                or any(body[k] is None for k in ("expected_source_id", "expected_version", "expected_path") if k in body)):
            invalid("须指定资料 id，可选打开方式、来源、路径和旧版版本号")
        mode = body.get("mode", "file")
        refresh = []
        target = Catalog(hub.runtime).resolve_open_target(body["id"], mode=mode,
            expected_source_id=body.get("expected_source_id"), expected_path=body.get("expected_path"),
            on_stale=refresh.append)
        server.md_opener(target)
        if refresh and hub._writable:
            def update_index():
                with suppress(Exception), server.activity():
                    refresh[0]()

            with suppress(RuntimeError, OSError):
                threading.Thread(target=update_index, daemon=True, name="MemoBridge-catalog").start()
        return dict(id=body["id"], mode=mode, opened=True, path=str(target))
    if route == "ui_prefs":
        return _save_ui_prefs(hub.root, body)
    if route == "updates":
        action = body.get("action")
        fields = {"action"}
        if action == "check":
            if body.get("confirm") is True:
                fields.add("confirm")
        elif action in ("enable", "mcp_enable", "defer", "skip", "install", "install_local"):
            if body.get("confirm") is not True:
                invalid("请先确认版本检查操作")
            fields.add("confirm")
            if action in ("defer", "skip", "install"):
                fields.add("version")
            if action == "install_local":
                fields.add("path")
                if "sha256" in body:
                    if not isinstance(body["sha256"], str):
                        invalid("发布页 SHA-256 须为字符串")
                    fields.add("sha256")
        elif action in ("shown", "preflight"):
            fields.add("version")
        elif action not in ("disable", "mcp_disable", "auto", "welcome_seen"):
            invalid("不支持该版本检查操作")
        if body.keys() != fields:
            invalid("版本检查参数无效")
        return server.updates(**body)
    if route == "inbox_apply":
        if set(body) != {"moves"} or not isinstance(body["moves"], list):
            invalid("须提供 moves 移动确认列表")
        moves = body["moves"]
        for move in moves:
            if not isinstance(move, dict) or "desktop_dir" in move:
                invalid("移动条目须为对象，不能指定 desktop_dir")
            if move.get("confirmed") is True:
                confirmed_digest(move, required=True)
            stamp = move.get("expected_mtime_ns")
            if isinstance(stamp, str) and re.fullmatch("-?[0-9]{1,20}", stamp):
                move["expected_mtime_ns"] = int(stamp)
        return apply_inbox_moves(hub.runtime, moves, desktop_dir=server.desktop_dir)
    if route == "inbox_undo":
        if body.keys() - {"on_conflict"} != {"batch_id"}:
            invalid("须指定 batch_id，可选 on_conflict")
        return undo_inbox_batch(hub.runtime, body["batch_id"], desktop_dir=server.desktop_dir,
                                on_conflict=body.get("on_conflict", "error"))
    if route == "import_apply":
        from .importer import parse_import_payload
        from .skills import forbid_export

        # 导入逐条提交。先按同一解析规则核对整批，避免遇到试验条目前已经写入前缀。
        for item in parse_import_payload(body):
            if item.keys() & {"skill_id", "skill_revision", "revision_digest"}:
                invalid("技能试验对象不能导入正式记忆")
            if item.get("body") is not None:
                forbid_export(hub, item["body"])
        return hub.apply_import(body)
    if route in ("promote", "move-scope"):
        required = {"expected_vuid", "target_scope"}
        optional = {"kind", "slot", "title", "body", "tags", "importance", "pinned", "archive_source",
                    "request_id", "expected_visibility", "expected_meta"}
        if route == "move-scope":
            optional.update(("actor", "reason"))
        if body.keys() - optional != required or not is_uuid4(body["expected_vuid"]):
            invalid("须提供 UUID4 格式的 expected_vuid 和 target_scope，不接受其他未声明字段")
        if route == "move-scope":
            if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", body["expected_vuid"], re.I):
                invalid("expected_vuid 必须使用标准 UUID4 格式")
            if any(value is None for value in body.values()):
                invalid("调整范围的字段不能为 null")
            return hub.move_scope(key, **body)
        return hub.promote_memory(key, **body)
    if route == "airdrop":
        if "preview" in body:
            if body.keys() != {"preview", "target_dir"} or not isinstance(body["preview"], dict):
                invalid("预览引用不能与其他材料混用")
        elif body.keys() - {"target_dir", "scope", "preset", "playbooks"} - _PACK_FLAGS:
            invalid("未知的空投参数")
        target = line(body.pop("target_dir", None), "target_dir", 32768)
        if "scope" in body:
            body["scope"] = line(body["scope"], "scope")
        if "playbooks" in body and not isinstance(body["playbooks"], list):
            invalid("playbooks 必须为工作流列表")
        if any(type(body[name]) is not bool for name in _PACK_FLAGS & body.keys()):
            invalid("勾选项必须为布尔值")
        try:
            return hub.airdrop_brief(target, **body)
        except OSError as exc:
            raise HubError("IO_ERROR", "无法更新简报或 Git 排除规则，请检查目标目录和权限") from exc
    if route == "open-md":
        if body:
            invalid("打开 Markdown 不接受参数")
        server.md_opener(_markdown_path(hub, key))
        return dict(mid=key, opened=True)
    if route == "archive":
        if (body.keys() != {"archived", "expected_vuid", "expected_meta", "request_id"}
                or not body["request_id"] or not is_uuid4(body["expected_vuid"])
                or not isinstance(body["expected_meta"], str) or not body["expected_meta"]):
            invalid("归档或恢复须提供请求编号和当前正文、元数据修订，请刷新后重试")
        return hub.archive_memory(key, actor="user", **body)
    if route == "pin":
        if body.keys() != {"pinned"} or type(body["pinned"]) is not bool:
            invalid("pinned 必须为布尔值")
        return hub.set_pinned(key, body["pinned"])
    if route == "visibility":
        if set(body) - {"expected_vuid", "expected_meta"} != {"visibility"}:
            invalid("须提供 visibility 和有效的当前修订")
        return hub.set_visibility(key, **body)
    if route == "merge":
        if body.keys() - {"preview"} != {"source_scope", "target_scope"}:
            invalid("须提供 source_scope 和 target_scope，可选 preview")
        return hub.merge_scope(body["source_scope"], body["target_scope"], dry_run=body.get("preview", False))
    if route.startswith("cloud_"):
        return _cloud_request(hub, route, key, body)
    if route == "sync":
        if set(body) != {"check"} or type(body["check"]) is not bool:
            invalid("check 必须为布尔值")
        return hub.sync(check=body["check"])
    if route == "resolve":
        vid = body.get("expected_vid")
        if set(body) != {"expected_vid", "use"} or type(vid) is not int or vid <= 0:
            invalid("须提供 use 和正整数 expected_vid")
        return hub.resolve(int(key), body["use"], expected_vid=vid)
    if route == "platforms":
        if body.keys() - {"id", "name", "format", "category", "server_name", "agent", "notes"}:
            invalid("未知平台字段")
        return platforms.save_platform(body, root=hub.runtime)
    if route == "export":
        if body.keys() - {"format"} or ("format" in body and body["format"] not in platforms.FORMATS):
            invalid("导出格式无效")
        return platforms.export_platform(key, fmt=body.get("format"), root=hub.runtime)
    if body:
        invalid("操作不接受额外参数")
    if route == "reset":
        return platforms.reset_platform(key, root=hub.runtime)
    if route == "delete":
        return platforms.delete_platform(key, root=hub.runtime)
    raise HubError("NOT_FOUND", "未知操作")


def _deny_host(*args, **kwargs):
    raise HubError("FORBIDDEN", "隔离模式未提供对应的模拟宿主")


class _Server(ThreadingHTTPServer):
    def __init__(self, hub, port, auto_exit, idle_grace, startup_timeout, md_opener=None,
                 desktop_dir=None, catalog_http_opener=None, directory_picker=None,
                 adapter_factory=None, clipboard_relay_factory=None, desktop_host=False, steward_interval=None,
                 tunnel_options=None, tray_startup_options=None):
        # 只有进程内的受信调用方可以提供替身。隔离启动不能回退到系统 API 或自动席位。
        if hub.runtime.isolated:
            md_opener = md_opener or _deny_host
            directory_picker = directory_picker or _deny_host
            adapter_factory = adapter_factory or _deny_host
        elif clipboard_relay_factory is None:
            clipboard_relay_factory = ClipboardRelay
        self.tunnel = tunnel_manager.TunnelManager(hub, **(tunnel_options or {}))
        self.tray_startup = tunnel_manager.TrayStartup(hub.runtime, **(tray_startup_options or {}))
        super().__init__(("127.0.0.1", port), _Handler)
        self.hub = hub
        self.desktop_host = desktop_host
        self.update_pending = False
        self.update_progress = {}
        self.pet_progress = {}
        self.pet_latest = None
        self.pet_incompatible = None
        self.pet_restart = False
        self.pet_pending = False
        self.pet_warnings = []
        if hub._writable:
            from .pet_install import recover
            with suppress(HubError):
                self.pet_warnings = recover(hub.runtime)
        self.cleanup_message = ""
        self.cleanup_busy_sources = []
        self.startup_update_cleanup = False
        self.desktop_dir = desktop_dir
        self.catalog_http_opener = catalog_http_opener
        self.directory_picker = launcher.pick_directory if directory_picker is None else directory_picker
        self.md_opener = md_opener if md_opener is not None else lambda path: os.startfile(str(path))
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.token = self.launch_token = secrets.token_urlsafe(32)
        self.session_token = secrets.token_urlsafe(32)
        self.csrf_token = secrets.token_urlsafe(32)
        self.cookie_name = f"memhub_session_{self.server_port}"
        self.url = f"{self.origin}/?token={self.token}"
        self.auto_exit = auto_exit
        self.idle_grace = idle_grace
        self.condition = threading.Condition()
        self.stop_event = threading.Event()
        self.steward_stop = threading.Event()
        self.steward_thread = None
        if steward_interval is None and not hub.runtime.isolated and test_host() is None:
            steward_interval = 90
        self.steward_interval = steward_interval if hub._writable else None
        self.active_clients = self.active_writes = 0
        self.serving = False
        self.stopping = self.ever_connected = False
        self.idle_deadline = None
        self.startup_deadline = monotonic() + startup_timeout
        try:
            self.roundtable = RoundtableEngine(hub, RoundtableStore(hub.runtime), stop_event=self.stop_event,
                                               adapter_factory=adapter_factory,
                                               clipboard_relay_factory=clipboard_relay_factory)
            self.roundtable.start(wait_for_database=True)
        except Exception as exc:
            # 圆桌库独立，损坏或版本过新时禁止派发，核心管理台仍可使用。
            _log_failure("启动圆桌", exc)
            self.roundtable = None
        except BaseException:
            super().server_close()
            raise
        if auto_exit and not desktop_host:
            threading.Thread(target=self._monitor, daemon=True, name="MemHub-lifecycle").start()
        threading.Thread(target=self._refresh_relay, daemon=True, name="MemHub-relay").start()

    def _refresh_relay(self):
        from .history import History
        # 与手动核验共用来源隔离和退避逻辑。单个离线项目不阻断其他项目。
        with suppress(HubError, OSError, sqlite3.Error), self.activity():
            history = History(self.hub)
            for scope in self.hub.local_state.project_snapshot()["primary_workspace"]:
                if self.stopping:
                    break
                with suppress(HubError, OSError, sqlite3.Error):
                    history.refresh(scope=scope, force=False)

    def pet_status(self):
        from .updates import _version, progress_state
        result = pet_component_status(self.hub.root)
        with self.condition:
            result.update(progress=dict(progress_state(), **self.pet_progress),
                          latest_version=self.pet_latest, latest_incompatible=self.pet_incompatible,
                          warnings=list(self.pet_warnings))
            if self.pet_latest:
                result["update_available"] = _version(self.pet_latest) > _version(result["component_version"])
            if self.pet_restart:
                result["restart_required"] = True
        return result

    def manage_pet(self, action, **options):
        from . import pet_install, updates
        with self.condition:
            if self.pet_pending or self.update_pending:
                raise HubError("PET_BUSY", "桌宠组件正在变更中，请稍后重试。")
            self.pet_pending = True
            self.pet_progress = updates.progress_state()

        def progress(snapshot):
            with self.condition:
                self.pet_progress = snapshot

        try:
            result = pet_install.manage(self.hub.runtime, action, progress=progress, **options)
            with self.condition:
                if "latest_version" in result:
                    self.pet_latest = result["latest_version"]
                    self.pet_incompatible = result["latest_incompatible"]
                if result["changed"]:
                    self.pet_restart = result["restart_required"]
                    self.pet_start_error = None
                self.pet_warnings = result["warnings"]
            return self.pet_status()
        except HubError as exc:
            with self.condition:
                if action in ("check", "install_online"):
                    self.pet_latest = self.pet_incompatible = None
                if hasattr(exc, "restart_required"):
                    self.pet_restart = exc.restart_required
                    self.pet_warnings = exc.warnings
                self.pet_progress.update(stage="failed", error_code=exc.code, error_detail=exc.message, speed_bps=0)
            raise
        finally:
            with self.condition:
                self.pet_pending = False

    def updates(self, action="status", **options):
        from . import updates
        paths = self.hub.runtime
        if action in ("install", "install_local"):
            if not self.desktop_host:
                raise HubError("FORBIDDEN", "请通过 MemoBridge.exe 打开管理台后再更新")
            with self.condition:
                if self.update_pending or self.pet_pending:
                    raise HubError("CONFLICT", "正在下载或重启，请稍候")
                self.update_pending = True
                self.update_progress = updates.progress_state()
                self.update_progress["stage"] = "downloading" if action == "install" else "verifying"
            try:
                def progress(snapshot):
                    with self.condition:
                        self.update_progress.update(snapshot)

                if action == "install":
                    staged = updates.stage_update(paths, options["version"], progress=progress)
                else:
                    staged = updates.stage_local_update(paths, options["path"],
                                                        sha256_digest=options.get("sha256"), progress=progress)
                progress(dict(stage="switching", speed_bps=0, error_detail=None))
                # 只有桌面窗口能接收此行，在 Web 子进程的 Job Object 外启动更新器。
                try:
                    print(compact(staged), flush=True)
                except OSError as exc:
                    raise HubError("UPDATE_SWITCH", "无法通知桌面更新器切换版本，请重新打开管理台后重试。") from exc
            except HubError as exc:
                with self.condition:
                    self.update_progress.update(stage="failed", speed_bps=0, error_detail=exc.message, error_code=exc.code)
                    self.update_pending = False
                raise
            except Exception:
                with self.condition:
                    self.update_progress.update(stage="failed", speed_bps=0, error_detail="更新处理失败，请重新打开管理台后重试。")
                    self.update_pending = False
                raise
            return dict(restarting=True)
        report = updates.run(paths, action, **options)
        if action == "preflight":
            return report
        if (action == "auto" and report["mode"] == "desktop" and not self.update_pending
                and not self.startup_update_cleanup):
            # 关闭联网检查时仍维护本机目录。占用提示保留到下次巡检，普通 GET 不触发清理。
            try:
                self._cleanup_versions()
            except (OSError, HubError):
                self.cleanup_message = "旧版本目录暂未清理，将在下次空闲时重试。"
        with self.condition:
            progress = dict(updates.progress_state(), **self.update_progress)
        if not progress["stage"] and report.get("release"):
            progress.update({key: report["release"][key] for key in ("asset_url", "release_url")})
        phase = {"downloading": "download", "verifying": "verify", "extracting": "verify", "switching": "restart"}
        return dict(report, **progress, desktop_host=self.desktop_host, cleanup_message=self.cleanup_message,
                    cleanup_busy_sources=self.cleanup_busy_sources, update_phase=phase.get(progress["stage"]))

    def _cleanup_versions(self):
        from .updates import cleanup_versions
        result = cleanup_versions(self.hub.runtime)
        if not result.get("deferred"):
            self.cleanup_message = result["message"]
            self.cleanup_busy_sources = result.get("busy_sources", [])
        return result

    def serve_forever(self, poll_interval=0.1):
        with self.condition:
            self.serving = True
            if self.steward_interval and not self.stopping and self.steward_thread is None:
                self.steward_thread = threading.Thread(target=self._run_steward, daemon=True, name="MemoBridge-steward")
                self.steward_thread.start()
            self.condition.notify_all()
        self.tunnel.start()
        if self.desktop_host and self.auto_exit:
            # Window.cs 的启动命令已消费握手字节，宿主保留写端直到关窗。
            threading.Thread(target=self._watch_host, args=(sys.stdin.buffer,),
                             daemon=True, name="MemoBridge-host").start()
        try:
            super().serve_forever(poll_interval)
        finally:
            self.tunnel.close()
            self.steward_stop.set()

    def shutdown(self):
        self.tunnel.close()
        super().shutdown()

    def _run_steward(self):
        from . import steward
        while not self.steward_stop.wait(self.steward_interval):
            with suppress(HubError), self.activity():
                try:
                    _scheduled_backup(self.hub)
                except Exception as exc:
                    _log_failure("加密自动备份", exc)
                try:
                    self.hub.steward_tick(cancel_event=self.steward_stop)
                except Exception as exc:
                    _log_failure("后台管家节拍", exc)
                if not self.steward_stop.is_set():
                    try:
                        steward.run(self.hub, "idle", cancel_event=self.steward_stop)
                    except Exception as exc:
                        _log_failure("后台记忆巡检", exc)

    def _watch_host(self, stream):
        with suppress(OSError):
            while signal := stream.read(1):
                if signal == b"F":
                    with self.condition:
                        if self.update_progress.get("stage") == "switching":
                            self.update_progress.update(stage="failed", error_code="UPDATE_SWITCH",
                                                        error_detail="桌面更新器未能启动，无法切换版本。请重试。")
                            self.update_pending = False
        with self.condition:
            if self.stopping:
                return
            self._drain()
        self.shutdown()

    def _drain(self):
        self.stopping = True
        self.tunnel.close()
        self.steward_stop.set()
        if self.roundtable is not None:
            self.roundtable.request_stop()
        self.condition.notify_all()
        self.condition.wait_for(lambda: not self.active_writes)

    def _monitor(self):
        with self.condition:
            while not self.stopping:
                deadline = self.idle_deadline if self.ever_connected else self.startup_deadline
                if not self.serving or self.active_clients or self.active_writes or deadline is None:
                    self.condition.wait()
                elif (remaining := deadline - monotonic()) > 0:
                    self.condition.wait(remaining)
                else:
                    self._drain()
                    break
            else:
                return
        # shutdown 等待 serve_forever 返回，不得占用生命周期锁。
        self.shutdown()

    @contextmanager
    def activity(self, *, client=False):
        with self.condition:
            if self.stopping:
                raise HubError("STOPPING", "管理台正在关闭")
            if client:
                self.active_clients += 1
                self.ever_connected = True
                self.idle_deadline = None
            else:
                self.active_writes += 1
            self.condition.notify_all()
        try:
            yield
        finally:
            with self.condition:
                if client:
                    self.active_clients -= 1
                    if not self.active_clients:
                        self.idle_deadline = monotonic() + self.idle_grace
                else:
                    self.active_writes -= 1
                self.condition.notify_all()

    def server_close(self):
        with self.condition:
            self._drain()
        try:
            if self.steward_thread is not None:
                self.steward_thread.join()
            if self.roundtable is not None:
                self.roundtable.stop()
        finally:
            super().server_close()


_ROUTES = {
    "/api/pet": ("pet", "GET, POST"),
    "/api/pet/component": ("pet_component", "GET, POST"),
    "/api/pet/providers": ("pet_providers", "GET"),
    "/api/roundtable/appearance": ("rt_appearance", "GET, POST"),
    "/api/roundtable/seats": ("rt_seats", "GET"),
    "/api/roundtable/context": ("rt_context", "GET"),
    "/api/roundtable/seat-mode": ("rt_seat_mode", "POST"),
    "/api/roundtable/clipboard": ("rt_clipboard", "POST"),
    "/api/roundtable/meetings": ("rt_meetings", "GET, POST"),
    "/api/roundtable/poll": ("rt_poll", "GET"),
    "/api/roundtable/detail": ("rt_detail", "GET"),
    "/": ("index", "GET"),
    "/api/overview": ("overview", "GET"),
    "/api/config-diff": ("config_diff", "GET"),
    "/api/config-diff/brief": ("config_brief", "GET"),
    "/api/config-diff/slim": ("rule_slimming", "GET"),
    "/api/host-health": ("host_health", "GET"),
    "/api/pick-directory": ("pick_directory", "POST"),
    "/api/projects": ("project_create", "POST"),
    "/api/projects/update": ("project_update", "POST"),
    "/api/projects/remove": ("project_remove", "POST"),
    "/api/projects/status": ("project_status", "POST"),
    "/api/projects/scan-dirs": ("project_scan", "POST"),
    "/api/projects/organize": ("project_organize", "POST"),
    "/api/projects/rules": ("project_rules", "GET"),
    "/api/memories": ("memories", "GET"),
    "/api/ideas": ("idea_search", "GET"),
    "/api/ideas/save": ("idea_save", "POST"),
    "/api/ideas/manage": ("idea_manage", "POST"),
    "/api/catalog/sources": ("catalog_sources", "GET, POST"),
    "/api/catalog/search": ("catalog_search", "GET"),
    "/api/catalog/scan": ("catalog_scan", "POST"),
    "/api/catalog/open": ("catalog_open", "POST"),
    "/api/ui-prefs": ("ui_prefs", "GET, POST"),
    "/api/steward": ("steward", "GET, POST"),
    "/api/skills": ("skills", "GET, POST"),
    "/api/skills/match": ("skill_match", "POST"),
    "/api/archive": ("conversation_archive", "GET, POST"),
    "/api/about-me": ("about_me", "GET"),
    "/api/platforms/matrix": ("platform_matrix", "GET, POST"),
    "/api/platforms/overview": ("platform_overview", "GET"),
    "/api/platforms/external": ("platform_external", "POST"),
    "/api/platforms/tunnel": ("platform_tunnel", "GET, POST"),
    "/api/settings/tray-startup": ("tray_startup", "GET, POST"),
    "/api/platforms/connect": ("platform_connect", "POST"),
    "/api/platforms/roots": ("platform_roots", "POST"),
    "/api/platforms/probe": ("platform_probe", "POST"),
    "/api/platforms/migrate": ("platform_migrate", "GET, POST"),
    "/api/archive-backup": ("archive_backup", "GET, POST"),
    "/api/updates": ("updates", "GET, POST"),
    "/api/inbox/scan": ("inbox_scan", "GET"),
    "/api/inbox/history": ("inbox_history", "GET"),
    "/api/inbox/apply": ("inbox_apply", "POST"),
    "/api/inbox/undo": ("inbox_undo", "POST"),
    "/api/wakeup": ("wakeup", "GET"),
    "/api/context-pack": ("context_pack", "GET"),
    "/api/context-pack/prepare": ("prepare_pack", "POST"),
    "/api/private-draft": ("private_draft", "POST"),
    "/api/check-receipt": ("check_receipt", "POST"),
    "/api/relay/status": ("relay_status", "GET"),
    "/api/relay/configure": ("relay_configure", "POST"),
    "/api/relay/refresh": ("relay_refresh", "POST"),
    "/api/relay-check": ("relay_check", "POST"),
    "/api/web-brief": ("web_brief", "POST"),
    "/api/user-card": ("user_card", "GET"),
    "/api/portfolio": ("portfolio", "GET"),
    "/api/export/distill": ("distill", "GET"),
    "/api/import/preview": ("import_preview", "POST"),
    "/api/import/apply": ("import_apply", "POST"),
    "/api/brief/airdrop": ("airdrop", "POST"),
    "/api/scopes/merge": ("merge", "POST"),
    "/api/conflicts": ("conflicts", "GET"),
    "/api/lifecycle": ("lifecycle", "GET"),
    "/api/platforms": ("platforms", "GET, POST"),
    "/api/sync": ("sync", "POST"),
    "/api/cloud/status": ("cloud_status", "GET"),
    "/api/cloud/conflicts": ("cloud_conflicts", "GET"),
    "/api/cloud/history": ("cloud_history", "POST"),
    "/api/cloud/history/restore": ("cloud_restore", "POST"),
    "/api/cloud/config": ("cloud_config", "POST"),
    "/api/cloud/push": ("cloud_push", "POST"),
    "/api/cloud/pull": ("cloud_pull", "POST"),
}
_DYNAMIC = (
    (r"/api/ideas/([0-9a-f]{32})", "idea_detail", "GET"),
    (r"/api/skills/([0-9a-f]{32})", "skill_detail", "GET"),
    (r"/api/skills/([0-9a-f]{32})/preview", "skill_preview", "GET"),
    *((r"/api/skills/([0-9a-f]{32})/" + action, "skill_" + action, "POST")
      for action in ("edit", "reject", "withdraw", "approve")),
    (r"/api/pet/(.+)", "pet_resource", "GET"),
    (r"/api/roundtable/meetings/([0-9a-f]{32})/ingest", "rt_ingest", "POST"),
    (r"/api/roundtable/meetings/([0-9a-f]{32})/interject", "rt_interject", "POST"),
    (r"/api/roundtable/meetings/([0-9a-f]{32})/action", "rt_action", "POST"),
    (r"/api/roundtable/tasks/(T[0-9a-f]{32})/action", "rt_task_action", "POST"),
    (r"/api/catalog/sources/([^/]+)", "catalog_remove", "DELETE"),
    (r"/api/cloud/conflicts/([0-9]+)/resolve", "cloud_resolve", "POST"),
    (r"/api/memories/([^/]+)/timeline", "timeline", "GET"),
    (r"/api/memories/([^/]+)/promote", "promote", "POST"),
    (r"/api/memories/([^/]+)/move-scope", "move-scope", "POST"),
    (r"/api/memories/([^/]+)/archive", "archive", "POST"),
    (r"/api/memories/([^/]+)/pin", "pin", "POST"),
    (r"/api/memories/([^/]+)/visibility", "visibility", "POST"),
    (r"/api/memories/([^/]+)/open-md", "open-md", "POST"),
    (r"/api/conflicts/([0-9]{1,19})/resolve", "resolve", "POST"),
    (r"/api/platforms/([^/]+)/reset", "reset", "POST"),
    (r"/api/platforms/([^/]+)/export", "export", "POST"),
    (r"/api/platforms/([^/]+)", "delete", "DELETE"),
)


def _route(path):
    if path in _ROUTES:
        return (*_ROUTES[path], None)
    if path.startswith("/assets/") and path[8:] in _TYPES:
        return "asset", "GET", path[8:]
    for pattern, route, methods in _DYNAMIC:
        if match := re.fullmatch(pattern, path):
            return route, methods, match[1]
    raise HubError("NOT_FOUND", "路径不存在")


def _unique(pairs, *, repeated=None):
    result = {}
    for key, value in pairs:
        if key == repeated:
            result.setdefault(key, []).append(value)
            continue
        if key in result:
            invalid("参数不能重复")
        result[key] = value
    return result


def _matches(value, token):
    return value.isascii() and secrets.compare_digest(value, token)


def _forbidden():
    raise HubError("FORBIDDEN", "请求来源或会话无效，请通过启动地址打开管理台")


class _Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _send(self, status, body=b"", mime=None, headers=None):
        self.send_response(status)
        if mime:
            self.send_header("Content-Type", mime)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, status=200, headers=None):
        self._send(status, compact(data).encode(), "application/json; charset=utf-8", headers)

    def _authorize(self, writing):
        server = self.server
        cookies = self.headers.get_all("Cookie", [])
        if len(cookies) != 1:
            _forbidden()
        values = [part.strip().partition("=")[2] for part in cookies[0].split(";")
                  if part.strip().partition("=")[0] == server.cookie_name]
        if len(values) != 1 or not _matches(values[0], server.session_token):
            _forbidden()
        if writing:
            csrf = self.headers.get_all("X-MemHub-CSRF", [])
            if len(csrf) != 1 or not _matches(csrf[0], server.csrf_token):
                _forbidden()

    def _body(self, route):
        if "Transfer-Encoding" in self.headers:
            invalid("不支持 Transfer-Encoding")
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            raise HubError("LENGTH_REQUIRED", "缺少 Content-Length")
        if len(lengths) != 1 or not re.fullmatch("[0-9]+", lengths[0]):
            invalid("Content-Length 无效")
        digits = lengths[0].lstrip("0") or "0"
        limit = 256 if route in _IMPORT_ROUTES or route == "rt_ingest" else 64
        if len(digits) > 6 or int(digits) > limit * 1024:
            raise HubError("PAYLOAD_TOO_LARGE", f"请求体超过 {limit} KiB")
        size = int(digits)
        types = self.headers.get_all("Content-Type", [])
        if len(types) > 1:
            invalid("Content-Type 不能重复")
        if not size and not types and route in ("open-md", "catalog_remove"):
            return {}
        if not types or self.headers.get_content_type() != "application/json":
            raise HubError("UNSUPPORTED_MEDIA_TYPE", "仅接受 application/json")
        if not size and route in ("reset", "delete", "export", "open-md", "catalog_remove"):
            return {}
        raw = self.rfile.read(size)
        if len(raw) != size:
            invalid("请求体不完整")
        try:
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                              parse_constant=lambda _: invalid("非法 JSON 数值"))
            if route in _IMPORT_ROUTES and isinstance(body, dict) and set(body) == {"text"}:
                body = body["text"]
                if not isinstance(body, str):
                    invalid("text 必须为字符串")
            elif route not in _IMPORT_ROUTES and not isinstance(body, dict):
                invalid("请求体必须是 JSON 对象")
            compact(body).encode("utf-8")  # 拒绝孤立代理码点和溢出为无穷大的数值。
        except (ValueError, RecursionError):
            invalid("JSON 无效")
        return body

    def _lifecycle(self):
        server = self.server
        if not server.auto_exit:
            self._send(204)
            return
        with server.activity(client=True):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            ping = monotonic() + 15
            while not server.stop_event.is_set():
                if select.select([self.connection], [], [], 0.25)[0]:
                    if not self.connection.recv(1, socket.MSG_PEEK):
                        break
                    # SSE 为单向流，不接受后续管线请求。
                    break
                if monotonic() >= ping:
                    self.wfile.write(b": ping\n\n")
                    ping = monotonic() + 15

    def _get(self, route, key, args):
        server = self.server
        hub = server.hub
        if route == "index":
            page = (_ASSETS / "index.html").read_text("utf-8")
            page = page.replace("{{APP_MODE}}", "true" if server.auto_exit else "false")
            self._send(200, page.encode(), "text/html; charset=utf-8")
        elif route == "lifecycle":
            self._lifecycle()
        elif route == "pet_resource":
            from addons.pet.web_api import resource
            self._send(200, *resource(hub.root, key))
        else:
            if route.startswith("rt_"):
                data = rt_api.get(server, route, args)
            elif route == "overview":
                data = _overview(server)
            elif route == "memories":
                data = _memories(hub, args)
            elif route in ("idea_search", "idea_detail"):
                data = _read_ideas(hub, key, args)
            elif route in _LOCAL_PARAMS:
                data = _read_local(server, route, args)
            elif route in _READ_PARAMS:
                data = _read_pack(hub, route, args)
            elif route == "timeline":
                data = _timeline(hub, key)
            elif route == "conflicts":
                data = _conflicts(hub)
            elif route.startswith("cloud_"):
                data = _cloud_request(hub, route)
            elif route == "relay_status":
                from .history import History
                data = History(hub).status()
                data["source_labels"] = [d["hosts"][-1] for d in _RELAY_DIRECTIONS]
            elif route == "platforms":
                data = {"items": platforms.list_platforms(hub.runtime), "relay_directions": _RELAY_DIRECTIONS}
            elif route == "host_health":
                data = platforms.host_health(hub)
            elif route == "rule_slimming":
                from .prompt_drift import rule_slimming
                data = rule_slimming(hub, redact=_config_label)
            elif route == "steward":
                data = _steward_view(hub, args)
            elif route == "skills":
                from .skills import list_candidates
                data = dict(items=list_candidates(hub))
            elif route in ("skill_detail", "skill_preview"):
                from .skills import details
                data = details(hub, key)
                if route == "skill_preview":
                    data = {k: data[k] for k in ("revision", "content_hash", "status", "sources_valid",
                                                "summary", "receipts", "approval")}
            elif route == "conversation_archive":
                data = _archive_view(hub, args)
            elif route == "project_rules":
                data = _project_rules(hub, args)
            elif route == "about_me":
                data = _about_view(hub, args)
            elif route == "platform_matrix":
                data = hub.mcp_matrix()
            elif route == "platform_tunnel":
                data = server.tunnel.status()
            elif route == "tray_startup":
                data = server.tray_startup.status()
            elif route == "platform_overview":
                data = hub.platform_overview()
                data.update(relay_directions=_RELAY_DIRECTIONS, **_external_overview(hub),
                            external_available_scopes=_external_available_scopes(hub))
            elif route == "platform_migrate":
                if args.keys() != {"source", "target"}:
                    invalid("请选择迁移来源与目标")
                data = hub.migration_preview(**args)
            elif route == "archive_backup":
                data = _backup_status(hub, args)
            elif route == "ui_prefs":
                data = _read_ui_prefs(hub.root)
            elif route == "updates":
                data = server.updates()
            elif route in ("pet_component", "pet"):
                data = server.pet_status()
                if route == "pet" and data["installed"] and not data["restart_required"] and ensure_pet_importable():
                    from addons.pet.web_api import overview
                    data = dict(overview(hub.root), **data)
                    if getattr(server, "pet_start_error", None):
                        data["start_error"] = server.pet_start_error
            elif route == "pet_providers":
                from addons.pet.provider_runner import provider_catalog
                data = provider_catalog(hub.root)
            else:
                raise HubError("NOT_FOUND", "路径不存在")
            self._json({"ok": True, "data": data})

    def _dispatch(self):
        server = self.server
        origins = self.headers.get_all("Origin", [])
        writing = self.command in ("POST", "DELETE")
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0] not in (f"127.0.0.1:{server.server_port}", f"localhost:{server.server_port}"):
            _forbidden()
        if (writing or origins) and origins != ["http://" + hosts[0]]:
            _forbidden()
        path, _, query = self.path.partition("?")
        if not path.startswith("/") or "#" in self.path or self.headers.defects:
            invalid("请求格式无效")
        route, allow, key = _route(path)
        if self.command not in allow.split(", "):
            self.allow = allow
            raise HubError("METHOD_NOT_ALLOWED", "该路径不支持此方法")
        try:
            if re.search(r"%(?![a-fA-F0-9]{2})", query):
                invalid("查询参数编码无效")
            pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, errors="strict",
                              max_num_fields={"context_pack": 64, "conversation_archive": 9,
                                              "idea_search": 9}.get(route, 8))
            args = _unique(pairs, repeated="playbook" if route == "context_pack" else None)
        except ValueError:
            invalid("查询参数无效")
        if route == "index" and set(args) == {"token"}:
            if not _matches(args["token"], server.launch_token):
                _forbidden()
            cookie = f"{server.cookie_name}={server.session_token}; Path=/; HttpOnly; SameSite=Strict"
            self._send(303, headers={"Location": "/", "Set-Cookie": cookie})
            return
        if route == "asset":
            self._send(200, (_ASSETS / key).read_bytes(), _TYPES[key])
            return
        self._authorize(writing)
        if route.startswith("rt_") and server.roundtable is None:
            raise HubError("NOT_CONFIGURED", "圆桌启动失败，请检查圆桌库版本和完整性。核心记忆仍可使用。")
        if args and (writing or route not in ("memories", "rt_poll", "rt_meetings", "rt_detail", "rt_context")
                     and route not in _READ_PARAMS and route not in _LOCAL_PARAMS and route not in _V12_PARAMS):
            invalid("不支持额外查询参数")
        if route in _V12_PARAMS and args.keys() - _V12_PARAMS[route]:
            invalid("不支持的查询参数")
        if route in ("pet_providers", "pet_resource") or route == "pet" and writing:
            if server.pet_pending and writing:
                raise HubError("PET_BUSY", "桌宠组件正在变更中，请稍后重试。")
            if not ensure_pet_importable(resource=route == "pet_resource"):
                raise HubError("NOT_FOUND", "未安装桌宠组件。")
        if route == "import_preview":
            body = self._body(route)
            server.hub.local_state.read_readonly()
            self._json({"ok": True, "data": server.hub.preview_import(body)})
        elif writing:
            with server.activity():
                body = self._body(route)
                data = _write(server, route, key, body)
                if route == "import_apply":
                    # 每条建议独立提交。保留成功项，避免客户端因冲突重放整批。
                    errors = [r["error"] for r in data["results"] if not r["ok"]]
                    if errors:
                        error = next((e for e in errors if e["code"] == "INTERNAL_ERROR"), errors[0])
                        status = _STATUS.get(error["code"], 500)
                        self._json(dict(ok=False, data=data, error=dict(error, retryable=status == 503)), status)
                        return
                self._json({"ok": True, "data": data})
        else:
            self._get(route, key, args)

    def _handle(self):
        try:
            self._dispatch()
            return
        except HubError as exc:
            status = _STATUS.get(exc.code, 500)
            code, message = exc.code, exc.message
            if status == 500:
                _log_failure("管理台请求", exc)
            elif code in ("CLI_REVERIFY_REQUIRED", "CLI_ERROR", "UNAVAILABLE", "CANCELLED", "TIMEOUT"):
                message = diagnostic_error(exc)["message"]
        except (ConnectionError, TimeoutError):
            return
        except Exception as exc:
            _log_failure("管理台请求", exc)
            status = 500
        if status == 500:
            code, message = "INTERNAL_ERROR", "管理台处理请求失败"
        headers = {"Allow": self.allow} if status == 405 else None
        error = dict(code=code, message=message, retryable=status == 503 or code in
                     ("UPDATE_TIMEOUT", "UPDATE_CONNECTION"))
        try:
            self._json({"ok": False, "error": error}, status, headers)
            if self.close_connection and self.command in ("POST", "DELETE"):
                # 提前拒绝时请求体可能仍在路上。Windows 直接关闭会重置连接，冲掉已发出的错误响应。
                self.connection.shutdown(socket.SHUT_WR)
                deadline = monotonic() + 0.1
                for _ in range(16):  # 最多丢弃 256 KiB，不解析或执行请求。
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        break
                    self.connection.settimeout(remaining)
                    if not self.connection.recv(16384):
                        break
        except OSError:
            pass

    do_GET = do_POST = do_DELETE = _handle

    def send_error(self, code, message=None, explain=None):
        # 标准库对没有 do_* 的方法默认发送 HTML 501，统一交给路由生成 405 和 Allow。
        if code == 501:
            self._handle()
        else:
            super().send_error(code, message, explain)


def make_server(hub, port=0, *, auto_exit=False, idle_grace=3.0, startup_timeout=30.0, md_opener=None,
                desktop_dir=None, catalog_http_opener=None, directory_picker=None,
                adapter_factory=None, clipboard_relay_factory=None, desktop_host=False, steward_interval=None,
                tunnel_options=None, tray_startup_options=None):
    if type(port) is not int or not 0 <= port <= 65535:
        invalid("端口须在 0..65535")
    if not hub.db.path.is_file():
        raise HubError("NOT_FOUND", "请先执行 init")
    with hub.db.inspect_schema() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < SCHEMA_VERSION:
            raise HubError("NOT_FOUND", "请先执行 init 初始化或升级数据库")
        if version > SCHEMA_VERSION:
            invalid(f"数据库版本 {version} 高于当前支持的版本 {SCHEMA_VERSION}")
        from .db import _require_current
        _require_current(conn)
    return _Server(hub, port, auto_exit, idle_grace, startup_timeout, md_opener=md_opener,
                   desktop_host=desktop_host, steward_interval=steward_interval,
                   adapter_factory=adapter_factory, clipboard_relay_factory=clipboard_relay_factory,
                   desktop_dir=desktop_dir, catalog_http_opener=catalog_http_opener, directory_picker=directory_picker,
                   tunnel_options=tunnel_options, tray_startup_options=tray_startup_options)


def _start_pet_desktop(root):
    from addons.pet.desktop.manager import start_desktop
    from addons.pet.protocol import is_enabled, permission
    if is_enabled(root) and permission(root, "background"):
        start_desktop(root)


def _autostart(server, root, enabled=True):
    try:
        if server.startup_update_cleanup:
            # 新窗口可先通过健康检查。独立更新器释放锁并提交指针后，再移交桌宠。
            deadline = monotonic() + 70
            saw_pet = False
            while not server.stop_event.is_set():
                result = server._cleanup_versions()
                saw_pet |= result.get("pet_detected", False)
                if not result["deferred"] and not result.get("retry_pet"):
                    if not result["active"] or saw_pet or "unknown" in result.get("busy_sources", []):
                        return
                    break
                if monotonic() >= deadline or server.stop_event.wait(0.5):
                    return
        if enabled and ensure_pet_importable():
            _start_pet_desktop(root)
    except Exception:
        server.pet_start_error = "浮窗未能自动启动，请在办公区核对设置或手动重试。"
    finally:
        server.startup_update_cleanup = False


def serve(hub, port=0, *, open_browser=False, app_mode=False, idle_grace=3.0,
          startup_timeout=30.0, opener=None, autostart_pet=True, desktop_host=False):
    if not desktop_host and (open_browser or app_mode) and opener is None and hub.runtime.isolated:
        _deny_host()
    if app_mode and not desktop_host and opener is None and launcher.desktop_program(hub.runtime.install_root) is not None:
        return launcher.start_desktop(hub.runtime, port, autostart_pet)
    with make_server(hub, port, auto_exit=app_mode, idle_grace=idle_grace,
                     startup_timeout=startup_timeout, desktop_host=desktop_host) as server:
        if sys.stdout is not None:
            print(server.url, flush=True)
        if desktop_host:
            from .config import data_path
            print(data_path(hub.root, "cache", "WebView2"), flush=True)
        elif open_browser or app_mode:
            open_window = launcher.open_window if opener is None else opener
            result = open_window(server.url, app_mode=app_mode)
            if isinstance(result, dict) and result.get("opened") is False:
                raise HubError("IO_ERROR", "无法打开浏览器，请检查默认浏览器设置")
        from .config import desktop_root
        server.startup_update_cleanup = desktop_root(hub.runtime.install_root) is not None
        enabled = False
        if autostart_pet:
            try:
                if ensure_pet_importable():
                    from addons.pet.protocol import is_enabled, permission
                    enabled = is_enabled(hub.root) and permission(hub.root, "background")
            except Exception as exc:
                _log_failure("读取桌宠启动设置", exc)
                server.pet_start_error = "桌宠组件或配置异常，请在办公区检查。"
        if enabled or server.startup_update_cleanup:
            threading.Thread(target=_autostart, args=(server, hub.root, enabled), daemon=True).start()
        server.serve_forever()
