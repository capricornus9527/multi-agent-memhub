"""桌宠采样。进程探针和 Codex 会话目录均可注入，快照仅含展示字段。"""
import csv
from collections import deque
from contextlib import closing, contextmanager, ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
import io
from itertools import islice
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import threading
import time

from memhub import platforms as platform_registry
from memhub.config import checked_path, runtime
from memhub.db import check_database
from memhub.models import HubError, invalid

from .model_router import ModelRoute, route_model
from .packs import discover_packs
from .provider_runner import load_providers, probe_provider, quota_view, sampling_allowed, sampling_revision
from .protocol import (INTERACTION_SCRIPTS, SUPPORTED_STATES, clean_metadata, clean_tool_name, permission, pet_dir,
                       read_acknowledgements, read_config_readonly)


_TASK_STATES = {
    "task_started": "working", "turn_started": "working",
    "exec_command_begin": "working", "mcp_tool_call_begin": "working",
    "request_user_input": "waiting_input", "exec_approval_request": "waiting_input",
    "request_permissions": "waiting_input", "apply_patch_approval_request": "waiting_input",
    "task_complete": "done", "turn_complete": "done",
    "error": "error", "turn_aborted": "idle",
}
_TASK_TTL = 300
_HEARTBEAT_SEC = 180
_LIVE_STATES = ("working", "waiting_input")
_SESSION_SCAN_LIMIT = 256 * 1024
_SESSION_CANDIDATES = 8
_SESSION_METADATA_WINDOW = 4 * 1024 * 1024
_SESSION_RANK_LIMIT = 128


def _local_processes():
    if os.name == "nt":
        args = ["tasklist", "/FO", "CSV", "/NH"]
        options = dict(encoding="oem", creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        args = ["ps", "-A", "-o", "comm="]
        options = dict(encoding="utf-8")
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=4, check=True, errors="replace", **options)
    if os.name == "nt":
        return [row[0] for row in csv.reader(io.StringIO(result.stdout)) if row]
    return result.stdout.splitlines()


def _process_name(value):
    return value.strip().replace("\\", "/").rsplit("/", 1)[-1].casefold().removesuffix(".exe")


def _running_platforms(cards, rules, probe):
    try:
        processes = {_process_name(name) for name in probe() if isinstance(name, str)}
    except (OSError, subprocess.SubprocessError):
        return None
    running = set()
    for key in cards:
        names = rules.get(key, []) if isinstance(rules, dict) else []
        if isinstance(names, str):
            names = [names]
        candidates = {key}
        if isinstance(names, list):
            candidates.update(_process_name(name) for name in names if isinstance(name, str) and name.strip())
        if processes & candidates:
            running.add(key)
    return running


def _plain_file(path):
    """跳过重定向、硬链接与设备，避免读取同名诱饵或清理其他位置的文件。"""
    if path.resolve() != path.absolute():
        return False
    info = path.stat(follow_symlinks=False)
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _number(value):
    return type(value) in (int, float) and -1e20 < value < 1e20


def _events(root, now):
    folder = pet_dir(root) / "events"
    if folder.resolve() != folder.absolute():
        return
    for path in folder.glob("*.json"):
        try:
            if not _plain_file(path) or path.stat().st_size > 64 * 1024:
                continue
            event = json.loads(path.read_bytes())
            if (not isinstance(event, dict) or not isinstance(event.get("id"), str)
                    or event.get("type") not in ("activity", "interaction")):
                continue
            created, ttl = event.get("created_at"), event.get("ttl_sec")
            if not _number(created) or not _number(ttl) or ttl <= 0:
                continue
            if created <= now:
                yield event, path, path.stat().st_mtime_ns
        except (OSError, ValueError, RecursionError, RuntimeError):
            continue


def _open_rollout(path, paths, revision):
    from .protocol import _switch_lock
    # 只串行授权核对和文件打开，不在配置锁内遍历文件。
    with _switch_lock(pet_dir(paths), timeout=2):
        if not revision or revision != sampling_revision(paths) or not sampling_allowed(paths, source="codex"):
            raise HubError("FORBIDDEN", "会话采样授权已变化")
        return path.open("rb")


def _recent_sessions(folder, official, *, paths, revision, since=None, now=None, other_rollouts=None):
    if folder.resolve() != folder.absolute() or not folder.is_dir():
        return
    # Windows 的 scandir 已带 mtime；避免每两秒对所有历史文件逐一打开句柄。
    folders, sessions = [folder], []
    while folders:
        try:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    if entry.is_symlink() or entry.is_junction() or _sensitive_name(entry.name):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.path)
                    elif entry.name.endswith(".jsonl") and (not official or entry.name.startswith("rollout-")):
                        info = entry.stat(follow_symlinks=False)
                        sessions.append((info.st_mtime_ns, entry.path))
        except OSError:
            continue
    candidates = []
    for _, filename in sorted(sessions, reverse=True):
        path = Path(filename)
        try:
            if _plain_file(path):
                info = path.stat()
                candidates.append((info.st_mtime_ns, path, info.st_size, info.st_ino))
                if len(candidates) == (_SESSION_RANK_LIMIT if since is not None else _SESSION_CANDIDATES):
                    break
        except (OSError, RuntimeError):
            continue
    if since is not None and len(candidates) > _SESSION_CANDIDATES:
        # Windows 上 Codex 长期持有写句柄，目录 mtime 可能停在数小时前。
        # 先用小片文件尾重排，再打开入选日志提取回合元数据。
        def activity_order(candidate):
            modified = candidate[0] / 1e9
            stamp = _last_rollout_stamp(*candidate, paths, revision)
            return (max(modified, stamp) if stamp is not None and since <= stamp <= now else modified,
                    modified)
        candidates.sort(key=activity_order, reverse=True)
    if other_rollouts is not None:
        other_rollouts.extend(candidates[_SESSION_CANDIDATES:])
    yield from candidates[:_SESSION_CANDIDATES]


