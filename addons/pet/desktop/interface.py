"""可选透明浮窗接口。核心和采样器可在无图形会话的环境中运行。"""
from abc import ABC, abstractmethod
import ctypes
from functools import cache
import os


def probe_pyside6():
    """显式调用时探测 Qt 控件及本机动态库，不创建 QApplication。"""
    try:
        from PySide6 import QtWidgets
    except (ImportError, OSError):
        return {"available": False, "install_hint": "未检测到可用的 PySide6 和 Qt 运行库。"}
    return {"available": hasattr(QtWidgets, "QWidget"), "install_hint": ""}


@cache
def _native_libraries():
    return tuple(ctypes.WinDLL(name, winmode=0x800) for name in
                 ("user32", "gdi32", "gdiplus", "windowscodecs"))


def probe_desktop_runtime():
    """探测操作系统绘图库，既不创建窗口也不启动采集。"""
    pyside6 = probe_pyside6()
    reason = "原生透明浮窗需要 Windows"
    if os.name == "nt":
        try:
            _native_libraries()
        except OSError as exc:
            reason = f"无法加载 Windows 浮窗运行库：{exc}"
        else:
            return dict(available=True, backend="win32_layered", reason="", pyside6=pyside6)
    return dict(available=False, backend=None, reason=reason, pyside6=pyside6)


class DesktopRenderer(ABC):
    """宿主在 UI 线程推送完整快照。平台按 id 更新，缺席的平台撤下。

    platforms 各项的 state 选择角色包同名状态，quota 为 None 时隐藏额度。
    interactions 按 id 去重，到 created_at + ttl_sec 结束。enabled 为假时收起浮窗。
    """

    @abstractmethod
    def consume_snapshot(self, snapshot):
        """将一次 collect_snapshot 的结果应用到透明浮窗。"""

    @abstractmethod
    def close(self):
        """释放窗口、动画和定时器。"""
