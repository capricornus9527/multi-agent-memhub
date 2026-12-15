"""读取桌宠 CLI 注册表，按平台、池及探针类型调度只读 JSON 探针。"""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import lru_cache
import atexit
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import threading
import time

from memhub.config import PYTHON, ROOT
from memhub.models import HubError
from memhub.platforms import validate_platform_id

from .protocol import (SUPPORTED_STATES, _validate_preference, clean_metadata, clean_tool_name,
                       read_config_readonly)


_MAX_BYTES = 256 * 1024
_TOKENS = re.compile(r"\{(python|repo|root|pool)\}")


class _ProbePool:
    def __init__(self, root=None):
        self.root = root
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.queue = deque()
        self.workers = set()
        self.entry = lru_cache(maxsize=512)(lambda *key: _Entry())

    def drain(self):
        while True:
            with self.lock:
                if not self.queue:
                    self.workers.remove(threading.current_thread())
                    return
                refresh = self.queue.popleft()
            refresh()

    def schedule(self, refresh):
        with self.lock:
            if self.stopped.is_set() or len(self.queue) >= 2048:
                return False
            self.queue.append(refresh)
            if len(self.workers) < 8:
                worker = threading.Thread(target=self.drain, name="pet-provider", daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    if not self.workers:
                        self.queue.pop()
                        return False
                else:
                    self.workers.add(worker)
            return True

    def close(self):
        with self.lock:
            self.stopped.set()
            queued, workers = list(self.queue), list(self.workers)
            self.queue.clear()
        # 已排队的合并请求也须收到完成通知。refresh 检查 stopped 后不再启动命令。
        for refresh in queued:
            refresh()
        deadline = time.monotonic() + 4
        for worker in workers:
            worker.join(max(0, deadline - time.monotonic()))
        if any(worker.is_alive() for worker in workers):
            raise TimeoutError("等待后台探针退出超时")
        self.entry.cache_clear()


_shared_pool = _ProbePool()
atexit.register(_shared_pool.close)
_sampling_pool = ContextVar("pet_probe_pool", default=_shared_pool)


def _pool_for(root):
    pool = _sampling_pool.get()
    return pool if pool.root in (None, root) else _shared_pool


@contextmanager
def provider_session(root):
    """daemon 的缓存和在途命令仅属于此次启用周期，与其他调用线程独立。"""
    pool = _ProbePool(Path(root).absolute())
    token = _sampling_pool.set(pool)
    try:
        yield
    finally:
        _sampling_pool.reset(token)
        pool.close()


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    quota_cmd: tuple = ()
    status_cmd: tuple = ()
    quota_pools: tuple = ("",)
    timeout_sec: float = 4
    quota_interval_sec: float = 30
    probe_interval_sec: float = 2
    enabled: bool = True
    builtin: bool = False

    @property
    def modes(self):
        return [mode for mode, cmd in (("quota", self.quota_cmd), ("status", self.status_cmd)) if cmd]


def _defaults(root):
    isolated = Path(root).absolute() != ROOT
    registry = {}
    for key, label, script, data_args in (
        ("codex", "Codex", "codex_cli", ("--sessions-dir", "{root}/data/pet/codex_sessions", "--no-live")),
        ("antigravity", "Antigravity", "agy_cli", ("--cockpit-dir", "{root}/data/pet/cockpit")),
        ("workbuddy", "WorkBuddy", "workbuddy_cli", ("--data-dir", "{root}/data/pet/workbuddy")),
        ("qoder_cn", "Qoder CN", "qoder_cn_cli", ("--data-dir", "{root}/data/pet/qoder_cn", "--no-cli")),
    ):
        base = ("{python}", "-B", "-u", "-X", "utf8", "{repo}/addons/pet/providers/" + script + ".py")
        args = data_args if isolated else ()
        pools = ("gemini", "claude") if key == "antigravity" else ("",)
        quota = (*base, "--mode", "quota", *args)
        if key == "antigravity":
            quota += ("--pool", "{pool}")
        status = () if key == "antigravity" else (*base, "--mode", "status", *args)
        registry[key] = Provider(key, label, quota, status, pools, builtin=True)
    return registry


def _text(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() and bool(value.strip())


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


def _invalid_constant(_):
    raise ValueError("JSON 数值须为有限数")


def _provider(base, settings):
    if not isinstance(settings, dict) or settings.keys() - {
        "label", "enabled", "quota_cmd", "status_cmd", "quota_pools",
        "timeout_sec", "quota_interval_sec", "probe_interval_sec",
    }:
        raise ValueError("探针配置字段无效")
    fields = dict(settings)
    for name, value in fields.items():
        if name.endswith("_cmd"):
            if not isinstance(value, list) or len(value) > 128 or not all(_text(arg, 8192) for arg in value):
                raise ValueError("探针命令须为参数列表")
            fields[name] = tuple(value)
        elif name == "quota_pools":
            if (not isinstance(value, list) or not 1 <= len(value) <= 16
                    or any(not isinstance(p, str) or p and validate_platform_id(p) != p for p in value)
                    or len(set(value)) != len(value)):
                raise ValueError("额度池无效")
            fields[name] = tuple(value)
        elif name == "label" and not _text(value, 128):
            raise ValueError("平台名称无效")
        elif name == "enabled" and type(value) is not bool:
            raise ValueError("平台开关无效")
        elif name == "timeout_sec" and not _number(value, 0.05, 120):
            raise ValueError("超时秒数无效")
        elif name.endswith("_interval_sec") and not _number(value, 0, 86400):
            raise ValueError("采样间隔无效")
    return replace(base, builtin=False, **fields)


def load_providers(root, config=None, *, errors=None):
    """相对路径从数据根起算。缺文件采用内置表，损坏的配置或条目不启动命令。"""
    registry = _defaults(root)
    relative = ""

    def reject(reason):
        if errors is not None:
            errors.append(reason)
        return {}

    try:
        base = Path(root).absolute()
        if config is None:
            config = read_config_readonly(base)
        relative = config.get("providers_file", "")
        _validate_preference("providers_file", relative)
        path = base / (relative.replace("\\", "/") or "data/pet/providers.json")
        if not path.is_relative_to(base) or path.resolve() != path:
            return reject("探针配置路径超出数据根或发生重定向")
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES:
            return reject("探针配置须为不超过 256 KiB 的独立普通文件")
        with path.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            return reject("探针配置超过 256 KiB")
        value = json.loads(raw, parse_constant=_invalid_constant)
        entries = value.get("providers", value) if isinstance(value, dict) else None
        if not isinstance(entries, dict) or len(entries) > 64:
            return reject("providers 须为最多 64 个平台的对象")
        for key, overrides in entries.items():
            try:
                validate_platform_id(key)
            except HubError:
                if errors is not None:
                    errors.append("存在非法平台 ID，已跳过")
                continue
            try:
                registry[key] = _provider(registry.get(key, Provider(key, key)), overrides)
            except (ValueError, HubError) as exc:
                registry.pop(key, None)
                if errors is not None:
                    reason = ("请将 probe_cmd 改为 status_cmd"
                              if isinstance(overrides, dict) and "probe_cmd" in overrides else str(exc))
                    errors.append(f"{key} 配置无效，已跳过。{reason}")
        return registry
    except FileNotFoundError:
        if relative and errors is not None:
            errors.append("providers_file 指定的文件不存在，正在使用内置探针")
        return registry
    except json.JSONDecodeError as exc:
        return reject(f"探针配置 JSON 错误，第 {exc.lineno} 行第 {exc.colno} 列")
    except (OSError, UnicodeError, ValueError, RuntimeError, TypeError, HubError):
        return reject("探针配置无法读取，请检查路径、权限和 JSON 格式")


def provider_catalog(root):
    """管理台与 CLI 共用的公开清单，只读注册表，不暴露命令行参数。"""
    errors = []
    registry = load_providers(root, errors=errors)
    result = {"providers": [dict(id=p.id, label=p.label, enabled=p.enabled, modes=p.modes,
                                 quota_pools=list(p.quota_pools)) for p in registry.values()]}
    if errors:
        result["errors"] = errors
    return result


def run_provider_test(root, provider, mode, pool=None):
    from .providers._common import output

    if pool is None:
        pool = provider.quota_pools[0] if mode == "quota" else ""
    report = probe_provider(root, provider, mode, pool, force=True)
    return report or output(provider.id, mode, pool=pool, reason="探针不可用或未返回有效结果")


@contextmanager
def _posix_probe(argv, root, env):
    with subprocess.Popen(argv, cwd=root, env=env, shell=False, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True) as process:
        try:
            yield process.stdout.fileno(), process.poll
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _capture(argv, root, timeout):
    """单个截止时间同时约束输出和退出。继承管道的后代不能阻塞读取直到 EOF。"""
    if os.name == "nt":
        from ._windows_probe import probe_process
        executable = shutil.which(argv[0])
        if not executable or Path(executable).suffix.lower() in (".bat", ".cmd"):
            return None
        argv[0] = executable
    else:
        probe_process = _posix_probe
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    if root != ROOT:
        env.update(HOME=str(root), USERPROFILE=str(root), APPDATA=str(root / "AppData/Roaming"),
                   LOCALAPPDATA=str(root / "AppData/Local"), CODEX_HOME=str(root / "data/pet/codex_home"),
                   MEMHUB_PET_QODER_ISOLATED=str(root / "data/pet/qoder_cn"),
                   MEMHUB_PET_COCKPIT_DIR=str(root / "data/pet/cockpit"), TEMP=str(root), TMP=str(root))
    deadline = time.monotonic() + timeout
    stopped = _pool_for(root).stopped
    with probe_process(argv, root, env) as (fd, poll):
        os.set_blocking(fd, False)
        output = bytearray()
        while not stopped.is_set() and (remaining := deadline - time.monotonic()) > 0:
            try:
                chunk = os.read(fd, min(65536, _MAX_BYTES + 1 - len(output)))
            except BlockingIOError:
                chunk = None
            if chunk:
                output.extend(chunk)
                if len(output) > _MAX_BYTES:
                    break
                continue
            if chunk == b"" and (code := poll()) is not None:
                if code == 0:
                    return json.loads(output, parse_constant=_invalid_constant)
                break
            stopped.wait(min(remaining, 0.01))
    return None


def _items(raw):
    if not isinstance(raw, list) or len(raw) > 128:
        return None
    items = []
    for entry in raw:
        if not isinstance(entry, dict) or not _text(entry.get("label"), 128):
            continue
        item = {"label": entry["label"]}
        if _number(entry.get("remaining_percent"), 0, 100):
            item["remaining_percent"] = entry["remaining_percent"]
        if _text(entry.get("text"), 256):
            item["text"] = entry["text"]
        if len(item) == 1:
            continue
        if entry.get("window") in ("primary", "secondary"):
            item["window"] = entry["window"]
        for field in ("window_minutes", "resets_at"):
            number = entry.get(field)
            if type(number) is int and 0 < number < 2**63:
                item[field] = number
        items.append(item)
    return items if items or not raw else None


def _runs(raw, platform):
    if not isinstance(raw, list) or len(raw) > 512:
        return None
    runs = []
    for entry in raw:
        if (not isinstance(entry, dict) or entry.get("state") not in ("working", "done", "idle", "error")
                or not _number(entry.get("updated_at"), 0, 2**53)):
            continue
        session = clean_metadata(entry.get("session_id"))
        run = clean_metadata(entry.get("run_id"))
        if (entry.get("session_id") not in (None, "") and not session
                or entry.get("run_id") not in (None, "") and not run):
            continue
        item = dict(session_id=session, run_id=run, state=entry["state"],
                    model=clean_metadata(entry.get("model"), model=True),
                    tool=clean_tool_name(entry.get("tool")), updated_at=entry["updated_at"])
        if item["state"] == "working" and entry.get("awaiting_input") is True:
            item["awaiting_input"] = True
        if platform == "codex" and entry.get("model_unobserved") is True and entry.get("model") in ("", None):
            item["model_unobserved"] = True
        runs.append(item)
    return runs if runs or not raw else None


def _normalize(raw, provider, mode, pool):
    if not isinstance(raw, dict) or raw.get("platform") != provider.id or type(raw.get("ok")) is not bool:
        return None
    if mode == "quota" and raw.get("pool", "") != pool:
        return None
    if not raw["ok"]:
        reason = raw.get("reason")
        failed = dict(ok=False, platform=provider.id, reason=reason if _text(reason, 256) else "探针暂无数据")
        if _number(raw.get("updated_at"), 0, 2**53):
            failed["updated_at"] = raw["updated_at"]
        if mode == "quota":
            failed.update(pool=pool, items=[])
        else:
            failed["runs"] = []
        return failed
    if not _number(raw.get("updated_at"), 0, 2**53):
        return None
    result = dict(ok=True, platform=provider.id, updated_at=raw["updated_at"])
    if mode == "quota":
        data = _items(raw.get("items"))
        result.update(pool=pool, items=data)
    else:
        data = _runs(raw.get("runs"), provider.id)
        result["runs"] = data
        scope = raw.get("scope_id")
        if isinstance(scope, str) and re.fullmatch(r"[a-f0-9]{64}", scope):
            result["scope_id"] = scope
        activity = raw.get("platform_activity")
        if (isinstance(activity, dict) and activity.get("state") in SUPPORTED_STATES
                and _number(activity.get("updated_at"), 0, 2**53)):
            result["platform_activity"] = dict(state=activity["state"], updated_at=activity["updated_at"])
    return result if data is not None else None


def quota_view(result, now=None):
    """投影为带 items 的额度视图；有百分比的窗口同时提供旧版已用比例。"""
    if not result or not result.get("ok") or "items" not in result:
        return None
    now = time.time() if now is None else now
    items = [item.copy() for item in result["items"] if item.get("resets_at", now + 1) > now]
    if not items:
        return None
    view = dict(items=items)
    for item in items:
        if "remaining_percent" not in item:
            continue
        default = "secondary" if item.get("window_minutes", 0) >= 10080 or "primary" in view else "primary"
        name = item.get("window", default)
        if name not in view:
            view[name] = {key: item[key] for key in ("window_minutes", "resets_at") if key in item}
            view[name]["used_percent"] = 100 - item["remaining_percent"]
    return view


class _Entry:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = None
        self.started = False
        self.value = None
        self.next_due = 0


def probe_provider(root, provider, mode="quota", pool=None, *, force=False):
    """普通采样立即返回缓存；force 同步运行，已有同一探针在途时等该次结果。"""
    if mode not in ("quota", "status") or not provider.enabled:
        return None
    cmd = provider.quota_cmd if mode == "quota" else provider.status_cmd
    if pool is None:
        pool = provider.quota_pools[0] if mode == "quota" else ""
    if not cmd or (pool not in provider.quota_pools if mode == "quota" else bool(pool)):
        return None
    root = Path(root).absolute()
    scheduler = _pool_for(root)
    entry = scheduler.entry(root, provider, mode, pool)
    with entry.lock:
        if not force and (entry.pending is not None or entry.next_due > time.monotonic()):
            return deepcopy(entry.value)
        if entry.pending is None:
            entry.pending = threading.Event()
            entry.started = False
        pending = entry.pending

    def refresh():
        with entry.lock:
            if entry.pending is not pending or entry.started:
                return
            entry.started = True
        result = None
        token = _sampling_pool.set(scheduler)
        try:
            if scheduler.stopped.is_set():
                return
            values = dict(python=str(PYTHON), repo=str(ROOT), root=str(root), pool=pool)
            argv = [_TOKENS.sub(lambda m: values[m[1]], arg) for arg in cmd]
            result = _normalize(_capture(argv, root, provider.timeout_sec), provider, mode, pool)
        except (OSError, ValueError, OverflowError, RuntimeError, subprocess.SubprocessError):
            pass
        finally:
            _sampling_pool.reset(token)
            interval = provider.quota_interval_sec if mode == "quota" else provider.probe_interval_sec
            with entry.lock:
                if result is not None:
                    entry.value = result
                entry.next_due = time.monotonic() + interval
                entry.pending.set()
                entry.pending = None

    if force:
        refresh()
        pending.wait(timeout=provider.timeout_sec + 0.2)
    elif not scheduler.schedule(refresh):
        with entry.lock:
            if entry.pending is pending and not entry.started:
                entry.pending.set()
                entry.pending = None
    with entry.lock:
        return deepcopy(entry.value)
