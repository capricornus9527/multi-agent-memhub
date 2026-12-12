"""桌面收件口。扫描只给建议，确认移动和撤销共用不覆盖的文件操作。"""
import ctypes
import errno
import hashlib
import msvcrt
import os
from pathlib import Path
import re
import shutil
import stat
import uuid

from .catalog import Catalog, check_limit, open_file, plain_directory, plain_file, verified_info
from .db import file_lock
from .models import HubError, invalid, is_uuid4, now

_CATEGORIES = {
    "文档": {".doc", ".docx", ".pdf", ".txt", ".md", ".ppt", ".pptx"},
    "表格": {".xls", ".xlsx", ".csv"},
    "图片": {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"},
    "压缩包": {".zip", ".rar", ".7z", ".gz"},
    "笔记": {".ipynb"},
}
_HIDDEN = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM | stat.FILE_ATTRIBUTE_REPARSE_POINT


def resolve_desktop_dir(override=None):
    if override is None:
        # CSIDL_DESKTOPDIRECTORY | CSIDL_FLAG_DONT_VERIFY，遵循系统重定向且不创建桌面。
        buffer = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x4010, None, 0, buffer) != 0:
            invalid("无法定位当前用户桌面")
        override = buffer.value
    return plain_directory(override)


def _eligible(path, info):
    name = path.name.casefold()
    return (stat.S_ISREG(info.st_mode) and not info.st_file_attributes & _HIDDEN
            and not name.startswith(("~$", ".")) and not name.endswith(".lnk")
            and name not in ("desktop.ini", "zotero.sqlite"))


def _protected(root, cloud):
    protected = [root / "data", root / "views", root / ".git"]
    if cloud:
        protected.append(Path(cloud))
    return protected


def _check_restore(root, desktop, path, cloud):
    if (path.parent != desktop or desktop.drive.casefold() == "g:" or ":" in path.name
            or any(desktop.is_relative_to(p) or path == p for p in _protected(root, cloud))):
        invalid("原位置必须在锁定桌面，且不能位于 G 盘或受保护目录")


def _destination(root, raw, cloud):
    if not isinstance(raw, (str, Path)) or Path(raw).drive.casefold() == "g:":
        invalid("请指定非 G 盘的本机目标目录")
    directory = plain_directory(raw)
    if (directory.drive.casefold() == "g:" or ".git" in (p.casefold() for p in directory.parts)
            or any(directory.is_relative_to(p) or p.is_relative_to(directory) for p in _protected(root, cloud))):
        invalid("目标目录不能与云盘、数据库、视图或 Git 目录重叠")
    return directory


_set_info = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
_set_info.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong)
_set_info.restype = ctypes.c_int


class _RenameInfo(ctypes.Structure):
    _fields_ = [("ReplaceIfExists", ctypes.c_ubyte), ("RootDirectory", ctypes.c_void_p),
                ("FileNameLength", ctypes.c_ulong), ("FileName", ctypes.c_wchar * 1)]


def _set_file_info(stream, kind, data):
    handle = msvcrt.get_osfhandle(stream.fileno())
    if not _set_info(handle, kind, ctypes.byref(data), ctypes.sizeof(data)):
        raise ctypes.WinError(ctypes.get_last_error())


def _delete_handle(stream):
    _set_file_info(stream, 4, ctypes.c_ubyte(1))  # FileDispositionInfo


def _rename_handle(stream, destination):
    name = str(destination).encode("utf-16-le")
    data = ctypes.create_string_buffer(ctypes.sizeof(_RenameInfo) + len(name))
    info = _RenameInfo.from_buffer(data)
    info.ReplaceIfExists = False
    info.FileNameLength = len(name)
    ctypes.memmove(ctypes.addressof(data) + _RenameInfo.FileName.offset, name, len(name))
    _set_file_info(stream, 3, data)  # FileRenameInfo


