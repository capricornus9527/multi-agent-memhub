"""本机历史只读适配器。来源授权与项目绑定由调用入口核实。"""
from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from time import monotonic
from urllib.parse import unquote

from .config import checked_path, data_path, fixture_root, test_host
from .coordination import read_state, save_state
from .db import file_lock
from .models import HubError, compact, invalid
from .roundtable.win_job import WinJobObject
from .scope import _strip_prefix

_CLIENT = {"name": "memhub_history", "version": "1"}
_CODEX_BASE = ("app-server", "-c", "analytics.enabled=false")
_CODEX_NO_MCP = ("-c", "mcp_servers={}")
_CODEX = _CODEX_BASE + ("-c", 'model_provider="ollama"') + _CODEX_NO_MCP
_AGY = ("acp", "--stdio", "--disable-telemetry", "--include-default-customizations=false",
        "--gemini-dir=.gemini", "--app-data-dir=antigravity-cli",
        "--cloud_code_endpoint=http://127.0.0.1:1")
_TIMEOUT = 20
_MAX_BYTES = 64 * 1024 * 1024


_COMMANDS = {"codex": "codex.exe", "antigravity": "agy.exe"}
CLI_CACHE_PLATFORMS = frozenset(_COMMANDS)
_CONFLICT = object()


def _owner(*rows, previous=None):
    """只接受宿主的稳定标识，不使用当前显示名、目录或登录凭证。"""
    owner = previous
    for row in rows:
        for name in ("owner_id", "ownerId", "account_id", "accountId"):
            value = row.get(name)
            if isinstance(value, str) and (value := value.strip()):
                if owner is not None and value != owner:
                    return _CONFLICT
                owner = value
    return owner


def partial(data):
    return bool(data.get("partial") or data.get("truncated") or data.get("text_offset"))


def _path_candidates(name):
    return (Path(folder) / name for folder in os.get_exec_path()
            if Path(folder).is_absolute() and len(Path(folder).drive) == 2)


def codex_candidates(paths, *, cancel_event=None, deadline=None):
    """统一 PATH 与当前用户已注册的 Store 包发现，按需执行回退。"""
    for path, _ in _codex_locations(paths, cancel_event=cancel_event, deadline=deadline):
        yield path


