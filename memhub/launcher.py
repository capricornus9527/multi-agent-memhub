"""Windows 桌面入口。快捷方式放在程序根，启动参数指定用户根。"""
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

from .config import ENTRY, PYTHON, ROOT, checked_path, desktop_program, project_path, runtime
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

_SHORTCUT = r"""
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
function Test-MemHubLink($file) {
    try {
        $link = $shell.CreateShortcut($file)
        return ($link.TargetPath -eq $env:MEMHUB_TARGET -and $link.Arguments -ceq $env:MEMHUB_ARGS -and
            $link.WorkingDirectory -eq $env:MEMHUB_WORKDIR -and $link.Description -eq '' -and
            $link.Hotkey -eq '' -and $link.WindowStyle -eq 1 -and
            ($link.IconLocation -replace ',\s*0$', '') -eq $env:MEMHUB_ICON)
    } catch { return $false }
}
$temp = [IO.Path]::Combine($env:MEMHUB_WORKDIR, [guid]::NewGuid().ToString() + '.lnk')
try {
    $link = $shell.CreateShortcut($temp)
    $link.TargetPath = $env:MEMHUB_TARGET
    $link.Arguments = $env:MEMHUB_ARGS
    $link.WorkingDirectory = $env:MEMHUB_WORKDIR
    $link.IconLocation = $env:MEMHUB_ICON
    $link.Save()
    if (!(Test-MemHubLink $temp)) { throw 'link verification failed' }
    for ($i = 1; ; $i++) {
        $path = $env:MEMHUB_LINK
        if ($i -gt 1) { $path = $path.Substring(0, $path.Length - 4) + " ($i).lnk" }
        if ([IO.File]::Exists($path) -or [IO.Directory]::Exists($path)) {
            if (!(Test-MemHubLink $path)) { continue }
        } else {
            [IO.File]::Move($temp, $path)
            if (!(Test-MemHubLink $path)) { throw 'link readback failed' }
        }
        $kept = @()
        foreach ($entry in [IO.Directory]::EnumerateFiles($env:MEMHUB_WORKDIR, 'MemHub*.lnk')) {
            if ([IO.Path]::GetFileName($entry) -notmatch '^MemHub 管理台( \([0-9]+\))?\.lnk$' -or
                $entry -eq $path) { continue }
            $target = $null
            try { $target = $shell.CreateShortcut($entry).TargetPath } catch {}
            $kept += @{ shortcut=$entry; target=$target; matches=Test-MemHubLink $entry }
        }
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        [Console]::WriteLine((@{number=$i; kept=$kept} | ConvertTo-Json -Depth 3 -Compress))
        break
    }
} finally {
    [IO.File]::Delete($temp)
}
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


def start_desktop(paths, port, autostart_pet):
    if paths.isolated:
        invalid("隔离运行不允许启动本机窗口")
    desktop = desktop_program(paths.install_root)
    if desktop is None:
        invalid("未找到桌面程序，请核对安装目录后重建入口。")
    args = [str(desktop), *paths.arguments(), "--port", str(port)]
    if not autostart_pet:
        args.append("--no-pet")
    subprocess.Popen(args, cwd=desktop.parent, creationflags=subprocess.CREATE_NO_WINDOW)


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


def shortcut_plan(root=None, *, name="MemoBridge 管理台"):
    paths = runtime(root)
    desktop = None if paths.isolated else desktop_program(paths.install_root)
    folder = desktop.parent if desktop else paths.install_root
    path = project_path(checked_path(folder / (validate_shortcut_name(name) + ".lnk")))
    if desktop is not None:
        return {"shortcut": str(path), "target": str(desktop),
                "arguments": subprocess.list2cmdline(paths.arguments())}
    target = PYTHON.with_name("pythonw.exe")
    if not target.is_file():
        target = PYTHON
    args = subprocess.list2cmdline(["-B", "-u", "-X", "utf8", str(ENTRY),
                                    *paths.arguments(), "web", "--app"])
    return {"shortcut": str(path), "target": str(target), "arguments": args}


def create_shortcut(root=None, *, name="MemoBridge 管理台"):
    paths = runtime(root)
    plan = shortcut_plan(paths, name=name)
    path = Path(plan["shortcut"])
    paths.install_root.mkdir(parents=True, exist_ok=True)
    icon = ROOT / "memhub" / "web_assets" / "icon.ico"
    if Path(plan["target"]).parent == path.parent:
        icon = Path(plan["target"])
    env = dict(os.environ, MEMHUB_LINK=str(path), MEMHUB_TARGET=plan["target"], MEMHUB_ARGS=plan["arguments"],
               MEMHUB_WORKDIR=str(path.parent), MEMHUB_ICON=str(icon))
    encoded = base64.b64encode(_SHORTCUT.encode("utf-16le")).decode("ascii")
    try:
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                       env=env, capture_output=True, check=True, timeout=20,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        report = json.loads(result.stdout)
        number = report["number"]
        if report["kept"]:
            plan["preserved"] = report["kept"]
        if number > 1:
            path = path.with_stem(f"{path.stem} ({number})")
            plan["shortcut"] = str(path)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise HubError("IO_ERROR", "PowerShell 创建快捷方式失败") from exc
    if not path.is_file():
        raise HubError("IO_ERROR", "未生成快捷方式")
    return plan


def notify_error(title, message):
    if sys.stderr is None:
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
