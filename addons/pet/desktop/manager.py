"""桌面浮窗的独立生命周期。PID 文件在跨进程锁内发布，停止事件属于单个实例。"""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes as wt
from functools import cache
from hashlib import sha256
from itertools import combinations
import math
import os
from pathlib import Path
import re
import threading
import time
import uuid

from memhub.config import runtime
from ..daemon import _birth, _component_start, _launch, _lock, _path, _start_daemon, _stop_daemon, daemon_status
from ..model_router import FAMILIES, route_model
from ..protocol import (atomic_write_json, is_enabled, permission, pet_dir, read_config_readonly,
                        update_config, _read_object)
from .interface import probe_desktop_runtime
from .physics import collide


def desktop_cast(config, snapshot, hidden=()):
    hidden = set(hidden).union(config["hidden_platforms"])
    if config["summon_mode"] == "on_demand":
        return [card for card in snapshot.get("characters", ())
                if card.get("visible") is True and card["id"] not in hidden]

    cards = {card["id"]: card for card in snapshot.get("platforms", ())}
    characters = {card["id"]: card for card in snapshot.get("characters", ())}
    packs = snapshot.get("packs", {})
    default_names = {"codex": "Codex", "antigravity": "Antigravity"}
    choices = config["stage_cast"] or [
        key for key, card in cards.items() if config["enabled"] and card["state"] != "offline"
    ] or default_names
    cast = []
    for key in choices:
        if key in hidden:
            continue
        card = characters.get(key) if config["stage_cast"] else None
        if card is None and config["stage_cast"] and (key in FAMILIES or key in packs):
            route = route_model(key, available_packs=packs or None) if key in FAMILIES else None
            name = packs.get(key, {}).get("name") or (route.name if route else key)
            card = dict(id=key, name=name,
                        pack_id=route.pack_id if route else key, state="offline", quota=None,
                        active_task_count=0, sources=[])
        if card is None:
            card = cards.get(key) or dict(id=key, name=default_names.get(key, key), state="offline", quota=None)
        if not config["enabled"]:
            card = dict(card, state="offline", quota=None)
        cast.append(card)
    return cast


def advance_scene(actors, elapsed, now, cursor, physics, *, stroll=True, hovered=None,
                  held=None, origin=None):
    """在同一时间轴推进全部角色，每个物理子步都检测两两碰撞。"""
    actors = tuple(actors)
    elapsed = min(max(0., elapsed), .1)  # 菜单阻塞或系统唤醒后避免追赶整段暂停时间
    steps = max(1, math.ceil(elapsed * 120)) if any(
        a.motion.flying or a.motion.dragging for a in actors) else 1
    if held is not None:
        dx, dy = held.motion.x - origin[0], held.motion.y - origin[1]
        # Windows 可合并鼠标移动消息。按路径细分，防止快速横扫直接越过邻宠。
        if physics:
            radius = min(min(a.size) for a in actors) * .25
            steps = max(steps, math.ceil(math.hypot(dx, dy) / max(1., radius)))
    dt = elapsed / steps
    for step in range(steps):
        stamp = now - (steps - 1 - step) * dt
        if held is not None:
            fraction = (step + 1) / steps
            held.motion.x = origin[0] + dx * fraction
            held.motion.y = origin[1] + dy * fraction
        for actor in actors:
            neighbors = ((other.motion, other.size) for other in actors if other is not actor
                         and other.area == actor.area)
            speaking = getattr(actor, "line", "") and actor.until > stamp
            actor.motion.tick(dt, stamp, actor.area, actor.size, actor.card["state"], cursor, physics,
                              stroll=stroll and not speaking, hovered=actor is hovered, neighbors=neighbors)
        if physics:
            for a, b in combinations(actors, 2):
                if a.area == b.area:
                    collide(a.motion, b.motion, a.size, b.size, stamp)


@cache
def _kernel():
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, result, args in (
        ("CreateEventW", wt.HANDLE, [wt.LPVOID, wt.BOOL, wt.BOOL, wt.LPCWSTR]),
        ("OpenEventW", wt.HANDLE, [wt.DWORD, wt.BOOL, wt.LPCWSTR]),
        ("SetEvent", wt.BOOL, [wt.HANDLE]),
        ("WaitForSingleObject", wt.DWORD, [wt.HANDLE, wt.DWORD]),
        ("CloseHandle", wt.BOOL, [wt.HANDLE]),
    ):
        func = getattr(dll, name)
        func.restype, func.argtypes = result, args
    return dll


def _record(root):
    return _read_object(_path(root, "desktop.pid"))