def _codex_locations(paths, *, cancel_event=None, deadline=None):
    if paths.isolated or test_host() is not None:
        return
    for path in _path_candidates("codex.exe"):
        yield path, False
    if os.name != "nt":
        return
    from .roundtable.adapters import _execute
    directory = data_path(paths.user_root, "data")
    directory.mkdir(parents=True, exist_ok=True)
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    args = [str(powershell), "-NoProfile", "-NonInteractive", "-Command",
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; (Get-AppxPackage OpenAI.Codex).InstallLocation"]
    end = monotonic() + 5
    with tempfile.TemporaryDirectory(dir=directory, prefix="rt-appx-") as folder:
        code, locations, _ = _execute(args, Path(folder), cancel_event or threading.Event(),
                                      min(deadline, end) if deadline is not None else end)
    if code == 0:
        for location in locations.splitlines():
            path = Path(location.strip())
            if path.is_absolute():
                yield path / "app/resources/codex.exe", True


def cli_file(candidate):
    try:
        path = checked_path(candidate)
        if path.is_file() and path.suffix.lower() == ".exe":
            return path, path.stat()
    except (OSError, HubError):
        pass
    return None


def _cli_candidates(paths, source, name):
    override = os.getenv("CODEX_BIN" if source == "codex" else "AGY_BIN")
    if override and Path(override).is_absolute():
        yield Path(override), False
    if source == "codex":
        yield from _codex_locations(paths)
    else:
        for path in _path_candidates(name):
            yield path, False
        if local := os.getenv("LOCALAPPDATA"):
            path = Path(local) / "agy/bin/agy.exe"
            if path.is_absolute():
                yield path, False


def _same_origin(source, previous, path, appx):
    if Path(previous) == path:
        return True
    if source == "antigravity":
        local = os.getenv("LOCALAPPDATA")
        return bool(local and path == Path(local) / "agy/bin/agy.exe")
    if source == "codex":
        if appx:
            return True
        # PATH 中同名目录不能冒充 Store 安装根。
        package = path.parent.parent.parent
        return (path == package / "app/resources/codex.exe"
                and package.name.casefold().startswith("openai.codex_")
                and any(package.parent == Path(root) / "WindowsApps"
                        for key in ("ProgramFiles", "ProgramW6432") if (root := os.getenv(key))))
    return False


def _file_identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def executable(paths, source, *, injected=None, refresh=False, authorized=None):
    """只查普通本机文件，绝不执行探针或搜索当前目录。缓存不构成授权。"""
    host = test_host()
    name = _COMMANDS.get(source)
    if paths.isolated or host is not None:
        if not paths.isolated or host is None or injected is None:
            raise HubError("NOT_CONFIGURED", "隔离模式须显式注入模拟 CLI")
        if fixture_root(paths.external(injected), host) != paths.sandbox:
            invalid("模拟 CLI 跨越隔离夹具")
    if not name and injected is None:
        raise HubError("NOT_CONFIGURED", "该平台没有可用的本机历史读取接口")
    cache = data_path(paths.user_root, "data", "history-cli.json")
    saved = (read_state(cache) or {}).get(source)
    if (saved is not None and (not isinstance(saved, dict) or not isinstance(saved.get("path"), str))
            and not refresh):
        raise HubError("CLI_REVERIFY_REQUIRED", "CLI 缓存格式无效，请点击重新核验 CLI")
    previous = saved["path"] if saved and not refresh else None
    candidates = _cli_candidates(paths, source, name)
    if injected is not None:
        candidates = [(Path(injected), False)]
    elif previous:
        candidates = chain([(Path(previous), False)], candidates)
    for candidate, appx in candidates:
        found = cli_file(candidate) if injected is not None or candidate.name.casefold() == name else None
        if found is None:
            continue
        path, info = found
        if previous and Path(previous) == path and saved.get("appx") is True:
            appx = True
        if any(old and not _same_origin(source, old, path, appx) for old in (previous, authorized)):
            continue
        record = dict(path=str(path), identity=_file_identity(info))
        if appx:
            record["appx"] = True
        if saved == record:
            return path
        with file_lock(cache.with_suffix(".lock")):
            state = read_state(cache) or {}
            if state.get(source) not in (saved, record):
                raise HubError("VERSION_CONFLICT", "CLI 缓存已变化，请重新自检")
            state[source] = record
            save_state(cache, state)
        return path
    if saved is not None or authorized:
        label = "Codex 可能已更新，原有 CLI " if source == "codex" else f"{name} 的 CLI "
        raise HubError("CLI_REVERIFY_REQUIRED", label + "缓存路径失效或程序已变化，请点击重新核验 CLI")
    raise HubError("NOT_CONFIGURED", f"未找到可用的本机 {name or source}，请检查 CLI 安装及 PATH")


def archive_agy_executable(paths, binary):
    """仅档案补采可复用本夹具已注入的 agy。不在隔离环境中搜索 PATH。"""
    if paths.isolated and binary is None:
        state = read_state(data_path(paths.user_root, "data", "history-cli.json")) or {}
        saved = state.get("antigravity")
        if not isinstance(saved, dict) or not isinstance(saved.get("path"), str):
            _unavailable()
        binary = paths.external(saved["path"])
        if binary.name.lower() != "agy.exe" or fixture_root(binary, test_host()) != paths.sandbox:
            _unavailable()
        info = checked_path(binary).stat()
        if saved.get("identity") != _file_identity(info):
            _unavailable()
    return executable(paths, "antigravity", injected=binary)


def default_profile(paths, source):
    if paths.isolated or test_host() is not None:
        raise HubError("NOT_CONFIGURED", "隔离模式须显式注入模拟来源目录")
    if source == "codex":
        return Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    return Path(os.getenv("GEMINI_HOME") or Path.home())


def _digest(value):
    return hashlib.sha256(compact(value).encode()).hexdigest()


def _unavailable():
    raise HubError("NOT_CONFIGURED", "本机历史来源不可用或返回格式不受支持，请重新验证连接")


def _workspace(raw, codex):
    # ACP 在 Windows 也可能返回 URI 路径。普通绝对路径中的百分号必须原样保留。
    if not codex and re.match(r"^/[A-Za-z](?::|%3[aA])/", raw):
        if re.search(r"%(?:2f|5c)|%(?![0-9a-f]{2})|[?#\\]", raw, re.I):
            return None
        try:
            raw = unquote(raw[1:], errors="strict")
        except UnicodeError:
            return None
    path = Path(_strip_prefix(raw))
    return path if path.is_absolute() and ".." not in path.parts else None


def _environment(profile, temp, codex):
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC",
                                           "PATHEXT", "OS", "PROCESSOR_ARCHITECTURE") if key in os.environ}
    system = Path(env["SYSTEMROOT"])
    home = temp if codex else profile
    env.update(PATH=os.pathsep.join(map(str, (system / "System32", system))),
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="NUL", GIT_TERMINAL_PROMPT="0",
               HOME=str(home), USERPROFILE=str(home), HOMEDRIVE=home.drive, HOMEPATH=str(home)[2:],
               LOCALAPPDATA=str(home), APPDATA=str(home), XDG_CONFIG_HOME=str(home),
               TMP=str(temp), TEMP=str(temp), TMPDIR=str(temp))
    env["CODEX_HOME" if codex else "GEMINI_HOME"] = str(profile)
    return env


