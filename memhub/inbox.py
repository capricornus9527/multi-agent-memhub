"""桌面收件口。扫描只给建议，确认移动和撤销共用不覆盖的文件操作。"""
import _winapi
from contextlib import contextmanager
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

from .catalog import (Catalog, check_limit, covers_directory, directory_identity, open_file, plain_directory,
                      plain_file, verified_info)
from .config import is_protected, overlaps, protected_storage, test_host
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


def resolve_desktop_dir(override=None, *, paths=None):
    if override is None:
        if (paths is not None and paths.isolated) or test_host() is not None:
            raise HubError("FORBIDDEN", "隔离模式须提供模拟桌面")
        # CSIDL_DESKTOPDIRECTORY | CSIDL_FLAG_DONT_VERIFY，遵循系统重定向且不创建桌面。
        buffer = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x4010, None, 0, buffer) != 0:
            invalid("无法定位当前用户桌面")
        override = buffer.value
    else:
        if paths is None or not paths.isolated or not isinstance(override, (str, Path)):
            invalid("仅隔离模式可指定模拟桌面")
        override = paths.external(override)
    return plain_directory(override)


def _eligible(path, info):
    name = path.name.casefold()
    return (stat.S_ISREG(info.st_mode) and not info.st_file_attributes & _HIDDEN
            and not name.startswith(("~$", ".")) and not name.endswith(".lnk")
            and name not in ("desktop.ini", "zotero.sqlite"))


def _protected(paths, cloud):
    protected = [paths.install_root, *protected_storage(paths)]
    if cloud:
        protected.append(Path(cloud))
    return protected


def _check_restore(paths, desktop, path, cloud):
    if (path.parent != desktop or desktop.drive.casefold() == "g:" or ":" in path.name
            or any(desktop.is_relative_to(p) or path == p for p in _protected(paths, cloud))):
        invalid("原位置必须在锁定桌面，且不能位于 G 盘或受保护目录")


def _destination(paths, raw, cloud):
    if not isinstance(raw, (str, Path)) or Path(raw).drive.casefold() == "g:":
        invalid("请指定非 G 盘的本机目标目录")
    directory = plain_directory(paths.external(raw))
    if (directory.drive.casefold() == "g:" or ".git" in (p.casefold() for p in directory.parts)
            or is_protected(paths, directory) or overlaps(directory, paths.install_root)
            or cloud and overlaps(directory, Path(cloud))):
        invalid("目标目录不能与程序、用户数据、云盘或 Git 目录重叠")
    for parent in (directory, *directory.parents):
        # 隔离时不能向上探测夹具外的项目，夹具本身也可能由模拟版本库包围。
        if paths.isolated and paths.user_root.is_relative_to(parent):
            break
        try:
            (parent / ".git").lstat()
        except FileNotFoundError:
            continue
        invalid("目标目录不能位于 Git 工作树内")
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


def _target_credentials(catalog, state, directory):
    sources = list(catalog.checked_sources(state, directory=directory))
    if any(s.get("status") not in (None, "active") for s in sources):
        invalid("目标来源已暂停或待核")
    # 对外保留最近来源的编号。所有上级来源及最终子目录各有独立身份，不能相互替代。
    sources.sort(key=lambda s: (-len(Path(s["path"]).parts), s["source_type"] != "office_folder", s["id"]))
    source = sources[0] if sources else {}
    chain = []
    for s in sources:
        root_id = s.get("directory_id") or directory_identity(catalog.runtime.external(s["path"]))
        chain.append(dict(source_id=s["id"], mode=s["mode"], binding_revision=s.get("binding_revision"),
                          directory_id=root_id))
    return dict(suggested_source_id=source.get("id"),
                suggested_dst_identity=dict(directory_id=directory_identity(directory),
                                            binding_revision=source.get("binding_revision"), sources=chain))


