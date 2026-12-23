"""跨进程停写。共享句柄覆盖整次命令或宿主寿命，迁移要求两个根均能独占。"""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import hashlib
import json
import os
import time
import uuid
import _winapi

from .config import checked_path, data_path, overlaps
from .models import HubError, compact, invalid, is_uuid4


def key(root):
    return hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()


def control(paths):
    folder = paths.control_root
    if any(overlaps(folder, root) for root in (paths.install_root, paths.user_root)):
        invalid("迁移协调区必须独立于程序和数据目录")
    return checked_path(folder)


def read_state(path):
    try:
        data = json.loads(checked_path(path).read_text("utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise HubError("RECOVERY_REQUIRED", "迁移记录不可读，需核对恢复点") from exc


def save_state(path, data):
    checked_path(path)
    temp = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            stream.write(compact(data))
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(6):
            try:
                os.replace(temp, path)
                break
            except PermissionError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32) or attempt == 5:
                    raise
                time.sleep(0.01 * 2 ** attempt)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _handle(path, exclusive, existing):
    # Windows 在同进程和跨进程均检查共享模式。打开即登记，进程异常退出由系统释放。
    try:
        handle = _winapi.CreateFile(str(checked_path(path)), _winapi.GENERIC_READ,
                                    0 if exclusive else 1, 0,
                                    _winapi.OPEN_EXISTING if existing else 4, 0x00200000, 0)
    except FileNotFoundError:
        if not existing:
            raise
        yield
        return
    except OSError as exc:
        if exc.winerror in (32, 33):
            raise HubError("MIGRATION_BUSY", "存在活动服务或迁移，请停写后重试") from exc
        raise
    try:
        yield
    finally:
        _winapi.CloseHandle(handle)


@contextmanager
def access(paths, *, exclusive=False, readonly=False):
    folder = control(paths)
    if not readonly:
        folder.mkdir(parents=True, exist_ok=True)
    with ExitStack() as handles:
        for root in sorted((paths.install_root, paths.user_root), key=lambda p: os.path.normcase(str(p))):
            handles.enter_context(_handle(folder / (key(root) + ".lock"), exclusive, readonly))
        yield


LEGACY_LOCKS = tuple("data/" + name + ".lock" for name in (
    "roundtable_engine", "roundtable", "roundtable_codex", "roundtable_agy", "cloud", "sync", "catalog",
    "request", "write", "local_state", "ui_prefs", "finalize", "history", "steward", "session_grants", "governance/baseline",
    "pet/.daemon", "pet/.desktop",
    "pet/.config", "pet/.control")) + ("integrations/.platforms.lock",)


def _pending_files(paths, root):
    # 旧收件进程在两次目录事务之间仍持有源文件的 DELETE 句柄。
    # 排除已在途的移动只需检验共享模式，不读取文件内容或重试移动。
    from .migration_db import _reader

    database = data_path(root, "data/catalog.sqlite3")
    if not database.is_file():
        return set()
    result = set()
    with _reader(database) as conn:
        if not conn.execute("SELECT 1 FROM pragma_table_info('inbox_move_log') WHERE name='intent_id'").fetchone():
            return result
        for row in conn.execute("""SELECT src_path,dst_path,restored_path FROM inbox_move_log
                                   WHERE status IN ('pending','undoing') AND intent_id IS NOT NULL"""):
            for raw in row:
                if raw:
                    path = checked_path(paths.external(Path(raw)))
                    if path.exists():
                        if not path.is_file():
                            invalid("收件意图文件类型已改变，须核对原位置")
                        result.add(path)
    return result


@contextmanager
def legacy_locks(paths, root):
    """旧程序不识别协调区。离线确认后非阻塞排除旧模块的所有字节偏移。"""
    with ExitStack() as handles:
        for name in LEGACY_LOCKS:
            path = data_path(root, name)
            if path.parent.is_dir():
                handles.enter_context(_handle(path, True, False))
        for path in sorted(_pending_files(paths, root)):
            handles.enter_context(_handle(path, True, True))
        yield


def journal_path(paths):
    return control(paths) / (key(paths.user_root) + ".json")


def journal(paths):
    row = read_state(journal_path(paths))
    if row is not None and (row.get("target") != key(paths.user_root) or not is_uuid4(row.get("batch"))
                            or not isinstance(row.get("source"), str) or not isinstance(row.get("original"), str)
                            or row.get("phase") not in ("copying", "verified", "installed", "active", "rolled_back")
                            or row["phase"] in ("verified", "installed", "active") and
                            (not is_uuid4(row.get("dataset")) or not isinstance(row.get("verified"), str))):
        raise HubError("RECOVERY_REQUIRED", "迁移记录与目标不一致")
    return row