def _digest(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _error(exc):
    if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (32, 33):
        return f"文件被占用或权限不足：{exc}"
    return str(exc)


def scan_desktop_inbox(root, *, desktop_dir=None, rules=None):
    desktop = resolve_desktop_dir(desktop_dir)
    catalog = Catalog(root)
    state = catalog.state.read_readonly()
    if rules is None:
        rules = {}
    if not isinstance(rules, dict):
        invalid("rules 必须是扩展名或分类到目标目录的映射")
    office = next((s["path"] for s in state["catalog_sources"] if s["source_type"] == "office_folder"), None)
    items = []
    for path in sorted(desktop.iterdir()):
        try:
            info = path.lstat()
            if not _eligible(path, info) or info.st_nlink > 1:
                continue
        except FileNotFoundError:
            continue
        ext = path.suffix.lower()
        category = next((k for k, extensions in _CATEGORIES.items() if ext in extensions), "其他")
        target = rules.get(ext, rules.get(category, rules.get("default", office or desktop / category)))
        item = dict(src_path=str(path), file_size=info.st_size, mtime_ns=info.st_mtime_ns,
                    category=category, sha256=None, occupied=False, suggested_dst_dir=str(target),
                    conflict=False, error=None)
        try:
            directory = _destination(catalog.root, target, state["cloud_dir"])
            item["conflict"] = os.path.lexists(directory / path.name)
        except (HubError, OSError) as exc:
            item["target_warning"] = str(exc)
        try:
            with open_file(path, delete=True) as stream:
                verified_info(stream, info)
                item["sha256"] = _digest(stream)
        except (OSError, HubError) as exc:
            item.update(occupied=isinstance(exc, OSError), error=_error(exc))
        items.append(item)
    return {"desktop_dir": str(desktop), "items": items}


def _place(stream, dest, policy, prepare, *, src=None, move_op=None):
    candidate = dest
    index = 0
    while True:
        prepare(candidate, os.fstat(stream.fileno()))
        try:
            if move_op:
                move_op(src, candidate)
            plain_directory(candidate.parent)
            _rename_handle(stream, candidate)
            return candidate
        except FileExistsError:
            if policy == "skip":
                return None
            if policy != "rename":
                invalid("原位已有同名文件，拒绝覆盖")
            index += 1
            candidate = dest.with_name(f"{dest.stem} ({index}){dest.suffix}")


def _cross_volume(src, stream, dest, policy, digest, original, prepare):
    plain_directory(dest.parent)
    temp = dest.parent / f".memhub-{uuid.uuid4().hex}.tmp"
    with open_file(temp, delete=True, create=True) as output:
        committed = False
        try:
            created = os.fstat(output.fileno())
            stream.seek(0)
            shutil.copyfileobj(stream, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
            output.seek(0)
            if _digest(output) != digest:
                invalid("跨盘副本 SHA256 校验失败")
            placed = _place(output, dest, policy, prepare)
            if placed is None:
                return None
            if not os.path.samestat(plain_file(placed), created):
                invalid("复制期间目标文件已变化")
            if not os.path.samestat(plain_file(src), original):
                invalid("复制期间源文件已变化")
            _delete_handle(stream)
            committed = True
            return placed
        finally:
            if not committed:
                _delete_handle(output)


def _identity(info):
    return f"{info.st_dev}:{info.st_ino}"


def _transfer(catalog, log, src, dest, policy, move_op, info, expected_hash, *, restoring=False):
    def prepare(candidate, actual):
        # 先提交本次占名的精确路径和文件身份。重名改道或跨盘发布时须刷新意图。
        if restoring:
            _check_restore(catalog.root, dest.parent, candidate, catalog.state.read_readonly()["cloud_dir"])
        else:
            log["dst_path"] = str(candidate)
        with catalog.write() as conn:
            conn.execute("""UPDATE inbox_move_log SET status=?,dst_path=?,restored_path=?,
                file_size=?,sha256=?,intent_id=?,error=NULL WHERE batch_id=? AND seq=?""",
                ("undoing" if restoring else "pending", log["dst_path"], str(candidate) if restoring else None,
                 info.st_size, digest, _identity(actual), log["batch_id"], log["seq"]))

    with open_file(src, delete=True) as stream:
        verified_info(stream, info)
        digest = _digest(stream)
        if not restoring:
            log["sha256"] = digest
        if expected_hash is not None and digest != expected_hash:
            invalid("文件已修改，SHA256 与确认值或移动日志不一致")
        current = plain_file(src)
        if (not os.path.samestat(info, current) or info.st_size != current.st_size
                or info.st_mtime_ns != current.st_mtime_ns):
            invalid("源文件已变化，请重新扫描")
        plain_directory(dest.parent)
        if src.drive.casefold() == dest.drive.casefold():
            try:
                return _place(stream, dest, policy, prepare, src=src, move_op=move_op)
            except OSError as exc:
                if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
                    raise
        else:
            prepare(dest, info)
        return _cross_volume(src, stream, dest, policy, digest, info, prepare)


def confirmed_digest(move, *, required=False):
    if not required and "expected_sha256" not in move and "sha256" not in move:
        return None
    value = move.get("expected_sha256", move.get("sha256"))
    if not isinstance(value, str) or not re.fullmatch("[0-9a-fA-F]{64}", value):
        invalid("已确认条目需要 64 位十六进制 expected_sha256 或 sha256")
    return value.lower()


def _apply_one(catalog, desktop, move, move_op, log):
    policy = move.get("on_conflict", "rename")
    if policy not in ("rename", "skip"):
        invalid("on_conflict 必须为 rename 或 skip")
    src = Path(log["src_path"])
    cloud = catalog.state.read_readonly()["cloud_dir"]
    _check_restore(catalog.root, desktop, src, cloud)
    info = plain_file(src)
    log["file_size"] = info.st_size
    if not _eligible(src, info):
        invalid("不支持移动该桌面文件")
    size, mtime = move.get("expected_size"), move.get("expected_mtime_ns")
    if (type(size) is not int or type(mtime) is not int or
            (size, mtime) != (info.st_size, info.st_mtime_ns)):
        invalid("源文件大小或修改时间与确认时不一致，请重新扫描")
    directory = _destination(catalog.root, move.get("dst_dir"), cloud)
    if directory == desktop:
        invalid("目标目录不能是原桌面")
    dest = directory / src.name
    log["dst_path"] = str(dest)
    placed = _transfer(catalog, log, src, dest, policy, move_op, info, confirmed_digest(move))
    if placed is None:
        log.update(status="skipped", error="目标重名，已跳过")
    else:
        log.update(status="moved", dst_path=str(placed))


def apply_inbox_moves(root, moves, *, desktop_dir=None, move_op=None):
    desktop = resolve_desktop_dir(desktop_dir)
    if not isinstance(moves, list) or not all(isinstance(m, dict) for m in moves):
        invalid("moves 必须是移动确认列表")
    catalog = Catalog(root)
    batch = str(uuid.uuid4())
    result = dict(batch_id=batch, moved=0, skipped=0, failed=0, items=[])
    confirmed = [(seq, m) for seq, m in enumerate(moves, 1) if m.get("confirmed") is True]
    if not confirmed:
        return result
    with catalog.write() as conn:
        conn.execute("INSERT INTO inbox_batch VALUES(?,'running',?,NULL)", (batch, now()))
    try:
        for seq, move in confirmed:
            log = dict(batch_id=batch, seq=seq, src_path=str(move.get("src_path", "")),
                       dst_path=str(move.get("dst_dir", "")), file_size=None, sha256=None,
                       status="pending", error=None, created_at=now())
            with catalog.write() as conn:
                conn.execute("""INSERT INTO inbox_move_log(batch_id,seq,src_path,dst_path,status,created_at)
                    VALUES(:batch_id,:seq,:src_path,:dst_path,:status,:created_at)""", log)
            try:
                _apply_one(catalog, desktop, move, move_op, log)
            except (OSError, HubError, ValueError) as exc:
                log.update(status="failed", error=_error(exc))
            with catalog.write() as conn:
                conn.execute("""UPDATE inbox_move_log SET status=:status,error=:error,dst_path=:dst_path,
                    file_size=:file_size,sha256=:sha256,intent_id=NULL WHERE batch_id=:batch_id AND seq=:seq""", log)
            result[log["status"]] += 1
            result["items"].append(log)
    finally:
        with catalog.write() as conn:
            conn.execute("UPDATE inbox_batch SET status='completed',finished_at=? WHERE batch_id=?", (now(), batch))
    return result


def inbox_history(root, *, limit=20):
    check_limit(limit)
    with Catalog(root).read_strict() as conn:
        if conn is None:
            return {"items": []}
        rows = conn.execute("""SELECT * FROM inbox_move_log WHERE batch_id IN (
            SELECT batch_id FROM inbox_move_log GROUP BY batch_id ORDER BY max(created_at) DESC LIMIT ?
        ) ORDER BY created_at DESC,seq DESC""", (limit,))
        return {"items": [dict(r) for r in rows]}


def _undo_one(catalog, desktop, log, on_conflict, move_op):
    dest, src = Path(log["src_path"]), Path(log["dst_path"])
    cloud = catalog.state.read_readonly()["cloud_dir"]
    _check_restore(catalog.root, desktop, dest, cloud)
    if not log["sha256"]:
        invalid("移动意图缺少 SHA256，请核对文件")
    _destination(catalog.root, src.parent, cloud)
    if log["status"] == "undoing" and log["restored_path"]:
        restored = Path(log["restored_path"])
        _check_restore(catalog.root, desktop, restored, cloud)
        if os.path.lexists(restored):
            if os.path.lexists(src):
                invalid("撤销中断，两端均有文件，请核对")
            info = plain_file(restored)
            with open_file(restored) as stream:
                actual = verified_info(stream, info)
                if _identity(actual) != log["intent_id"] or _digest(stream) != log["sha256"]:
                    invalid("撤销中断，恢复文件与意图不符")
            return restored
    info = plain_file(src)
    if log["status"] in ("pending", "undoing"):
        # 只在单端存在且身份可证实时续办。仅凭同名或同内容无法认定是本次移动。
        if _identity(info) != log["intent_id"] or (log["status"] == "pending" and os.path.lexists(dest)):
            invalid("移动中断，文件位置或身份不明确，请核对")
    return _transfer(catalog, log, src, dest, on_conflict, move_op, info, log["sha256"], restoring=True)


def undo_inbox_batch(root, batch_id, *, desktop_dir=None, on_conflict="error", move_op=None):
    if not is_uuid4(batch_id) or on_conflict not in ("error", "rename"):
        invalid("需要有效 batch_id，on_conflict 必须为 error 或 rename")
    desktop = resolve_desktop_dir(desktop_dir)
    catalog = Catalog(root)
    result = dict(batch_id=batch_id, undone=0, failed=0, items=[])
    if not catalog.path.exists():
        invalid("没有可撤销的移动日志")
    # 独立锁位串行化撤销，防止将仍在执行的 undoing 当作中断接管。文件操作不占 SQLite 写锁。
    with file_lock(catalog.lock, offset=1):
        with catalog.write() as conn:
            batch = conn.execute("SELECT status FROM inbox_batch WHERE batch_id=?", (batch_id,)).fetchone()
            if not batch:
                invalid("未找到该移动批次")
            if batch["status"] != "completed":
                raise HubError("CONFLICT_PENDING", "移动批次尚未完成，请稍后撤销")
            rows = conn.execute("""SELECT * FROM inbox_move_log WHERE batch_id=?
                AND status IN ('moved','pending','undoing') ORDER BY seq DESC""", (batch_id,)).fetchall()
        for row in rows:
            log = dict(row)
            try:
                placed = _undo_one(catalog, desktop, log, on_conflict, move_op)
                log.update(status="undone", error=None, undone_at=now(), restored_path=str(placed))
                result["undone"] += 1
            except (OSError, HubError, ValueError) as exc:
                log["error"] = _error(exc)
                result["failed"] += 1
            if log["status"] in ("moved", "undone"):
                log["intent_id"] = None
            with catalog.write() as conn:
                conn.execute("""UPDATE inbox_move_log SET status=:status,error=:error,undone_at=:undone_at,
                    restored_path=:restored_path,intent_id=:intent_id WHERE batch_id=:batch_id AND seq=:seq""", log)
            result["items"].append(log)
    return result
