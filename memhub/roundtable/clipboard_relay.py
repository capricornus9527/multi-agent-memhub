"""本机圆桌网页接力。窗口线程独占剪贴板操作，数据库事务与 OpenClipboard 严格分离。"""
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
import ctypes as c
from ctypes import wintypes as w
import hashlib
import logging
import re
import threading
import time
import uuid

from ..models import HubError, invalid
from .protocol import PROMPT_SENTINEL, REPLY_START, delivery_prompt, parse_reply

WM_CLOSE = 0x0010
WM_CLIPBOARDUPDATE = 0x031D
_REFRESH = 0x8001
_CONFIGURE = 0x8002
CF_UNICODETEXT = 13
NO_HISTORY = "CanIncludeInClipboardHistory"
NO_CLOUD = "CanUploadToCloudClipboard"
EXCLUDE = "ExcludeClipboardContentFromMonitorProcessing"
_MAX_BYTES = 512 * 1024
_CONTROL_TIMEOUT = 5
_HEADER = re.compile(r"(?m)^[ \t]*" + re.escape(REPLY_START) + r"[ \t]*\r?$")
_RECEIPT = re.compile(r"(T[0-9a-f]{32})#([0-9]{1,19})\.([0-9]{1,19})\.([0-9]{1,19})")


def _utf16_limit(text, units):
    return text.encode("utf-16-le")[:units * 2].decode("utf-16-le", errors="ignore")


