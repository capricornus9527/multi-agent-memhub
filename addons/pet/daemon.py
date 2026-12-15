"""独立采样进程。以 PID、进程创建时间和实例标识区分每一次启动。"""
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from .protocol import atomic_write_json, is_enabled, pet_dir, read_config_readonly, set_enabled


def _path(root, name):
    path = pet_dir(root) / name
    if path.is_symlink() or path.is_junction():
        raise ValueError("守护进程文件不能重定向")
    return path


@contextmanager
def _lock(root, name):
    path = _path(root, name)
    if os.name == "nt":
        from memhub.db import file_lock
        with file_lock(path):
            yield
    else:
        import fcntl
        with path.open("ab") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield


def _read(root):
    try:
        data = json.loads(_path(root, "daemon.pid").read_text("utf-8"))
    except (FileNotFoundError, ValueError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _remove_pid(root):
    # 调用方持有 PID 锁。Windows 只读查询短暂占用文件时，等待后再清理同一实例。
    path = _path(root, "daemon.pid")
    for delay in (0.01, 0.03, 0.1, None):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if os.name != "nt" or delay is None:
                raise
            time.sleep(delay)


def _birth(pid):
    """只查询进程，不发送信号。进程已退出或不可查询时返回 None。"""
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes.wintypes import HANDLE
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = HANDLE
        handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)
        if not handle:
            return None
        try:
            times = [ctypes.c_uint64() for _ in range(4)]
            if (kernel.WaitForSingleObject(HANDLE(handle), 0) == 258 and
                    kernel.GetProcessTimes(HANDLE(handle), *(ctypes.byref(t) for t in times))):
                return str(times[0].value)
        finally:
            kernel.CloseHandle(HANDLE(handle))
        return None
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "stat=", "-o", "lstart="],
                                capture_output=True, timeout=2, env=dict(os.environ, LC_ALL="C"))
        status, started = result.stdout.strip().split(maxsplit=1)
        return None if status.startswith(b"Z") else started.decode("ascii")
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return None


def _status(record):
    birth = record.get("birth")
    if (not isinstance(record.get("token"), str) or not birth
            or record.get("phase") not in ("starting", "running", "stopping")
            or _birth(record.get("pid")) != birth):
        return {"running": False, "pid": None, "phase": "stopped"}
    return {"running": True, "pid": record["pid"], "phase": record["phase"]}


def daemon_status(root):
    return _status(_read(root))


def _save(root, pid, token, phase):
    birth = _birth(pid)
    if birth is None:
        raise RuntimeError("无法核对采样进程的身份")
    atomic_write_json(_path(root, "daemon.pid"), dict(pid=pid, birth=birth, token=token, phase=phase))


def _wait_for(root, token, *, stopping):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        record = _read(root)
        status = _status(record)
        if record.get("token") != token or not status["running"]:
            if stopping:
                return status
            raise RuntimeError("采样进程在就绪前退出或已停止")
        if not stopping and status["phase"] == "running":
            return status
        time.sleep(0.05)
    raise TimeoutError("等待采样进程停止超时" if stopping else "等待采样进程就绪超时")


def switch_pet(root, enabled, *, start_sampler=False):
    """串行执行开关、采样器操作与失败回滚，返回这次操作的配置和采样器状态。"""
    directory = pet_dir(root)
    if not enabled and not directory.is_dir():
        return read_config_readonly(root), daemon_status(root)
    directory.mkdir(parents=True, exist_ok=True)
    with _lock(root, ".control.lock"):
        if not enabled:
            status = _stop_daemon(root)
            return set_enabled(root, False), status
        was_enabled = is_enabled(root)
        config = set_enabled(root, True)
        try:
            status = _start_daemon(root) if start_sampler else daemon_status(root)
        except Exception:
            if not was_enabled:
                set_enabled(root, False)
            raise
        return config, status


def start_daemon(root, *, sessions_dir=None):
    if not pet_dir(root).is_dir():
        raise ValueError("请先启用桌宠")
    with _lock(root, ".control.lock"):
        return _start_daemon(root, sessions_dir=sessions_dir)


