"""平台授权后的只读枚举。调用方只在完整消费且正常退出后确认缺失。"""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from . import history_sources
from .config import checked_path, test_host
from .models import HubError, compact, invalid, line


def _unavailable():
    raise HubError("NOT_CONFIGURED", "档案来源不可达、身份变化或枚举不完整")


def _id(value):
    if not isinstance(value, str) or not value.strip():
        _unavailable()
    return value


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(filter(None, (_text(v) for v in value)))
    if isinstance(value, dict) and value.get("type") in (None, "text", "input_text", "output_text"):
        return _text(value.get("text"))
    return ""


def _message(turns, role, content, timestamp):
    if role in ("user", "assistant", "outline") and (text := _text(content)):
        turns.append(dict(role=role, text=text, created_at=timestamp))
        return True
    return False


def _record(key, turns, *, title=None, cwd=None, created=None, updated=None, model=None,
            origin="user", archived=False, **meta):
    if any(v is not None and not isinstance(v, str) for v in (title, cwd, model)):
        _unavailable()
    return dict(external_id=_id(key), cwd=cwd or None, origin_kind=origin, title_raw=title or "",
                created_at=created or (turns[0]["created_at"] if turns else None),
                updated_at=updated or (turns[-1]["created_at"] if turns else None) or created,
                model_observed=model or None, meta_json=meta, turns=turns,
                status="archived" if archived else "active")


def _pages(client, method, *, check=lambda: None, **params):
    cursors = set()
    while True:
        check()
        result = client._call(method, params.copy())
        if (not isinstance(result, dict) or not isinstance(result.get("data"), list)
                or result.get("threadId", params.get("threadId")) != params.get("threadId")):
            _unavailable()
        for row in result["data"]:
            check()
            if not isinstance(row, dict):
                _unavailable()
            yield row
        cursor = result.get("nextCursor")
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            _unavailable()
        cursors.add(cursor)
        params["cursor"] = cursor


def _codex_origin(row):
    source = row.get("source")
    if isinstance(source, dict):
        source = next(iter(source), "unknown")
    source = str(source or "").casefold()
    originator = str(row.get("originator") or "").casefold()
    if row.get("parentThreadId") or source.startswith("subagent") or "subagent" in originator:
        return "subagent"
    if (row.get("ephemeral") or source in ("exec", "mcp", "codex_mcp")
            or any(tag in originator for tag in ("mcp", "memhub", "memobridge", "exec", "automation",
                                                 "steward", "patrol", "machine", "roundtable"))):
        return "machine"
    if not source and not originator:
        return "unknown"
    if source and source not in ("cli", "vscode", "appserver", "app_server", "desktop", "user"):
        return "unknown"
    return "user"


def collect_codex(client, *, check=lambda: None):
    """归档和未归档各有游标，移动中重复的会话不能构成完整枚举。"""
    seen = set()
    kinds = ["cli", "vscode", "appServer", "exec", "subAgent", "subAgentReview",
             "subAgentCompact", "subAgentThreadSpawn", "subAgentOther", "unknown"]
    for archived in (False, True):
        for row in _pages(client, "thread/list", modelProviders=[], currentAccountOnly=True,
                          sourceKinds=kinds, archived=archived, limit=64, check=check):
            key = _id(row.get("id"))
            if key in seen:
                _unavailable()
            seen.add(key)
            turns = []
            for entry in _pages(client, "thread/items/list", threadId=key, sortDirection="desc", limit=32, check=check):
                item = entry.get("item", entry)
                if not isinstance(item, dict):
                    _unavailable()
                role = {"userMessage": "user", "agentMessage": "assistant"}.get(item.get("type"))
                timestamp = item.get("createdAt") or entry.get("createdAt") or entry.get("timestamp")
                _message(turns, role, item.get("text") if role == "assistant" else item.get("content"), timestamp)
            turns.reverse()
            yield _record(key, turns, title=row.get("name") or (row.get("preview") or "")[:256],
                          cwd=row.get("cwd"), created=row.get("createdAt"), updated=row.get("updatedAt"),
                          model=row.get("model"), origin=_codex_origin(row), archived=archived,
                          parentThreadId=row.get("parentThreadId"), ephemeral=bool(row.get("ephemeral")),
                          originator=row.get("originator"))