class _Icon(c.Structure):
    _fields_ = [
        ("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
        ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
        ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
        ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
        ("guidItem", c.c_byte * 16), ("hBalloonIcon", w.HICON),
    ]


def _bind(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = result, args
    return fn


def _require(result):
    if not result:
        raise c.WinError(c.get_last_error())
    return result


class Win32Backend:
    """使用系统 STATIC 类的隐藏消息窗口，所有权和消息泵均在接力线程。"""

    def create(self):
        user = c.WinDLL("user32", use_last_error=True, winmode=0x800)
        kernel = c.WinDLL("kernel32", use_last_error=True, winmode=0x800)
        shell = c.WinDLL("shell32", use_last_error=True, winmode=0x800)
        create = _bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                       c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p)
        self._get = _bind(user, "GetMessageW", c.c_int, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
        self._dispatch = _bind(user, "DispatchMessageW", c.c_ssize_t, c.POINTER(w.MSG))
        self._post = _bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self._destroy = _bind(user, "DestroyWindow", w.BOOL, w.HWND)
        self._quit = _bind(user, "PostQuitMessage", None, c.c_int)
        self._add = _bind(user, "AddClipboardFormatListener", w.BOOL, w.HWND)
        self._remove = _bind(user, "RemoveClipboardFormatListener", w.BOOL, w.HWND)
        self._open = _bind(user, "OpenClipboard", w.BOOL, w.HWND)
        self._close = _bind(user, "CloseClipboard", w.BOOL)
        self._empty = _bind(user, "EmptyClipboard", w.BOOL)
        self._next_format = _bind(user, "EnumClipboardFormats", w.UINT, w.UINT)
        self._available = _bind(user, "IsClipboardFormatAvailable", w.BOOL, w.UINT)
        self._data = _bind(user, "GetClipboardData", w.HANDLE, w.UINT)
        self._set = _bind(user, "SetClipboardData", w.HANDLE, w.UINT, w.HANDLE)
        self.sequence = _bind(user, "GetClipboardSequenceNumber", w.DWORD)
        self.owner = _bind(user, "GetClipboardOwner", w.HWND)
        self._alloc = _bind(kernel, "GlobalAlloc", w.HANDLE, w.UINT, c.c_size_t)
        self._free = _bind(kernel, "GlobalFree", w.HANDLE, w.HANDLE)
        self._lock = _bind(kernel, "GlobalLock", c.c_void_p, w.HANDLE)
        self._unlock = _bind(kernel, "GlobalUnlock", w.BOOL, w.HANDLE)
        self._size = _bind(kernel, "GlobalSize", c.c_size_t, w.HANDLE)
        self._shell = _bind(shell, "Shell_NotifyIconW", w.BOOL, w.DWORD, c.POINTER(_Icon))
        load_icon = _bind(user, "LoadIconW", w.HICON, w.HINSTANCE, c.c_void_p)
        register = _bind(user, "RegisterClipboardFormatW", w.UINT, w.LPCWSTR)
        self._formats = {name: _require(register(name)) for name in (EXCLUDE, NO_HISTORY, NO_CLOUD)}
        self._icon = _Icon(cbSize=c.sizeof(_Icon), uID=1, hIcon=load_icon(None, 32512))
        self._added = False
        self.hwnd = _require(create(0, "STATIC", "MemoBridge", 0, 0, 0, 0, 0, -3, None, None, None))
        self._icon.hWnd = self.hwnd

    def receive(self):
        msg = w.MSG()
        while True:
            rc = self._get(c.byref(msg), None, 0, 0)
            if rc <= 0:
                return WM_CLOSE
            if msg.hWnd == self.hwnd and msg.message in (WM_CLOSE, WM_CLIPBOARDUPDATE, _REFRESH, _CONFIGURE):
                return msg.message
            self._dispatch(c.byref(msg))

    def post(self, message):
        _require(self._post(self.hwnd, message, 0, 0))

    def listen(self, active):
        _require((self._add if active else self._remove)(self.hwnd))

    def balloon(self, title, text):
        icon = self._icon
        if not self._added:
            icon.uFlags = 0x02  # NIF_ICON
            self._added = bool(self._shell(0, c.byref(icon)))  # NIM_ADD
        if self._added:
            icon.uFlags = 0x10  # NIF_INFO
            icon.dwInfoFlags = 0x80 | 0x10  # NIIF_RESPECT_QUIET_TIME | NIIF_NOSOUND
            icon.szInfoTitle = _utf16_limit(title, 63)
            icon.szInfo = _utf16_limit(text, 255)
            self._shell(1, c.byref(icon))  # NIM_MODIFY

    def remove_icon(self):
        if self._added:
            for attempt in range(3):
                if self._shell(2, c.byref(self._icon)):  # NIM_DELETE
                    self._added = False
                    return
                if attempt < 2:
                    time.sleep(.03)
            logging.warning("圆桌托盘图标删除失败，已尝试三次")

    def destroy(self):
        _require(self._destroy(self.hwnd))

    def quit(self):
        self._quit(0)

    def open(self):
        return bool(self._open(self.hwnd))

    def close(self):
        _require(self._close())

    def empty(self):
        _require(self._empty())

    def is_empty(self):
        c.set_last_error(0)
        return self._next_format(0) == 0 and c.get_last_error() == 0

    def has_format(self, fmt):
        return self._available(self._formats.get(fmt, fmt))

    def size(self):
        self._handle = _require(self._data(CF_UNICODETEXT))
        return self._size(self._handle)

    def read_text(self, size):
        ptr = _require(self._lock(self._handle))
        try:
            raw = c.string_at(ptr, size)
            return raw.decode("utf-16-le", errors="replace").split("\0", 1)[0]
        finally:
            self._unlock(self._handle)

    def set_data(self, fmt, data):
        handle = _require(self._alloc(0x42, len(data)))  # GMEM_MOVEABLE | GMEM_ZEROINIT
        try:
            ptr = _require(self._lock(handle))
            try:
                c.memmove(ptr, data, len(data))
            finally:
                self._unlock(handle)
            _require(self._set(self._formats.get(fmt, fmt), handle))
        except BaseException:
            self._free(handle)  # 成功时内存归系统所有。
            raise


def _token(task):
    return task["task_id"], task["generation_epoch"], task["attempt_no"], task["prompt_rev"]


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class _Command:
    meeting_id: str | None
    refill_seq: int | None
    copied: tuple | None = None
    event: threading.Event = field(default_factory=threading.Event)
    cancelled: bool = False


class ClipboardRelay:
    """HTTP 控制命令与系统事件共用消息队列。有网页待办或手动开启时才创建窗口。"""

    def __init__(self, engine, *, backend=None):
        self.engine = engine
        self.backend = backend if backend is not None else Win32Backend()
        self._control = threading.Lock()
        self._binding = threading.Lock()
        self._ready = threading.Event()
        self._closing = threading.Event()
        self._thread = None
        self._commands = deque()
        self._listening = False
        self._slot = None
        self._first_fill = True
        self._replaceable = None
        self.self_written_seq = None
        self.self_written_sha256 = None
        self._state = dict(enabled=False, meeting_id=None, active_task_id=None, seat_id=None,
                           message="接力已关闭", warning=False)

    @property
    def meeting_id(self):
        return self._state["meeting_id"]

    def status(self):
        return self._state.copy()

    def is_alive(self):
        return self._thread is not None and self._thread.is_alive()

    def enable_default(self):
        # 与手动开关串行，避免巡检拿着关闭前的快照重新开启。
        with self._control:
            if not self.engine.is_leader or self._closing.is_set() or self._state["active_task_id"]:
                return
            mid = self.engine.store.default_relay_meeting(self.meeting_id)
            if mid and mid != self.meeting_id:
                self._send(mid, None)

    def configure(self, *, enabled=None, meeting_id=None, refill=False):
        if type(refill) is not bool or (enabled is not None and type(enabled) is not bool):
            invalid("接力开关需要布尔值")
        if enabled is None and not refill or refill and enabled is False:
            invalid("请指定接力开关或重填操作")
        refill_seq = self.backend.sequence() if refill and self._ready.is_set() else None
        with self._control:
            if not self.engine.is_leader or self._closing.is_set():
                raise HubError("INVALID_STATE", "请在主管理台开启剪贴板接力")
            previous = self.meeting_id
            if refill:
                if not self.meeting_id or meeting_id not in (None, self.meeting_id):
                    raise HubError("INVALID_STATE", "请先开启本场接力")
                meeting_id = self.meeting_id
            elif enabled:
                if not isinstance(meeting_id, str) or not re.fullmatch("[0-9a-f]{32}", meeting_id):
                    invalid("请指定有效会议")
                self.engine.store.get_meeting(meeting_id)
            else:
                if meeting_id is not None and meeting_id != previous:
                    raise HubError("INVALID_STATE", "接力会议已切换，请刷新后再关闭")
                meeting_id = None
            state = self._send(meeting_id, refill_seq)
            if previous != meeting_id:
                self.engine.store.set_relay_enabled(meeting_id or previous, enabled)
            return state

    def select_copied(self, meeting_id, token):
        with self._control:
            if self.meeting_id == meeting_id and self.is_alive() and not self._closing.is_set():
                self._send(meeting_id, self.backend.sequence(), copied=token)

    def _send(self, meeting_id, refill_seq, *, copied=None):
        if not self.is_alive():
            if meeting_id is None:
                return self.status()
            self._ready.clear()
            self._thread = threading.Thread(target=self._run, name="Roundtable-clipboard", daemon=True)
            self._thread.start()
            if not self._ready.wait(5) or not self.is_alive():
                raise HubError("INVALID_STATE", "无法启动剪贴板接力")
        command = _Command(meeting_id, refill_seq, copied)
        with self._binding:
            self._commands.append(command)
        try:
            self.backend.post(_CONFIGURE)
        except OSError:
            with self._binding:
                self._commands.remove(command)
            raise HubError("INVALID_STATE", "无法通知剪贴板接力") from None
        if not command.event.wait(_CONTROL_TIMEOUT) or not self.is_alive():
            command.cancelled = True
            raise HubError("INVALID_STATE", "剪贴板接力未响应")
        return self.status()

    def notify(self):
        if self.meeting_id and self.is_alive() and not self._closing.is_set():
            self.backend.post(_REFRESH)

    def stop(self):
        with self._control:
            self._closing.set()
            if self.is_alive():
                self.backend.post(WM_CLOSE)

    def join(self):
        if self._thread:
            self._thread.join()

    def _run(self):
        try:
            self.backend.create()
        except Exception:
            self._ready.set()
            return
        self._ready.set()
        try:
            while True:
                message = self.backend.receive()
                if message == WM_CLOSE:
                    break
                if self._closing.is_set():
                    continue
                command = None
                try:
                    if message == _CONFIGURE and self._commands:
                        command = self._commands.popleft()
                        if command.cancelled:
                            continue
                        mid = command.meeting_id
                        switching = mid != self.meeting_id
                        if switching:
                            self._deactivate()
                            self._state = dict(self._state, enabled=mid is not None, meeting_id=mid,
                                               message="等待网页待办" if mid else "接力已关闭", warning=False)
                        if command.copied is None:
                            self._refresh(command)
                        else:
                            self._select_copied(command)
                        if switching and command.cancelled:
                            self._deactivate()
                            self._state = dict(self._state, enabled=False, meeting_id=None,
                                               message="接力控制已超时，请重新开启", warning=True)
                    elif message == _REFRESH:
                        self._refresh()
                    elif message == WM_CLIPBOARDUPDATE and self._listening:
                        self._incoming()
                except Exception:
                    # 不传播第三方剪贴板数据、解析异常或堆栈。
                    self._notice("接力暂不可用，请手动确认或重填剪贴板", True)
                finally:
                    if command is not None:
                        command.event.set()
        except Exception:
            self._state = dict(self._state, warning=True, message="接力已停止")
        finally:
            for cleanup in (self._deactivate, self.backend.remove_icon, self.backend.destroy, self.backend.quit):
                try:
                    cleanup()
                except Exception:
                    pass
            self._state = dict(self._state, enabled=False, meeting_id=None, active_task_id=None, seat_id=None)
            while self._commands:
                self._commands.popleft().event.set()

    def _notice(self, text, warning=False):
        self._state = dict(self._state, message=text, warning=warning)
        try:
            self.backend.balloon("圆桌接力", text)
        except Exception:
            pass  # 页内状态始终可用。

    def _deactivate(self):
        if self._listening:
            self.backend.listen(False)
            self._listening = False
            if not self._closing.is_set():
                self.backend.remove_icon()
        self._slot = None
        self._state = dict(self._state, active_task_id=None, seat_id=None)

    def _head(self, task_id=None):
        if not self.meeting_id or self._closing.is_set():
            return None
        with self.engine.store.read() as db:
            return db.execute("""SELECT t.task_id,t.seat_id,t.generation_epoch,t.attempt_no,t.prompt_rev,
                t.stale,t.prompt_text FROM rt_task t JOIN rt_meeting m USING(meeting_id)
                WHERE t.meeting_id=? AND m.status='active' AND t.round_no=m.current_round
                AND t.generation_epoch=m.generation_epoch AND t.kind='web_relay'
                AND t.status='waiting_external' AND t.prompt_text<>''
                AND (? IS NULL OR t.task_id=?)
                ORDER BY (t.task_id=?) DESC,t.rowid LIMIT 1""",
                (self.meeting_id, task_id, task_id, self._slot[0] if self._slot else None)).fetchone()

    def _select_copied(self, command):
        task = self._head(command.copied[0])
        if task is None or _token(task) != command.copied or command.cancelled:
            return
        if not self._listening:
            self.backend.listen(True)
            self._listening = True
        self._first_fill = False
        self._slot = command.copied
        self.self_written_seq = command.refill_seq
        self.self_written_sha256 = _digest(delivery_prompt(task["prompt_text"]))
        self._replaceable = None
        self._state = dict(self._state, active_task_id=task["task_id"], seat_id=task["seat_id"])
        self._notice("提示词已复制，请粘贴到网页，再复制完整回复")
        self._incoming()

    def _switch_pending(self):
        # 在 _binding 内使用。另一线程排入禁用或切会后，当前在途读写都不得再提交。
        return self._closing.is_set() or any(c.meeting_id != self.meeting_id and not c.cancelled
                                             for c in self._commands)

    @contextmanager
    def _clipboard(self):
        for attempt in range(5):
            if self.backend.open():
                try:
                    yield self.backend
                finally:
                    self.backend.close()
                return
            if attempt < 4:
                time.sleep(.03 + attempt * .005)
        raise OSError("剪贴板忙")

    def _refresh(self, command=None):
        refill = command is not None and command.refill_seq is not None
        initial = self.backend.sequence()
        task = self._head()
        if task is None:
            self._deactivate()
            if self.meeting_id:
                self._state = dict(self._state, message="等待讨论恢复或网页待办", warning=False)
            return
        token = _token(task)
        if not refill and self._slot == token:
            return
        if not self._listening:
            self.backend.listen(True)
            self._listening = True
        first, self._first_fill = self._first_fill, False
        self._slot = token
        tid, epoch, attempt, rev = token
        self._state = dict(self._state, active_task_id=tid, seat_id=task["seat_id"])
        text = delivery_prompt(task["prompt_text"])
        digest = _digest(text)
        with self._clipboard() as cb:
            # 退避期间任务可能被跳过、暂停或重发。锁内只做只读快照复核。
            current = self._head()
            if command is not None and command.cancelled:
                return
            if current is None or _token(current) != token:
                self.notify()
                return
            # 自动切换、插话和恢复只可替换本机写入的提示或刚确认入账的回复。
            seq, owner = cb.sequence(), cb.owner()
            safe = (seq == command.refill_seq if refill else
                    (first and seq == initial and cb.is_empty()) or bool(owner) and self._replaceable == (seq, owner))
            if command is not None and command.cancelled:
                return
            if safe and not self._closing.is_set():
                store = self.engine.store
                store.check_delivery(store.get_meeting(self.meeting_id))
                with self._binding:
                    if self._switch_pending() or command is not None and command.cancelled:
                        return
                    cb.empty()
                    # 先禁用历史与云端。任一保护格式失败时不写入讨论正文。
                    cb.set_data(NO_HISTORY, bytes(4))
                    cb.set_data(NO_CLOUD, bytes(4))
                    cb.set_data(CF_UNICODETEXT, (text + "\0").encode("utf-16-le"))
                    self.self_written_seq = cb.sequence()
                    self.self_written_sha256 = digest
                    self._replaceable = (self.self_written_seq, cb.hwnd)
        if self._closing.is_set():
            return
        if not safe:
            self._notice("剪贴板已变化，请点「重填剪贴板」获取新提示词", True)
            return
        if not task["stale"]:
            # 新建待办无需清除过期标志，自动复制不应改变会议版本。
            self._notice("提示词已复制，请粘贴到网页，再复制完整回复")
            return
        try:
            self.engine.mark_copied(tid, request_id="relay-" + uuid.uuid4().hex,
                expected_epoch=epoch, expected_attempt=attempt, expected_rev=rev, require_active=True)
        except HubError as exc:
            if exc.code not in ("VERSION_CONFLICT", "INVALID_STATE"):
                raise
            self.notify()
            return
        self._notice("提示词已复制，请粘贴到网页，再复制完整回复")

    def _incoming(self):
        if not self._slot or self.backend.sequence() == self.self_written_seq:
            return
        mid = self.meeting_id
        with self._clipboard() as cb:
            if cb.sequence() == self.self_written_seq or cb.has_format(EXCLUDE) or not cb.has_format(CF_UNICODETEXT):
                return
            size = cb.size()
            if size <= 0 or size > _MAX_BYTES or size % 2:
                return
            observed = cb.sequence(), cb.owner()
            text = cb.read_text(size)
        if PROMPT_SENTINEL in text or not (match := _HEADER.search(text)) or match.end() > 200:
            return
        digest = _digest(text)
        if digest == self.self_written_sha256:
            return
        try:
            receipt = _RECEIPT.fullmatch(parse_reply(text)["task_id"] or "")
        except HubError:
            receipt = None
        if not receipt:
            self._notice("回执缺失或格式错误，请手动粘贴并确认归属", True)
            return
        tid, epoch, attempt, rev = receipt.groups()
        try:
            # 提示仍按队列填充。入账按完整回执在当前会议的写事务中重新匹配。
            with self._binding:
                if self._switch_pending():
                    return
                before = self.engine.store.state_version(mid)
                result = self.engine.ingest_web_reply(mid, raw_text=text, require_active=True,
                    forced_task_id=tid, request_id=f"clip-{tid}-{epoch}-{attempt}-{rev}-{digest[:12]}")
                if result["state_version"] > before:
                    self._replaceable = observed
                    if tid != self._slot[0]:
                        self._notice("已按回执接收其他席位的发言，当前提示保持不变")
        except HubError:
            self._notice("会议或待办已变化，请人工确认", True)
        self._refresh()
