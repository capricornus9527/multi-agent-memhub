"""本机 CLI 适配器。各 CLI 的串行锁与 SQLite 写锁互不嵌套。"""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from time import monotonic
import tomllib

from ..config import checked_path, data_path, is_protected, runtime
from ..db import file_lock
from ..models import HubError, compact, invalid, line
from ..platforms import DEFAULT_SERVER_NAME, LEGACY_SERVER_NAME
from ..scope import normalize_workspace_path
from .win_job import WinJobObject

_EFFORT = {"fast": "low", "balanced": "medium", "deep": "high"}
MEMHUB_READONLY_TOOLS = ("memory_recall", "memory_meta", "memory_timeline", "roundtable_read")
# 新旧服务键都可识别，但通用读库权限无法限于本次会议，席位始终禁用。
_UNSCOPED_MCPS = (DEFAULT_SERVER_NAME, LEGACY_SERVER_NAME, "zotero")
_READONLY_MCPS = (*_UNSCOPED_MCPS, "context7", "gemini-api-docs")
_SERVER_NAME = re.compile(r"[A-Za-z0-9_-]+")
_AGY_SETTINGS = compact({"toolPermission": "request-review", "permissions": {"deny": [
    "mcp(*)",
    "write_file(*)", "edit_file(*)", "command(*)", "run_command(*)",
    "write_file", "edit_file", "command", "run_command"]}})
_AGY_MODELS = {"fast": "gemini-4-neon-low", "balanced": "gemini-4-neon-high", "deep": "gemini-4-neon-xhigh"}
_HOST_ENV = {"RPC_PROXY_DEST_OVERRIDE", "RPC_PROXY_HEADER_AS_EXTENSION", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH",
             "SSL_CERT_FILE", "CURL_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "EXEBOXESCAPE",
             "ANTIGRAVITY_LS_ADDRESS"}


@dataclass(frozen=True)
class AdapterResult:
    raw_text: str
    stderr_tail: str = ""


def validate_workspace_path(value, paths):
    line(value, "workspace_path", 1024)
    if re.search(r"[\x00-\x1f\x7f-\x9f]", value):
        invalid("工作区路径不能含控制字符")
    path = normalize_workspace_path(value, paths=paths)
    if not path:
        invalid("工作区必须是已存在且不经过链接或重解析点的绝对目录")
    if is_protected(paths, path):
        invalid("工作区不能与用户数据目录、旧资料或恢复区重叠，请选择源码子目录")
    return path


def _check(event, deadline):
    if event.is_set():
        raise HubError("CANCELLED", "CLI 任务已取消")
    if monotonic() >= deadline:
        raise HubError("TIMEOUT", "CLI 执行超时")


@contextmanager
def _slot(path, event, deadline):
    while True:
        _check(event, deadline)
        lock = file_lock(path, timeout=0.1)
        try:
            lock.__enter__()
            break
        except HubError as exc:
            if exc.code != "LOCK_TIMEOUT":
                raise
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def _execute(argv, cwd, event, deadline, prompt=None, *, temp_dir=None, env=None, read_stdout=None,
             allow_timeout=False):
    """Windows 的 communicate 可能阻塞在 stdin 写入，独立监视线程负责终止整棵树。"""
    done = threading.Event()
    timed_out = False

    def watch():
        nonlocal timed_out
        while not done.wait(.05):
            if event.is_set() or monotonic() >= deadline:
                if not event.is_set() and monotonic() >= deadline:
                    timed_out = True
                try:
                    job.terminate()
                finally:
                    if proc.poll() is None:
                        proc.kill()
                return

    with ExitStack() as resources:
        try:
            _check(event, deadline)
            if temp_dir is None:
                temp_dir = cwd  # 能力探测和程序发现本身就在独立临时目录运行。
            else:
                env = dict(os.environ if env is None else env, TMP=str(temp_dir), TEMP=str(temp_dir), TMPDIR=str(temp_dir))
            stdout = resources.enter_context(tempfile.TemporaryFile(dir=temp_dir))
            stderr = resources.enter_context(tempfile.TemporaryFile(dir=temp_dir))
            job = resources.enter_context(WinJobObject())
            proc = job.spawn(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, env=env)
            watcher = threading.Thread(target=watch, daemon=True, name="Roundtable-cancel")
            watcher.start()
        except Exception as exc:
            # 输入只走 stdin。进入 communicate 后，即使是同类系统错误也不能证明未投递。
            exc.before_dispatch = True
            raise
        try:
            proc.communicate(input=prompt)
        except OSError as exc:
            if prompt is None:
                raise
            raise HubError("SENT_UNKNOWN", "CLI 投递中断，请先核对执行回执") from exc
        finally:
            done.set()
            watcher.join()
            # 主进程正常退出后，仍可能有继承工作目录或输出句柄的子进程。
            job.terminate()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if event.is_set():
            raise HubError("CANCELLED", "CLI 任务已取消")
        if timed_out and not allow_timeout:
            raise HubError("TIMEOUT", "CLI 执行超时")
        if not timed_out:
            _check(event, deadline)
        stderr.seek(max(0, stderr.seek(0, 2) - 8192))
        tail = stderr.read(8192).decode("utf-8", errors="replace")
        stdout.seek(0)
        output = read_stdout(stdout) if read_stdout else stdout.read(131072).decode("utf-8", errors="replace")
        return (None if timed_out else proc.returncode), output, tail