def _confirmed_destination(catalog, move, state):
    mode = move.get("dst_mode")
    suggested = mode == "suggested" or "suggested_source_id" in move or "suggested_dst_identity" in move
    try:
        directory = _destination(catalog.runtime, move.get("dst_dir"), state["cloud_dir"])
        if mode == "path_only" and not suggested:
            return directory, directory_identity(directory)
        # 兼容只传路径的旧预览。即使没有凭据，也不能越过已登记来源的暂停状态。
        expected = _target_credentials(catalog, state, directory)
    except (HubError, OSError) as exc:
        invalid(f"目标目录不可用，请重新扫描：{exc}")
    if mode not in (None, "suggested") or (suggested and not expected.items() <= move.items()):
        invalid("目标来源或目录身份已变，或建议凭据不完整，请重新扫描")
    return directory, expected


def scan_desktop_inbox(root, *, desktop_dir=None, rules=None):
    catalog = Catalog(root)
    desktop = resolve_desktop_dir(desktop_dir, paths=catalog.runtime)
    state = catalog.state.read_readonly()
    if any(desktop.is_relative_to(p) for p in _protected(catalog.runtime, state["cloud_dir"])):
        invalid("不能扫描受保护目录")
    if rules is None:
        rules = {}
    if not isinstance(rules, dict):
        invalid("rules 必须是扩展名或分类到目标目录的映射")
    previews = {}

    def preview(target):
        key = str(target)
        if key not in previews:
            try:
                directory = _destination(catalog.runtime, target, state["cloud_dir"])
                previews[key] = dict(suggested_dst_dir=str(directory),
                                     **_target_credentials(catalog, state, directory))
            except (HubError, OSError) as exc:
                # 保留尚未创建的桌面分类路径提示，但不能把失效的登记路径当作分类目录兜底。
                covered = any(covers_directory(s, Path(key)) for s in state["catalog_sources"])
                previews[key] = dict(suggested_dst_dir="" if covered else key, target_warning=str(exc))
        return previews[key]

    office = next((s["path"] for s in state["catalog_sources"] if s["source_type"] == "office_folder"
                   and preview(s["path"])["suggested_dst_dir"]), None)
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
                    category=category, sha256=None, occupied=False, conflict=False, error=None, **preview(target))
        if "target_warning" not in item:
            item["conflict"] = os.path.lexists(Path(item["suggested_dst_dir"]) / path.name)
        try:
            with open_file(path, delete=True) as stream:
                verified_info(stream, info)
                item["sha256"] = _digest(stream)
        except (OSError, HubError) as exc:
            item.update(occupied=isinstance(exc, OSError), error=_error(exc))
        items.append(item)
    return {"desktop_dir": str(desktop), "items": items}


def _place(stream, dest, policy, prepare, guard, *, src=None, move_op=None):
    candidate = dest
    index = 0
    while True:
        prepare(candidate, os.fstat(stream.fileno()))
        try:
            if move_op:
                move_op(src, candidate)
            with guard():
                _rename_handle(stream, candidate)
            return candidate
        except FileExistsError:
            if policy == "skip":
                return None
            if policy != "rename":
                invalid("原位已有同名文件，拒绝覆盖")
            index += 1
            candidate = dest.with_name(f"{dest.stem} ({index}){dest.suffix}")


def _cross_volume(src, stream, dest, policy, digest, original, prepare, guard):
    temp = dest.parent / f".memhub-{uuid.uuid4().hex}.tmp"
    # 在保护范围内创建文件，避免把临时副本写入已经失效的目录。大文件复制不占状态锁。
    with guard():
        output = open_file(temp, delete=True, create=True)
    with output:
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
            placed = _place(output, dest, policy, lambda candidate, actual: prepare(candidate, actual, temp), guard)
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


