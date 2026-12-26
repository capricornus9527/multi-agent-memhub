"""Dot 本机记忆桥接。每次调用建立一个短命的 MCP stdio 连接。"""

import argparse
from contextlib import nullcontext
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
from threading import Thread
import time


_TOOLS = {"memory_meta", "memory_brief", "memory_recall", "memory_timeline", "memory_propose"}


if os.name == "nt":
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def _winapi(name, result, *arguments):
        function = getattr(_kernel, name)
        function.argtypes = arguments
        function.restype = result
        return function

    _HANDLE, _DWORD, _BOOL = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
    _PTR = ctypes.c_void_p
    _create_job = _winapi("CreateJobObjectW", _HANDLE, _PTR, wintypes.LPCWSTR)
    _set_job = _winapi("SetInformationJobObject", _BOOL, _HANDLE, ctypes.c_int, _PTR, _DWORD)
    _assign_job = _winapi("AssignProcessToJobObject", _BOOL, _HANDLE, _HANDLE)
    _terminate_job = _winapi("TerminateJobObject", _BOOL, _HANDLE, wintypes.UINT)
    _close_handle = _winapi("CloseHandle", _BOOL, _HANDLE)
    _open_process = _winapi("OpenProcess", _HANDLE, _DWORD, _BOOL, _DWORD)
    _snapshot = _winapi("CreateToolhelp32Snapshot", _HANDLE, _DWORD, _DWORD)
    _first_thread = _winapi("Thread32First", _BOOL, _HANDLE, _PTR)
    _next_thread = _winapi("Thread32Next", _BOOL, _HANDLE, _PTR)
    _open_thread = _winapi("OpenThread", _HANDLE, _DWORD, _BOOL, _DWORD)
    _resume_thread = _winapi("ResumeThread", _DWORD, _HANDLE)

    class _JobLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", _DWORD),
                    ("minimum", ctypes.c_size_t), ("maximum", ctypes.c_size_t), ("processes", _DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", _DWORD), ("scheduling", _DWORD)]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", _JobLimits), ("io_counters", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [(field, _DWORD) for field in ("size", "usage", "tid", "pid", "priority", "delta", "flags")]


def _resume_process(pid):
    # Popen 已关闭初始线程句柄。CREATE_SUSPENDED 期间可以按 PID 找到唯一初始线程。
    snapshot = _snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
    if snapshot == _HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = _ThreadEntry(ctypes.sizeof(_ThreadEntry))
        found = _first_thread(snapshot, ctypes.byref(entry))
        while found:
            if entry.pid == pid:
                thread = _open_thread(0x2, False, entry.tid)  # THREAD_SUSPEND_RESUME
                if not thread:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if _resume_thread(thread) == 0xffffffff:
                        raise ctypes.WinError(ctypes.get_last_error())
                    return
                finally:
                    _close_handle(thread)
            entry.size = ctypes.sizeof(_ThreadEntry)
            found = _next_thread(snapshot, ctypes.byref(entry))
        raise OSError("找不到挂起进程的初始线程")
    finally:
        _close_handle(snapshot)


class _WindowsJob:
    def __enter__(self):
        self.handle = _create_job(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _set_job(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error
        return self

    def spawn(self, command, **pipes):
        # 先绑定 Job 再运行启动器，防止解释器或助手子进程在绑定前逃出进程树。
        child = subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW | 0x4, **pipes)  # CREATE_SUSPENDED
        try:
            process = _open_process(0x101, False, child.pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not _assign_job(self.handle, process):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                _close_handle(process)
            _resume_process(child.pid)
            return child
        except BaseException:
            child.kill()
            child.wait(timeout=3)
            child.stdin.close()
            child.stdout.close()
            raise

    def terminate(self):
        _terminate_job(self.handle, 1)
        self.close()  # 即使显式终止失败，关闭最后一个 Job 句柄仍会回收成员。

    def close(self):
        if self.handle:
            _close_handle(self.handle)
            self.handle = None

    def __exit__(self, *_):
        self.close()


class BridgeError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.payload = {"error": {"code": code, "message": message}}


def _frame(method, request_id=None, **params):
    frame = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        frame["id"] = request_id
    return (json.dumps(frame, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def _receive(child, request_id):
    for raw in child.stdout:
        message = json.loads(raw.decode("utf-8"))
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            break
        if "id" not in message and "method" in message:  # 通知没有响应帧。
            continue
        if message.get("id") != request_id:
            break
        if "error" in message:
            raise BridgeError("MCP_ERROR", "MCP 返回协议错误")
        if isinstance(message.get("result"), dict):
            return message["result"]
        break
    raise BridgeError("MCP_PROTOCOL", "MCP 子进程未返回预期的 JSON-RPC 响应，请查看 stderr")


def _exchange(child, tool, arguments):
    def send(frame):
        child.stdin.write(frame)
        child.stdin.flush()

    send(_frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                clientInfo={"name": "memobridge-dot", "version": "1"}))
    _receive(child, 1)
    send(_frame("notifications/initialized"))
    if tool is None:
        send(_frame("tools/list", 2))
        return _receive(child, 2), True
    send(_frame("tools/call", 2, name=tool, arguments=arguments))
    result = _receive(child, 2)
    blocks = result.get("content")
    if (not isinstance(blocks, list) or len(blocks) != 1 or not isinstance(blocks[0], dict)
            or blocks[0].get("type") != "text" or not isinstance(blocks[0].get("text"), str)):
        raise BridgeError("MCP_PROTOCOL", "忆桥工具应返回单个 JSON 文本块")
    payload = json.loads(blocks[0]["text"])
    if not isinstance(payload, dict):
        raise BridgeError("MCP_PROTOCOL", "忆桥工具返回的文本需要是 JSON 对象")
    return payload, not result.get("isError", False)


def _call(command, tool, arguments, timeout, *, env=None):
    with (_WindowsJob() if os.name == "nt" else nullcontext()) as job:
        spawn = job.spawn if job else subprocess.Popen
        child = spawn(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
        replies = Queue()

        def worker():
            try:
                replies.put(_exchange(child, tool, arguments))
            except BridgeError as exc:
                replies.put(exc)
            except (OSError, ValueError, RecursionError):
                replies.put(BridgeError("MCP_PROTOCOL", "无法读写 MCP UTF-8 帧，请查看 stderr"))
            finally:
                child.stdin.close()
                child.stdout.close()

        thread = Thread(target=worker, daemon=True)
        deadline = time.monotonic() + timeout
        try:
            thread.start()
            result = replies.get(timeout=timeout)
            child.wait(timeout=max(0, deadline - time.monotonic()))
            if isinstance(result, BridgeError):
                raise result
            return result
        except (Empty, subprocess.TimeoutExpired):
            raise BridgeError("TIMEOUT", "连接超时。若已发出提案，请先按原 request_id 核对回执") from None
        finally:
            if job:
                job.terminate()
            if child.poll() is None:
                child.kill()
            child.wait(timeout=3)
            if thread.ident is not None:
                thread.join(timeout=1)
            else:
                child.stdin.close()
                child.stdout.close()


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    server = parser.add_mutually_exclusive_group()
    server.add_argument("--mcp-exe", metavar="PATH", help="安装版 MemoBridgeMcp.exe 路径，默认从 PATH 查找")
    server.add_argument("--python-entry", metavar="PATH", help="使用当前 Python 运行指定的 hub.py")
    parser.add_argument("--root", metavar="PATH", help="忆桥用户数据目录")
    parser.add_argument("--local-app-data", metavar="PATH", help="传给 MCP 的本机应用数据绝对目录")
    parser.add_argument("--timeout", type=float, default=15, help="单次连接总超时秒数")
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("list-tools")
    call = commands.add_parser("call")
    call.add_argument("tool", choices=sorted(_TOOLS))
    propose = commands.add_parser("propose")
    for sub in (call, propose):
        data = sub.add_mutually_exclusive_group(required=sub is propose)
        data.add_argument("--json", metavar="OBJECT", help="JSON 参数对象")
        data.add_argument("--stdin", action="store_true", help="从 stdin 读取 UTF-8 JSON 参数")
    for name in ("meta", "brief", "recall", "timeline"):
        command = commands.add_parser(name)
        scope = command.add_mutually_exclusive_group()
        scope.add_argument("--scope")
        if name in ("meta", "brief"):
            command.add_argument("--session-id")
        if name == "timeline":
            scope.add_argument("--mid")
        if name in ("brief", "recall"):
            command.add_argument("--query")
            command.add_argument("--include-global", action=argparse.BooleanOptionalAction, default=None)
        if name in ("recall", "timeline"):
            command.add_argument("--kind")
        if name != "meta":
            command.add_argument("--limit", type=int)
    return parser


def _request(options):
    operation = options.operation
    if operation == "list-tools":
        return None, {}
    if operation in ("call", "propose"):
        if options.stdin:
            raw = sys.stdin.buffer.read().decode("utf-8-sig")
        else:
            raw = options.json or "{}"
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise BridgeError("INVALID_ARGUMENT", "参数必须是 JSON 对象")
        return options.tool if operation == "call" else "memory_propose", payload
    return f"memory_{operation}", {key: value for key, value in vars(options).items() if value is not None
                                  and key in ("scope", "mid", "query", "include_global", "kind", "limit", "session_id")}


def main():
    options = _parser().parse_args()
    if options.python_entry:
        command = [sys.executable, "-B", "-u", "-Xutf8", options.python_entry]
    else:
        command = [options.mcp_exe or "MemoBridgeMcp.exe"]
    if options.root:
        command += ["--root", options.root]
    if options.python_entry:
        command.append("mcp")
    command += ["--agent", "dot", "--propose-only"]
    try:
        env = None
        if options.local_app_data is not None:
            path = Path(options.local_app_data)
            if (not path.is_absolute() or len(path.drive) != 2 or not path.name or ".." in path.parts
                    or any(re.search(r'[<>"|?*:\x00-\x1f]', part) for part in path.parts[1:])):
                raise BridgeError("INVALID_ARGUMENT", "--local-app-data 需要无上级跳转的本机绝对目录")
            command += ["--local-app-data", str(path)]
            env = dict(os.environ, LOCALAPPDATA=str(path))
        if not math.isfinite(options.timeout) or options.timeout <= 0:
            raise BridgeError("INVALID_ARGUMENT", "timeout 必须为有限正数")
        tool, arguments = _request(options)
        payload, ok = _call(command, tool, arguments, options.timeout, env=env)
    except BridgeError as exc:
        payload, ok = exc.payload, False
    except OSError:
        payload, ok = BridgeError("MCP_START", "无法启动忆桥 MCP 子进程，请核对入口路径").payload, False
    except (ValueError, RecursionError):
        payload, ok = BridgeError("INVALID_ARGUMENT", "参数必须是有效 UTF-8 JSON").payload, False
    sys.stdout.buffer.write((json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