def _start_daemon(root, *, sessions_dir=None):
    root = Path(root).resolve()
    if not is_enabled(root):
        raise ValueError("请先启用桌宠")
    with _lock(root, ".daemon.lock"):
        existing = _read(root)
        status = _status(existing)
        if status["phase"] == "running":
            return status
        if status["phase"] == "stopping":
            raise RuntimeError("采样进程正在停止")
        if status["phase"] == "starting":
            token = existing["token"]
        else:
            if not is_enabled(root):
                raise ValueError("请先启用桌宠")
            token = uuid.uuid4().hex
            executable = Path(sys.executable)
            options = {}
            if os.name == "nt":
                windowless = executable.with_name("pythonw.exe")
                if windowless.is_file():
                    executable = windowless
                options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            else:
                options["start_new_session"] = True
            repo = Path(__file__).resolve().parents[2]
            args = [str(executable), "-B", "-u", "-X", "utf8", str(repo / "hub.py"),
                    "--root", str(root), "pet", "daemon", "run", "--token", token]
            if sessions_dir is not None:
                args.extend(["--sessions-dir", str(Path(sessions_dir).absolute())])
            process = subprocess.Popen(args, cwd=repo,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, **options)
            # 虚拟环境的 Windows 启动器可能另起解释器。子进程在同一把锁下登记实际 PID。
            _save(root, process.pid, token, "starting")
    try:
        return _wait_for(root, token, stopping=False)
    except (RuntimeError, TimeoutError):
        # 启动器崩溃或导入卡住时撤销票据，迟到的子进程不能再接管。
        with _lock(root, ".daemon.lock"):
            current = _read(root)
            if current.get("token") == token and current.get("phase") == "starting":
                _remove_pid(root)
            elif current.get("token") == token and _status(current)["phase"] == "running":
                return _status(current)
        raise


def stop_daemon(root):
    if not pet_dir(root).is_dir():
        return _status({})
    with _lock(root, ".control.lock"):
        return _stop_daemon(root)


def _stop_daemon(root):
    path = _path(root, "daemon.pid")
    if not path.exists():
        return _status({})
    with _lock(root, ".daemon.lock"):
        record = _read(root)
        status = _status(record)
        if not status["running"] or status["phase"] == "starting":
            _remove_pid(root)
            return _status({})
        atomic_write_json(path, dict(record, phase="stopping"))
    result = _wait_for(root, record["token"], stopping=True)
    # 进程异常退出可能留下记录；仅清理本次停止的实例。
    with _lock(root, ".daemon.lock"):
        current = _read(root)
        if current.get("token") == record["token"] and not _status(current)["running"]:
            _remove_pid(root)
    return result


def _active(root, token):
    record = _read(root)
    return is_enabled(root) and record.get("token") == token and record.get("phase") == "running"


def run_daemon_loop(root, *, sessions_dir=None, _token=None):
    """前台运行直至停用或收到停止请求；后台启动器另传实例标识。"""
    from .collectors import collect_snapshot
    from .provider_runner import provider_session

    if not is_enabled(root):
        return
    token = _token or uuid.uuid4().hex
    # 后台子进程的启动方已持有控制锁并等候就绪；前台调用自行串行登记 PID。
    registration = _lock(root, ".control.lock") if _token is None else nullcontext()
    with registration, _lock(root, ".daemon.lock"):
        if not is_enabled(root):
            return
        record = _read(root)
        if _token is None:
            if _status(record)["running"]:
                raise ValueError("已有采样进程")
        elif record.get("token") != token or record.get("phase") != "starting":
            return
        _save(root, os.getpid(), token, "running")
    try:
        with provider_session(root):
            while _active(root, token):
                snapshot = collect_snapshot(root, sessions_dir=sessions_dir)
                with _lock(root, ".daemon.lock"):
                    if not _active(root, token):
                        break
                    atomic_write_json(_path(root, "state.json"), snapshot)
                interval = read_config_readonly(root)["poll_interval_sec"]
                deadline = time.monotonic() + interval
                while (remaining := deadline - time.monotonic()) > 0 and _active(root, token):
                    time.sleep(min(0.2, remaining))
    finally:
        with _lock(root, ".daemon.lock"):
            if _read(root).get("token") == token:
                _remove_pid(root)