@lru_cache(maxsize=1024)
def _last_rollout_stamp(mtime_ns, path, size, inode, paths, revision):
    try:
        with _open_rollout(path, paths, revision) as stream:
            info = os.fstat(stream.fileno())
            if info.st_ino != inode or info.st_nlink != 1 or not _plain_file(path):
                return None
            for raw in _recent_lines(stream, limit=8192):
                if b'"timestamp"' not in raw:
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict) and (stamp := _event_time(row.get("timestamp"), None)) is not None:
                    return stamp
    except (OSError, RuntimeError):
        pass
    return None


def _sensitive_name(name):
    return any(word in name.casefold() for word in ("auth", "cookie", "token", "credential"))


def _recent_lines(stream, *, limit=_SESSION_SCAN_LIMIT):
    """倒序读取固定大小的文件尾，舍弃扫描边界处的不完整行。"""
    offset = stream.seek(0, os.SEEK_END)
    lower = max(0, offset - limit)
    partial = b""
    while offset > lower:
        count = min(offset - lower, 64 * 1024)
        offset -= count
        stream.seek(offset)
        pieces = stream.read(count).split(b"\n")
        for piece in reversed(pieces[1:]):
            yield piece + partial
            partial = b""
        partial = pieces[0] + partial
    if lower == 0 and partial:
        yield partial


def _quota_windows(limits):
    windows = {}
    if isinstance(limits, dict):
        for name in ("primary", "secondary"):
            item = limits.get(name)
            if not isinstance(item, dict):
                continue
            percent = item.get("used_percent")
            if not _number(percent) or not 0 <= percent <= 100:
                continue
            window = {"used_percent": percent}
            for field in ("window_minutes", "resets_at"):
                value = item.get(field)
                if type(value) is int and 0 < value < 2**63:
                    window[field] = value
            windows[name] = window
    return windows


def _live_windows(result):
    if not isinstance(result, dict):
        return {}
    buckets = result.get("rateLimitsByLimitId")
    limits = buckets.get("codex") if isinstance(buckets, dict) else None
    if not isinstance(limits, dict):
        limits = result.get("rateLimits")
    if not isinstance(limits, dict) or limits.get("limitId") not in (None, "codex"):
        return {}
    normalized = {}
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if isinstance(window, dict):
            normalized[name] = dict(used_percent=window.get("usedPercent"),
                                    window_minutes=window.get("windowDurationMins"),
                                    resets_at=window.get("resetsAt"))
    return _quota_windows(normalized)


def _rpc_limits(command, timeout=3):
    """通过 stdio 完成握手并只取指定请求的响应。读取与等待共用同一截止时间。"""
    deadline = time.monotonic() + min(3, timeout)
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        def send(message):
            process.stdin.write(json.dumps(message).encode("ascii") + b"\n")
            process.stdin.flush()

        try:
            # Python 3.12 支持 Windows 匿名管道非阻塞读取。即使有后代持有输出
            # 句柄，超时退出也无需等待 EOF 或遗留的读取线程。
            fd = process.stdout.fileno()
            os.set_blocking(fd, False)
            send(dict(id=1, method="initialize", params=dict(clientInfo=dict(name="memhub_pet", version="1"))))
            expected = 1
            pending = bytearray()
            received = 0
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    block = os.read(fd, 65536)
                except BlockingIOError:
                    time.sleep(min(0.01, remaining))
                    continue
                received += len(block)
                if not block or received > 256 * 1024:
                    return None
                pending.extend(block)
                while (end := pending.find(b"\n")) >= 0:
                    message = json.loads(pending[:end])
                    del pending[:end + 1]
                    if not isinstance(message, dict) or message.get("id") != expected:
                        continue
                    if "error" in message or "result" not in message:
                        return None
                    if expected == 2:
                        return message["result"]
                    send(dict(method="initialized"))
                    send(dict(id=2, method="account/rateLimits/read"))
                    expected = 2
        except (OSError, ValueError, RecursionError):
            return None
        finally:
            if process.poll() is None:
                process.kill()
    return None


def _codex_binary():
    if os.name != "nt":
        return shutil.which("codex")
    # npm 的 .cmd 是多层启动器。直接运行随它安装的 CLI，超时即可回收该进程。
    binary = shutil.which("codex.exe")
    if binary and not Path(binary).with_name("resources.pak").exists():
        return binary
    shim = shutil.which("codex.cmd")
    if shim:
        package = Path(shim).parent / "node_modules" / "@openai" / "codex"
        for pattern in ("vendor/*-pc-windows-msvc/codex/codex.exe",
                        "node_modules/@openai/codex-win32-*/vendor/*/codex/codex.exe"):
            for path in package.glob(pattern):
                if path.is_file():
                    return str(path)
    return None


_quota_lock = threading.Lock()
_next_probe = 0
_cached_windows = {}


def _system_quota():
    global _next_probe, _cached_windows
    with _quota_lock:
        if time.monotonic() >= _next_probe:
            try:
                binary = _codex_binary()
                _cached_windows = _live_windows(_rpc_limits([binary, "app-server"])) if binary else {}
            except (OSError, subprocess.SubprocessError):
                _cached_windows = {}
            _next_probe = time.monotonic() + 60
        return _cached_windows


def _event_time(value, fallback):
    if _number(value):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return fallback


def _session_metadata(stream):
    try:
        row = json.loads(stream.readline(_SESSION_SCAN_LIMIT))
    except (ValueError, RecursionError):
        row = None
    meta = row.get("payload") if isinstance(row, dict) and row.get("type") == "session_meta" else None
    if not isinstance(meta, dict):
        meta = {}
    owner = tuple(value if isinstance(value, str) and value else None
                  for value in (meta.get("creator_account_id"), meta.get("creator_user_id")))
    model = clean_metadata(meta["model"], model=True) if "model" in meta else None
    start = meta.get("subagent_history_start_ordinal", 0)
    return owner, clean_metadata(meta.get("id")), model, start if type(start) is int and start >= 0 else 0


