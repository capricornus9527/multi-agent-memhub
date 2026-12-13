"""本机 Codex CLI 适配器。专属串行锁与 SQLite 写锁互不嵌套。"""
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from time import monotonic

from ..config import project_path
from ..db import file_lock
from ..models import HubError, invalid
from .win_job import WinJobObject

_REQUIRED = ("--sandbox", "--ephemeral", "--ignore-user-config", "--ignore-rules",
             "--skip-git-repo-check", "--output-last-message")
_EFFORT = {"fast": "low", "balanced": "medium", "deep": "high"}


@dataclass(frozen=True)
class AdapterResult:
    raw_text: str
    stderr_tail: str = ""


def _check(event, deadline):
    if event.is_set():
        raise HubError("CANCELLED", "Codex 任务已取消")
    if monotonic() >= deadline:
        raise HubError("TIMEOUT", "Codex 执行超时")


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


def _execute(argv, cwd, event, deadline, prompt=None):
    """Windows 的 communicate 可能阻塞在 stdin 写入，独立监视线程负责终止整棵树。"""
    _check(event, deadline)
    with (tempfile.TemporaryFile(dir=cwd.parent) as stdout,
          tempfile.TemporaryFile(dir=cwd.parent) as stderr, WinJobObject() as job):
        proc = job.spawn(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr)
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
            if proc.poll() is None:
                job.terminate()
                proc.kill()
                proc.wait()
        _check(event, deadline)
        stderr.seek(max(0, stderr.seek(0, 2) - 8192))
        tail = stderr.read(8192).decode("utf-8", errors="replace")
        stdout.seek(0)
        return proc.returncode, stdout.read(131072).decode("utf-8", errors="replace"), tail


class CodexCliAdapter:
    def __init__(self, root: Path, *, explicit_bin=None, timeout_s=120.0):
        self.directory = project_path(Path(root) / "data")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = project_path(self.directory / "roundtable_codex.lock")
        self.explicit_bin = explicit_bin
        self.timeout_s = timeout_s

    def discover_binary(self, *, cancel_event=None, deadline=None):
        for path in (self.explicit_bin, os.environ.get("CODEX_BIN")):
            if path and Path(path).is_file():
                return str(Path(path).resolve())
        binary = shutil.which("codex")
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

    def probe_capabilities(self, binary):
        event, deadline = threading.Event(), monotonic() + 10
        with _slot(self.lock, event, deadline):
            return self._probe(binary, event, deadline)

    def _probe(self, binary, event, deadline):
        stat = Path(binary).stat()
        key = (binary, stat.st_mtime_ns, stat.st_size)
        # 串行锁内的首次探测也绑定 Job，避免 --help 挂死阻塞关窗。
        if key not in _probes:
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="rt-probe-") as folder:
                code, help_text, _ = _execute([binary, "exec", "--help"], Path(folder), event,
                                              min(deadline, monotonic() + 10))
            flags = set(re.findall(r"--[\w-]+", help_text))
            missing = [flag for flag in _REQUIRED if flag not in flags]
            _probes[key] = dict(ok=code == 0 and not missing, missing=missing)
        return _probes[key].copy()

    def run_turn(self, *, prompt: str, effort: str, cancel_event: threading.Event):
        if effort not in _EFFORT:
            invalid("未知思考力度")
        deadline = monotonic() + self.timeout_s
        with _slot(self.lock, cancel_event, deadline):
            binary = self.discover_binary(cancel_event=cancel_event, deadline=deadline)
            if not binary:
                raise HubError("NOT_CONFIGURED", "未找到本机 Codex CLI")
            info = self._probe(binary, cancel_event, deadline)
            if not info["ok"]:
                raise HubError("NOT_CONFIGURED", "Codex CLI 能力检查失败，缺少 " + ", ".join(info["missing"]))
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="rt-turn-") as folder:
                cwd = Path(folder) / "empty"
                cwd.mkdir()
                output = Path(folder) / "reply.txt"
                args = [binary, "exec", "-C", str(cwd), "--skip-git-repo-check", "--sandbox", "read-only",
                        "--ephemeral", "--ignore-user-config", "--ignore-rules", "--color", "never",
                        "-c", f'model_reasoning_effort="{_EFFORT[effort]}"', "-o", str(output), "-"]
                code, _, tail = _execute(args, cwd, cancel_event, deadline, prompt.encode("utf-8"))
                if code or not output.is_file():
                    raise HubError("CLI_ERROR", f"Codex 未生成回复，退出码 {code}")
                text = output.read_text("utf-8-sig")
                if not text.strip():
                    raise HubError("CLI_ERROR", "Codex 回复为空")
                return AdapterResult(text, tail)


_probes = {}


def get_adapter(adapter_type, root, config):
    if adapter_type == "codex_cli":
        return CodexCliAdapter(root, **config)
    raise HubError("NOT_CONFIGURED", f"尚未启用 {adapter_type} 自动席位")