def _workspace(raw):
    if isinstance(raw, str) and raw.startswith("["):
        raw = json.loads(raw)
    if isinstance(raw, list):
        # 多工作区不能把原文自动指派给其中某一个项目。
        raw = raw[0] if len(raw) == 1 else None
    if not isinstance(raw, str) or not raw:
        return None
    path = history_sources._workspace(raw.removeprefix("file://"), False)
    return str(path) if path else None


def _conversation_id(row):
    return _id(row.get("conversation_id") or row.get("id") or row.get("trajectory_id"))


def collect_antigravity(db_path, *, check=lambda: None):
    db = checked_path(db_path)
    uri = db.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        def progress():
            try:
                check()
            except HubError:
                return 1
            return 0

        conn.set_progress_handler(progress, 1000)
        sessions = {}
        for row in conn.execute("SELECT * FROM conversation_summaries"):
            check()
            row = dict(row)
            key = _conversation_id(row)
            if key in sessions:
                _unavailable()
            child = row.get("parent_conversation_id") or int(row.get("nesting_depth") or 0) > 0
            sessions[key] = _record(
                key, [], cwd=_workspace(row.get("workspace_uris") or row.get("cwd")),
                title=row.get("title") or row.get("summary"),
                created=row.get("created_at") or row.get("creation_time") or row.get("create_time"),
                updated=row.get("last_user_input_time") or row.get("updated_at") or row.get("last_modified_time"),
                origin="subagent" if child else "user", model=row.get("model"),
                archived=row.get("archived") in (True, "1"), not_fully_idle=bool(row.get("not_fully_idle")))
        for raw in conn.execute("SELECT * FROM conversations_fts ORDER BY CAST(chunk_index AS INTEGER)"):
            check()
            chunk = dict(raw)
            key = _conversation_id(chunk)
            if key not in sessions:
                sessions[key] = _record(key, [], origin="unknown", title=chunk.get("title"))
            row = sessions[key]
            if chunk["archived"] in (True, "1", "true"):
                row["status"] = "archived"
            for role, field in (("user", "user_body"), ("assistant", "agent_body")):
                _message(row["turns"], role, chunk[field], chunk.get("created_at"))
        yield from sessions.values()


def _entries(directory, suffix, *, check=lambda: None):
    # 不用 glob 以免把目录枚举异常当成空目录。
    for child in checked_path(directory).iterdir():
        check()
        if child.suffix.casefold() == suffix:
            yield checked_path(child)


def _workbuddy(file, *, check=lambda: None):
    session = title = cwd = model = created = updated = parent = None
    turns, parents = [], []
    with file.open(encoding="utf-8-sig") as stream:
        for line in stream:
            check()
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                _unavailable()
            kind = row.get("type")
            data = row.get("data") or row.get("meta") or {}
            if not isinstance(data, dict):
                data = {}
            if key := row.get("sessionId") or data.get("sessionId"):
                if session and session != key:
                    _unavailable()
                session = key
            cwd = row.get("cwd") or data.get("cwd") or cwd
            timestamp = row.get("timestamp") or data.get("timestamp")
            created = created or row.get("createdAt") or data.get("createdAt") or timestamp
            updated = timestamp or updated
            if kind == "session-meta":
                title = title or row.get("title") or data.get("title")
                parent = row.get("parentId") or data.get("parentId")
            elif kind == "ai-title":
                title = (row.get("title") or row.get("aiTitle") or data.get("title")
                         or _text(row.get("content")) or _text(row.get("data")) or title)
            elif kind == "message":
                message = row.get("message") or data.get("message") or (data if "role" in data else row)
                if not isinstance(message, dict):
                    _unavailable()
                provider = message.get("providerData") or row.get("providerData") or data.get("providerData") or {}
                if isinstance(provider, dict):
                    model = provider.get("model") or model
                # 普通消息也有 parentId，不能因此把整场对话判为子代理。
                if _message(turns, message.get("role"), message.get("content"), timestamp or message.get("timestamp")):
                    parents.append(row.get("parentId") or message.get("parentId"))
    if not turns and not session and not title:
        _unavailable()
    return _record(session or file.stem, turns, title=title, cwd=cwd, model=model, created=created, updated=updated,
                   origin="subagent" if parent else "user", parentId=parent, message_parents=parents)