class _CliAdapter:
    env = None
    before_send = None
    probe_timeout_s = 20
    accept_probe_timeout_with_flags = False

    def __init__(self, root: Path, *, explicit_bin=None, timeout_s=None):
        self.runtime = runtime(root)
        self.directory = data_path(self.runtime.user_root, "data")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = data_path(self.directory, f"roundtable_{self.command}.lock")
        self.explicit_bin = explicit_bin
        self.timeout_s = timeout_s

    def _find_binary(self):
        for path in (self.explicit_bin, os.environ.get(self.command.upper() + "_BIN")):
            if path:
                binary = checked_path(self.runtime.external(path)) if self.runtime.isolated else Path(path)
                if binary.is_file():
                    return str(binary.resolve())
        return None if self.runtime.isolated else shutil.which(self.command)

    def probe_capabilities(self, binary, *, refresh=False):
        timeout_s = max(1.0, float(self.probe_timeout_s))
        event, deadline = threading.Event(), monotonic() + timeout_s
        with _slot(self.lock, event, deadline):
            return self._probe(binary, event, deadline, refresh=refresh)

    def check_execution(self, *, refresh=False):
        binary = self.discover_binary()
        if not binary:
            label = "WorkBuddy" if self.command == "workbuddy" else self.command
            raise HubError("NOT_CONFIGURED", f"未找到 {label} 无头 CLI，请检查安装及 PATH 后重新核验 CLI")
        self._require_capabilities(self.probe_capabilities(binary, refresh=refresh))

    def _launch(self, binary):
        return [binary], self.env

    def _probe(self, binary, event, deadline, *, refresh=False):
        if self.runtime.isolated:
            checked_path(self.runtime.external(binary))
            # --help 也是实际进程，缺少模拟配置时不能先探测再拒绝。
            checked_path(self.runtime.external(os.getenv(self.profile_variable, "")))
        stat = Path(binary).stat()
        key = (binary, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        # 串行锁内的首次探测也绑定 Job，避免 --help 挂死阻塞关窗。
        if refresh or key not in self._probes:
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="rt-probe-", ignore_cleanup_errors=True) as folder:
                argv, env = self._launch(binary)
                probe_deadline = min(deadline, monotonic() + max(1.0, float(self.probe_timeout_s)))
                kwargs = dict(env=env)
                if self.accept_probe_timeout_with_flags:
                    kwargs["allow_timeout"] = True
                code, help_text, err_text = _execute([*argv, *self.help_args], Path(folder), event,
                                                     probe_deadline, **kwargs)
            flags = set(re.findall(r"--[\w-]+", help_text + "\n" + err_text))
            missing = [flag for flag in self.required if flag not in flags]
            if code is None:
                if self.accept_probe_timeout_with_flags and self.required and not missing:
                    ok = True
                else:
                    raise HubError("TIMEOUT", "CLI 执行超时")
            else:
                ok = code == 0 and not missing
            self._probes[key] = dict(ok=ok, missing=missing, flags=frozenset(flags))
        return self._probes[key].copy()

    def _require_capabilities(self, info):
        missing = list(info["missing"]) if not info["ok"] else []
        if getattr(self, "model", None) and self.model.lower() != "auto" and "--model" not in info["flags"]:
            missing.append("--model")
        if not info["ok"] or missing:
            reason = "，缺少 " + ", ".join(missing) if missing else ""
            raise HubError("NOT_CONFIGURED", f"{self.command} CLI 能力检查失败{reason}，请更新 CLI 后重新核验")

    def run_turn(self, *, prompt: str, effort: str, cancel_event: threading.Event, workspace_dir=None, scope=None):
        if effort not in _EFFORT:
            invalid("未知思考力度")
        if workspace_dir is not None:
            # 能力探测也需要临时文件，先排除工作区覆盖临时目录的情况。
            workspace_dir = validate_workspace_path(os.fspath(workspace_dir), self.runtime)
        timeout_s = self.timeout_s
        if timeout_s is None:
            timeout_s = 420.0 if workspace_dir is not None or effort == "deep" else 300.0
        deadline = monotonic() + timeout_s
        with _slot(self.lock, cancel_event, deadline):
            binary = self.discover_binary(cancel_event=cancel_event, deadline=deadline)
            if not binary:
                raise HubError("NOT_CONFIGURED", f"未找到本机 {self.command} CLI")
            self._require_capabilities(self._probe(binary, cancel_event, deadline))
            with tempfile.TemporaryDirectory(dir=self.directory, prefix=f"rt-{self.command}-turn-",
                                             ignore_cleanup_errors=True) as folder:
                temp_dir = Path(folder)
                if workspace_dir is None:
                    cwd = temp_dir / "empty"
                    cwd.mkdir()
                else:
                    # 排队和能力探测期间目录可能被删除，或替换成目录联接。
                    cwd = Path(validate_workspace_path(workspace_dir, self.runtime))
                return self._turn(binary, cwd, temp_dir, prompt, effort, cancel_event, deadline, scope, timeout_s)


