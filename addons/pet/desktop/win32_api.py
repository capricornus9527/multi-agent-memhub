"""桌面引擎用到的 Win32 ABI。所有句柄及窗口回调均按指针宽度传递。"""
import ctypes as c
from ctypes import wintypes as w
from functools import lru_cache
from hashlib import sha256
import os

from memhub.config import test_host

SCALE_PERCENT = {2: 75, 3: 100, 4: 125, 5: 150, 11: 175}


class MonitorInfo(c.Structure):
    _fields_ = [("size", w.DWORD), ("monitor", w.RECT), ("work", w.RECT), ("flags", w.DWORD)]


def _bind(dll, name, result, *args):
    proc = getattr(dll, name)
    proc.restype, proc.argtypes = result, args
    return proc


def _rect(rect):
    return rect.left, rect.top, rect.right, rect.bottom


@lru_cache(maxsize=1)
def _hidden_desktop(host):
    # 同一测试宿主及子进程共用不可切换的隐藏桌面。句柄随测试进程存活。
    create = _bind(c.WinDLL("user32", use_last_error=True), "CreateDesktopW", w.HANDLE,
                   w.LPCWSTR, w.LPCWSTR, w.LPVOID, w.DWORD, w.DWORD, w.LPVOID)
    name = "MemHubPetTest-" + sha256(str(host).encode()).hexdigest()
    handle = create(name, None, None, 0, 0xC7, None)  # 读写对象、建窗和菜单、枚举；不申请切换权限。
    if not handle:
        raise c.WinError(c.get_last_error())
    return handle


def bind_test_desktop():
    host = test_host()
    if host is None:
        raise RuntimeError("缺少隔离桌面测试宿主")
    desktop = _hidden_desktop(host)
    bind = _bind(c.WinDLL("user32", use_last_error=True), "SetThreadDesktop", w.BOOL, w.HANDLE)
    if not bind(desktop):
        raise c.WinError(c.get_last_error())
    return desktop


