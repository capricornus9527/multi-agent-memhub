"""平台授权后的只读枚举。调用方只在完整消费且正常退出后确认缺失。"""
from collections import defaultdict
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
import hashlib
from itertools import batched
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from . import history_sources
from .config import checked_path, test_host
from .history_sources import _CONFLICT, _owner, partial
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
            origin="user", archived=False, owner=None, **meta):
    if owner is _CONFLICT:
        return dict(external_id=_id(key), owner_conflict=True)
    if any(v is not None and not isinstance(v, str) for v in (title, cwd, model)):
        _unavailable()
    return dict(external_id=_id(key), cwd=cwd or None, origin_kind=origin, title_raw=title or "",
                created_at=created or (turns[0]["created_at"] if turns else None),
                updated_at=updated or (turns[-1]["created_at"] if turns else None) or created,
                model_observed=model or None, meta_json=meta, turns=turns,
                status="archived" if archived else "active", **({"owner_id": owner} if owner else {}))


def _pages(client, method, *, check=lambda: None, **params):
    cursors = set()
    while True:
        check()
        result = client._call(method, params.copy())
        if (not isinstance(result, dict) or not isinstance(result.get("data"), list)
                or result.get("threadId", params.get("threadId")) != params.get("threadId")):
            _unavailable()
        if partial(result):
            raise HubError("PARTIAL_SNAPSHOT", "宿主返回了截断的页面")
        for row in result["data"]:
            check()
            if not isinstance(row, dict):
                _unavailable()
            yield row
        cursor = result.get("nextCursor")
        if cursor is None:
            if result.get("hasMore") or result.get("hasNextPage"):
                raise HubError("PARTIAL_SNAPSHOT", "宿主仍有后续页却没有提供游标")
            return
        if not isinstance(cursor, str) or not cursor:
            _unavailable()
        if cursor in cursors:
            raise HubError("REPEATED_CURSOR", "宿主游标重复，无法确认完整性")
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


