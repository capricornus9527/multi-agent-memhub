"""仅管理本安装的桌宠实例。即使组件不可导入，也须先核验原生进程身份。"""
from contextlib import contextmanager, ExitStack
import ctypes
from ctypes import wintypes
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import _winapi

from . import config, pet_component as pet, updates
from .db import file_lock
from .models import HubError


def _owner(root):
    return sha256(os.fsencode(os.path.normcase(str(root)))).hexdigest()


@contextmanager
def lease(component, root, kind):
    """字节 0 串行父进程启动，字节 1 仅保护子进程登记与切换，避免父子相互等待。"""
    if component == config.ROOT:
        yield
        return
    base = config.desktop_root(config.ROOT)
    if not base:
        raise HubError("PET_BROKEN", "无法定位安装目录。")
    with ExitStack() as stack:
        try:
            with file_lock(base / ".pet.lock", timeout=0, offset=1):
                if config.ensure_pet_importable() != component:
                    raise HubError("PET_RESTART_REQUIRED", "桌宠已切换，请重新启动。")
                folder = config.data_path(base, "components/pet/leases")
                folder.mkdir(exist_ok=True)
                name = f"{_owner(root)}.{os.getpid()}.{kind}.lock"
                stack.enter_context(file_lock(folder / name, timeout=0))
        except HubError as exc:
            if exc.code == "LOCK_TIMEOUT":
                raise HubError("PET_BUSY", "桌宠组件正在变更中，请稍后重试。") from exc
            raise
        yield


def leases(slot):
    """仅在持有登记锁时调用。进程意外退出后同一字节可重新锁定。"""
    folder = config.data_path(slot, "leases")
    active = []
    if folder.exists():
        for path in folder.iterdir():
            match = re.fullmatch(r"([0-9a-f]{64})\.(\d+)\.(daemon|desktop)\.lock", path.name)
            if not match:
                raise HubError("PET_BUSY", "桌宠运行记录异常，请检查组件租约目录。")
            try:
                with file_lock(path, timeout=0):
                    pass
            except HubError as exc:
                if exc.code != "LOCK_TIMEOUT":
                    raise
                active.append((match[1], int(match[2]), match[3]))
            else:
                path.unlink()
    return active


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("buffer", ctypes.c_void_p)]


