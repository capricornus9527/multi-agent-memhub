"""在一个随采样器句柄关闭而终止的 Windows Job 中启动探针进程树。"""
from contextlib import contextmanager, ExitStack
import ctypes
from ctypes.wintypes import DWORD, HANDLE
import msvcrt
import os
import subprocess
import _winapi


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", DWORD),
        ("min_working_set", ctypes.c_size_t), ("max_working_set", ctypes.c_size_t),
        ("active_process_limit", DWORD), ("affinity", ctypes.c_size_t),
        ("priority", DWORD), ("scheduling", DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("basic", _BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
                ("memory_limits_and_peaks", ctypes.c_size_t * 4)]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel.CreateJobObjectW.restype = HANDLE
_kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
_kernel.SetInformationJobObject.argtypes = (HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD)
_kernel.AssignProcessToJobObject.argtypes = (HANDLE, HANDLE)
_kernel.ResumeThread.argtypes = (HANDLE,)
_kernel.ResumeThread.restype = DWORD


@contextmanager
def probe_process(argv, root, env):
    # subprocess.Popen 关闭了主线程句柄。直接使用 CPython 同一 CreateProcess 包装，
    # 先挂起并纳入 Job，再恢复主线程，涵盖 venv 启动器及后来创建的 SDK 子进程。
    with ExitStack() as handles:
        read_fd, write_fd = os.pipe()
        handles.callback(os.close, read_fd)
        with ExitStack() as inherited:
            inherited.callback(os.close, write_fd)
            devnull = inherited.enter_context(open(os.devnull, "r+b", buffering=0))
            write_handle = msvcrt.get_osfhandle(write_fd)
            null_handle = msvcrt.get_osfhandle(devnull.fileno())
            os.set_handle_inheritable(write_handle, True)
            os.set_handle_inheritable(null_handle, True)
            startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [write_handle, null_handle]})
            startup.dwFlags = subprocess.STARTF_USESTDHANDLES
            startup.hStdInput = startup.hStdError = null_handle
            startup.hStdOutput = write_handle

            job = _kernel.CreateJobObjectW(None, None)
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = _ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            try:
                if not _kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                    raise ctypes.WinError(ctypes.get_last_error())
                process, thread, _, _ = _winapi.CreateProcess(
                    argv[0], subprocess.list2cmdline(argv), None, None, True,
                    subprocess.CREATE_NO_WINDOW | 0x00000004, env, str(root), startup)
            except BaseException:
                _winapi.CloseHandle(job)
                raise
            handles.callback(_winapi.CloseHandle, process)
            handles.callback(_winapi.WaitForSingleObject, process, 2000)
            handles.callback(_winapi.CloseHandle, job)
            try:
                if not _kernel.AssignProcessToJobObject(job, process):
                    raise ctypes.WinError(ctypes.get_last_error())
                if _kernel.ResumeThread(thread) == 0xffffffff:
                    raise ctypes.WinError(ctypes.get_last_error())
            except BaseException:
                _winapi.TerminateProcess(process, 1)
                raise
            finally:
                _winapi.CloseHandle(thread)

        def poll():
            if _winapi.WaitForSingleObject(process, 0) == _winapi.WAIT_OBJECT_0:
                return _winapi.GetExitCodeProcess(process)
            return None

        yield read_fd, poll