def collect_codex(client, *, check=lambda: None, require_owner=False, expected_owner=None):
    """归档和未归档各有游标，移动中重复的会话不能构成完整枚举。"""
    seen, listing, owners = set(), [], set()
    kinds = ["cli", "vscode", "appServer", "exec", "subAgent", "subAgentReview",
             "subAgentCompact", "subAgentThreadSpawn", "subAgentOther", "unknown"]
    for archived in (False, True):
        for row in _pages(client, "thread/list", modelProviders=[], currentAccountOnly=require_owner,
                          sourceKinds=kinds, archived=archived, limit=64, check=check):
            key = _id(row.get("id"))
            if key in seen:
                _unavailable()
            seen.add(key)
            owner = _owner(row)
            if owner and owner is not _CONFLICT:
                owners.add(owner)
            listing.append((key, archived, row, owner))
    # 首次枚举没有可信基准时，不按列表顺序猜测哪一个非空 ID 才是本人。
    for key, archived, row, owner in listing:
        if owner is _CONFLICT or owner and (
                hashlib.sha256(compact(owner).encode()).hexdigest() != expected_owner
                if expected_owner else len(owners) > 1):
            yield dict(external_id=key, owner_conflict=True)
            continue
        turns = []
        try:
            if partial(row):
                raise HubError("PARTIAL_SNAPSHOT", "宿主返回了截断的会话")
            for entry in _pages(client, "thread/items/list", threadId=key, sortDirection="desc", limit=16, check=check):
                item = entry.get("item", entry)
                if not isinstance(item, dict):
                    _unavailable()
                owner = _owner(entry, item, previous=owner)
                if owner is _CONFLICT:
                    break
                role = {"userMessage": "user", "agentMessage": "assistant"}.get(item.get("type"))
                content = item.get("text") if role == "assistant" else item.get("content")
                parts = content if isinstance(content, list) else (content,)
                if partial(entry) or partial(item) or any(partial(c) for c in parts if isinstance(c, dict)):
                    raise HubError("PARTIAL_SNAPSHOT", "宿主返回了截断的消息")
                timestamp = item.get("createdAt") or entry.get("createdAt") or entry.get("timestamp")
                _message(turns, role, content, timestamp)
        except HubError as exc:
            if exc.code not in ("PARTIAL_SNAPSHOT", "REPEATED_CURSOR", "NOT_CONFIGURED"):
                raise
            yield dict(external_id=key, snapshot_error=exc.code)
            continue
        turns.reverse()
        yield _record(key, turns, title=row.get("name") or (row.get("preview") or "")[:256], owner=owner,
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


def _stage_db(src, dest):
    # 仅复制数据库和未并入的 WAL。由临时副本自行重建共享内存。
    main = checked_path(src)
    wal = checked_path(str(src) + "-wal")
    shutil.copyfile(main, dest)
    if wal.exists():
        shutil.copyfile(wal, str(dest) + "-wal")


def _read_agy_batch(client, workspace, batch, sessions, check):
    for candidate in client.recent():
        key = candidate["id"]
        if key not in batch or Path(candidate["cwd"]) != workspace:
            continue
        check()
        row = sessions[key]
        owner = _owner(row, candidate)
        if owner is _CONFLICT:
            row["owner_conflict"] = True
            continue
        try:
            sample = client.read(dict(candidate, owner_id=owner), limit=None)
        except HubError as exc:
            if exc.code == "CANCELLED":
                raise
            row["snapshot_error"] = exc.code
            continue
        except OSError:
            continue
        if partial(sample) or not sample["messages"]:
            continue
        row.update(turns=sample["messages"], owner_id=sample.get("owner_id") or owner,
                   updated_at=row["updated_at"] or candidate.get("updated"))
        del row["snapshot_error"]


def _replay_agy(hub, db, sessions, binary, check, cancel_event):
    grant = hub.archive.grants().get("antigravity")
    if not grant:
        return

    def authorized():
        check()
        if hub.archive.grants().get("antigravity") != grant:
            raise HubError("FORBIDDEN", "补采期间档案授权已改变")

    groups = defaultdict(list)
    for key, row in sessions.items():
        if row.get("owner_conflict"):
            continue
        if row["cwd"] and re.fullmatch("[a-zA-Z0-9_-]{1,128}", key):
            groups[Path(row["cwd"])].append(key)
    if not groups:
        return
    runtime = hub.runtime
    try:
        exe = history_sources.archive_agy_executable(runtime, binary)
    except (HubError, OSError):
        return
    for workspace, keys in groups.items():
        # ACP 的 session/load 会写宿主 WAL。每批只给它同一目录内最多五条会话的副本，
        # 与 recent 的上限一致，不复制凭据、配置或其他项目。
        for batch in batched(keys, 5):
            authorized()
            try:
                workspace = checked_path(runtime.external(workspace))
                with tempfile.TemporaryDirectory(dir=hub.db.directory, prefix=".acp-") as folder:
                    profile = Path(folder)
                    target = profile / ".gemini/antigravity-cli/conversations"
                    target.mkdir(parents=True)
                    staged = set()
                    for key in batch:
                        src = db.parent / "conversations" / (key + ".db")
                        try:
                            if checked_path(src).is_file():
                                _stage_db(src, target / src.name)
                            staged.add(key)
                        except (HubError, OSError):
                            continue
                    authorized()
                    with history_sources.open_source("antigravity", profile, workspace, binary=exe,
                            isolated=runtime.isolated, scratch_root=hub.db.directory, cancel_event=cancel_event) as client:
                        _read_agy_batch(client, workspace, staged, sessions, authorized)
            except (HubError, OSError) as exc:
                if isinstance(exc, HubError) and exc.code in ("CANCELLED", "FORBIDDEN"):
                    raise


def collect_antigravity(db_path, *, check=lambda: None, fallback=None, scratch_root=None):
    db = checked_path(db_path)
    uri = db.as_uri() + "?mode=ro&immutable=1"
    with ExitStack() as stack:
        conn = stack.enter_context(closing(sqlite3.connect(uri, uri=True)))
        has_fts = conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='conversations_fts'").fetchone()
        if not has_fts and scratch_root and not _checkpointed(db):
            # 新库的最新工作区和归属也可能只在 WAL，不能用旧摘要匹配新正文。
            folder = stack.enter_context(tempfile.TemporaryDirectory(dir=scratch_root, prefix=".summaries-"))
            copy = Path(folder) / db.name
            _stage_db(db, copy)
            conn = stack.enter_context(closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)))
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
                key, [], cwd=_workspace(row.get("workspace_uris") or row.get("cwd")), owner=_owner(row),
                title=row.get("title") or row.get("summary"),
                created=row.get("created_at") or row.get("creation_time") or row.get("create_time"),
                updated=row.get("last_user_input_time") or row.get("updated_at") or row.get("last_modified_time"),
                origin="subagent" if child else "user", model=row.get("model"),
                archived=row.get("archived") in (True, "1"), not_fully_idle=bool(row.get("not_fully_idle")))
        if not has_fts:
            for row in sessions.values():
                row["snapshot_error"] = "PARTIAL_SNAPSHOT"
            if fallback:
                fallback(sessions)
            yield from sessions.values()
            return
        for raw in conn.execute("SELECT * FROM conversations_fts ORDER BY CAST(chunk_index AS INTEGER)"):
            check()
            chunk = dict(raw)
            key = _conversation_id(chunk)
            if key not in sessions:
                sessions[key] = _record(key, [], origin="unknown", title=chunk.get("title"))
            row = sessions[key]
            if row.get("owner_conflict"):
                continue
            owner = _owner(row, chunk)
            if owner is _CONFLICT:
                sessions[key] = dict(external_id=key, owner_conflict=True)
                continue
            if owner:
                row["owner_id"] = owner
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
    owner = None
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
            owner = _owner(row, data, previous=owner)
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
                owner = _owner(message, previous=owner)
                provider = message.get("providerData") or row.get("providerData") or data.get("providerData") or {}
                if isinstance(provider, dict):
                    model = provider.get("model") or model
                # 普通消息也有 parentId，不能因此把整场对话判为子代理。
                if _message(turns, message.get("role"), message.get("content"), timestamp or message.get("timestamp")):
                    parents.append(row.get("parentId") or message.get("parentId"))
    if not turns and not session and not title:
        _unavailable()
    return _record(session or file.stem, turns, title=title, cwd=cwd, model=model, created=created,
                   updated=updated, owner=owner,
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
                   origin="subagent" if child else "user", full_text_available=False, owner=_owner(identity, record))


