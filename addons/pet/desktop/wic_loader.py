"""用 Windows Imaging Component 将首帧等比解码为从上到下的预乘 BGRA。"""
import ctypes as ct
from contextlib import ExitStack
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import stat
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Bitmap:
    width: int
    height: int
    pixels: bytes


def _guid(value):
    return (ct.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)


_FACTORY = _guid("cacaf262-9370-4615-a13b-9f5539da4c0a")
_FACTORY_IID = _guid("ec5ec8a9-c395-4314-9c77-54d7a935ff70")
_PBGRA = _guid("6fddc324-4e03-4bfe-b185-3d77768dc910")
_PTR = ct.c_void_p
_UINT = ct.c_uint32
MINI_FRAME_SIZE = (136, 148)
MINI_FRAMES = 20


def _check(hr):
    if hr < 0:
        raise OSError(f"WIC HRESULT 0x{hr & 0xffffffff:08x}")


def _call(obj, index, argtypes, *args):
    table = ct.cast(obj, ct.POINTER(ct.POINTER(_PTR))).contents
    method = ct.WINFUNCTYPE(ct.c_int32, _PTR, *argtypes)(table[index])
    return method(obj, *args)


@lru_cache(maxsize=1)
def _ole32():
    ole = ct.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [_PTR, _UINT]
    ole.CoCreateInstance.argtypes = [_PTR, _PTR, _UINT, _PTR, _PTR]
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None
    return ole


def _decode(path, width, height, *, exact=False):
    ole = _ole32()
    with ExitStack() as cleanup:
        hr = ole.CoInitializeEx(None, 2)  # STA；也可复用宿主已有的 MTA。
        if hr >= 0:
            cleanup.callback(ole.CoUninitialize)
        elif hr != -2147417850:  # RPC_E_CHANGED_MODE
            _check(hr)

        def own():
            ptr = _PTR()
            cleanup.callback(lambda: _call(ptr, 2, ()) if ptr else None)
            return ptr

        factory, decoder, frame = own(), own(), own()
        _check(ole.CoCreateInstance(_FACTORY, None, 1, _FACTORY_IID, ct.byref(factory)))
        _check(_call(factory, 3, (ct.c_wchar_p, _PTR, _UINT, _UINT, _PTR),
                     path, None, 0x80000000, 0, ct.byref(decoder)))
        _check(_call(decoder, 13, (_UINT, _PTR), 0, ct.byref(frame)))
        src_w, src_h = _UINT(), _UINT()
        _check(_call(frame, 3, (_PTR, _PTR), ct.byref(src_w), ct.byref(src_h)))
        if not src_w.value or not src_h.value:
            return None
        if exact and (src_w.value, src_h.value) != (width, height):
            return None
        ratio = min(1.0, width / src_w.value, height / src_h.value)
        w, h = max(1, round(src_w.value * ratio)), max(1, round(src_h.value * ratio))
        source = frame
        if (w, h) != (src_w.value, src_h.value):
            source = own()
            _check(_call(factory, 11, (_PTR,), ct.byref(source)))
            _check(_call(source, 8, (_PTR, _UINT, _UINT, _UINT), frame, w, h, 3))  # Fant
        converter = own()
        _check(_call(factory, 10, (_PTR,), ct.byref(converter)))
        _check(_call(converter, 8, (_PTR, _PTR, _UINT, _PTR, ct.c_double, _UINT),
                     source, _PBGRA, 0, None, 0., 0))
        pixels = (ct.c_ubyte * (w * h * 4))()
        _check(_call(converter, 7, (_PTR, _UINT, _UINT, _PTR), None, w * 4, len(pixels), pixels))
        return Bitmap(w, h, bytes(pixels))


@lru_cache(maxsize=48)
def _cached(path, mtime_ns, width, height):
    try:
        return _decode(path, width, height)
    except OSError:
        # 坏图或缺少系统编解码器时，每一帧都可直接走徽章回退。
        return None


def load_bitmap(path, width, height):
    """将本地位图放入指定像素框。不可读、格式不支持或无 WIC 时返回 None。"""
    if (os.name != "nt" or type(width) is not int or type(height) is not int
            or not 1 <= width <= 2048 or not 1 <= height <= 2048):
        return None
    try:
        path = Path(path).absolute()
        if path.suffix.lower() not in (".png", ".apng", ".webp", ".gif", ".jpg", ".jpeg"):
            return None
        return _cached(str(path), path.stat().st_mtime_ns, width, height)
    except (OSError, ValueError, TypeError):
        return None


load_bitmap.cache_info = _cached.cache_info
load_bitmap.cache_clear = _cached.cache_clear


@lru_cache(maxsize=8)
def _mini_sheet(path, mtime_ns):
    # 缓存内只有 Python 像素。解码前再次检查目录、硬链接和实际帧尺寸。
    info = path.lstat()
    if path.resolve(strict=True) != path or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
        return None
    width, height = MINI_FRAME_SIZE
    try:
        return _decode(str(path), MINI_FRAMES * width, height, exact=True)
    except OSError:
        return None


def load_mini_sheet(path):
    """只接受由 PackArt 定位的固定文件名，解码整条精灵表，不缩放源矩形。"""
    if os.name != "nt" or path is None:
        return None
    try:
        path = Path(path).absolute()
        if path.name.lower() == "mini.webp":
            return _mini_sheet(path, path.stat().st_mtime_ns)
    except (OSError, RuntimeError, ValueError, TypeError):
        pass
    return None
