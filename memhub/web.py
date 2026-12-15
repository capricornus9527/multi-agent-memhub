"""仅监听本机的 MemHub 管理台。启动令牌只用于换取端口独立的会话。"""
from collections import Counter
from contextlib import contextmanager
import difflib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import stat
import sys
import threading
from time import monotonic
from urllib.parse import parse_qsl

from . import launcher, platforms, portable, prompts
from .catalog import Catalog
from .cloud import Cloud, RESOLUTIONS, _ancestors
from .db import SCHEMA_VERSION, file_lock
from .inbox import apply_inbox_moves, confirmed_digest, inbox_history, scan_desktop_inbox, undo_inbox_batch
from .local_state import project_binding, project_stamp
from .markdown import relative_path
from .models import HubError, compact, invalid, is_uuid4, line, now, validate_body, validate_tags
from .roundtable import web_api as rt_api
from .roundtable.clipboard_relay import ClipboardRelay
from .roundtable.engine import RoundtableEngine
from .roundtable.store import RoundtableStore
from .scope import display_workspace_path, is_reserved_scope, project_path_key, validate_project_path
from .service import _can_remove, _project_names, _removal_blockers, _require_project, project_actors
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
    "IDEMPOTENCY_CONFLICT": 409, "SYNC_PENDING": 409, "CONFLICT_PENDING": 409,
    "DIRTY_VIEWS": 409, "OPEN_CONFLICTS": 409, "CLOUD_CONFLICT_COPY": 409,
    "NOT_CONFIGURED": 409, "PUSH_PENDING": 409, "SCHEMA_MISMATCH": 409,
    "INVALID_STATE": 409, "INVALID_SNAPSHOT": 422, "CLOUD_SYNCING": 503, "CLOUD_IO_ERROR": 503,
}
_IMPORT_ROUTES = {"import_preview", "import_apply"}
_PACK_FLAGS = {"include_global", "include_user_card", "include_portfolio"}
_READ_PARAMS = {
    "wakeup": {"scope"},
    "context_pack": {"scope", "preset", "playbook"} | _PACK_FLAGS,
    "user_card": set(),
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


def _ui_prefs_defaults():
    return dict(theme="auto", custom_prompts=[], prompt_usage={}, hidden_prompts=[])


def _validate_ui_prefs(data):
    if not isinstance(data, dict) or data.keys() - {"theme", "custom_prompts", "prompt_usage", "hidden_prompts"}:
        invalid("界面偏好格式无效")
    theme = data.get("theme", "auto")
    if theme not in _UI_THEMES:
        invalid("theme 必须为 auto、light 或 dark")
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
    return dict(theme=theme, custom_prompts=cleaned_prompts, prompt_usage=cleaned_usage,
                hidden_prompts=list(dict.fromkeys(hidden)))


def _read_ui_prefs(root):
    path = root / "data" / "ui_prefs.json"
    if not path.is_file():
        return _ui_prefs_defaults()
    try:
        saved = json.loads(path.read_text("utf-8"))
        return _validate_ui_prefs(saved)
    except (OSError, ValueError, HubError):
        return _ui_prefs_defaults()


def _save_ui_prefs(root, body):
    cleaned = _validate_ui_prefs(body)
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / "ui_prefs.lock"
    target = data_dir / "ui_prefs.json"
    with file_lock(lock_path):
        platforms._atomic_write(target, compact(cleaned) + "\n", "utf-8")
    return cleaned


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


def _project_rows(conn, local):
    counts = {r["scope"]: r for r in conn.execute("""
        SELECT scope, count(*) AS count, sum(active) AS active_count,
               sum(active AND kind='handoff') AS active_handoff_count
        FROM (
            SELECT m.scope, m.kind, m.archived_at IS NULL AND
                   (v.expires_at IS NULL OR v.expires_at > ?) AS active
            FROM memory m JOIN current_version v USING(mid)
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


def _overview(server):
    hub = server.hub
    local = hub.local_state.project_snapshot()
    with hub.db.read_strict() as conn:
        actors = [r[0] for r in conn.execute("SELECT DISTINCT actor FROM current_version ORDER BY actor")]
        scopes = _project_rows(conn, local)
        kinds = dict(conn.execute("SELECT kind, count(*) FROM memory GROUP BY kind"))
        versions, conflicts, pending, sync_conflicts = conn.execute("""
            SELECT (SELECT count(*) FROM version),
                   (SELECT count(*) FROM md_conflict WHERE resolved_at IS NULL),
                   (SELECT count(*) FROM md_outbox),
                   (SELECT count(*) FROM sync_conflict WHERE resolved_at IS NULL)
        """).fetchone()
    active_handoffs = sum(s["active_handoff_count"] for s in scopes if s["archived_at"] is None)
    return dict(memories=sum(kinds.values()), versions=versions, scopes=scopes, kinds=kinds, actors=actors,
                conflicts=conflicts, pending=pending, views_dir=str(hub.root / "views"),
                open_sync_conflicts=sync_conflicts, active_handoff_count=active_handoffs,
                app_mode=server.auto_exit, csrf_token=server.csrf_token)


def _memories(hub, args):
    if args.keys() - {"scope", "kind", "query", "limit", "include_expired", "include_archived_scopes",
                      "actor", "status"}:
        invalid("未知筛选项")
    if "status" in args and "include_expired" in args:
        invalid("status 与 include_expired 不能同时使用")
    limit, expired = args.get("limit", "50"), args.get("include_expired", "0")
    if not re.fullmatch("[0-9]{1,3}", limit) or expired not in ("0", "1"):
        invalid("limit 须为 1..100，include_expired 须为 0 或 1")
    archived = args.get("include_archived_scopes")
    if archived not in (None, "0", "1", "false", "true"):
        invalid("include_archived_scopes 必须为 0、1、false 或 true")
    data = hub.browse(strict=True, scope=args.get("scope"), query=args.get("query", ""),
                      include_archived_scopes=None if archived is None else archived in ("1", "true"),
                      actor=args.get("actor"), status=args.get("status"),
                      kinds=[args["kind"]] if "kind" in args else None,
                      limit=int(limit), include_expired=expired == "1")
    for item in data["items"]:
        _paths(hub, item)
    return data


def _read_pack(hub, route, args):
    if args.keys() - _READ_PARAMS[route]:
        invalid("未知的查询参数")
    if route == "wakeup":
        return hub.wakeup_card(**args)
    # 唤醒卡在聚合时读取本机映射。其余出口只校验本机状态，不分配设备标识。
    hub.local_state.read_readonly()
    if route == "user_card":
        return hub.user_card()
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
    return hub.context_pack(**args)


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
    root = server.hub.root
    if route in ("config_diff", "config_brief"):
        return _config_diff(root, route, **args)
    if route == "catalog_sources":
        return Catalog(root).list_sources()
    if route == "catalog_search":
        return Catalog(root).search(args.pop("q", ""), **args)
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
    with hub.db.read_strict() as conn:
        pending = [dict(row) for row in conn.execute("""
            SELECT o.*, m.scope, m.kind, v.title FROM md_outbox o
            JOIN memory m USING(mid) JOIN version v ON v.vid=o.vid ORDER BY o.vid
        """)]
        items = []
        for record in conn.execute("SELECT * FROM md_conflict WHERE resolved_at IS NULL ORDER BY id"):
            conflict = dict(record)
            memory = dict(conn.execute("SELECT * FROM memory WHERE mid=?", (record["mid"],)).fetchone())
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
    remote = []
    for device, head in state["heads"].items():
        if device == state["device_id"]:
            continue
        sid = head["snapshot_id"]
        m = snapshots[sid]
        included = sid in known
        branched = not included and (state["dirty"] or (base and base not in _ancestors(snapshots, sid)))
        remote.append(dict(head, needs_pull=not included, diverged=bool(branched),
                           has_open_conflicts=m["has_open_conflicts"], schema_version=m["schema_version"],
                           compatible=m["schema_version"] == SCHEMA_VERSION))
    state["remote_heads"] = sorted(remote, key=lambda h: h["created_at"], reverse=True)
    return state


def _cloud_conflicts(cloud):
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
        item["diff"] = _diff(item["remote"], item["local"], "远端", "本地")
    return {"items": items}


def _cloud_request(hub, route, key=None, body=None):
    cloud = Cloud(hub)
    try:
        if route == "cloud_status":
            with hub.db.read_strict() as conn:
                return _cloud_status(cloud.status(connection=conn))
        if route == "cloud_conflicts":
            return _cloud_conflicts(cloud)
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
            if body.keys() - {"snapshot_id", "device_id"} or not all(is_uuid4(v) for v in body.values()):
                invalid("只接受有效的 snapshot_id 或 device_id")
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
    if not re.fullmatch("[0-9a-f]{32}", mid):
        invalid("无效 mid")
    with hub.db.read_strict() as conn:
        row = conn.execute("SELECT mid, scope, kind FROM memory WHERE mid=?", (mid,)).fetchone()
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
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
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
            online = os.path.isdir(path)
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


def _scan_roots(values):
    if not isinstance(values, list):
        invalid("scan_roots 必须为目录列表")
    return list(dict.fromkeys(project_path_key(path) for path in values))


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
        projects = _project_rows(conn, state)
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
    roots = _scan_roots(body.get("scan_roots", list(state["scan_roots"])))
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
            if name in names and not os.path.isdir(path):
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
                ignored_display_paths={p: display_workspace_path(p) for p in state["ignored_dirs"]},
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
            validate_project_path(target)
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
        roots = _scan_roots(body["scan_roots"])
        hub.local_state.edit_projects(lambda state: state.update(scan_roots=roots))
        return dict(status="ok", scan_roots=roots)
    if action in ("ignore_dir", "unignore_dir") and body.keys() == {"action", "path"}:
        path = project_path_key(body["path"])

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
            result["project"] = next((p for p in _project_rows(conn, state) if p["scope"] == result["scope"]), None)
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
    key = validate_project_path(path)
    display = display_workspace_path(path)
    return dict(cancelled=False, path=display, display_path=display, normalized_path=key)


def _write(server, route, key, body):
    if route == "pick_directory":
        return _pick_directory(server, body)
    if route.startswith("rt_"):
        return rt_api.write(server, "rt_create" if route == "rt_meetings" else route, key, body)
    hub = server.hub
    if route.startswith("project_"):
        return _projects(hub, route, body)
    if route == "catalog_sources":
        if body.keys() - {"path", "api_url", "label"} != {"source_type"}:
            invalid("须指定来源类型、路径或本机 API 地址，可选 label")
        return Catalog(hub.root).add_source(**body)
    if route in ("catalog_remove", "catalog_scan"):
        catalog = Catalog(hub.root, http_opener=server.catalog_http_opener)
        if route == "catalog_remove":
            if body or not is_uuid4(key):
                invalid("须指定有效的来源 ID，不接受额外参数")
            return catalog.remove_source(key)
        if body.keys() - {"source_id", "rebuild"}:
            invalid("扫描仅接受 source_id 与 rebuild")
        return catalog.scan(**body)
    if route == "catalog_open":
        if body.keys() - {"id", "mode"} or "id" not in body:
            invalid("须指定资料 id，可选 mode（file 或 folder）")
        mode = body.get("mode", "file")
        target = Catalog(hub.root).resolve_open_target(body["id"], mode=mode)
        server.md_opener(target)
        return dict(id=body["id"], mode=mode, opened=True, path=str(target))
    if route == "ui_prefs":
        return _save_ui_prefs(hub.root, body)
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
        return apply_inbox_moves(hub.root, moves, desktop_dir=server.desktop_dir)
    if route == "inbox_undo":
        if body.keys() - {"on_conflict"} != {"batch_id"}:
            invalid("须指定 batch_id，可选 on_conflict")
        return undo_inbox_batch(hub.root, body["batch_id"], desktop_dir=server.desktop_dir,
                                on_conflict=body.get("on_conflict", "error"))
    if route == "import_apply":
        return hub.apply_import(body)
    if route in ("promote", "move-scope"):
        required = {"expected_vuid", "target_scope"}
        optional = {"kind", "slot", "title", "body", "tags", "importance", "pinned", "archive_source"}
        if route == "move-scope":
            optional.update(("actor", "reason", "request_id"))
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
        if body.keys() - {"target_dir", "scope", "preset", "playbooks"} - _PACK_FLAGS:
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
    if route in ("archive", "pin"):
        field, setter = ("archived", hub.set_archived) if route == "archive" else ("pinned", hub.set_pinned)
        if set(body) != {field} or type(body[field]) is not bool:
            invalid(f"{field} 必须为布尔值")
        return setter(key, body[field])
    if route == "visibility":
        if set(body) != {"visibility"}:
            invalid("须提供 visibility")
        return hub.set_visibility(key, body["visibility"])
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
        return platforms.save_platform(body, root=hub.root)
    if route == "export":
        if body.keys() - {"format"} or ("format" in body and body["format"] not in platforms.FORMATS):
            invalid("导出格式无效")
        return platforms.export_platform(key, fmt=body.get("format"), root=hub.root)
    if body:
        invalid("操作不接受额外参数")
    if route == "reset":
        return platforms.reset_platform(key, root=hub.root)
    if route == "delete":
        return platforms.delete_platform(key, root=hub.root)
    raise HubError("NOT_FOUND", "未知操作")


class _Server(ThreadingHTTPServer):
    def __init__(self, hub, port, auto_exit, idle_grace, startup_timeout, md_opener=None,
                 desktop_dir=None, catalog_http_opener=None, directory_picker=None):
        super().__init__(("127.0.0.1", port), _Handler)
        self.hub = hub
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
        self.active_clients = self.active_writes = 0
        self.serving = False
        self.stopping = self.ever_connected = False
        self.idle_deadline = None
        self.startup_deadline = monotonic() + startup_timeout
        try:
            self.roundtable = RoundtableEngine(hub, RoundtableStore(hub.root), stop_event=self.stop_event,
                                               clipboard_relay_factory=ClipboardRelay)
            self.roundtable.start(wait_for_database=True)
        except BaseException:
            super().server_close()
            raise
        if auto_exit:
            threading.Thread(target=self._monitor, daemon=True, name="MemHub-lifecycle").start()

    def serve_forever(self, poll_interval=0.1):
        with self.condition:
            self.serving = True
            self.condition.notify_all()
        super().serve_forever(poll_interval)

    def _monitor(self):
        with self.condition:
            while not self.stopping:
                deadline = self.idle_deadline if self.ever_connected else self.startup_deadline
                if not self.serving or self.active_clients or self.active_writes or deadline is None:
                    self.condition.wait()
                elif (remaining := deadline - monotonic()) > 0:
                    self.condition.wait(remaining)
                else:
                    self.stopping = True
                    self.roundtable.request_stop()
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
            self.stopping = True
            self.roundtable.request_stop()
            self.condition.notify_all()
            self.condition.wait_for(lambda: not self.active_writes)
        try:
            self.roundtable.stop()
        finally:
            super().server_close()


_ROUTES = {
    "/api/roundtable/appearance": ("rt_appearance", "GET, POST"),
    "/api/roundtable/seats": ("rt_seats", "GET"),
    "/api/roundtable/seat-mode": ("rt_seat_mode", "POST"),
    "/api/roundtable/clipboard": ("rt_clipboard", "POST"),
    "/api/roundtable/meetings": ("rt_meetings", "GET, POST"),
    "/api/roundtable/poll": ("rt_poll", "GET"),
    "/api/roundtable/detail": ("rt_detail", "GET"),
    "/": ("index", "GET"),
    "/api/overview": ("overview", "GET"),
    "/api/config-diff": ("config_diff", "GET"),
    "/api/config-diff/brief": ("config_brief", "GET"),
    "/api/pick-directory": ("pick_directory", "POST"),
    "/api/projects": ("project_create", "POST"),
    "/api/projects/update": ("project_update", "POST"),
    "/api/projects/remove": ("project_remove", "POST"),
    "/api/projects/status": ("project_status", "POST"),
    "/api/projects/scan-dirs": ("project_scan", "POST"),
    "/api/projects/organize": ("project_organize", "POST"),
    "/api/memories": ("memories", "GET"),
    "/api/catalog/sources": ("catalog_sources", "GET, POST"),
    "/api/catalog/search": ("catalog_search", "GET"),
    "/api/catalog/scan": ("catalog_scan", "POST"),
    "/api/catalog/open": ("catalog_open", "POST"),
    "/api/ui-prefs": ("ui_prefs", "GET, POST"),
    "/api/inbox/scan": ("inbox_scan", "GET"),
    "/api/inbox/history": ("inbox_history", "GET"),
    "/api/inbox/apply": ("inbox_apply", "POST"),
    "/api/inbox/undo": ("inbox_undo", "POST"),
    "/api/wakeup": ("wakeup", "GET"),
    "/api/context-pack": ("context_pack", "GET"),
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
    "/api/cloud/config": ("cloud_config", "POST"),
    "/api/cloud/push": ("cloud_push", "POST"),
    "/api/cloud/pull": ("cloud_pull", "POST"),
}
_DYNAMIC = (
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
        else:
            if route.startswith("rt_"):
                data = rt_api.get(server, route, args)
            elif route == "overview":
                data = _overview(server)
            elif route == "memories":
                data = _memories(hub, args)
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
            elif route == "platforms":
                data = {"items": platforms.list_platforms(hub.root)}
            elif route == "ui_prefs":
                data = _read_ui_prefs(hub.root)
            else:
                raise HubError("NOT_FOUND", "路径不存在")
            self._json({"ok": True, "data": data})

    def _dispatch(self):
        server = self.server
        origins = self.headers.get_all("Origin", [])
        writing = self.command in ("POST", "DELETE")
        if self.headers.get_all("Host") != [f"127.0.0.1:{server.server_port}"]:
            _forbidden()
        if (writing or origins) and origins != [server.origin]:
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
                              max_num_fields=64 if route == "context_pack" else 8)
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
        if args and (writing or route not in ("memories", "rt_poll", "rt_meetings", "rt_detail")
                     and route not in _READ_PARAMS and route not in _LOCAL_PARAMS):
            invalid("不支持额外查询参数")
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
        except (ConnectionError, TimeoutError):
            return
        except Exception:
            status = 500
        if status == 500:
            code, message = "INTERNAL_ERROR", "管理台处理请求失败"
        headers = {"Allow": self.allow} if status == 405 else None
        error = dict(code=code, message=message, retryable=status == 503)
        try:
            self._json({"ok": False, "error": error}, status, headers)
        except (ConnectionError, TimeoutError):
            pass

    do_GET = do_POST = do_DELETE = _handle

    def send_error(self, code, message=None, explain=None):
        # 标准库对没有 do_* 的方法默认发送 HTML 501，统一交给路由生成 405 和 Allow。
        if code == 501:
            self._handle()
        else:
            super().send_error(code, message, explain)


def make_server(hub, port=0, *, auto_exit=False, idle_grace=3.0, startup_timeout=30.0, md_opener=None,
                desktop_dir=None, catalog_http_opener=None, directory_picker=None):
    if type(port) is not int or not 0 <= port <= 65535:
        invalid("端口须在 0..65535")
    if not hub.db.path.is_file():
        raise HubError("NOT_FOUND", "请先执行 init")
    with hub.db.read_strict() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < SCHEMA_VERSION:
            raise HubError("NOT_FOUND", "请先执行 init 初始化或升级数据库")
        if version > SCHEMA_VERSION:
            invalid(f"数据库版本 {version} 高于当前支持的版本 {SCHEMA_VERSION}")
    return _Server(hub, port, auto_exit, idle_grace, startup_timeout, md_opener=md_opener,
                   desktop_dir=desktop_dir, catalog_http_opener=catalog_http_opener, directory_picker=directory_picker)


def serve(hub, port=0, *, open_browser=False, app_mode=False, idle_grace=3.0,
          startup_timeout=30.0, opener=None):
    with make_server(hub, port, auto_exit=app_mode, idle_grace=idle_grace,
                     startup_timeout=startup_timeout) as server:
        if sys.stdout is not None:
            print(server.url, flush=True)
        if open_browser or app_mode:
            result = (opener or launcher.open_window)(server.url, app_mode=app_mode)
            if isinstance(result, dict) and result.get("opened") is False:
                raise HubError("IO_ERROR", "无法打开浏览器，请检查默认浏览器设置")
        server.serve_forever()