def _skip_line(stream, end):
    while stream.tell() < end:
        part = stream.readline(min(end - stream.tell(), _SESSION_SCAN_LIMIT))
        if not part or part.endswith(b"\n"):
            break


def _rollout_rows(stream, size, first, read_models):
    """按原始行号跳过分叉继承的记录；超长单行分块丢弃，不把正文装入内存。"""
    stream.seek(0)
    if not read_models and not first and size > _SESSION_SCAN_LIMIT:
        stream.seek(size - _SESSION_SCAN_LIMIT - 1)
        _skip_line(stream, size)
    ordinal = 0
    while (offset := stream.tell()) < size:
        if _SESSION_METADATA_WINDOW <= offset < size - _SESSION_METADATA_WINDOW:
            # 超大日志分别读前、后段。不能确认子线程继承历史边界时交由 SQLite 补充。
            if ordinal < first:
                break
            stream.seek(size - _SESSION_METADATA_WINDOW - 1)
            _skip_line(stream, size)
            yield offset, "scan_gap", {}, {}
            continue
        end = _SESSION_METADATA_WINDOW if offset < _SESSION_METADATA_WINDOW < size - _SESSION_METADATA_WINDOW else size
        raw = stream.readline(min(end - offset, _SESSION_SCAN_LIMIT + 1))
        if not raw:
            break
        if len(raw) > _SESSION_SCAN_LIMIT or (not raw.endswith(b"\n") and stream.tell() < size):
            if not raw.endswith(b"\n"):
                _skip_line(stream, end)
        elif ordinal >= first and (b'"event_msg"' in raw or b'"turn_context"' in raw):
            try:
                row = json.loads(raw)
            except (ValueError, RecursionError):
                row = None
            if isinstance(row, dict) and row.get("type") in ("turn_context", "event_msg"):
                payload = row.get("payload")
                if isinstance(payload, dict):
                    kind = "turn_context" if row["type"] == "turn_context" else payload.get("type")
                    if isinstance(kind, str):
                        yield offset, kind, payload, row
        ordinal += 1


@lru_cache(maxsize=_SESSION_CANDIDATES * 2)
def _read_session(mtime_ns, path, size, inode, read_models, revision, paths):
    observations, events = [], deque(maxlen=512)
    models, first_models, states = {}, {}, {}
    current_turn, prior, task = "", None, None
    lower = max(0, size - _SESSION_SCAN_LIMIT)
    with _open_rollout(path, paths, revision) as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_ino != inode or opened.st_nlink != 1 or not _plain_file(path):
            raise OSError("会话文件已更换")
        owner, session, session_model, first = _session_metadata(stream)
        session = session or f"rollout-{inode:x}"
        for offset, kind, payload, row in _rollout_rows(stream, size, first, read_models):
            if kind == "scan_gap":
                current_turn = ""
                states.clear()
                prior = task = None
                models.pop("", None)
                continue
            if kind == "token_count" and offset >= lower:
                limits = payload.get("rate_limits")
                if not isinstance(limits, dict) or limits.get("limit_id") not in (None, "codex"):
                    continue
                if owner[0] and limits.get("account_id") not in (None, owner[0]):
                    continue
                windows = _quota_windows(limits)
                stamp = _event_time(row.get("timestamp"), None)
                if windows and (stamp is not None or "timestamp" not in row):
                    observations.append((stamp, windows))
            if kind not in _TASK_STATES and kind not in ("turn_context", "item_completed"):
                continue
            raw_turn = payload.get("turn_id", payload.get("run_id"))
            turn = clean_metadata(raw_turn)
            if raw_turn not in (None, "") and not turn:
                continue
            if kind == "turn_context" or (kind in ("task_started", "turn_started") and turn):
                current_turn = turn
            if kind == "item_completed":
                # 只延续同一线程中已知仍在执行的回合，迟到的工具记录不能重启已结束的任务。
                if not turn or states.get(turn) not in _LIVE_STATES or payload.get("thread_id") != session:
                    continue
                state = states[turn]
            else:
                state = _TASK_STATES.get(kind)
            turn = turn or current_turn
            if "model" in payload or "model" in row:
                model = clean_metadata(payload.get("model", row.get("model")), model=True)
                models[turn] = model
                if kind == "turn_context" and turn:
                    first_models.setdefault(turn, model)
            if kind == "turn_context":
                continue
            if state == "done" and payload.get("error"):
                state = "error"
            states[turn] = state
            stamp = _event_time(row.get("timestamp"), None)
            tool = clean_tool_name(payload.get("tool_name"))
            if not tool and kind == "exec_command_begin":
                tool = "exec_command"
            event = dict(id=f"codex-{session}-{offset:016x}", type="activity", platform="codex",
                         session_id=session, run_id=turn, model=models.get(turn), state=state,
                         created_at=stamp if stamp is not None else mtime_ns / 1e9, ttl_sec=_TASK_TTL, tool=tool)
            if stamp is None:
                event["inferred_time"] = True
            task = event["created_at"], state
            if offset < lower:
                prior = event
            else:
                events.append(event)
            if state not in _LIVE_STATES and turn == current_turn:
                current_turn = ""
                models.pop("", None)
    if prior is not None:
        events.appendleft(prior)
    # task_started 可能先于自己的 turn_context。只用相同 turn 的上下文回填。
    for event in events:
        if event["model"] is None:
            event["model"] = first_models.get(event["run_id"], session_model)
    return owner, list(reversed(observations)), task, list(events), {
        (session, turn): model for turn, model in models.items() if turn}


@lru_cache(maxsize=16)
def _model_history(root, source, epoch, owner):
    """按数据根、启用周期和账号隔离，只在采样进程内保存元数据。"""
    return threading.Lock(), {}