@contextmanager
def _event(root, record, *, create=False):
    """事件名绑定数据根、PID 与随机票据；复制到其他根的记录不能控制原实例。"""
    kernel = _kernel()
    namespace = sha256(os.fsencode(os.path.normcase(os.path.realpath(root)))).hexdigest()[:24]
    name = f"Local\\MemHubPetDesktop-{namespace}-{record['pid']}-{record['token']}"
    handle = (kernel.CreateEventW(None, True, False, name) if create else
              kernel.OpenEventW(0x100002, False, name))  # SYNCHRONIZE | EVENT_MODIFY_STATE
    if create and not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        if handle:
            kernel.CloseHandle(handle)


def _live(root, record):
    if (os.name != "nt" or not re.fullmatch(r"[0-9a-f]{32}", str(record.get("token", "")))
            or not record.get("birth") or _birth(record.get("pid")) != record["birth"]):
        return False
    if record.get("phase") == "launching":
        return True
    if record.get("phase") in ("starting", "running", "stopping"):
        with _event(root, record) as handle:
            return bool(handle)
    return False


def desktop_is_running(root):
    return _live(root, _record(root))


def desktop_status(root):
    record = _record(root)
    running = _live(root, record)
    phase = record["phase"] if running else "stopped"
    characters = record.get("characters", []) if running else []
    return dict(probe_desktop_runtime(), running=running, pid=record.get("pid") if running else None,
                phase=phase, characters=characters, visible_count=len(characters),
                standby=phase == "running" and not characters,
                scale=read_config_readonly(root)["desktop_scale"])


def reset_desktop_positions(root):
    if not is_enabled(root) and not desktop_is_running(root):
        return read_config_readonly(root)
    return update_config(root, {"desktop_positions": {}})


def _require_runtime():
    runtime = probe_desktop_runtime()
    if not runtime["available"]:
        raise ValueError(runtime["reason"])


def _register(root, pid, token, phase):
    birth = _birth(pid)
    if not birth:
        raise RuntimeError("无法核对桌面进程的创建时间")
    record = dict(pid=pid, birth=birth, token=token, phase=phase)
    atomic_write_json(_path(root, "desktop.pid"), record)


def _remove(root, token):
    """调用方持有 .desktop.lock，仅撤销原票据。"""
    if _record(root).get("token") == token:
        path = _path(root, "desktop.pid")
        for delay in (0.01, 0.03, 0.1, None):
            try:
                path.unlink(missing_ok=True)
                return
            except PermissionError:
                if delay is None:
                    raise
                time.sleep(delay)


@_component_start()
def start_desktop(root):
    if not is_enabled(root) or not permission(root, "sample"):
        return _start_desktop(root)
    # 状态检查、首次启动及失败回滚串行，避免误关另一次请求启动的采样器。
    with _lock(root, ".control.lock"):
        started = False
        sampler = {"running": False, "pid": None, "phase": "unknown"}
        try:
            sampler = daemon_status(root)
            if not sampler["running"]:
                sampler = _start_daemon(root)
                started = True
        except Exception as exc:
            # 采样器不可用时仍可单独使用桌面。
            sampler = dict(sampler, error=str(exc) or type(exc).__name__)
        try:
            return dict(_start_desktop(root), daemon=sampler)
        except Exception as exc:
            if started:
                try:
                    _stop_daemon(root)
                except Exception as stop_error:
                    raise RuntimeError(f"浮窗启动失败：{exc}；采样器回滚失败：{stop_error}") from exc
            raise


def _start_desktop(root):
    _require_runtime()
    paths = runtime(root)
    root = paths.user_root
    pet_dir(root).mkdir(parents=True, exist_ok=True)
    with _lock(root, ".desktop.lock"):
        record = _record(root)
        if _live(root, record):
            if record["phase"] == "stopping":
                raise RuntimeError("浮窗正在退出，请稍后放出")
            token = record["token"]
        else:
            token = uuid.uuid4().hex
            process = _launch(paths, "desktop", token)
            # 管理台存在时正常回收启动器句柄；管理台先退出时浮窗仍独立运行。
            threading.Thread(target=process.wait, daemon=True).start()
            # venv 的 python 可能是启动器。子进程稍后用自己的 PID 替换它。
            _register(root, process.pid, token, "launching")
    deadline = time.monotonic() + 15
    while True:
        record = _record(root)
        if record.get("token") != token or record.get("phase") == "stopping":
            raise RuntimeError("桌面浮窗启动已取消")
        if record.get("phase") == "running" and _live(root, record):
            return desktop_status(root)
        if time.monotonic() > deadline or not _live(root, record):
            with _lock(root, ".desktop.lock"):
                latest = _record(root)
                if latest.get("token") == token and latest.get("phase") == "running" and _live(root, latest):
                    return desktop_status(root)
                _remove(root, token)
            raise RuntimeError(record.get("reason") or "桌面浮窗未能绘制首帧")
        time.sleep(0.025)