def source_identity(codex, profile, binary, desktop):
    """连接绑定获准目录，程序来源由 executable 单独核验。"""
    try:
        path = checked_path(profile)
        if not path.is_dir():
            _unavailable()
        info = path.stat()
    except OSError:
        _unavailable()
    return _digest([codex, desktop, os.path.normcase(path), info.st_dev, info.st_ino])


class _History:
    def __init__(self, codex, profile, workspace, binary, proc, job, *, desktop=False,
                 stderr=lambda: (b"", False), cancel_event=None, deadline=None):
        self.desktop = desktop
        self.codex, self.profile, self.workspace, self.binary = codex, profile, workspace, binary
        self.proc, self.job, self.serial = proc, job, 0
        self.cancelled = cancel_event or threading.Event()
        self.stderr = stderr
        self.deadline = deadline
        if codex:
            self._call("initialize", dict(clientInfo=_CLIENT))
            self._send(dict(method="initialized", params={}))
        else:
            result = self._call("initialize", dict(protocolVersion=1, clientCapabilities={}, clientInfo=_CLIENT))
            caps = result.get("agentCapabilities")
            if (not isinstance(caps, dict) or caps.get("loadSession") is not True
                    or "list" not in (caps.get("sessionCapabilities") or {})):
                _unavailable()
        self.connection = self.identity()

    def identity(self):
        return source_identity(self.codex, self.profile, self.binary, self.desktop)

    def cancel(self):
        self.cancelled.set()
        self.job.terminate()

    def _send(self, frame):
        self.proc.stdin.write((compact(dict(jsonrpc="2.0", **frame)) + "\n").encode())
        self.proc.stdin.flush()

    def _cli_failure(self, reason):
        # CLI 原文可能回显对话或凭证。只保留可识别的故障类别。
        raw, failed = self.stderr()
        tail = raw.decode("utf-8", errors="replace").lower()
        if failed:
            reason += "，读取宿主诊断输出时发生管道故障"
        if re.search(r"\b(?:unauthorized|not logged in|authentication failed|login required)\b", tail):
            reason += "，请检查宿主登录状态"
        elif re.search(r"\b(?:permission denied|access is denied)\b", tail):
            reason += "，宿主报告访问被拒绝"
        elif re.search(r"\b(?:unknown option|unexpected argument|unrecognized option)\b", tail):
            reason += "，宿主不支持请求的启动参数，请更新并重新核验 CLI"
        elif tail:
            reason += "，宿主输出了诊断信息"
        return HubError("CLI_ERROR", reason)

    def _call(self, method, params, update=None, *, require_object=True):
        self.serial += 1
        expired = threading.Event()

        def timeout():
            expired.set()
            self.job.terminate()

        remaining = _TIMEOUT if self.deadline is None else min(_TIMEOUT, self.deadline - monotonic())
        if remaining <= 0:
            raise HubError("TIMEOUT", "历史 CLI 响应超时，请重新核验连接")
        timer = threading.Timer(remaining, timeout)
        timer.start()
        reason = "历史 CLI 返回的协议帧过多"
        try:
            self._send(dict(id=self.serial, method=method, params=params))
            left = _MAX_BYTES
            for _ in range(8192):
                raw = self.proc.stdout.readline(left + 1)
                left -= len(raw)
                if not raw:
                    code = self.proc.poll()
                    reason = "历史 CLI 提前关闭连接" + (f"（退出码 {code}）" if code is not None else "")
                    break
                if left < 0:
                    reason = "历史 CLI 响应超过大小上限"
                    break
                frame = json.loads(raw)
                if not isinstance(frame, dict):
                    reason = "历史 CLI 返回了无效协议帧"
                    break
                if "method" in frame:
                    if "id" in frame:
                        raise HubError("FORBIDDEN", "只读历史连接拒绝宿主回调")
                    if update is not None and frame["method"] == "session/update":
                        update(frame["params"])
                    continue
                if frame.get("id") != self.serial:
                    reason = "历史 CLI 响应与当前请求不匹配"
                    break
                if "error" in frame:
                    error = frame["error"]
                    code = error.get("code") if isinstance(error, dict) else None
                    hint = {-32601: "宿主版本不支持此查询", -32602: "宿主拒绝了查询参数",
                            -32603: "宿主处理请求时发生内部错误"}
                    reason = hint.get(code, "宿主拒绝了历史查询") if type(code) is int else "宿主拒绝了历史查询"
                    if type(code) is int and -32768 <= code <= 32767:
                        reason += f"（JSON-RPC {code}）"
                    if (method == "thread/items/list" and type(code) is int
                            and not self.cancelled.is_set() and not expired.is_set()):
                        # 已收到当前请求的完整错误帧，连接仍可继续读取下一条会话。
                        raise HubError("PARTIAL_SNAPSHOT", reason)
                    break
                if "result" not in frame or require_object and not isinstance(frame["result"], dict):
                    reason = "历史 CLI 返回了无效的查询结果"
                    break
                if self.cancelled.is_set() or expired.is_set():
                    break
                return frame["result"]
        except OSError:
            reason = "历史 CLI 通信管道读写失败"
        except (ValueError, RecursionError, KeyError, TypeError):
            reason = "历史 CLI 返回的数据格式无效"
        finally:
            timer.cancel()
            timer.join()
        if self.cancelled.is_set():
            raise HubError("CANCELLED", "历史读取已取消")
        if expired.is_set():
            raise HubError("TIMEOUT", "历史 CLI 响应超时，请重新核验连接")
        raise self._cli_failure(reason)

    def rate_limits(self):
        if not self.codex:
            invalid("额度查询仅支持 Codex")
        return self._call("account/rateLimits/read", {}, require_object=False)

    def recent(self, limit=5):
        if type(limit) is not int or not 1 <= limit <= 5:
            invalid("历史目录每次仅可取 1 至 5 条")
        if self.identity() != self.connection:
            raise HubError("FORBIDDEN", "历史来源身份已改变，请重新授权")
        cwd = str(self.workspace)
        if self.codex:
            rows = self._call("thread/list", dict(cwd=cwd, modelProviders=[], currentAccountOnly=True,
                                                  limit=limit)).get("data")
        else:
            rows = self._call("session/list", dict(cwd=cwd)).get("sessions")
        if not isinstance(rows, list):
            _unavailable()
        found, seen = [], set()
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("cwd"), str):
                continue
            key = row.get("id" if self.codex else "sessionId")
            if not isinstance(key, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,128}", key):
                continue
            if key in seen:
                raise HubError("FORBIDDEN", "来源返回重复的会话引用，无法核验项目归属")
            seen.add(key)
            if _workspace(row["cwd"], self.codex) != self.workspace:
                continue
            title = row.get("name" if self.codex else "title") or ""
            updated = row.get("updatedAt")
            if not isinstance(title, str) or type(updated) not in (int, str) or not updated:
                continue
            if isinstance(updated, int):
                try:
                    updated = datetime.fromtimestamp(updated, UTC).isoformat()
                except (ValueError, OSError, OverflowError):
                    _unavailable()
            if len(updated) > 64:
                _unavailable()
            created = row.get("createdAt")
            if type(created) not in (int, str) or isinstance(created, str) and len(created) > 64:
                created = None
            revision = _digest([self.connection, key, cwd, title, updated, created])
            owner = _owner(row)
            if owner is _CONFLICT:
                continue
            found.append(dict(id=key, title=title[:256], title_digest=_digest(title), owner_id=owner,
                              created_at=created, updated=updated, cwd=cwd, revision=revision))
        return sorted(found, key=lambda item: item["updated"], reverse=True)[:limit]

    def _verify(self, candidate):
        if (not isinstance(candidate, dict) or candidate.get("cwd") != str(self.workspace)
                or not checked_path(self.workspace).is_dir()):
            raise HubError("FORBIDDEN", "历史会话与项目不匹配")
        matched = [row for row in self.recent() if row["id"] == candidate.get("id")]
        if len(matched) != 1 or matched[0]["revision"] != candidate.get("revision"):
            raise HubError("VERSION_CONFLICT", "会话已变化或已离开近期目录，请重新定位")
        return matched[0]

    def read(self, candidate, limit=4000, *, before_read=None):
        # 接力传 None，在原有宿主响应上限内保留整条消息，交给资格检查后裁剪。
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 24000):
            invalid("历史片段长度须为 1 至 24000 字符")
        owner = _owner(candidate, self._verify(candidate))
        if before_read is not None:
            before_read()
        key, messages, truncated = candidate["id"], [], False

        if self.codex:
            result = self._call("thread/items/list", dict(threadId=key, limit=32, sortDirection="desc"))
            if result.get("threadId", key) != key:
                raise HubError("FORBIDDEN", "历史结果与获准会话不匹配")
            rows = result.get("data")
            if not isinstance(rows, list):
                _unavailable()
            truncated = bool(result.get("nextCursor"))
            for row in reversed(rows):
                item = row.get("item") if isinstance(row, dict) else None
                if not isinstance(item, dict):
                    continue
                owner = _owner(row, item, previous=owner)
                if partial(row) or partial(item) or partial(result):
                    truncated = True
                    continue
                if item.get("type") == "userMessage" and isinstance(item.get("content"), list):
                    if any(partial(c) for c in item["content"] if isinstance(c, dict)):
                        truncated = True
                        continue
                    text = "\n".join(c["text"] for c in item["content"] if isinstance(c, dict)
                                     and c.get("type") == "text" and isinstance(c.get("text"), str))
                    if text:
                        messages.append(dict(role="user", text=text))
                elif item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                    messages.append(dict(role="assistant", text=item["text"]))
        else:
            def update(event):
                nonlocal owner
                if event["sessionId"] != key:
                    raise HubError("FORBIDDEN", "历史通知与获准会话不匹配")
                change = event["update"]
                owner = _owner(event, change, previous=owner)
                role = {"user_message_chunk": "user", "agent_message_chunk": "assistant"}.get(change["sessionUpdate"])
                if not role:
                    return
                content = change["content"]
                if content["type"] == "text" and isinstance(content["text"], str):
                    if not messages or messages[-1]["role"] != role:
                        messages.append(dict(role=role, chunks=[], partial=False))
                    messages[-1]["chunks"].append(content["text"])
                    if partial(event) or partial(change) or partial(content):
                        messages[-1]["partial"] = True

            result = self._call("session/load", dict(sessionId=key, cwd=str(self.workspace), mcpServers=[]), update)
            truncated = bool(partial(result) or any(m["partial"] for m in messages))
            messages = [dict(role=m["role"], text="".join(m["chunks"])) for m in messages
                        if not partial(result) and not m["partial"]]
        owner = _owner(result, self._verify(candidate), previous=owner)
        if owner is _CONFLICT:
            raise HubError("OWNER_UNVERIFIED", "同一会话的归属标识冲突，已跳过该会话")
        if limit is None:
            return dict(messages=messages, truncated=truncated, complete_messages=True, owner_id=owner)
        kept = []
        for msg in reversed(messages):
            if not limit:
                truncated = True
                break
            text = msg["text"]
            if len(text) > limit:
                truncated = True
                msg["text"] = text[-limit:]
            kept.append(msg)
            limit -= len(msg["text"])
        return dict(messages=kept[::-1], truncated=truncated)