@lru_cache(maxsize=1)
def _toolhelp():
    class ProcessEntry(c.Structure):
        _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
                    ("heap", c.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
                    ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
                    ("exe", w.WCHAR * 260)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    create = _bind(kernel, "CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
    first = _bind(kernel, "Process32FirstW", w.BOOL, w.HANDLE, c.POINTER(ProcessEntry))
    advance = _bind(kernel, "Process32NextW", w.BOOL, w.HANDLE, c.POINTER(ProcessEntry))
    close = _bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    return ProcessEntry, create, first, advance, close


def process_names():
    """Toolhelp 一次复制进程名，避免定时采样另起长寿命子进程。"""
    entry_type, create, first, advance, close = _toolhelp()
    snapshot = create(2, 0)
    if snapshot == c.c_void_p(-1).value:
        raise c.WinError()
    names = []
    try:
        entry = entry_type(size=c.sizeof(entry_type))
        ok = first(snapshot, c.byref(entry))
        while ok:
            names.append(entry.exe)
            ok = advance(snapshot, c.byref(entry))
        if not names or c.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise c.WinError()
    finally:
        close(snapshot)
    return names


class WindowAPI:
    def __init__(self, callback):
        self._isolated = test_host() is not None
        if self._isolated:
            bind_test_desktop()
        self.user = u = c.WinDLL("user32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        self._previous_dpi = None
        try:
            _bind(u, "SetProcessDpiAwarenessContext", w.BOOL, w.HANDLE)(-4)
        except (AttributeError, OSError):
            pass  # 旧系统或宿主已设置 DPI 时仍可使用线程级设置。
        if hasattr(u, "SetThreadDpiAwarenessContext"):
            self._dpi_context = _bind(u, "SetThreadDpiAwarenessContext", w.HANDLE, w.HANDLE)
            self._previous_dpi = self._dpi_context(-4)  # PER_MONITOR_AWARE_V2
        wndproc = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WindowClass(c.Structure):
            _fields_ = [("style", w.UINT), ("proc", wndproc), ("class_extra", c.c_int),
                        ("window_extra", c.c_int), ("instance", w.HINSTANCE), ("icon", w.HICON),
                        ("cursor", w.HANDLE), ("background", w.HBRUSH), ("menu", w.LPCWSTR),
                        ("name", w.LPCWSTR)]

        self.instance = _bind(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)(None)
        self.default = _bind(u, "DefWindowProcW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self._create = _bind(u, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR,
                             w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int, w.HWND,
                             w.HMENU, w.HINSTANCE, w.LPVOID)
        self.show = _bind(u, "ShowWindow", w.BOOL, w.HWND, c.c_int)
        self.destroy = _bind(u, "DestroyWindow", w.BOOL, w.HWND)
        self._unregister = _bind(u, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)
        self._parameters = _bind(u, "SystemParametersInfoW", w.BOOL, w.UINT, w.UINT, w.LPVOID, w.UINT)
        self._monitor = _bind(u, "MonitorFromPoint", w.HMONITOR, w.POINT, w.DWORD)
        self._monitor_info = _bind(u, "GetMonitorInfoW", w.BOOL, w.HMONITOR, c.POINTER(MonitorInfo))
        self._system_dpi = (_bind(u, "GetDpiForSystem", w.UINT) if hasattr(u, "GetDpiForSystem")
                            else lambda: 96)
        try:
            self._monitor_dpi = _bind(c.WinDLL("shcore"), "GetDpiForMonitor", c.c_long, w.HMONITOR,
                                      c.c_int, c.POINTER(w.UINT), c.POINTER(w.UINT))
        except (AttributeError, OSError):
            self._monitor_dpi = None
        self._cursor = _bind(u, "GetCursorPos", w.BOOL, c.POINTER(w.POINT))
        self._to_screen = _bind(u, "ClientToScreen", w.BOOL, w.HWND, c.POINTER(w.POINT))
        self.point_window = _bind(u, "WindowFromPoint", w.HWND, w.POINT)
        self.capture = _bind(u, "SetCapture", w.HWND, w.HWND)
        self.release = _bind(u, "ReleaseCapture", w.BOOL)
        self._peek = _bind(u, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
        self._translate = _bind(u, "TranslateMessage", w.BOOL, c.POINTER(w.MSG))
        self._dispatch = _bind(u, "DispatchMessageW", c.c_ssize_t, c.POINTER(w.MSG))
        self._wait = _bind(u, "MsgWaitForMultipleObjectsEx", w.DWORD, w.DWORD, w.LPVOID, w.DWORD,
                           w.DWORD, w.DWORD)
        self._menu = _bind(u, "CreatePopupMenu", w.HMENU)
        self._append = _bind(u, "AppendMenuW", w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
        self._track = _bind(u, "TrackPopupMenu", c.c_int, w.HMENU, w.UINT, c.c_int, c.c_int,
                            c.c_int, w.HWND, w.LPVOID)
        self._destroy_menu = _bind(u, "DestroyMenu", w.BOOL, w.HMENU)
        self._foreground = _bind(u, "SetForegroundWindow", w.BOOL, w.HWND)
        self.end_menu = _bind(u, "EndMenu", w.BOOL)
        self._set_timer = _bind(u, "SetTimer", c.c_size_t, w.HWND, c.c_size_t, w.UINT, w.LPVOID)
        self._kill_timer = _bind(u, "KillTimer", w.BOOL, w.HWND, c.c_size_t)
        cursor = _bind(u, "LoadCursorW", w.HANDLE, w.HINSTANCE, c.c_void_p)(None, 32512)
        self.name = f"MemHubDesktopPet.{os.getpid()}.{id(self):x}"
        self.callback = wndproc(callback)
        wc = WindowClass(0, self.callback, 0, 0, self.instance, None, cursor, None, None, self.name)
        register = _bind(u, "RegisterClassW", w.ATOM, c.POINTER(WindowClass))
        if not register(c.byref(wc)):
            self.close()
            raise c.WinError(c.get_last_error())

    def create(self, title):
        # WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE, WS_POPUP
        hwnd = self._create(0x08080088, self.name, title, 0x80000000, 0, 0, 1, 1,
                            None, None, self.instance, None)
        if not hwnd:
            raise c.WinError(c.get_last_error())
        return hwnd

    def primary(self):
        rect = w.RECT()
        if not self._parameters(0x30, 0, c.byref(rect), 0):
            raise c.WinError(c.get_last_error())
        return _rect(rect), self._system_dpi()

    def display(self, x, y):
        monitor = self._monitor(w.POINT(x, y), 2)
        info = MonitorInfo(size=c.sizeof(MonitorInfo))
        if not self._monitor_info(monitor, c.byref(info)):
            return self.primary()
        dx, dy = w.UINT(), w.UINT()
        dpi = self._system_dpi()
        if self._monitor_dpi and self._monitor_dpi(monitor, 0, c.byref(dx), c.byref(dy)) == 0:
            dpi = dx.value
        return _rect(info.work), dpi

    def cursor(self):
        if self._isolated:
            return None
        point = w.POINT()
        return point if self._cursor(c.byref(point)) else None

    def mouse_point(self, hwnd, lparam):
        point = w.POINT(c.c_short(lparam & 0xffff).value, c.c_short((lparam >> 16) & 0xffff).value)
        return point if self._to_screen(hwnd, c.byref(point)) else self.cursor()

    def popup(self, hwnd, point, scale, desktop_mini_helper=True, desktop_physics=True,
              desktop_stroll=True, *, summon_mode="on_demand", idle_hide_sec=300):
        menu = self._menu()
        if not menu:
            raise c.WinError(c.get_last_error())
        timer = 0
        try:
            self._append(menu, 0, 1, "来一段对话")
            self._append(menu, 0x800, 0, None)
            for command, percent in SCALE_PERCENT.items():
                self._append(menu, 8 if scale == percent / 100 else 0, command, f"缩放 {percent}%")
            self._append(menu, 0x800, 0, None)
            self._append(menu, 0, 9, "隐藏迷你小帮手" if desktop_mini_helper else "显示迷你小帮手")
            self._append(menu, 0, 10, "物理抛掷与碰撞：" + ("开" if desktop_physics else "关"))
            self._append(menu, 0, 12, "自主散步：" + ("开" if desktop_stroll else "关"))
            self._append(menu, 0x800, 0, None)
            self._append(menu, 0, 13, "切换为常驻桌面" if summon_mode == "on_demand" else "切换为按需召唤")
            self._append(menu, 0, 14, "切换为空闲 5 分钟退场" if idle_hide_sec == 0 else "切换为召出后常驻")
            self._append(menu, 0x800, 0, None)
            self._append(menu, 0, 6, "全部归位右下角")
            self._append(menu, 0, 7, "隐藏这只角色")
            self._append(menu, 0x800, 0, None)
            self._append(menu, 0, 8, "关闭全部桌面浮窗")
            self._foreground(hwnd)
            timer = self._set_timer(hwnd, 1, 60, None)
            if not timer:
                raise c.WinError(c.get_last_error())
            return self._track(menu, 0x182, point.x, point.y, 0, hwnd, None)
        finally:
            if timer:
                self._kill_timer(hwnd, timer)
            self._destroy_menu(menu)

    def pump(self, wait_ms):
        self._wait(0, None, wait_ms, 0x04FF, 4)
        msg = w.MSG()
        for _ in range(64):
            if not self._peek(c.byref(msg), None, 0, 0, 1):
                break
            if msg.message == 0x12:  # WM_QUIT
                return False
            self._translate(c.byref(msg))
            self._dispatch(c.byref(msg))
        return True

    def close(self):
        self._unregister(self.name, self.instance)
        if self._previous_dpi:
            self._dpi_context(self._previous_dpi)
