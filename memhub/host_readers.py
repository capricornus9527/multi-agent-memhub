"""供模型目录、管家与可选桌宠共用的本地元数据读取函数。"""
from contextlib import closing, contextmanager, ExitStack
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from .models import HubError


_SESSION_SCAN_LIMIT = 256 * 1024
_MODEL_ID = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9._-]*/)*[A-Za-z0-9][A-Za-z0-9._:@+-]*")


def clean_model_name(value):
    """保留模型标识的大小写、命名空间和版本；拒绝控制符、多词正文及截断碰撞。"""
    if not isinstance(value, str) or len(value) > 128:
        return ""
    name = value.strip(" ")
    return name if _MODEL_ID.fullmatch(name) else ""


def clean_metadata(value, *, model=False):
    """仅收取有界的单个标识符；保留原始大小写以便区分会话与请求。"""
    if model:
        return clean_model_name(value)
    if not isinstance(value, str) or len(value) > 128:
        return ""
    name = value.strip(" ")
    return name if re.fullmatch(r"[\w][\w.:@+-]*", name) else ""


def _plain_file(path):
    """跳过重定向、硬链接与设备，避免读取同名诱饵或清理其他位置的文件。"""
    if path.resolve() != path.absolute():
        return False
    info = path.stat(follow_symlinks=False)
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _number(value):
    return type(value) in (int, float) and -1e20 < value < 1e20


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


@contextmanager
def _reader(path):
    if not _plain_file(path):
        raise OSError("无可读数据库")
    wal, shm, journal = (Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))
    uri = path.as_uri() + "?mode=ro&readonly_shm=1"
    with ExitStack() as stack:
        if wal.exists() or shm.exists():
            # Windows 的 rb 句柄不共享删除；保持原旁文件到查询结束，避免 WAL 切换。
            # readonly_shm 让 SQLite VFS 以只读方式打开 SHM，不能创建或修改 WAL 索引。
            for sidecar in (wal, shm):
                if not _plain_file(sidecar):
                    raise OSError("数据库旁文件不可用")
                stack.enter_context(sidecar.open("rb"))
        else:
            if os.name == "nt":
                import _winapi
                handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1, 0,
                                            _winapi.OPEN_EXISTING, 0, 0)
                stack.callback(_winapi.CloseHandle, handle)
            if any(p.exists() for p in (wal, shm, journal)):
                raise OSError("数据库日志正在切换")
            # 已完成检查点的 WAL 库可能没有旁文件，普通 mode=ro 打开可能创建它们。
            uri += "&immutable=1"
        db = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=0.1)))
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        yield db


@contextmanager
def _cockpit_reader(path):
    from .db import check_database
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