def _codex_servers(cwd, run):
    """所有层都贡献待禁用名称，只有用户配置可以提供启动参数。"""
    home = os.environ.get("CODEX_HOME")
    if run.isolated:
        if not home:
            raise HubError("NOT_CONFIGURED", "隔离席位须指定模拟 Codex 配置目录")
        config_home = run.external(home)
    else:
        config_home = cwd / home if home else Path.home() / ".codex"
    paths = [config_home / "config.toml"]
    paths.extend(folder / ".codex/config.toml" for folder in (*reversed(cwd.parents), cwd)
                 if not run.isolated or folder.is_relative_to(run.user_root))
    trusted, blocked = {}, set()
    for index, path in enumerate(paths):
        try:
            if run.isolated:
                checked_path(path)
            with path.open("rb") as stream:
                layer = tomllib.load(stream).get("mcp_servers", {})
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError) as exc:
            raise HubError("NOT_CONFIGURED", f"无法读取或解析 Codex 配置 {path}，已停止本轮") from exc
        if not isinstance(layer, dict):
            raise HubError("NOT_CONFIGURED", f"Codex 配置中的 mcp_servers 必须是表：{path}")
        for name, fields in layer.items():
            if not _SERVER_NAME.fullmatch(name):
                raise HubError("NOT_CONFIGURED", f"配置中存在无法安全覆盖的 MCP 服务器名：{path}")
            if not isinstance(fields, dict) or type(fields.get("enabled", True)) is not bool:
                raise HubError("NOT_CONFIGURED", f"MCP 服务器 {name} 配置无效：{path}")
            if index == 0:
                trusted[name] = fields
            elif name not in trusted or any(trusted[name].get(k) != v for k, v in fields.items()):
                # 任意祖先覆盖都不能通过更近的一层“恢复”身份，包括环境变量或启动目录。
                blocked.add(name)
    return trusted, blocked