def _transfer(catalog, log, src, dest, policy, move_op, info, expected_hash, *, recheck):
    restoring = recheck is None

    @contextmanager
    def guard():
        if restoring:
            plain_directory(dest.parent)
            yield
        else:
            with file_lock(catalog.state.lock):
                recheck()
                yield

    def prepare(candidate, actual, temp=None):
        # 先提交本次占名的精确路径和文件身份。重名改道或跨盘发布时须刷新意图。
        intent = _identity(actual)
        if restoring:
            _check_restore(catalog.runtime, dest.parent, candidate, catalog.state.read_readonly()["cloud_dir"])
            if temp is not None:
                # 跨卷撤销的原件与已刷盘副本同时存在。重启时须能分别证明其身份。
                intent = f"{_identity(info)}|{intent}|{temp.name}"
        else:
            log["dst_path"] = str(candidate)
        with catalog.write() as conn:
            conn.execute("""UPDATE inbox_move_log SET status=?,dst_path=?,restored_path=?,
                file_size=?,sha256=?,intent_id=?,error=NULL WHERE batch_id=? AND seq=?""",
                ("undoing" if restoring else "pending", log["dst_path"], str(candidate) if restoring else None,
                 info.st_size, digest, intent, log["batch_id"], log["seq"]))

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
                return _place(stream, dest, policy, prepare, guard, src=src, move_op=move_op)
            except OSError as exc:
                if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
                    raise
        else:
            prepare(dest, info)
        return _cross_volume(src, stream, dest, policy, digest, info, prepare, guard)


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
    state = catalog.state.read_readonly()
    _check_restore(catalog.runtime, desktop, src, state["cloud_dir"])
    info = plain_file(src)
    log["file_size"] = info.st_size
    if not _eligible(src, info):
        invalid("不支持移动该桌面文件")
    size, mtime = move.get("expected_size"), move.get("expected_mtime_ns")
    if (type(size) is not int or type(mtime) is not int or
            (size, mtime) != (info.st_size, info.st_mtime_ns)):
        invalid("源文件大小或修改时间与确认时不一致，请重新扫描")
    # 旧客户端只给路径，也须固定首次核验结果。之后来源消失不能按手选目录重新解释。
    initial = _confirmed_destination(catalog, move, state)
    directory, _ = initial

    def recheck():
        if _confirmed_destination(catalog, move, catalog.state.read_readonly()) != initial:
            invalid("目标来源或目录身份已变，请重新扫描")

    if directory == desktop:
        invalid("目标目录不能是原桌面")
    dest = directory / src.name
    log["dst_path"] = str(dest)
    # 打开目录本身，不共享删除。核对到发布期间不允许把目标换成另一个目录或联接。
    try:
        handle = _winapi.CreateFile(str(directory), 1, 0x1 | 0x2, 0, _winapi.OPEN_EXISTING,
                                    0x02000000 | 0x00200000, 0)
    except OSError as exc:
        invalid(f"目标目录无法锁定，请重新扫描：{exc}")
    try:
        # 首次核验与拿到句柄之间也可能换址，跨卷时不得先把临时副本写入新目录。
        recheck()
        placed = _transfer(catalog, log, src, dest, policy, move_op, info, confirmed_digest(move), recheck=recheck)
    finally:
        _winapi.CloseHandle(handle)
    if placed is None:
        log.update(status="skipped", error="目标重名，已跳过")
    else:
        log.update(status="moved", dst_path=str(placed))


def _batch_offset(batch):
    # 0 是目录写锁，1 是撤销锁。每个移动批次另持一个锁位直到最后一次提交。
    return 2 + uuid.UUID(batch).int % (2**30)


def apply_inbox_moves(root, moves, *, desktop_dir=None, move_op=None):
    catalog = Catalog(root)
    desktop = resolve_desktop_dir(desktop_dir, paths=catalog.runtime)
    if not isinstance(moves, list) or not all(isinstance(m, dict) for m in moves):
        invalid("moves 必须是移动确认列表")
    batch = str(uuid.uuid4())
    result = dict(batch_id=batch, moved=0, skipped=0, failed=0, items=[])
    confirmed = [(seq, m) for seq, m in enumerate(moves, 1) if m.get("confirmed") is True]
    if not confirmed:
        return result
    catalog.initialize()
    with file_lock(catalog.lock, offset=_batch_offset(batch)):
        return _apply_batch(catalog, desktop, batch, confirmed, result, move_op)