def _dsh_file(file):
    try:
        record = _dsh_record(json.loads(checked_path(file).read_bytes()), file.stem)
        if record is not None:
            compact(record).encode("utf-8")
        return record
    except (HubError, OSError, ValueError, RecursionError):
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


def _identity(path):
    # 授权绑定本机档案文件或目录，正常写入、程序升级和凭据续期不改变身份。
    info = checked_path(path).stat()
    parts = [os.path.normcase(path), info.st_dev, info.st_ino]
    return hashlib.sha256(compact(parts).encode()).hexdigest()


def _codex_identity(client):
    return _identity(client.profile), True


def _checkpointed(path):
    try:
        return checked_path(str(path) + "-wal").stat().st_size == 0
    except FileNotFoundError:
        return True


@dataclass
class _Snapshot:
    signature: str
    stream: Iterator[dict]
    complete: bool


@contextmanager
def open_collector(hub, platform, surface, *, path=None, binary=None, on_skip=lambda: None, check=lambda: None,
                   cancel_event=None, expected_owner=None):
    """退出上下文后，快照的 complete 才能用于判断是否可确认缺失。"""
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
            yield _Snapshot(signature, collect_codex(client, check=check, require_owner=True,
                                                     expected_owner=expected_owner), complete)
            check()
            if _codex_identity(client) != (signature, complete):
                _unavailable()
        return
    if platform not in ("antigravity", "workbuddy", "dsh"):
        invalid("未知档案来源")
    signature = _identity(path)
    # immutable 不回放 WAL。任一端有待合并写入时，只采信已读出的对话。
    complete = platform != "antigravity" or _checkpointed(path)
    if platform == "antigravity":
        def fallback(sessions):
            # ACP 只能证明已回放的正文，不能证明未见的会话已删除。
            snapshot.complete = False
            if surface == "cli":
                _replay_agy(hub, path, sessions, binary, check, cancel_event)

        stream = collect_antigravity(path, check=check, fallback=fallback, scratch_root=hub.db.directory)
    elif platform == "dsh":
        stream = collect_dsh(path, on_skip=on_skip, check=check)
    else:
        stream = collect_workbuddy(path, check=check)
    snapshot = _Snapshot(signature, stream, complete)
    yield snapshot
    check()
    if signature != _identity(path):
        _unavailable()
    if platform == "antigravity" and snapshot.complete:
        snapshot.complete = _checkpointed(path)