def stop_desktop(root, *, expected=None):
    if not _path(root, "desktop.pid").exists():
        return desktop_status(root)
    with _lock(root, ".desktop.lock"):
        record = _record(root)
        if expected is not None and (record.get("pid"), record.get("birth")) != expected:
            return desktop_status(root)
        token = record.get("token")
        if not _live(root, record):
            _remove(root, token)
            return desktop_status(root)
        with _event(root, record) as handle:
            if handle:
                atomic_write_json(_path(root, "desktop.pid"), dict(record, phase="stopping"))
                if not _kernel().SetEvent(handle):
                    raise ctypes.WinError(ctypes.get_last_error())
            else:
                # 尚未登记自身事件的启动器；子进程持锁检查票据时会自行退出。
                _remove(root, token)
    deadline = time.monotonic() + 1
    while _birth(record["pid"]) == record["birth"]:
        if time.monotonic() >= deadline:
            raise TimeoutError("浮窗已收到停止请求，未在一秒内退出")
        time.sleep(0.01)
    with _lock(root, ".desktop.lock"):
        _remove(root, token)
    return desktop_status(root)


def run_desktop(root, *, once=False, duration_sec=None, _token=None):
    """显式前台运行或接管启动票据。未开启办公区时，限时预览全程只读。"""
    from memhub.pet_process import lease
    with lease(Path(__file__).resolve().parents[3], root, "desktop"):
        return _run_desktop(root, once=once, duration_sec=duration_sec, _token=_token)


def _run_desktop(root, *, once=False, duration_sec=None, _token=None):
    _require_runtime()
    if duration_sec is not None and (type(duration_sec) not in (int, float)
            or not math.isfinite(duration_sec) or duration_sec <= 0):
        raise ValueError("运行时长须为有限正数")
    from .win32_pet import run_windows

    if _token is None and (once or duration_sec is not None) and not is_enabled(root):
        if desktop_is_running(root):
            raise ValueError("已有桌面浮窗")
        return run_windows(root, should_stop=lambda: False, on_ready=lambda: None,
                           once=once, duration_sec=duration_sec)
    token = _token or uuid.uuid4().hex
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("桌面实例票据无效")
    if _token is not None and not pet_dir(root).is_dir():
        raise ValueError("桌面启动票据已撤销")
    pet_dir(root).mkdir(parents=True, exist_ok=True)
    record = dict(pid=os.getpid(), token=token)
    with _event(root, record, create=True) as handle:
        with _lock(root, ".desktop.lock"):
            old = _record(root)
            if _token is None and _live(root, old):
                raise ValueError("已有桌面浮窗")
            if _token and (old.get("token") != token or old.get("phase") != "launching"):
                raise ValueError("桌面启动票据已撤销")
            _register(root, os.getpid(), token, "starting")

        characters = []
        published = False

        def visibility_changed(visible):
            nonlocal characters
            characters = visible
            if published:
                with _lock(root, ".desktop.lock"):
                    current = _record(root)
                    if current.get("token") == token and current.get("phase") == "running":
                        atomic_write_json(_path(root, "desktop.pid"), dict(current, characters=characters))

        def ready():
            nonlocal published
            with _lock(root, ".desktop.lock"):
                current = _record(root)
                if current.get("token") != token or current.get("phase") != "starting":
                    raise RuntimeError("桌面启动已取消")
                atomic_write_json(_path(root, "desktop.pid"), dict(current, phase="running", characters=characters))
                published = True

        next_check = 0

        def stopped():
            nonlocal next_check
            if _kernel().WaitForSingleObject(handle, 0) == 0:
                return True
            now = time.monotonic()
            if now >= next_check:
                next_check = now + .25
                current = _record(root)
                return current.get("token") != token or current.get("phase") == "stopping"
            return False

        try:
            return run_windows(root, should_stop=stopped, on_ready=ready, on_visibility=visibility_changed,
                               once=once, duration_sec=duration_sec)
        except Exception as exc:
            # 无控制台的子进程把首帧失败原因交回启动方；父进程负责收走失败票据。
            with _lock(root, ".desktop.lock"):
                current = _record(root)
                if _token and current.get("token") == token and current.get("phase") == "starting":
                    atomic_write_json(_path(root, "desktop.pid"), dict(current, phase="failed", reason=str(exc)))
            raise
        finally:
            with _lock(root, ".desktop.lock"):
                if _record(root).get("phase") != "failed":
                    _remove(root, token)