def collect_workbuddy(projects_path, *, check=lambda: None):
    for project in checked_path(projects_path).iterdir():
        check()
        if checked_path(project).is_dir():
            for file in _entries(project, ".jsonl", check=check):
                yield _workbuddy(file, check=check)


def _outline_rows(rows):
    if isinstance(rows, dict):
        rows = [rows]
    fields = ("title", "turnOutline", "goal", "modelSelection", "subagent")
    for row in rows:
        kind = row.get("type") or row.get("kind") or row.get("key")
        stamp = row.get("createdAt") or row.get("timestamp")
        if kind in fields:
            yield kind, row.get("value", row.get("data", row.get(kind, row))), stamp
        else:
            for field in fields:
                if field in row:
                    yield field, row[field], stamp


def _value(value, *fields):
    if isinstance(value, dict):
        return next((value[k] for k in fields if value.get(k)), "")
    return value


def _dsh_record(data, fallback):
    from .archive import _time

    if not isinstance(data, dict):
        return None
    record = data if isinstance(data.get("identity"), dict) else data.get("record")
    if not isinstance(record, dict) or not isinstance(identity := record.get("identity"), dict):
        return None
    rows = record.get("rows")
    if not isinstance(rows, dict) and (not isinstance(rows, list)
                                       or any(not isinstance(row, dict) for row in rows)):
        return None
    title = model = None
    turns = []
    child = False
    for kind, value, stamp in _outline_rows(rows):
        if kind == "subagent":
            child |= bool(value)
            continue
        for entry in value if isinstance(value, list) else [value]:
            if kind == "modelSelection":
                selected = _value(entry, "model", "modelId", "id", "value")
                model = _value(selected, "id", "modelId", "name") or model
            elif kind == "title":
                title = _value(entry, "title", "text", "value") or title
            elif entry:
                text = _value(entry, "text", "title", "summary", "outline", "goal", "prompt", "value")
                timestamp = entry.get("createdAt") or entry.get("timestamp") if isinstance(entry, dict) else None
                _message(turns, "outline", text or compact(entry), timestamp or stamp)
    key = next((v for k in ("sessionId", "id") if isinstance(v := identity.get(k), str) and v.strip()), fallback)
    try:
        key = line(key, "external_id", 1024)
    except HubError:
        key = fallback
    cwd = identity.get("cwd")
    created = identity.get("createdAt")
    updated = identity.get("updatedAt") or record.get("updatedAt") or data.get("updatedAt")
    for stamp in (created, updated, *(turn["created_at"] for turn in turns)):
        if stamp:
            _time(stamp)
    return _record(key, turns, cwd=cwd if isinstance(cwd, str) else None, created=created, updated=updated,
                   title=title if isinstance(title, str) else None, model=model if isinstance(model, str) else None,
                   origin="subagent" if child else "user", full_text_available=False)


def _dsh_file(file):
    try:
        record = _dsh_record(json.loads(checked_path(file).read_bytes()), file.stem)
        if record is not None:
            compact(record).encode("utf-8")
        return record
    except (OSError, ValueError, RecursionError, HubError):
        return None


def collect_dsh(sessions_path, *, on_skip=lambda: None, check=lambda: None):
    for file in checked_path(sessions_path).iterdir():
        check()
        if file.suffix.casefold() != ".json":
            continue
        record = _dsh_file(file)
        if record is None:
            on_skip()
        else:
            yield record