def _remember_model_events(history, events, now, mappings):
    # 尾部扫描窗可能在回合结束前滚过 turn_context；仅沿用同会话同回合的已知模型。
    lock, remembered = history
    with lock:
        combined = dict(remembered)
        for event in events:
            if event["model"] is not None or event["id"] not in combined:
                combined[event["id"]] = event
        latest_family, latest_run, models = {}, {}, {}
        for event in sorted(combined.values(), key=lambda e: (e["created_at"], e["state"] not in _LIVE_STATES, e["id"])):
            key = event["session_id"], event["run_id"]
            model = event["model"]
            if model is None and key[1]:
                model = models.get(key)
            if key[1]:
                models[key] = model
            route = route_model(model, mappings)
            if route is None:
                continue
            if event["model"] is None:
                event = dict(event, model=model)
            latest_family[route.model_family] = event
            if now < event["created_at"] + _HEARTBEAT_SEC:
                # 无 run 的结束标记释放整个会话；后续匿名任务不能覆盖这个标记。
                session_end = not key[1] and event["state"] not in _LIVE_STATES
                latest_run[route.model_family, key, session_end] = event
        remembered.clear()
        remembered.update((e["id"], e) for e in latest_family.values())
        remembered.update((e["id"], e) for e in latest_run.values())
        return list(remembered.values())


@dataclass
class CodexObservations:
    folder: Path
    revision: str | None = None
    owner: tuple | None = None
    task: tuple | None = None
    quota: dict | None = None
    quota_at: float | None = None
    turn_models: dict = field(default_factory=dict)
    other_rollouts: list = field(default_factory=list)
    paths: object = None

    def recover_turn_models(self, history, owner):
        """较早回合在 SQLite 中可能没有模型。按已核对的文件和回合补读，保留原状态、时间。"""
        missing = {(r["session_id"], r["run_id"]) for r in history if r.get("model_unobserved")}
        session_ids = {session for session, turn in missing - self.turn_models.keys()}
        if not session_ids:
            return
        suffixes = tuple("-" + session for session in session_ids)
        matches = (c for c in self.other_rollouts if c[1].stem.endswith(suffixes))
        for candidate in islice(matches, _SESSION_CANDIDATES):
            try:
                scope, _, _, _, models = _read_session(*candidate, True, self.revision, self.paths)
            except OSError:
                continue
            if scope == owner:
                self.turn_models.update((key, models[key]) for key in missing & models.keys())


def read_codex_sessions(root, sessions_dir, now, since=None):
    """只读同一账号最近的会话，返回窗口和时间范围内各回合的展示字段。"""
    paths = runtime(root)
    revision = sampling_revision(paths)
    if not revision or not sampling_allowed(paths, source="codex"):
        return CodexObservations(pet_dir(paths) / "codex_sessions"), []
    official = sessions_dir is None
    if official:
        home = os.environ.get("CODEX_HOME")
        if paths.isolated and not home:
            invalid("隔离采样须提供模拟 Codex 宿主")
        folder = (Path(home) if home else Path.home() / ".codex") / "sessions"
    else:
        if not paths.isolated:
            invalid("仅隔离模式可显式指定会话样例")
        folder = Path(sessions_dir)
    folder = checked_path(paths.external(folder))
    sample = CodexObservations(folder, revision, paths=paths)
    model_events = []
    try:
        recent = _recent_sessions(folder, official, paths=paths, revision=revision, since=since, now=now,
                                  other_rollouts=sample.other_rollouts)
        for index, candidate in enumerate(recent):
            try:
                owner, observations, activity, events, models = _read_session(*candidate, since is not None, revision, paths)
            except OSError:
                if index == 0:
                    break
                continue
            if index == 0:
                sample.owner = owner
                if activity and activity[0] <= now < activity[0] + _TASK_TTL:
                    sample.task = activity
            elif owner != sample.owner:
                continue
            if since is not None:
                sample.turn_models.update(models)
                model_events.extend(event for event in events if since <= event["created_at"] <= now)
            for stamp, windows in observations:
                # 旧格式无事件时间只作最后回退，不使用 mtime 冒充额度时间。
                if stamp is None:
                    if sample.quota is not None:
                        continue
                elif stamp > now or (sample.quota_at is not None and stamp <= sample.quota_at):
                    continue
                valid = {key: dict(window) for key, window in windows.items()
                         if window.get("resets_at", now + 1) > now}
                if valid:
                    sample.quota = valid
                    sample.quota_at = stamp
    except (OSError, RuntimeError):
        pass
    if revision != sampling_revision(paths):
        raise HubError("FORBIDDEN", "会话读取授权已更新，丢弃在途结果")
    return sample, model_events


def _codex_telemetry(root, sessions_dir, now, epoch, mappings):
    paths = runtime(root)
    try:
        sample, events = read_codex_sessions(paths, sessions_dir, now, epoch / 1e9 if epoch is not None else None)
    except HubError:
        return None, None, []
    if epoch is not None and sample.owner is not None:
        history = _model_history(paths.user_root, sample.folder, sample.revision, sample.owner)
        events = _remember_model_events(history, events, now, mappings)
    return sample.quota, sample.task, events


@contextmanager
def _cockpit_reader(path):
    check_database(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    uri = path.as_uri() + "?mode=ro"
    with ExitStack() as stack:
        if os.name == "nt":
            with path.open("rb") as header:
                header.seek(18)
                wal_format = header.read(2) == b"\x02\x02"
            wal, shm = (path.with_name(path.name + suffix) for suffix in ("-wal", "-shm"))
            if wal_format and not (wal.exists() and shm.exists()):
                # 已检查点的 WAL 库可能没有旁文件。只在能保证主文件稳定时读它，
                # 避免 SQLite 在外部目录创建旁文件，也不忽略已提交的 WAL 页。
                import _winapi
                share_read = 1
                handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, share_read, 0,
                                            _winapi.OPEN_EXISTING, 0, 0)
                stack.callback(_winapi.CloseHandle, handle)
                if wal.exists() or shm.exists() or path.with_name(path.name + "-journal").exists():
                    raise sqlite3.OperationalError("Cockpit 日志正在切换")
                uri += "&immutable=1"
        connection = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=0.1)))
        connection.execute("BEGIN")
        yield connection


