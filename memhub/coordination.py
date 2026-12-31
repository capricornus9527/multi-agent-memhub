"""跨进程停写。共享句柄覆盖整次命令或宿主寿命，迁移要求两个根均能独占。"""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import hashlib
import json
import os
import time
import uuid
import _winapi

from .config import checked_path, data_path, desktop_root, overlaps
from .db import SCHEMA_VERSION
from .models import HubError, compact, invalid, is_uuid4


def key(root):
    return hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()


def control(paths):
    return _checked_control(paths, paths.control_root)


def _root_control(paths):
    # 迁移日志按数据根定位。--local-app-data 仍决定应用级凭据和历史登记位置。
    folder = paths.sandbox / "coordination" if paths.isolated else paths.user_root.parent / "MemHub-Control"
    return _checked_control(paths, folder)


def _checked_control(paths, folder):
    if any(overlaps(folder, root) for root in (paths.install_root, paths.user_root)):
        invalid("迁移协调区必须独立于程序和数据目录")
    return checked_path(folder)


def read_state(path, *, object_pairs_hook=None):
    try:
        data = json.loads(checked_path(path).read_text("utf-8"), object_pairs_hook=object_pairs_hook)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise HubError("RECOVERY_REQUIRED", "迁移记录不可读，需核对恢复点") from exc


def schema_declaration():
    return dict(schema_version=SCHEMA_VERSION, archive_schema_version=1,
                data_schema_min=SCHEMA_VERSION, data_schema_max=SCHEMA_VERSION,
                requires_exclusive_upgrade=True)


def check_schema(doc, *, package=False, legacy_layout=False):
    """独占升级声明描述目标版本。exclusive_migration 则是尚未解除的停写标记。"""
    main = doc.get("schema_version", SCHEMA_VERSION)
    archive = doc.get("archive_schema_version", 1)
    lo, hi = doc.get("data_schema_min"), doc.get("data_schema_max")
    required = doc.get("requires_exclusive_upgrade")
    bounded = package or "data_schema_min" in doc or "data_schema_max" in doc
    identified = "schema_version" in doc or bounded
    newer = max(v for v in (SCHEMA_VERSION, main, lo) if type(v) is int)
    if (doc.get("exclusive_migration") is True or required is True and not identified
            or newer > SCHEMA_VERSION or type(archive) is int and archive > 1):
        reason = (f"主库 v{newer}" if newer > SCHEMA_VERSION else
                  f"档案库 v{archive}" if type(archive) is int and archive > 1 else "当前声明")
        raise HubError("SCHEMA_MISMATCH",
                       f"EXCLUSIVE_MIGRATION：{reason} 需要独占迁移，请停止所有宿主，使用新版 Setup 核对数据根"
                       "和程序、数据成对恢复点。未提交时回滚事务，尚无新版写入时才可成对恢复。"
                       "已有新版写入或撤回时须使用兼容程序，禁止只切回 v5 或恢复旧快照。")
    # v5 只作为待升级数据根，不可作为更新包、回退目标或程序清单。
    legacy = legacy_layout and not package and main == 5
    expected = not legacy
    if (type(main) is not int or not (legacy or main == SCHEMA_VERSION)
            or type(archive) is not int or archive != 1
            or doc.get("exclusive_migration", False) is not False
            or (bounded or "requires_exclusive_upgrade" in doc) and required is not expected
            or bounded and (type(lo) is not int or type(hi) is not int or lo != main or hi != main)):
        raise HubError("SCHEMA_MISMATCH", "数据兼容声明无效或不支持当前版本，请核对安装清单及恢复点。")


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
def _register(root, exclusive):
    """以无名额上限的共享句柄登记，同一根跨会话互斥，无需为只读进程创建锁文件。"""
    import ctypes as c

    kernel = c.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateEventExW
    create.restype = c.c_void_p
    inspect = kernel.OpenEventW
    inspect.restype = c.c_void_p
    prefix = "Global\\MemoBridge-" + key(root)
    own, opposite = ("-exclusive", "-shared") if exclusive else ("-shared", "-exclusive")
    # 先发布自己的句柄，再查对方。并发竞争最多双方退让，不可能双方都通过。
    # 事件只用于存在性检测，最后一个进程退出（含强杀）时由系统自动清理。
    c.set_last_error(0)
    handle = create(None, prefix + own, 0, _winapi.SYNCHRONIZE)
    if not handle:
        raise c.WinError(c.get_last_error())
    try:
        if exclusive and c.get_last_error() == _winapi.ERROR_ALREADY_EXISTS:
            raise HubError("MIGRATION_BUSY", "存在独占迁移，请停写后重试")
        other = inspect(_winapi.SYNCHRONIZE, False, prefix + opposite)
        if other:
            _winapi.CloseHandle(other)
            raise HubError("MIGRATION_BUSY", "存在活动服务或迁移，请停写后重试")
        if c.get_last_error() != 2:  # ERROR_FILE_NOT_FOUND 才能认定对方不存在。
            raise c.WinError(c.get_last_error())
        yield
    finally:
        _winapi.CloseHandle(handle)


@contextmanager
def access(paths, *, exclusive=False, readonly=False):
    folder = control(paths)
    with ExitStack() as handles:
        # 版本切换时，即使目标数据根也改变，仍与旧版本共享稳定入口的登记。
        roots = {paths.install_root, paths.user_root}
        if base := desktop_root(paths.install_root):
            roots.add(base)
        ordered = sorted(roots, key=lambda p: os.path.normcase(str(p)))
        for root in ordered:
            handles.enter_context(_register(root, exclusive))
        # 保留旧版进程可识别的文件锁。首次只读即使无文件也已完成跨进程登记。
        if not readonly:
            folder.mkdir(parents=True, exist_ok=True)
            if exclusive and (receipts := _root_control(paths)) != folder:
                receipts.mkdir(parents=True, exist_ok=True)
        for root in ordered:
            handles.enter_context(_handle(folder / (key(root) + ".lock"), exclusive, readonly))
        # 上次独占迁移进程可能已退出。取得锁并不代表持久化停写要求已解除。
        journal(paths)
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
    return _root_control(paths) / (key(paths.user_root) + ".json")


def journal(paths):
    from .local_state import unique_keys

    path = journal_path(paths)
    row = read_state(path, object_pairs_hook=unique_keys)
    if row is not None:
        check_schema(row)
    legacy = control(paths) / path.name
    if legacy != path:
        old = read_state(legacy, object_pairs_hook=unique_keys)
        if old is not None:
            check_schema(old)
            if row is not None and old != row:
                raise HubError("RECOVERY_REQUIRED", "新旧迁移记录冲突，请核对成对恢复点")
            row = old
    if row is not None and (row.get("target") != key(paths.user_root) or not is_uuid4(row.get("batch"))
                            or not isinstance(row.get("source"), str) or not isinstance(row.get("original"), str)
                            or row.get("phase") not in ("copying", "verified", "installed", "active", "rolled_back")
                            or row["phase"] in ("verified", "installed", "active") and
                            (not is_uuid4(row.get("dataset")) or not isinstance(row.get("verified"), str))):
        raise HubError("RECOVERY_REQUIRED", "迁移记录与目标不一致")
    return row