@contextmanager
def open_source(platform, profile: Path, workspace: Path, *, binary: Path, isolated: bool, scratch_root=None,
                desktop=False, account_models=False, cancel_event=None, timeout=None):
    if platform not in ("codex", "antigravity", "agy"):
        invalid("未知的历史来源")
    if type(desktop) is not bool or desktop and platform != "antigravity":
        invalid("桌面来源仅适用于 Antigravity")
    codex = platform == "codex"
    options = _CODEX if codex else _AGY
    if account_models:
        if not codex:
            invalid("账号模型发现仅支持 Codex")
        # 历史采集保持原来的本地提供商，只有显式发现模型时才使用账号提供商。
        options = _CODEX_BASE + _CODEX_NO_MCP
    if desktop:
        options = tuple("--app-data-dir=antigravity" if v == "--app-data-dir=antigravity-cli" else v
                        for v in options)
    host = test_host()
    if isolated or host is not None:
        if not isolated or host is None:
            invalid("历史来源缺少隔离标志或模拟宿主")
        root = fixture_root(profile, host)
        scratch_root = scratch_root or Path(profile).parent
        if any(fixture_root(p, host) != root for p in (workspace, scratch_root, binary)):
            invalid("历史来源跨越隔离夹具")
    profile, workspace, binary = map(checked_path, (profile, workspace, binary))
    if not profile.is_dir() or not workspace.is_dir() or not binary.is_file():
        _unavailable()
    if scratch_root is not None:
        scratch_root = checked_path(scratch_root)
    deadline = monotonic() + timeout if timeout is not None else None
    with tempfile.TemporaryDirectory(dir=scratch_root, prefix=".history-") as folder, WinJobObject() as job:
        temp = Path(folder)
        (temp / ".git").mkdir()
        with job.spawn(
                [str(binary), *options], cwd=temp, env=_environment(profile, temp, codex),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            tail = bytearray()
            drained = threading.Event()
            stderr_failed = False

            def drain_stderr():
                nonlocal stderr_failed
                try:
                    while chunk := proc.stderr.read1(4096):
                        tail.extend(chunk)
                        del tail[:-8192]
                except OSError:
                    stderr_failed = True
                finally:
                    drained.set()

            def stderr_snapshot():
                drained.wait(.05)
                return bytes(tail), stderr_failed

            reader = threading.Thread(target=drain_stderr, daemon=True, name="MemoBridge-history-stderr")
            reader.start()
            done = threading.Event()
            watcher = None
            if cancel_event is not None:
                def watch():
                    while not done.wait(.05):
                        if cancel_event.is_set():
                            job.terminate()
                            return

                watcher = threading.Thread(target=watch, daemon=True, name="MemoBridge-history-cancel")
                watcher.start()
            try:
                yield _History(codex, profile, workspace, binary, proc, job, desktop=desktop,
                               stderr=stderr_snapshot, cancel_event=cancel_event, deadline=deadline)
            finally:
                done.set()
                if watcher is not None:
                    watcher.join()
                job.terminate()
                reader.join()