def _server_identity(server):
    if "url" in server:
        if "command" in server or "args" in server or not isinstance(server["url"], str):
            return None
        return {"https://mcp.context7.com/mcp": "context7",
                "https://gemini-api-docs-mcp.dev": "gemini-api-docs"}.get(server["url"].rstrip("/"))
    command, argv = server.get("command"), server.get("args", [])
    if (not isinstance(command, str) or not command.strip() or server.get("transport", "stdio") != "stdio"
            or not isinstance(argv, list) or not all(isinstance(a, str) for a in argv) or "--" in argv):
        return None
    exe = Path(command).name.lower().removesuffix(".exe").removesuffix(".cmd")
    if exe == "npx":
        args = argv
        if args[:1] in (["-y"], ["--yes"]):
            args = args[1:]
        if args and args[0] in ("@upstash/context7-mcp", "@upstash/context7-mcp@latest"):
            if len(args) == 1 or (len(args) == 3 and args[1] == "--api-key"):
                return "context7"
    return None


def _mcp_overrides(cwd, allowed, run):
    trusted, blocked = _codex_servers(cwd, run)
    args = []
    for name in sorted(trusted.keys() | blocked):
        key = f"mcp_servers.{name}"
        server = trusted.get(name, {})
        if name not in blocked and name in _READONLY_MCPS and name in allowed and server.get("enabled", True):
            # 入口独立于键名识别，别名或同名冒充均不启动。
            if name not in _UNSCOPED_MCPS and _server_identity(server) == name:
                continue
            logging.warning("本轮禁用 %s，无法确认服务身份或将权限限制在本席位内", name)
        args.extend(("-c", f"{key}.enabled=false"))
    return args


