"""Windows 桌面入口。快捷方式的代码路径固定，工作目录和数据根可独立指定。"""
import base64
import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import unicodedata
import webbrowser

from .config import ENTRY, PYTHON, ROOT, project_path
from .models import HubError, invalid
from .scope import display_workspace_path, validate_project_path

_PICKER_LOCK = threading.Lock()
_PICKER = """
import ctypes, json, os, sys
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except (AttributeError, OSError):
    pass

import tkinter as tk
from tkinter import filedialog

options = json.load(sys.stdin)
initial = options["initial_dir"]
root = tk.Tk()
try:
    root.withdraw()
    root.attributes("-topmost", True)
    root.update()
    path = filedialog.askdirectory(parent=root, title=options["title"], mustexist=True,
                                   initialdir=initial if initial and os.path.isdir(initial) else None)
    print(json.dumps({"path": path or None}, ensure_ascii=False))
finally:
    root.destroy()
"""

_SHORTCUT = """
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut($env:MEMHUB_LINK)
$link.TargetPath = $env:MEMHUB_TARGET
$link.Arguments = $env:MEMHUB_ARGS
$link.WorkingDirectory = $env:MEMHUB_WORKDIR
$link.IconLocation = $env:MEMHUB_ICON
$link.Save()
"""


def pick_directory(*, initial_dir=None, title="选择文件夹"):
    """Tk 的创建、事件循环与销毁全部留在子进程主线程。"""
    if not _PICKER_LOCK.acquire(blocking=False):
        raise HubError("CONFLICT", "已有文件夹选择窗口，请先完成选择或取消")
    try:
        result = subprocess.run(
            [str(PYTHON), "-B", "-u", "-X", "utf8", "-c", _PICKER],
            input=json.dumps(dict(initial_dir=initial_dir, title=title)), encoding="utf-8",
            capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        path = json.loads(result.stdout)["path"]
        if path is None:
            return None
        validate_project_path(path)  # 不能先 realpath 再检查链接
        return display_workspace_path(path)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise HubError("IO_ERROR", "无法打开文件夹选择窗口，请手动输入目录") from exc
    finally:
        _PICKER_LOCK.release()


def validate_shortcut_name(name):
    if (not isinstance(name, str) or not name or name.endswith((" ", "."))
            or any(ch in '<>:"/\\|?*' or unicodedata.category(ch) in ("Cc", "Cs") for ch in name)
            or Path(name).is_reserved()):
        invalid("快捷方式必须为有效的 Windows 单文件名，不能使用保留设备名或以点、空格结尾")
    return name


def _app_browsers():
    for vendor, product, exe in (("Microsoft", "Edge", "msedge.exe"),
                                 ("Google", "Chrome", "chrome.exe")):
        for folder in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            if location := os.environ.get(folder):
                path = Path(location) / vendor / product / "Application" / exe
                if path.is_file():
                    yield path
        if found := shutil.which(exe):
            yield Path(found)


def find_app_browser():
    return next(_app_browsers(), None)


def open_window(url, *, app_mode=True, browser_finder=None, popen=None, webbrowser_open=None):
    if app_mode:
        try:
            candidates = (browser_finder or _app_browsers)()
            if isinstance(candidates, (str, os.PathLike)):
                candidates = [candidates]
            for browser in dict.fromkeys(candidates or ()):
                try:
                    (popen or subprocess.Popen)([str(browser), f"--app={url}", "--window-size=1220,820"])
                except OSError:
                    continue
                return {"mode": "app", "browser": str(browser), "opened": True}
        except OSError:
            pass
    opened = (webbrowser_open or webbrowser.open)(url)
    return {"mode": "browser", "opened": bool(opened)}


def create_shortcut(root=ROOT, *, name="MemHub 管理台"):
    root = project_path(root)
    path = root / (validate_shortcut_name(name) + ".lnk")
    if project_path(path) != path or path.parent != root:
        invalid("快捷方式必须直接位于指定项目根目录内")
    target = PYTHON.with_name("pythonw.exe")
    if not target.is_file():
        target = Path(sys.executable)
    args = subprocess.list2cmdline(["-B", "-u", "-X", "utf8", str(ENTRY),
                                    "--root", str(root), "web", "--app"])
    root.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, MEMHUB_LINK=str(path), MEMHUB_TARGET=str(target), MEMHUB_ARGS=args,
               MEMHUB_WORKDIR=str(root), MEMHUB_ICON=str(ROOT / "memhub" / "web_assets" / "icon.ico"))
    encoded = base64.b64encode(_SHORTCUT.encode("utf-16le")).decode("ascii")
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                       env=env, capture_output=True, check=True, timeout=20,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.SubprocessError as exc:
        raise HubError("IO_ERROR", "PowerShell 创建快捷方式失败") from exc
    if not path.is_file():
        raise HubError("IO_ERROR", "未生成快捷方式")
    return {"shortcut": str(path), "target": str(target), "arguments": args}


def notify_error(title, message):
    if sys.stderr is None:
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