def read_antigravity_quota(directory, now, pool):
    """按 Cockpit 当前账户与创建时间，读取指定池的两个窗口及最近观测时间。"""
    metric_prefix = {"gemini": "gemini", "claude": "3p"}.get(pool)
    if metric_prefix is None:
        return None, None
    try:
        directory = Path(directory).expanduser().absolute()
        with _cockpit_reader(directory / "antigravity_accounts.sqlite") as accounts:
            row = accounts.execute("SELECT state FROM account_index_state WHERE singleton=1").fetchone()
            state = json.loads(row[0]) if row else None
            if not isinstance(state, dict) or not isinstance(state.get("current_id"), str):
                return None, None
            account = state["current_id"]
            if not account or type(state.get("source")) is not int:
                return None, None
            identity = accounts.execute(
                "SELECT created_at FROM summaries WHERE source=? AND account_id=?",
                (state["source"], account)).fetchone()
            if not identity or type(identity[0]) is not int:
                return None, None
        windows = {}
        updated_at = 0
        with _cockpit_reader(directory / "platform-quota-history-v1.sqlite") as history:
            for key, period, minutes in (("primary", "5h", 300), ("secondary", "weekly", 10080)):
                row = history.execute(
                    "SELECT observed_at, remaining, reset_at FROM quota_observations "
                    "WHERE platform='antigravity' AND account_id=? AND account_created_at=? AND metric=? "
                    "ORDER BY observed_at DESC LIMIT 1", (account, identity[0], f"{metric_prefix}-{period}")).fetchone()
                if not row:
                    continue
                observed, remaining, reset = row
                if type(observed) is not int or not 0 < observed <= now * 1000:
                    continue
                if not _number(remaining) or not 0 <= remaining <= 100:
                    continue
                window = dict(used_percent=100 - remaining, window_minutes=minutes)
                if reset is None:
                    if now >= observed / 1000 + minutes * 60:
                        continue
                elif type(reset) is int and reset // 1000 > now:
                    window["resets_at"] = reset // 1000
                else:
                    continue
                windows[key] = window
                updated_at = max(updated_at, observed / 1000)
        return windows or None, updated_at or None
    except (HubError, sqlite3.Error, OSError, TypeError, ValueError, OverflowError, RecursionError, RuntimeError):
        return None, None


def _antigravity_quota(directory, now):
    return read_antigravity_quota(directory, now, "gemini")[0]


def resolve_pack_id(platform_id, packs, config):
    bound = config["pack_bindings"].get(platform_id)
    if bound in packs:
        return bound
    if platform_id in packs:
        return platform_id
    family = {"antigravity": "gemini", "codex": "gpt", "dsh": "deepseek"}.get(platform_id)
    return family if family in packs else "generic"


@dataclass(frozen=True)
class _ModelActivity:
    route: ModelRoute | None
    platform: str
    session_id: str
    run_id: str
    state: str
    stamp: float
    ttl: float
    event_id: str
    selected: bool = False
    previous: ModelRoute | None = None
    heartbeat: bool = False
    evidence: "_ModelActivity | None" = None
    tool_name: str = ""

    @property
    def order(self):
        # 粗粒度时钟下同刻结束优先，避免随机 UUID 使已结束的租约复活。
        priority = 1 if self.selected else (0 if self.state in _LIVE_STATES else 2)
        return self.stamp, priority, self.event_id


def _model_activity(event, aliases, config, packs):
    platform = event.get("platform")
    key = aliases.get(platform) if isinstance(platform, str) else None
    if key is None or event.get("state") not in SUPPORTED_STATES:
        return None
    route = route_model(event.get("model"), config["model_mappings"], packs)
    selected = (platform in ("qoder_cn", "qoder-cn", "qoder") and event["state"] == "idle"
                and event.get("model_selected") is True and bool(clean_metadata(event.get("model"), model=True)))
    previous = route_model(event.get("from_model"), config["model_mappings"], packs) if selected else None
    session = clean_metadata(event.get("session_id"))
    run = clean_metadata(event.get("run_id"))
    # 损坏的 ID 不应被解释成一次无 run_id 的整会话释放。
    if ((event.get("session_id") not in (None, "") and not session)
            or (event.get("run_id") not in (None, "") and not run)):
        return None
    heartbeat = event.get("tool_heartbeat") is True and event["state"] == "working"
    end = event.get("run_finished") is True and event["state"] in ("done", "idle", "error")
    can_bind = event.get("model") in (None, "") and (heartbeat or (end and run))
    if route is None and not (session and (can_bind or (run and previous))):
        return None
    return _ModelActivity(route, key, session, run, event["state"], event["created_at"],
                          event["ttl_sec"], event["id"], selected, previous, heartbeat,
                          tool_name=clean_tool_name(event.get("tool_name", event.get("tool"))))