class CodexCliAdapter(_CliAdapter):
    command = "codex"
    profile_variable = "CODEX_HOME"
    help_args = ("exec", "--help")
    required = ("--sandbox", "--ephemeral", "--skip-git-repo-check", "--output-last-message", "--disable")
    _probes = {}

    def __init__(self, root: Path, *, explicit_bin=None, timeout_s=None, readonly_mcps=None, models=None):
        super().__init__(root, explicit_bin=explicit_bin, timeout_s=timeout_s)
        self.readonly_mcps = _READONLY_MCPS if readonly_mcps is None else tuple(readonly_mcps)
        self.models = models or {}

    def discover_binary(self, *, cancel_event=None, deadline=None):
        from ..history_sources import cli_file, codex_candidates
        for value in (self.explicit_bin, os.getenv("CODEX_BIN")):
            if value:
                path = self.runtime.external(value) if self.runtime.isolated else value
                if found := cli_file(path):
                    return str(found[0])
        for path in codex_candidates(self.runtime, cancel_event=cancel_event, deadline=deadline):
            if found := cli_file(path):
                return str(found[0])
        return None

    def _turn(self, binary, cwd, temp_dir, prompt, effort, cancel_event, deadline, scope, timeout_s):
        output = temp_dir / "reply.txt"
        overrides = _mcp_overrides(cwd, self.readonly_mcps if scope is not None else (), self.runtime)
        if model := self.models.get(effort):
            overrides.extend(("-c", "model=" + json.dumps(model)))
        args = [binary, "exec", "-C", str(cwd), "--skip-git-repo-check", "--sandbox", "read-only",
                "--ephemeral", "--color", "never", "--disable", "plugins", "--disable", "apps", *overrides,
                "-c", f'model_reasoning_effort="{_EFFORT[effort]}"', "-o", str(output), "-"]
        if self.before_send:
            self.before_send()
        code, _, tail = _execute(args, cwd, cancel_event, deadline, prompt.encode("utf-8"), temp_dir=temp_dir)
        if code:
            raise HubError("SENT_UNKNOWN", f"Codex 退出码 {code}，请先核对执行回执")
        try:
            text = output.read_text("utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise HubError("SENT_UNKNOWN", "未读到 Codex 回复，请先核对执行回执") from exc
        if not text.strip():
            raise HubError("SENT_UNKNOWN", "Codex 回复为空，请先核对执行回执")
        return AdapterResult(text, tail)


def _last_result(stdout):
    # 结果前可能有大量流式事件，不能截取 stdout 前缀，也不必把整个文件读入内存。
    result = {}
    for raw in stdout:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "result":
            payload = event.get("result")
            result = payload if isinstance(payload, dict) else event
    return result


class AgyCliAdapter(_CliAdapter):
    command = "agy"
    profile_variable = "GEMINI_HOME"
    help_args = ("--help",)
    required = ("--input-format", "--output-format", "--model", "--disable-slash-commands",
                "--settings", "--print-timeout")
    _probes = {}

    def __init__(self, root: Path, *, explicit_bin=None, timeout_s=None, model=None, models=None,
                 app_data_dir=None):
        super().__init__(root, explicit_bin=explicit_bin, timeout_s=timeout_s)
        if app_data_dir not in (None, "antigravity", "antigravity-cli"):
            invalid("未知 Antigravity 账号目录")
        self.app_data_dir = app_data_dir
        self.model = model
        self.models = _AGY_MODELS | (models or {})

    def discover_binary(self, *, cancel_event=None, deadline=None):
        binary = self._find_binary()
        if binary or self.runtime.isolated:
            return binary
        if local := os.environ.get("LOCALAPPDATA"):
            path = Path(local) / "agy/bin/agy.exe"
            if path.is_file():
                return str(path)
        return None

    @property
    def env(self):
        if "RPC_PROXY_DEST_OVERRIDE" in os.environ or "ANTIGRAVITY_LS_ADDRESS" in os.environ:
            return {k: v for k, v in os.environ.items() if k.upper() not in _HOST_ENV}
        return None

    def _turn(self, binary, cwd, temp_dir, prompt, effort, cancel_event, deadline, scope, timeout_s):
        args = [binary, "--input-format", "stream-json", "--output-format", "stream-json"]
        if self.app_data_dir:
            args.append("--app-data-dir=" + self.app_data_dir)
        if self.model != "":
            args.extend(["--model", self.model or self.models[effort]])
        args.extend(["--disable-slash-commands", "--settings", _AGY_SETTINGS,
                     "--print-timeout", f"{timeout_s:g}s"])
        data = compact({"event": "user", "message": {"content": prompt}}) + "\n"
        if self.before_send:
            self.before_send()
        code, result, tail = _execute(args, cwd, cancel_event, deadline, data.encode("utf-8"),
                                      temp_dir=temp_dir, env=self.env, read_stdout=_last_result)
        if result.get("status") in ("ERROR", "FAILED") or result.get("error"):
            reason = result.get("error") or f"退出码 {code} {tail.strip()}"
            raise HubError("CLI_ERROR", f"agy 执行失败，{reason}")
        if code or result.get("status") != "SUCCESS":
            raise HubError("SENT_UNKNOWN", f"agy 未确认结果，退出码 {code} {tail.strip()}")
        text = result.get("response")
        if not isinstance(text, str) or not text.strip():
            raise HubError("SENT_UNKNOWN", "agy 回复为空，请先核对执行回执")
        return AdapterResult(text, tail)


def _uninstall_locations(matches):
    if os.name != "nt":
        return
    import winreg

    key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key, access=winreg.KEY_READ | view) as uninstall:
                    for index in range(winreg.QueryInfoKey(uninstall)[0]):
                        try:
                            name = winreg.EnumKey(uninstall, index)
                            with winreg.OpenKey(uninstall, name) as app:
                                if not matches(name.casefold()):
                                    label, _ = winreg.QueryValueEx(app, "DisplayName")
                                    if not matches(label.casefold()):
                                        continue
                                location, _ = winreg.QueryValueEx(app, "InstallLocation")
                                if location:
                                    path = Path(os.path.expandvars(location.strip('" ')))
                                    if path.is_absolute():
                                        yield path
                        except OSError:
                            continue
            except OSError:
                continue