def _identity(handle):
    """同一句柄核验映像、创建 FILETIME 和命令行，避免 PID 回收后误停其他进程。"""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    native = wintypes.HANDLE(handle)
    times = [ctypes.c_uint64() for _ in range(4)]
    image = ctypes.create_unicode_buffer(32768)
    length = wintypes.DWORD(len(image))
    if (not kernel.GetProcessTimes(native, *(ctypes.byref(t) for t in times))
            or not kernel.QueryFullProcessImageNameW(native, 0, image, ctypes.byref(length))):
        raise ctypes.WinError(ctypes.get_last_error())
    # ProcessCommandLineInformation 返回本地缓冲区中的 UNICODE_STRING。
    raw = ctypes.create_string_buffer(131072)
    query = ctypes.WinDLL("ntdll").NtQueryInformationProcess
    if query(native, 60, raw, len(raw), None) != 0:
        raise ValueError
    command = _UnicodeString.from_buffer(raw)
    address = ctypes.addressof(raw)
    if (not command.buffer or command.length % 2 or command.length > command.maximum
            or not address <= command.buffer <= address + len(raw) - command.length):
        raise ValueError
    args = updates._command_args(ctypes.wstring_at(command.buffer, command.length // 2))
    return Path(image.value), str(times[0].value), args


def _matches(paths, kind, ticket, identity):
    image, birth, argv = identity
    if (birth != ticket.get("birth") or image != config.PYTHON or not argv
            or Path(argv[0]) != image or not re.fullmatch("[0-9a-f]{32}", str(ticket.get("token", "")))):
        return False
    args = argv[1:]
    while args and args[0] in ("-B", "-u", "-I", "-X", "-Xutf8"):
        if args[0] == "-X":
            if args[1:2] != ["utf8"]:
                return False
            args.pop(0)
        args.pop(0)
    if not args or Path(args.pop(0)) != config.ENTRY:
        return False
    root = None
    isolated = False
    while args and args[0].startswith("--"):
        option, _, value = args.pop(0).partition("=")
        if option in ("--root", "--local-app-data"):
            value = value or (args.pop(0) if args else "")
            if option == "--root":
                if root is not None:
                    return False
                root = Path(value)
        elif option == "--isolated":
            isolated = True
        elif option != "--json":
            return False
    if root != paths.user_root or isolated != paths.isolated or args[:3] != ["pet", kind, "run"]:
        return False
    if "--token" in args:
        i = args.index("--token")
        return args[i+1:i+2] == [ticket["token"]]
    return all(not arg.startswith("--token=") or arg == "--token=" + ticket["token"] for arg in args)


def _open_instance(paths, kind, stack, *, terminate):
    marker = config.data_path(paths.user_root, "data/pet", kind + ".pid")
    if not marker.is_file():
        return None
    ticket = pet.read(marker, 65536)
    pid = ticket.get("pid")
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        raise ValueError
    try:
        handle = _winapi.OpenProcess(0x1000 | _winapi.SYNCHRONIZE | int(terminate), False, pid)
    except OSError as exc:
        if exc.winerror == 87:  # 已退出
            return None
        raise
    stack.callback(_winapi.CloseHandle, handle)
    if _winapi.WaitForSingleObject(handle, 0) == 0:
        return None
    identity = _identity(handle)
    if not _matches(paths, kind, ticket, identity):
        raise ValueError
    # 一次性预览、限时运行或限定采样目录的实例不能改成无限制后台进程。
    limited = any(arg.split("=", 1)[0] in ("--once", "--duration-sec", "--sessions-dir") for arg in identity[2])
    return handle, not limited


def _control(paths, kind, action):
    proc = subprocess.run([config.PYTHON, "-B", "-u", "-X", "utf8", config.ENTRY, *paths.arguments(),
                           "--json", "pet", kind, action], cwd=config.ROOT, capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=25, creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.returncode or json.loads(proc.stdout)["running"] is not (action == "start"):
        raise ValueError


_ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError)


def stop(paths, slot, stopped):
    """只停止原来正在运行的本资料根实例；其他资料根一律不发停止请求。"""
    if any(owner != _owner(paths.user_root) for owner, _, _ in leases(slot)):
        raise HubError("PET_BUSY", "其他资料目录仍有桌宠进程运行，请先退出后再试。")
    if not any(config.data_path(paths.user_root, "data/pet", name + ".pid").exists()
               for name in ("desktop", "daemon")):
        if leases(slot):
            raise HubError("PET_BUSY", "仍有桌宠实例未能停止，请稍后重试。")
        return
    pet.invalidate()
    healthy = config.pet_installed()
    try:
        with ExitStack() as stack:
            running = {kind: _open_instance(paths, kind, stack, terminate=not healthy)
                       for kind in ("desktop", "daemon")}
            for kind, instance in running.items():
                if instance is None:
                    continue
                handle, restartable = instance
                try:
                    if healthy:
                        _control(paths, kind, "stop")
                    else:
                        _winapi.TerminateProcess(handle, 1)
                finally:
                    if _winapi.WaitForSingleObject(handle, 5000) == 0:
                        stopped[kind] = restartable
                if kind not in stopped:
                    raise ValueError
    except _ERRORS as exc:
        raise HubError("PET_BUSY", "桌宠进程身份无法确认或未能停止，已中止操作。") from exc
    if leases(slot):
        raise HubError("PET_BUSY", "仍有桌宠实例未能停止，请稍后重试。")


def resume(paths, stopped):
    """退出组件锁后恢复原有实例。不得替用户开启采样或扩大进程集合。"""
    try:
        data = config.data_path(paths.user_root, "data/pet")
        if not config.data_path(data, "enabled").is_file() or not config.pet_installed():
            return False
        prefs = pet.read(data / "config.json", 1024**2) if (data / "config.json").is_file() else {}
        grants = prefs.get("permissions", {})
        if not isinstance(grants, dict):
            return False
        if "daemon" in stopped:
            if not stopped["daemon"] or grants.get("sample") is not True:
                return False
            _control(paths, "daemon", "start")
        if "desktop" in stopped:
            if not stopped["desktop"] or grants.get("sample") and "daemon" not in stopped:
                return False
            _control(paths, "desktop", "start")
        return True
    except (*_ERRORS, HubError):
        return False