def _apply_batch(catalog, desktop, batch, confirmed, result, move_op):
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
                    file_size=:file_size,sha256=:sha256,
                    intent_id=CASE WHEN :status='moved' THEN intent_id END
                    WHERE batch_id=:batch_id AND seq=:seq""", log)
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


def _resume_copy(src, restored, intent, digest):
    source_id, copy_id, temp_name = intent.groups()
    temp = restored.with_name(temp_name)
    try:
        copied = plain_file(temp)
        published = False
    except FileNotFoundError:
        copied = plain_file(restored)
        published = True
    with open_file(restored if published else temp, delete=not published) as output:
        if _identity(verified_info(output, copied)) != copy_id or _digest(output) != digest:
            invalid("跨卷撤销副本已被替换或修改，请核对")
        try:
            original = plain_file(src)
        except FileNotFoundError:
            if published:
                return restored  # 删除归位原件后未能提交最终回执。
            invalid("跨卷撤销原件缺失，保留临时副本")
        with open_file(src, delete=True) as stream:
            if _identity(verified_info(stream, original)) != source_id or _digest(stream) != digest:
                invalid("跨卷撤销原件已被替换或修改，请核对")
            # 两个句柄均禁止其他写者和重命名。只续办此次已确认的目标，绝不覆盖占位文件。
            if not published:
                plain_directory(restored.parent)
                _rename_handle(output, restored)
            if not os.path.samestat(plain_file(restored), copied) or not os.path.samestat(plain_file(src), original):
                invalid("跨卷撤销路径已变化，请核对")
            _delete_handle(stream)
    return restored


def _undo_one(catalog, desktop, log, on_conflict, move_op):
    dest, src = Path(log["src_path"]), Path(log["dst_path"])
    cloud = catalog.state.read_readonly()["cloud_dir"]
    _check_restore(catalog.runtime, desktop, dest, cloud)
    if not log["sha256"]:
        invalid("移动意图缺少 SHA256，请核对文件")
    _destination(catalog.runtime, src.parent, cloud)
    if log["status"] == "undoing" and log["restored_path"]:
        restored = Path(log["restored_path"])
        _check_restore(catalog.runtime, desktop, restored, cloud)
        intent = re.fullmatch(r"([0-9]+:[0-9]+)\|([0-9]+:[0-9]+)\|(\.memhub-[0-9a-f]{32}\.tmp)",
                              log["intent_id"] or "")
        if intent:
            return _resume_copy(src, restored, intent, log["sha256"])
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
    # 完成移动也保留发布时的身份。历史日志若只有摘要，不能据此接管同内容替换件。
    if not log["intent_id"] or _identity(info) != log["intent_id"]:
        invalid("原移动文件身份缺失或已变化，请手工核对")
    if log["status"] == "pending" and os.path.lexists(dest):
        invalid("移动中断，文件位置不明确，请核对")
    return _transfer(catalog, log, src, dest, on_conflict, move_op, info, log["sha256"], recheck=None)


def undo_inbox_batch(root, batch_id, *, desktop_dir=None, on_conflict="error", move_op=None):
    if not is_uuid4(batch_id) or on_conflict not in ("error", "rename"):
        invalid("需要有效 batch_id，on_conflict 必须为 error 或 rename")
    catalog = Catalog(root)
    desktop = resolve_desktop_dir(desktop_dir, paths=catalog.runtime)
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
                # 零等待探测。仍有持有者时立即释放目录写锁，允许它提交下一步。
                try:
                    with file_lock(catalog.lock, timeout=0, offset=_batch_offset(batch_id)):
                        conn.execute("UPDATE inbox_batch SET status='completed',finished_at=? WHERE batch_id=?",
                                     (now(), batch_id))
                except HubError as exc:
                    if exc.code != "LOCK_TIMEOUT":
                        raise
                    raise HubError("CONFLICT_PENDING", "移动批次尚未完成，请稍后撤销") from None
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
            if log["status"] == "undone":
                log["intent_id"] = None
            with catalog.write() as conn:
                conn.execute("""UPDATE inbox_move_log SET status=:status,error=:error,undone_at=:undone_at,
                    restored_path=:restored_path,intent_id=:intent_id WHERE batch_id=:batch_id AND seq=:seq""", log)
            result["items"].append(log)
    return result