class _StdinCliAdapter(_CliAdapter):
    def _configured_binaries(self, *variables):
        for value in (self.explicit_bin, *(os.getenv(name) for name in variables)):
            if value:
                binary = checked_path(self.runtime.external(value)) if self.runtime.isolated else Path(value)
                if binary.is_file():
                    yield str(binary.resolve())

    def _turn(self, binary, cwd, temp_dir, prompt, effort, cancel_event, deadline, scope, timeout_s):
        argv, env = self._launch(binary)
        if self.before_send:
            self.before_send()
        code, output, tail = _execute([*argv, *self._arguments()], cwd, cancel_event, deadline,
                                      prompt.encode("utf-8"), temp_dir=temp_dir, env=env)
        if self.command == "workbuddy" and (re.search(
                r"\b(?:authentication (?:required|failed)|not (?:logged in|authenticated)|login required|unauthorized)\b",
                tail, re.IGNORECASE) or (code or not output.strip()) and re.search(r"(?<![\w/])/login\b", tail, re.I)):
            raise HubError("CLI_ERROR", "WorkBuddy CLI 登录鉴权失败，请打开 CodeBuddy CLI 执行 /login 后重试")
        if not output.strip():
            raise HubError("SENT_UNKNOWN", f"{self.command} 回复为空，退出码 {code}，请先核对执行回执")
        if code:
            raise HubError("CLI_ERROR", f"{self.command} 执行失败，退出码 {code}")
        return AdapterResult(output.strip(), tail)


