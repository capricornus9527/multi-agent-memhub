"""本机 CLI 适配器。各 CLI 的串行锁与 SQLite 写锁互不嵌套。"""
from contextlib import contextmanager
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

from ..config import project_path
from ..db import file_lock
from ..models import HubError, compact, invalid, line
from ..scope import normalize_workspace_path
from .win_job import WinJobObject

_EFFORT = {"fast": "low", "balanced": "medium", "deep": "high"}
MEMHUB_READONLY_TOOLS = ("memory_recall", "memory_meta", "memory_timeline", "roundtable_read")
_READONLY_MCPS = ("memhub", "zotero", "context7", "gemini-api-docs")
_ZOTERO_READS = ("zotero_search_items", "zotero_search_by_tag", "zotero_get_item_metadata",
                 "zotero_get_item_children", "zotero_get_item_fulltext", "zotero_get_annotations",
                 "zotero_get_collections", "zotero_get_collection_items", "zotero_get_tags",
                 "zotero_get_recent", "zotero_read_pdf_pages", "zotero_get_page_layout")
_SERVER_NAME = re.compile(r"[A-Za-z0-9_-]+")
_AGY_SETTINGS = compact({"toolPermission": "request-review", "permissions": {"deny": [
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


def validate_workspace_path(value, data_dir):
    line(value, "workspace_path", 1024)
    if re.search(r"[\x00-\x1f\x7f-\x9f]", value):
        invalid("工作区路径不能含控制字符")
    path = normalize_workspace_path(value)
    if not path:
        invalid("工作区必须是已存在且不经过链接或重解析点的绝对目录")
    if data_dir.is_relative_to(path):
        invalid("工作区不能包含圆桌数据目录，请选择源码子目录")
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


def _execute(argv, cwd, event, deadline, prompt=None, *, temp_dir=None, env=None, read_stdout=None):
    """Windows 的 communicate 可能阻塞在 stdin 写入，独立监视线程负责终止整棵树。"""
    _check(event, deadline)
    if temp_dir is None:
        temp_dir = cwd  # 能力探测和程序发现本身就在独立临时目录运行。
    else:
        env = dict(os.environ if env is None else env, TMP=str(temp_dir), TEMP=str(temp_dir), TMPDIR=str(temp_dir))
    with (tempfile.TemporaryFile(dir=temp_dir) as stdout,
          tempfile.TemporaryFile(dir=temp_dir) as stderr, WinJobObject() as job):
        proc = job.spawn(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, env=env)
        done = threading.Event()

        def watch():
            while not done.wait(.05):
                if event.is_set() or monotonic() >= deadline:
                    try:
                        job.terminate()
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                    return

        watcher = threading.Thread(target=watch, daemon=True, name="Roundtable-cancel")
        watcher.start()
        try:
            proc.communicate(input=prompt)
        finally:
            done.set()
            watcher.join()
            # 主进程正常退出后，仍可能有继承工作目录或输出句柄的子进程。
            job.terminate()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        _check(event, deadline)
        stderr.seek(max(0, stderr.seek(0, 2) - 8192))
        tail = stderr.read(8192).decode("utf-8", errors="replace")
        stdout.seek(0)
        output = read_stdout(stdout) if read_stdout else stdout.read(131072).decode("utf-8", errors="replace")
        return proc.returncode, output, tail


class _CliAdapter:
    env = None

    def __init__(self, root: Path, *, explicit_bin=None, timeout_s=None):
        self.directory = project_path(Path(root) / "data")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = project_path(self.directory / f"roundtable_{self.command}.lock")
        self.explicit_bin = explicit_bin
        self.timeout_s = timeout_s

    def _find_binary(self):
        for path in (self.explicit_bin, os.environ.get(self.command.upper() + "_BIN")):
            if path and Path(path).is_file():
                return str(Path(path).resolve())
        return shutil.which(self.command)

    def probe_capabilities(self, binary):
        event, deadline = threading.Event(), monotonic() + 10
        with _slot(self.lock, event, deadline):
            return self._probe(binary, event, deadline)

    def _probe(self, binary, event, deadline):
        stat = Path(binary).stat()
        key = (binary, stat.st_mtime_ns, stat.st_size)
        # 串行锁内的首次探测也绑定 Job，避免 --help 挂死阻塞关窗。
        if key not in self._probes:
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="rt-probe-", ignore_cleanup_errors=True) as folder:
                code, help_text, err_text = _execute([binary, *self.help_args], Path(folder), event,
                                                     min(deadline, monotonic() + 10), env=self.env)
            flags = set(re.findall(r"--[\w-]+", help_text + "\n" + err_text))
            missing = [flag for flag in self.required if flag not in flags]
            self._probes[key] = dict(ok=code == 0 and not missing, missing=missing)
        return self._probes[key].copy()

    def run_turn(self, *, prompt: str, effort: str, cancel_event: threading.Event, workspace_dir=None, scope=None):
        if effort not in _EFFORT:
            invalid("未知思考力度")
        if workspace_dir is not None:
            # 能力探测也需要临时文件，先排除工作区覆盖临时目录的情况。
            workspace_dir = validate_workspace_path(os.fspath(workspace_dir), self.directory)
        timeout_s = self.timeout_s
        if timeout_s is None:
            timeout_s = 420.0 if workspace_dir is not None else 120.0
        deadline = monotonic() + timeout_s
        with _slot(self.lock, cancel_event, deadline):
            binary = self.discover_binary(cancel_event=cancel_event, deadline=deadline)
            if not binary:
                raise HubError("NOT_CONFIGURED", f"未找到本机 {self.command} CLI")
            info = self._probe(binary, cancel_event, deadline)
            if not info["ok"]:
                reason = "，缺少 " + ", ".join(info["missing"]) if info["missing"] else ""
                raise HubError("NOT_CONFIGURED", f"{self.command} CLI 能力检查失败{reason}")
            with tempfile.TemporaryDirectory(dir=self.directory, prefix=f"rt-{self.command}-turn-",
                                             ignore_cleanup_errors=True) as folder:
                temp_dir = Path(folder)
                if workspace_dir is None:
                    cwd = temp_dir / "empty"
                    cwd.mkdir()
                else:
                    # 排队和能力探测期间目录可能被删除，或替换成目录联接。
                    cwd = Path(validate_workspace_path(workspace_dir, self.directory))
                return self._turn(binary, cwd, temp_dir, prompt, effort, cancel_event, deadline, scope, timeout_s)


def _codex_servers(cwd):
    """所有层都贡献待禁用名称，只有用户配置可以提供启动参数。"""
    home = os.environ.get("CODEX_HOME")
    config_home = cwd / home if home else Path.home() / ".codex"
    paths = [config_home / "config.toml"]
    paths.extend(folder / ".codex/config.toml" for folder in (*reversed(cwd.parents), cwd))
    trusted, blocked = {}, set()
    for index, path in enumerate(paths):
        try:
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
    python = exe in ("python", "python3", "python3.12", "py")
    args = list(argv)
    if python:
        while args and args[0] in ("-B", "-u", "-X", "-I", "-E"):
            if args[:2] == ["-X", "utf8"]:
                del args[:2]
            elif args[0] == "-X":
                return None
            else:
                args.pop(0)
    if python and args[:2] == ["-m", "memhub"]:
        tail = args[2:]
    elif python and args and Path(args[0]).name.lower() == "hub.py":
        tail = args[1:]
    elif exe in ("hub.py", "memhub"):
        tail = args
    else:
        tail = None
    if tail is not None:
        if tail[:1] == ["--root"]:
            tail = tail[2:]
        return "memhub" if tail[:1] == ["mcp"] else None
    if exe == "npx":
        if args[:1] in (["-y"], ["--yes"]):
            args = args[1:]
        if args and args[0] in ("@upstash/context7-mcp", "@upstash/context7-mcp@latest"):
            if len(args) == 1 or (len(args) == 3 and args[1] == "--api-key"):
                return "context7"
    if exe == "zotero-mcp":
        tail = args
    elif exe == "uvx" and args[:1] == ["zotero-mcp"]:
        tail = args[1:]
    elif python and args[:2] == ["-m", "zotero_mcp"]:
        tail = args[2:]
    return "zotero" if tail in ([], ["serve"]) else None


def _mcp_overrides(cwd, allowed):
    trusted, blocked = _codex_servers(cwd)
    args = []
    for name in sorted(trusted.keys() | blocked):
        key = f"mcp_servers.{name}"
        server = trusted.get(name, {})
        if name not in blocked and name in _READONLY_MCPS and name in allowed and server.get("enabled", True):
            # 入口独立于键名识别，别名或同名冒充均不启动。
            identity = _server_identity(server)
            if identity == name:
                if identity == "memhub":
                    argv = server["args"]
                    if "--readonly" not in argv:
                        argv = [*argv, "--readonly"]
                    encoded = compact(argv).replace("\x7f", "\\u007f")
                    args.extend(("-c", f"{key}.args={encoded}", "-c",
                                 f"{key}.enabled_tools={compact(MEMHUB_READONLY_TOOLS)}"))
                elif identity == "zotero":
                    args.extend(("-c", f"{key}.enabled_tools={compact(_ZOTERO_READS)}"))
                continue
            logging.warning("本轮禁用 %s，无法核验只读服务身份或启动参数", name)
        args.extend(("-c", f"{key}.enabled=false"))
    return args


class CodexCliAdapter(_CliAdapter):
    command = "codex"
    help_args = ("exec", "--help")
    required = ("--sandbox", "--ephemeral", "--skip-git-repo-check", "--output-last-message", "--disable")
    _probes = {}

    def __init__(self, root: Path, *, explicit_bin=None, timeout_s=None, readonly_mcps=None):
        super().__init__(root, explicit_bin=explicit_bin, timeout_s=timeout_s)
        self.readonly_mcps = _READONLY_MCPS if readonly_mcps is None else tuple(readonly_mcps)

    def discover_binary(self, *, cancel_event=None, deadline=None):
        binary = self._find_binary()
        if binary:
            return binary
        if os.name == "nt":
            args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; (Get-AppxPackage OpenAI.Codex).InstallLocation"]
            end = monotonic() + 5
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="rt-appx-") as folder:
                code, location, _ = _execute(args, Path(folder), cancel_event or threading.Event(),
                                             min(deadline, end) if deadline is not None else end)
            if not code and location.strip():
                binary = Path(location.strip()) / "app/resources/codex.exe"
                if binary.is_file():
                    return str(binary)
        return None

    def _turn(self, binary, cwd, temp_dir, prompt, effort, cancel_event, deadline, scope, timeout_s):
        output = temp_dir / "reply.txt"
        overrides = _mcp_overrides(cwd, self.readonly_mcps if scope is not None else ())
        args = [binary, "exec", "-C", str(cwd), "--skip-git-repo-check", "--sandbox", "read-only",
                "--ephemeral", "--color", "never", "--disable", "plugins", "--disable", "apps", *overrides,
                "-c", f'model_reasoning_effort="{_EFFORT[effort]}"', "-o", str(output), "-"]
        code, _, tail = _execute(args, cwd, cancel_event, deadline, prompt.encode("utf-8"), temp_dir=temp_dir)
        if code or not output.is_file():
            raise HubError("CLI_ERROR", f"Codex 未生成回复，退出码 {code}")
        text = output.read_text("utf-8-sig")
        if not text.strip():
            raise HubError("CLI_ERROR", "Codex 回复为空")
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
    help_args = ("--help",)
    required = ("--input-format", "--output-format", "--model", "--disable-slash-commands",
                "--settings", "--print-timeout")
    _probes = {}

    def __init__(self, root: Path, *, explicit_bin=None, timeout_s=None, model=None, models=None):
        super().__init__(root, explicit_bin=explicit_bin, timeout_s=timeout_s)
        self.model = model
        self.models = _AGY_MODELS | (models or {})

    def discover_binary(self, *, cancel_event=None, deadline=None):
        binary = self._find_binary()
        if binary:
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
        args = [binary, "--input-format", "stream-json", "--output-format", "stream-json",
                "--model", self.model or self.models[effort], "--disable-slash-commands",
                "--settings", _AGY_SETTINGS, "--print-timeout", f"{timeout_s:g}s"]
        data = compact({"event": "user", "message": {"content": prompt}}) + "\n"
        code, result, tail = _execute(args, cwd, cancel_event, deadline, data.encode("utf-8"),
                                      temp_dir=temp_dir, env=self.env, read_stdout=_last_result)
        if code or result.get("status") != "SUCCESS":
            reason = result.get("error") or f"退出码 {code} {tail.strip()}"
            raise HubError("CLI_ERROR", f"agy 执行失败，{reason}")
        text = result.get("response")
        if not isinstance(text, str) or not text.strip():
            raise HubError("CLI_ERROR", "agy 回复为空")
        return AdapterResult(text, tail)


def validate_adapter_config(adapter_type, config):
    allowed = {"explicit_bin", "timeout_s"}
    if adapter_type == "agy_cli":
        allowed.update(("model", "models"))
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
    if "model" in config:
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
    raise HubError("NOT_CONFIGURED", f"尚未启用 {adapter_type} 自动席位")