class _ProcessHistory:
    """每个采样进程只记最近观察到的退出；单次探针缺失不能证明 CLI 已结束。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = set()
        self.exited = {}
        self.sampled = float("-inf")

    def observe(self, running, now):
        with self.lock:
            if running is not None and now >= self.sampled:
                self.exited.update(dict.fromkeys(self.running - running, now))
                self.running = running
                self.sampled = now
                self.exited = {k: t for k, t in self.exited.items() if t + _HEARTBEAT_SEC > now}
            return self.exited.copy()


@lru_cache(maxsize=16)
def _process_history(root, enabled_epoch):
    return _ProcessHistory()


def _tool_candidates(event, tasks):
    return [item for (family, run), item in tasks.items()
            if (event.route is None or family == event.route.model_family)
            and (not event.run_id or run == event.run_id)
            and event.stamp < item.stamp + _HEARTBEAT_SEC]


def _replay_leases(activities, exits, now):
    """按事件时间重放；仅用同一平台、会话内仍在心跳窗的证据补全 Hook。"""
    latest, sessions, kept, bounds = {}, {}, set(), {}

    def preserve(item):
        # 保留跨进程回放仍需要的原事件。桥接链已保留的前缀不再遍历。
        scope = item.platform, item.session_id
        low, high = bounds.get(scope, (item.stamp, item.stamp))
        high = max(high, item.stamp)
        while item is not None and item.event_id not in kept:
            kept.add(item.event_id)
            low = min(low, item.stamp)
            item = item.evidence
        bounds[scope] = low, high

    for event in sorted(activities, key=lambda item: item.order):
        family = event.route.model_family if event.route else None
        if family:
            latest[family, event.platform] = event
        if event.stamp <= exits.get(event.platform, float("-inf")):
            continue
        tasks = sessions.setdefault((event.platform, event.session_id), {})
        if event.selected:
            if not (event.previous and event.session_id and event.run_id):
                continue
            old = tasks.pop((event.previous.model_family, event.run_id), None)
            if old and event.route and event.stamp < old.stamp + _HEARTBEAT_SEC:
                target = family, event.run_id
                if target not in tasks or old.order >= tasks[target].order:
                    tasks[target] = replace(old, route=event.route, event_id=event.event_id,
                                            selected=True, heartbeat=False, evidence=old)
            continue
        if event.heartbeat and event.session_id and (not family or not event.run_id):
            candidates = _tool_candidates(event, tasks)
            if not candidates and now < event.stamp + _HEARTBEAT_SEC:
                preserve(event)
            if len(candidates) > 1:
                if now < event.stamp + _HEARTBEAT_SEC:
                    for item in candidates:
                        preserve(item)
                continue
            if candidates:
                anchor = candidates[0]
                # 新心跳仍在上上次心跳窗内，中间那一步可以安全省略。
                parent = anchor.evidence
                if anchor.heartbeat and parent and event.stamp < parent.stamp + _HEARTBEAT_SEC:
                    anchor = parent
                match = candidates[0]
                event = replace(event, route=event.route or match.route, run_id=match.run_id, evidence=anchor)
            elif family is None:
                continue
            family = event.route.model_family
            latest[family, event.platform] = event
            if event.evidence and now < event.stamp + _HEARTBEAT_SEC:
                preserve(event)
        elif family is None:
            # 无模型的正式结束事件只能释放精确且唯一的回合。
            matches = [item for (_, run), item in tasks.items() if run == event.run_id
                       and event.stamp < item.stamp + _HEARTBEAT_SEC]
            if len(matches) == 1:
                source = matches[0].route
                latest[source.model_family, event.platform] = replace(event, route=source, evidence=matches[0])
                tasks.pop((source.model_family, event.run_id))
            continue
        if event.state in _LIVE_STATES:
            tasks[family, event.run_id] = event
        elif event.run_id:
            tasks.pop((family, event.run_id), None)
        else:
            for key in [key for key in tasks if key[0] == family]:
                del tasks[key]
    # 即使空闲窗口已过去，最近一次有明确归属的活动时间也须可重放。
    for event in latest.values():
        if event.evidence:
            preserve(event)
    # 保留证据时间段内的终止和选择，防止旧长 TTL 起点在冷回放时重新成为候选。
    for event in activities:
        span = bounds.get((event.platform, event.session_id))
        if span and event.state not in _LIVE_STATES:
            if span[0] - _HEARTBEAT_SEC <= event.stamp <= span[1]:
                kept.add(event.event_id)
    leases = {}
    for tasks in sessions.values():
        for event in tasks.values():
            if now < event.stamp + _HEARTBEAT_SEC:
                leases.setdefault((event.route.model_family, event.platform), []).append(event)
    return latest, leases, kept


def _source_snapshot(key, label, latest, leases, quota, now):
    working = [item for item in leases if item.state == "working"]
    display = max(working or leases, key=lambda item: item.order, default=latest)
    state = display.state
    if not leases and (state in _LIVE_STATES or now >= latest.stamp + latest.ttl):
        state = "idle"
    runs = [dict(session_id=item.session_id, run_id=item.run_id, state=item.state,
                 last_active_at=item.stamp) for item in leases]
    source = dict(platform=key, label=label, state=state, active_tasks=len(runs),
                  last_active_at=latest.stamp, quota=quota, runs=runs)
    return source, display


def _characters(activities, labels, pools, exits, config, now):
    latest, leases, kept = _replay_leases(activities, exits, now)
    groups = {}
    for (family, platform), event in latest.items():
        groups.setdefault(family, {})[platform] = event
    characters = []
    for family, platforms in sorted(groups.items()):
        displays = []
        for key, event in sorted(platforms.items()):
            available = pools.get(key, {})
            quota = available.get(family, available.get(""))
            displays.append(_source_snapshot(key, labels[key], event, leases.get((family, key), []), quota, now))
        sources = [source for source, _ in displays]
        primary, display = max(displays, key=lambda pair: (
            pair[0]["state"] == "working", bool(pair[0]["active_tasks"]),
            pair[0]["last_active_at"], pair[1].order))
        active_count = sum(source["active_tasks"] for source in sources)
        last_active = max(source["last_active_at"] for source in sources)
        hide = config["idle_hide_sec"]
        visible = bool(active_count or config["summon_mode"] == "always" or hide == 0
                       or now < last_active + hide)
        characters.append(dict(id=family, name=display.route.name, pack_id=display.route.pack_id,
                               state=primary["state"], active_task_count=active_count,
                               primary_platform=primary["platform"], sources=sources,
                               last_active_at=last_active, visible=visible))
        if primary["state"] == "working" and display.tool_name:
            characters[-1]["last_activity"] = dict(tool_name=display.tool_name, created_at=display.stamp)
    return characters, kept


def _provider_events(root, provider, key, epoch, now, mappings, report, revision):
    if not provider.status_cmd or epoch is None:
        return [], None
    events = []
    latest = None
    for run in (report or {}).get("runs", ()):
        stamp = run["updated_at"]
        state = "waiting_input" if run.get("awaiting_input") else run["state"]
        if stamp <= now < stamp + _TASK_TTL:
            entry = (stamp, "", state, _TASK_TTL, run["tool"])
            if latest is None or stamp >= latest[0]:
                latest = entry
        if epoch / 1e9 <= stamp <= now:
            # 同一缓存结果重复采样，必须沿用原始心跳，不能用采样时间续租。
            event_id = f"0probe/{key}/{run['session_id']}/{run['run_id']}/{stamp}/{run['state']}"
            model = None if run.get("model_unobserved") else run["model"]
            events.append(dict(id=event_id, type="activity", platform=key, model=model,
                               session_id=run["session_id"], run_id=run["run_id"], state=state,
                               tool_name=run["tool"], created_at=stamp, ttl_sec=_TASK_TTL))
    platform_event = (report or {}).get("platform_activity")
    if platform_event and platform_event["updated_at"] <= now < platform_event["updated_at"] + _TASK_TTL:
        latest = (platform_event["updated_at"], "", platform_event["state"], _TASK_TTL, "")
    history = _model_history(Path(root).absolute(), provider, revision, (key, (report or {}).get("scope_id")))
    return _remember_model_events(history, events, now, mappings), latest


def collect_snapshot(root, *, process_probe=None, sessions_dir=None, now=None, cleanup_expired=True,
                     quota_probe=None, cockpit_dir=None, provider_force=False, desktop_fallback=False):
    """采样一次。probe() 返回可执行文件名序列；sessions_dir=False 关闭 Codex 遥测。

    quota_probe() 可注入官方 rateLimits/read 的 result，False 禁止 Codex 实时额度查询。
    desktop_fallback 只读本地事件和未被覆盖的默认 Codex 会话，不调度外部探针。
    cockpit_dir 可显式指定 Cockpit 目录。now 为 Unix 秒。
    有效 quota 的 primary/secondary 窗口仅含 used_percent 及可选窗口分钟数、重置秒戳。
    """
    from .daemon import daemon_status

    paths = runtime(root)
    root = paths.user_root
    config = read_config_readonly(paths)
    enabled = config["enabled"]
    revision = sampling_revision(paths, config)
    sample = revision is not None
    sessions = sample and permission(paths, "sessions", source="codex")
    if not paths.isolated and (sessions_dir not in (None, False) or cockpit_dir is not None):
        invalid("只有隔离模式可指定模拟数据目录")
    if cockpit_dir is not None:
        cockpit_dir = checked_path(paths.external(cockpit_dir)) if sample else None
    cards = platform_registry._read(root)
    aliases = {card["agent"]: key for key, card in cards.items()}
    aliases.update({key: key for key in cards})
    for key, name in (("dsh", "DSH"), ("workbuddy", "WorkBuddy"), ("claude", "Claude")):
        if key not in aliases:
            cards[key] = dict(id=key, name=name, agent=key)
    packs = discover_packs(root)
    for key, pack in packs.items():
        if pack["mode"] == "crosspet":
            cards.setdefault(key, dict(id=key, name=pack["name"], agent=key, pack_only=True))
    for key in cards:
        aliases.setdefault(key, key)
    # Qoder CN 尚无旧平台卡，仅作为角色来源参与探测与聚合。
    labels = {key: card["name"] for key, card in cards.items()}
    model_aliases = dict(aliases)
    qoder = next((aliases[name] for name in ("qoder-cn", "qoder_cn", "qoder") if name in aliases),
                 "qoder-cn")
    labels.setdefault(qoder, "Qoder CN")
    for name in ("qoder-cn", "qoder_cn", "qoder"):
        model_aliases.setdefault(name, qoder)
    # 隔离采样只运行显式注册的离线探针，注入专项样例时不启动其他宿主。
    explicit_dirs = sessions_dir not in (None, False) or cockpit_dir is not None
    if not paths.isolated and (quota_probe is not None or sessions_dir is False):
        explicit_dirs = True
    registry = load_providers(paths, config) if sample and not explicit_dirs else {}
    providers = [p for p in registry.values() if p.enabled and (not paths.isolated or not p.builtin)
                 and (not p.needs_sessions or permission(paths, "sessions", source=p.id))]
    probe_reports = {}
    for provider in providers:
        key = model_aliases.setdefault(provider.id, provider.id)
        labels[key] = provider.label
        model_aliases[key] = key
        cards.setdefault(key, dict(id=key, name=provider.label, agent=key))
        if desktop_fallback:
            continue
        quotas = {}
        if provider.quota_cmd and not (key == "codex" and quota_probe is not None):
            for pool in provider.quota_pools:
                quotas[pool] = probe_provider(paths, provider, "quota", pool, force=provider_force)
        status = probe_provider(paths, provider, "status", force=provider_force) if provider.status_cmd else None
        probe_reports[provider.id] = quotas, status
    # 同步 CLI 可能在本次采样期间观察到新的 run；快照时钟应在获取报告后截取。
    now = time.time() if now is None else now
    rules = dict(config["custom_process_rules"])
    if qoder not in aliases:
        names = rules.get(qoder, [])
        rules[qoder] = [*(names if isinstance(names, list) else [names]), "qoder", "qoder_cn", "qoder-cn"]
    if process_probe is None and not paths.isolated:
        process_probe = _local_processes
    observed = None
    if sample and process_probe is not None:
        from .protocol import _switch_lock
        with _switch_lock(pet_dir(root), timeout=2):
            if sampling_revision(paths) == revision:
                observed = _running_platforms(labels, rules, process_probe)
    running = observed or set()
    marker = pet_dir(root) / "enabled"
    try:
        epoch = marker.stat().st_mtime_ns
    except FileNotFoundError:
        epoch = None
    history = _process_history(root, revision)
    exits = history.observe(observed, now)
    states, interactions = {}, []
    activities = []
    quota = None
    if cockpit_dir is not None and sessions_dir is None:
        sessions_dir = False
    legacy_codex = paths.isolated or explicit_dirs or quota_probe is not None
    if desktop_fallback:
        codex = registry.get("codex")
        legacy_codex = codex and codex.enabled and codex.builtin
    if sessions and legacy_codex and sessions_dir is not False:
        if paths.isolated and sessions_dir is None:
            sessions_dir = pet_dir(paths) / "codex_sessions"
        quota, task, codex_events = _codex_telemetry(paths, sessions_dir, now, epoch, config["model_mappings"])
        for event in codex_events:
            activity = _model_activity(event, model_aliases, config, packs)
            if activity:
                activities.append(activity)
        windows = {}
        if callable(quota_probe):
            try:
                windows = _live_windows(quota_probe())
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        quota = {name: dict(window) for name, window in windows.items()
                 if window.get("resets_at", now + 1) > now} or quota
        if task:
            states["codex"] = (task[0], "", task[1], _TASK_TTL, "")

    def platform(value):
        return aliases.get(value) if isinstance(value, str) else None

    latest_files, expired = {}, []
    for event, path, written in _events(root, now):
        activity = None
        if event["type"] == "activity" and epoch is not None and written >= epoch:
            activity = _model_activity(event, model_aliases, config, packs)
            if activity:
                activities.append(activity)
                if activity.route:
                    source = (activity.route.model_family, activity.platform)
                    if source not in latest_files or activity.order > latest_files[source][0]:
                        latest_files[source] = (activity.order, path)
        if now >= event["created_at"] + event["ttl_sec"]:
            if enabled and cleanup_expired and (not activity or now >= activity.stamp + _HEARTBEAT_SEC):
                expired.append((event["id"], path))
            continue
        key = platform(event.get("platform"))
        if event.get("type") == "activity" and key and event.get("state") in SUPPORTED_STATES:
            tool = event.get("tool_name")
            activity = (event["created_at"], event["id"], event["state"], event["ttl_sec"],
                        tool if isinstance(tool, str) else "")
            if key not in states or activity >= states[key]:
                states[key] = activity
        elif event.get("type") == "interaction":
            source, target = platform(event.get("from_platform")), platform(event.get("to_platform"))
            script = event.get("script")
            if source and target and isinstance(script, str) and script in INTERACTION_SCRIPTS:
                label = event.get("label")
                interactions.append(dict(id=event["id"], from_platform=source, to_platform=target,
                                         script=script, label=label if isinstance(label, str) else script,
                                         created_at=event["created_at"], ttl_sec=event["ttl_sec"]))
    quotas = {"codex": quota}
    pools = {"codex": {"": quota}}
    if cockpit_dir is not None:
        quotas["antigravity"] = _antigravity_quota(cockpit_dir, now)
        pools["antigravity"] = {"gemini": quotas["antigravity"],
                                "claude": read_antigravity_quota(cockpit_dir, now, "claude")[0]}
    for provider in providers:
        if desktop_fallback:
            continue
        key = model_aliases[provider.id]
        quota_reports, status = probe_reports[provider.id]
        pool_views = {pool: quota_view(report, now) for pool, report in quota_reports.items()}
        events, latest = _provider_events(root, provider, key, epoch, now, config["model_mappings"], status, revision)
        for pool, view in pool_views.items():
            if view is not None:
                pools.setdefault(key, {})[pool] = view
        primary_view = pool_views.get(provider.quota_pools[0])
        if primary_view is not None:
            quotas[key] = primary_view
        if latest is not None and (key not in states or latest > states[key]):
            states[key] = latest
        for event in events:
            activity = _model_activity(event, model_aliases, config, packs)
            if activity:
                activities.append(activity)
    platforms = []
    acknowledged = read_acknowledgements(root)
    for key, card in cards.items():
        state = states[key][2] if key in states else ("idle" if key in running else "offline")
        last_activity = None
        if key in states:
            stamp, _, _, _, tool = states[key]
            last_activity = dict(state=state, created_at=stamp)
            if tool:
                last_activity["tool_name"] = tool
        receipt = acknowledged.get(key)
        if isinstance(receipt, dict) and _number(receipt.get("created_at")):
            stamp = receipt["created_at"]
            if state == "done" and stamp >= last_activity["created_at"]:
                state = "idle"
            if (receipt.get("petted") is True and isinstance(receipt.get("id"), str)
                    and stamp <= now < stamp + 12):
                interactions.append(dict(id=receipt["id"], script="petted", platform=key,
                                         label="摸摸头", created_at=stamp, ttl_sec=12))
        view = dict(id=key, name=card["name"], state=state, quota=quotas.get(key),
                    last_activity=last_activity, pack_id=resolve_pack_id(key, packs, config))
        if card.get("pack_only"):
            view["pack_only"] = True
        platforms.append(view)
    active = {card["id"] for card in platforms if card["state"] != "offline"}
    codex = states.get("codex")
    if "antigravity" in active and codex and codex[2] == "working" and not any(
        item["script"] == "delegate_supervise" and item["from_platform"] == "antigravity" and
        item["to_platform"] == "codex" for item in interactions
    ):
        interactions.append(dict(id=f"delegate-{codex[1] or codex[0]}", from_platform="antigravity",
                                 to_platform="codex", script="delegate_supervise", label="派单督工",
                                 created_at=codex[0], ttl_sec=codex[3]))
    interactions.sort(key=lambda item: (item["created_at"], item["id"]))
    characters, evidence = _characters(activities, labels, pools, exits, config, now)
    # 每个角色来源保留最新召唤记录；仍在使用的稀疏心跳证据在租约到期后清理。
    remembered = {path for _, path in latest_files.values()}
    for event_id, path in expired:
        if path not in remembered and event_id not in evidence:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    if sample and sampling_revision(paths) != revision:
        platforms, characters, interactions = [], [], []
        enabled = read_config_readonly(paths)["enabled"]
        revision = None
    return dict(enabled=enabled, daemon=daemon_status(root), sampling_revision=revision,
                platforms=platforms, characters=characters,
                interactions=interactions, packs=packs, updated_at=now)
