"""Win32 Job。先挂起、绑定再恢复，避免 venv 启动器抢先创建逃逸的子进程。"""
import ctypes as c
from ctypes import wintypes as w
import os
import subprocess


if os.name == "nt":
    _kernel = c.WinDLL("kernel32", use_last_error=True)

    def _api(name, result, *args):
        func = getattr(_kernel, name)
        func.argtypes = args
        func.restype = result
        return func

    _create = _api("CreateJobObjectW", w.HANDLE, c.c_void_p, w.LPCWSTR)
    _set = _api("SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
    _open = _api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    _assign = _api("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
    _terminate = _api("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
    _close = _api("CloseHandle", w.BOOL, w.HANDLE)
    _snapshot = _api("CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
    _first = _api("Thread32First", w.BOOL, w.HANDLE, c.c_void_p)
    _next = _api("Thread32Next", w.BOOL, w.HANDLE, c.c_void_p)
    _open_thread = _api("OpenThread", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    _resume = _api("ResumeThread", w.DWORD, w.HANDLE)

    class _Limits(c.Structure):
        _fields_ = [
            ("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
            ("minimum", c.c_size_t), ("maximum", c.c_size_t), ("processes", w.DWORD),
            ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
        ]

    class _Extended(c.Structure):
        _fields_ = [("basic", _Limits), ("io_counters", c.c_uint64 * 6), ("memory", c.c_size_t * 4)]

    class _Thread(c.Structure):
        _fields_ = [(k, w.DWORD) for k in ("size", "usage", "tid", "pid", "priority", "delta", "flags")]


def _resume_initial_thread(pid):
    # Popen 已关闭主线程句柄。挂起的进程此时只有一个初始线程。
    snapshot = _snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
    if snapshot == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        entry = _Thread(c.sizeof(_Thread))
        found = _first(snapshot, c.byref(entry))
        while found:
            if entry.pid == pid:
                thread = _open_thread(0x2, False, entry.tid)  # THREAD_SUSPEND_RESUME
                if not thread:
                    raise c.WinError(c.get_last_error())
                try:
                    if _resume(thread) == 0xffffffff:
                        raise c.WinError(c.get_last_error())
                    return
                finally:
                    _close(thread)
            entry.size = c.sizeof(_Thread)
            found = _next(snapshot, c.byref(entry))
        raise OSError("找不到挂起进程的初始线程")
    finally:
        _close(snapshot)


class WinJobObject:
    def __init__(self):
        self.handle = None
        if os.name == "nt":
            self.handle = _create(None, None)
            if not self.handle:
                raise c.WinError(c.get_last_error())
            limits = _Extended()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not _set(self.handle, 9, c.byref(limits), c.sizeof(limits)):
                error = c.WinError(c.get_last_error())
                self.close()
                raise error

    def assign(self, pid):
        if os.name != "nt":
            return True
        proc = _open(0x101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not proc:
            raise c.WinError(c.get_last_error())
        try:
            if not _assign(self.handle, proc):
                raise c.WinError(c.get_last_error())
            return True
        finally:
            _close(proc)

    def spawn(self, argv, **kwargs):
        flags = subprocess.CREATE_NO_WINDOW | 0x4 if os.name == "nt" else 0  # CREATE_SUSPENDED
        proc = subprocess.Popen(argv, shell=False, creationflags=flags, **kwargs)
        try:
            self.assign(proc.pid)
            if os.name == "nt":
                _resume_initial_thread(proc.pid)
            return proc
        except BaseException:
            proc.kill()
            proc.wait()
            if proc.stdin:
                proc.stdin.close()
            raise

    def terminate(self, exit_code=1):
        if self.handle and not _terminate(self.handle, exit_code):
            raise c.WinError(c.get_last_error())

    def close(self):
        if self.handle:
            _close(self.handle)
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