def _default_path(runtime, platform, surface):
    if runtime.isolated or test_host() is not None:
        invalid("隔离采集须显式指定模拟来源")
    if platform == "codex":
        return history_sources.default_profile(runtime, "codex")
    if platform == "antigravity":
        folder = "antigravity-cli" if surface == "cli" else "antigravity"
        return history_sources.default_profile(runtime, platform) / ".gemini" / folder / "conversation_summaries.db"
    if platform == "workbuddy":
        return Path.home() / ".workbuddy" / "projects"
    if platform == "dsh":
        home = Path(os.getenv("DSH_HOME") or Path.home() / ".dsh")
        return home / "storages" / "session_projcache" / "sessions"
    invalid("未知档案来源")


def _identity(path, markers=()):
    # 目录变化时间随正常会话写入而变，只比较目录身份。授权标记仅 stat。
    info = checked_path(path).stat()
    parts = [os.path.normcase(path), info.st_dev, info.st_ino]
    for marker in markers:
        try:
            info = checked_path(marker).stat()
        except FileNotFoundError:
            continue
        parts.append((marker.name, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
    return hashlib.sha256(compact(parts).encode()).hexdigest()


def _codex_identity(client):
    if client.identity() != client.connection:
        _unavailable()
    account = client._call("account/read", dict(refreshToken=False)).get("account") or {}
    if not isinstance(account, dict):
        _unavailable()
    user = account.get("accountId") or account.get("email")
    profile = _identity(client.profile) if user else client.connection
    return hashlib.sha256(compact([profile, user]).encode()).hexdigest(), bool(user)


def _checkpointed(path):
    try:
        return checked_path(str(path) + "-wal").stat().st_size == 0
    except FileNotFoundError:
        return True


@contextmanager
def open_collector(hub, platform, surface, *, path=None, binary=None, on_skip=lambda: None, check=lambda: None,
                   cancel_event=None):
    """产出 (账户/配置身份, 单次枚举, 可否确认缺失)。授权在调用方核验。"""
    runtime = hub.runtime
    if path is None:
        path = _default_path(runtime, platform, surface)
    path = checked_path(runtime.external(path))
    if platform == "codex":
        exe = history_sources.executable(runtime, platform, injected=binary)
        with history_sources.open_source(platform, path, runtime.user_root, binary=exe,
                                         isolated=runtime.isolated, scratch_root=hub.db.directory,
                                         cancel_event=cancel_event) as client:
            signature, complete = _codex_identity(client)
            yield signature, collect_codex(client, check=check), complete
            check()
            if _codex_identity(client) != (signature, complete):
                _unavailable()
        return
    collectors = {"antigravity": collect_antigravity, "workbuddy": collect_workbuddy, "dsh": collect_dsh}
    if platform not in collectors:
        invalid("未知档案来源")
    markers = []
    complete = True
    if platform == "antigravity":
        markers.append(path.parent / "auth.json")
        if path.parent.parent.name == ".gemini":
            markers.append(path.parent.parent / "google_accounts.json")
        # immutable 不回放 WAL，主文件快照可以建档，但不能据此确认删除。
        complete = _checkpointed(path)
    elif platform == "workbuddy" and path.name == "projects":
        markers.append(path.parent / "auth.json")
    elif platform == "dsh" and path.parent.name == "session_projcache" and path.parent.parent.name == "storages":
        markers.append(path.parents[2] / "auth.json")
    markers = [runtime.external(marker) for marker in markers]
    signature = _identity(path, markers)
    stream = (collect_dsh(path, on_skip=on_skip, check=check) if platform == "dsh"
              else collectors[platform](path, check=check))
    yield signature, stream, complete
    check()
    if signature != _identity(path, markers):
        _unavailable()
    if platform == "antigravity" and complete and not _checkpointed(path):
        _unavailable()