class WorkBuddyCliAdapter(_StdinCliAdapter):
    command = "workbuddy"
    profile_variable = "WORKBUDDY_HOME"
    help_args = ("--help",)
    required = ("--print", "--output-format", "--permission-mode", "--tools", "--no-session-persistence",
                "--strict-mcp-config", "--mcp-config", "--max-turns")
    _probes = {}

    def __init__(self, root, *, explicit_bin=None, timeout_s=None, model=None):
        super().__init__(root, explicit_bin=explicit_bin, timeout_s=timeout_s)
        if model is not None and (not isinstance(model, str)
                                  or model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", model)):
            invalid("model 需要有效的模型标识")
        self.model = model

    def _node(self):
        node = Path.home() / ".workbuddy/binaries/node/versions/current/node.exe"
        if self.runtime.isolated:
            profile = checked_path(self.runtime.external(os.getenv(self.profile_variable, "")))
            node = checked_path(profile / "binaries/node/versions/current/node.exe")
        return str(node) if node.is_file() else (None if self.runtime.isolated else shutil.which("node"))

    @staticmethod
    def _uses_node(binary):
        path = Path(binary)
        return path.suffix.lower() in (".mjs", ".js") or path.match("*/cli/bin/codebuddy")

    def discover_binary(self, *, cancel_event=None, deadline=None):
        for binary in self._configured_binaries("WORKBUDDY_CLI_BIN", "CODEBUDDY_CLI_BIN"):
            if not self._uses_node(binary) or self._node():
                return binary
        if self.runtime.isolated:
            return None
        for command in ("codebuddy", "codebuddy.cmd", "cbc"):
            if binary := shutil.which(command):
                return binary
        roots = list(_uninstall_locations(lambda name: name.startswith("workbuddy")))
        if local := os.getenv("LOCALAPPDATA"):
            roots.append(Path(local) / "Programs/WorkBuddy")
        if program := os.getenv("ProgramFiles"):
            roots.append(Path(program) / "WorkBuddy")
        roots.extend(Path(drive + ":/WorkBuddy") for drive in ("E", "D", "C"))
        versions = (version for root in roots for version in (root / "versions").glob("*") if version.is_dir())
        for version in sorted(versions, key=lambda path: tuple(map(int, re.findall(r"[0-9]+", path.name))),
                              reverse=True):
            cli = version / "resources/app.asar.unpacked/cli"
            module = cli / "dist/codebuddy-lite-wb.mjs"
            if module.is_file() and self._node():
                return str(module)
            wrapper = cli / "bin/codebuddy"
            if wrapper.is_file() and self._node():
                return str(wrapper)
        return None

    def _launch(self, binary):
        if self._uses_node(binary):
            if not (node := self._node()):
                raise HubError("NOT_CONFIGURED", "未找到 WorkBuddy 所需的 Node")
            return [node, binary], self.env
        return super()._launch(binary)

    def _arguments(self):
        args = ["--print", "--output-format", "text", "--permission-mode", "plan", "--tools", "",
                "--no-session-persistence", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--max-turns", "1"]
        if self.model and self.model.lower() != "auto":
            args.extend(["--model", self.model])
        return args


class DshCliAdapter(_StdinCliAdapter):
    command = "dsh"
    profile_variable = "DSH_HOME"
    help_args = ("headless", "--help")
    required = ("--permission-mode", "--approval-policy")
    probe_timeout_s = 12
    accept_probe_timeout_with_flags = True
    _probes = {}
    _wrapper = Path("resources/runtime/cli/bin/dsh.cmd")
    _module = Path("resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js")

    def discover_binary(self, *, cancel_event=None, deadline=None):
        binary = next(self._configured_binaries("DSH_CLI_BIN"), None)
        if binary or self.runtime.isolated:
            return binary
        roots = []
        if local := os.getenv("LOCALAPPDATA"):
            roots.append(Path(local) / "Programs/DeepSeek Harness")
        roots.extend(_uninstall_locations(lambda name: name == "deepseek harness"))
        if desktop := next((str(root / self._wrapper) for root in roots if (root / self._wrapper).is_file()), None):
            return desktop
        for command in ("dsh", "dsh.cmd"):
            if binary := shutil.which(command):
                return binary
        return None

    def _launch(self, binary):
        path = Path(binary)
        if path.name.lower() == "dsh.cmd":
            roots = [path.parent]
            if path.match("*/" + self._wrapper.as_posix()):
                roots.append(path.parents[len(self._wrapper.parts) - 1])
            for root in roots:
                exe, module = root / "DeepSeek Harness.exe", root / self._module
                if self.runtime.isolated:
                    exe = checked_path(self.runtime.external(exe))
                # Electron 能直接读取打包在 app.asar 内的 JS，OS 只能 stat 容器。
                asar = root / "resources/app.asar"
                if exe.is_file() and (module.is_file() or asar.is_file()):
                    return [str(exe), "--expose-internals", str(module)], dict(os.environ, ELECTRON_RUN_AS_NODE="1")
        return super()._launch(binary)

    def _arguments(self):
        return ["--profile", "headless", "--permission-mode", "read-only", "--approval-policy", "never", "-"]


def validate_adapter_config(adapter_type, config):
    allowed = {"explicit_bin", "timeout_s"}
    if adapter_type == "agy_cli":
        allowed.update(("model", "models"))
    if adapter_type == "workbuddy_cli":
        allowed.add("model")
    if adapter_type == "codex_cli":
        allowed.add("readonly_mcps")
    if not isinstance(config, dict) or config.keys() - allowed:
        invalid("仅允许本地非敏感席位配置")
    if "explicit_bin" in config:
        line(config["explicit_bin"], "explicit_bin", 1024)
    if "readonly_mcps" in config:
        names = config["readonly_mcps"]
        if (not isinstance(names, list) or not names
                or any(name not in _READONLY_MCPS for name in names)):
            invalid("readonly_mcps 只能选择已核验的只读 MCP")
    if "timeout_s" in config:
        timeout = config["timeout_s"]
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            invalid("timeout_s 必须是 1..3600 的整数")
    models = config.get("models", {})
    if not isinstance(models, dict) or models.keys() - _EFFORT.keys():
        invalid("models 应按 fast、balanced、deep 指定模型")
    if "model" in config and not (adapter_type == "workbuddy_cli" and config["model"] == ""):
        models = models | {"model": config["model"]}
    for value in models.values():
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", value):
            invalid("model 需要有效的模型标识")


def get_adapter(adapter_type, root, config):
    validate_adapter_config(adapter_type, config)
    if adapter_type == "agy_cli":
        return AgyCliAdapter(root, **config)
    if adapter_type == "codex_cli":
        return CodexCliAdapter(root, **config)
    if adapter_type == "workbuddy_cli":
        return WorkBuddyCliAdapter(root, **config)
    if adapter_type == "dsh_cli":
        return DshCliAdapter(root, **config)
    raise HubError("NOT_CONFIGURED", f"尚未启用 {adapter_type} 自动席位")
