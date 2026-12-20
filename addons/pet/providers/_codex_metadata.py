"""从 Codex 分页历史读取回合元数据。只查询固定列，不读取对话或工具正文。"""
from contextlib import closing, contextmanager, ExitStack
import os
from pathlib import Path
import sqlite3

from addons.pet.collectors import _plain_file
from addons.pet.protocol import clean_metadata


_STATES = {"inProgress": "working", "completed": "done", "failed": "error", "interrupted": "idle"}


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


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def read_codex_runs(home, now, *, owner=None, limit=32):
    """返回最近一天的 (runs, owner)，owner 为 (creator_account_id, creator_user_id)。"""
    home = Path(home).absolute()
    try:
        with _reader(home / "state_5.sqlite") as state, _reader(home / "thread_history_1.sqlite") as history:
            return _runs(state, history, now, owner, limit)
    except (OSError, RuntimeError, sqlite3.Error):
        return [], None


def _runs(state, history, now, owner, limit):
    thread_cols = _columns(state, "threads")
    turn_cols = _columns(history, "thread_turns")
    item_cols = _columns(history, "thread_items")
    account, user = (key if key in thread_cols else "NULL"
                     for key in ("creator_account_id", "creator_user_id"))
    visible = "AND NOT archived" if "archived" in thread_cols else ""
    thread_info = f"SELECT model,{account},{user} FROM threads WHERE id=? {visible}"
    turn_model = "model" if "model" in turn_cols else "NULL"
    order = "rollout_ordinal" if "rollout_ordinal" in turn_cols else "started_at"
    item_times = [f"coalesce({key},0)" for key in ("created_at_ms", "started_at_ms", "completed_at_ms")
                  if key in item_cols]
    latest_item = None
    if item_times and {"thread_id", "turn_id"} <= item_cols:
        expr = item_times[0] if len(item_times) == 1 else f"max({','.join(item_times)})"
        latest_item = f"SELECT max({expr}) FROM thread_items WHERE thread_id=? AND turn_id=?"
    since = now - 86400
    rows = history.execute(f"""
        SELECT thread_id,turn_id,status,started_at,completed_at,{turn_model}
        FROM thread_turns
        WHERE status='inProgress' OR started_at>=? OR completed_at>=?
        ORDER BY status='inProgress' DESC, max(coalesce(started_at,0),coalesce(completed_at,0)) DESC
        LIMIT 512""", (since, since))
    threads, observed = {}, []
    for session, turn, status, start, end, model in rows:
        if status not in _STATES or not clean_metadata(session) or not clean_metadata(turn):
            continue
        if session not in threads:
            info = state.execute(thread_info, (session,)).fetchone()
            newest = history.execute(f"SELECT turn_id FROM thread_turns WHERE thread_id=? "
                                     f"ORDER BY {order} DESC,turn_id DESC LIMIT 1", (session,)).fetchone()
            threads[session] = info, newest[0]
        info, newest = threads[session]
        if info is None:
            continue
        scope = tuple(v if isinstance(v, str) and v else None for v in info[1:])
        if owner is not None and owner != scope:
            continue
        times = [v for v in (start, end) if type(v) in (int, float) and 0 < v <= now]
        if latest_item:
            ms, = history.execute(latest_item, (session, turn)).fetchone()
            if type(ms) in (int, float) and 0 < ms <= now * 1000:
                times.append(ms / 1000)
        stamp = max(times, default=0)
        if stamp < since or not stamp:
            continue
        # threads.model 是当前选择，不能把它倒填到该线程此前的其他回合。
        raw_model = info[0] if model is None and turn == newest else model
        run = dict(session_id=session, run_id=turn, state=_STATES[status],
                   model=clean_metadata(raw_model, model=True), tool="", updated_at=stamp)
        if raw_model is None:
            run["model_unobserved"] = True
        observed.append((run, scope))
    observed.sort(key=lambda item: item[0]["updated_at"], reverse=True)
    if not observed:
        return [], None
    scope = observed[0][1]
    return [run for run, account in observed if account == scope][:limit], scope
