"""用隔离的 Python CLI 和真实 Windows 进程树验证任务生命周期。"""
from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

from memhub.models import HubError
from memhub.roundtable.adapters import CodexCliAdapter, get_adapter
from memhub.roundtable.win_job import WinJobObject
from tests.common import FLAGS, PYTHON, environment, isolated

HELP = "--sandbox --ephemeral --ignore-user-config --ignore-rules --skip-git-repo-check --output-last-message"
FAKE = r"""
import json, os, subprocess, sys, time
from pathlib import Path
root = Path(__file__).parent
args = sys.argv[1:]
if args == ["exec", "--help"]:
    with (root / "probes").open("a") as log:
        log.write("1")
    print((root / "help").read_text())
    sys.exit()
cwd = Path(args[args.index("-C")+1])
out = Path(args[args.index("-o")+1])
prompt = sys.stdin.buffer.read().decode()
assert not list(cwd.iterdir()) and cwd.samefile(Path.cwd())
assert "<<<RT_PROMPT>>>" not in " ".join(args)
if "hang" in prompt:
    child = subprocess.Popen([sys.executable, "-B", "-u", "-X", "utf8", "-c",
        "import os, time, pathlib; pathlib.Path(" + repr(str(root / "child")) +
        ").write_text(str(os.getpid())); time.sleep(60)"])
    time.sleep(60)
if "block" in prompt:
    (root / "blocked").touch()
    while not (root / "release").exists():
        time.sleep(.01)
if "second" in prompt:
    (root / "second").touch()
print("x"*100000+"尾", file=sys.stderr)
out.write_text(json.dumps([args, prompt]), encoding="utf-8-sig")
"""


def wait_file(path):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if path.exists() and (path.name != "child" or path.stat().st_size):
            return
        threading.Event().wait(.01)
    raise AssertionError(f"本地 CLI 未到达 {path.name}")


class FakeCliCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.fake = self.root / "fake.exe"
        self.fake.touch()
        self.script = self.root / "cli.py"
        self.script.write_text(FAKE, "utf-8")
        (self.root / "help").write_text(HELP)
        self.enterContext(patch.dict(os.environ, dict(environment(self.root), CODEX_HOME=str(self.root / "codex"),
                                                      GEMINI_HOME=str(self.root / "gemini"), CODEX_BIN=str(self.fake))))
        popen = subprocess.Popen

        def launch(argv, *args, **kwargs):
            self.assertEqual(str(argv[0]), str(self.fake))
            self.assertFalse(kwargs.get("shell"))
            self.assertTrue(kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW)
            return popen([PYTHON, *FLAGS, self.script, *argv[1:]], *args, **kwargs)

        self.enterContext(patch("subprocess.Popen", launch))
        self.adapter = CodexCliAdapter(self.root, timeout_s=12)

    def turn(self, text, event=None):
        return self.adapter.run_turn(prompt=text, effort="balanced", cancel_event=event or threading.Event())

    def track_child(self):
        wait_file(self.root / "child")
        return self.track_pid(int((self.root / "child").read_text()))

    def track_pid(self, pid):
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(k.OpenProcess(0x100000, False, pid))
        self.assertTrue(handle)
        self.addCleanup(k.CloseHandle, handle)
        self.assertEqual(k.WaitForSingleObject(handle, 0), 258)
        return lambda: self.assertEqual(k.WaitForSingleObject(handle, 3000), 0)


class AdapterTests(FakeCliCase):
    def test_discovery_precedence_and_unsupported_adapter(self):
        other = self.root / "other.exe"
        other.touch()
        self.assertEqual(CodexCliAdapter(self.root, explicit_bin=str(other)).discover_binary(), str(other))
        with patch("shutil.which", return_value=str(other)):
            self.assertEqual(self.adapter.discover_binary(), str(self.fake))
            del os.environ["CODEX_BIN"]
            self.assertEqual(self.adapter.discover_binary(), str(other))
        binary = self.root / "app/resources/codex.exe"
        binary.parent.mkdir(parents=True)
        binary.touch()
        with patch("shutil.which", return_value=None), patch("memhub.roundtable.adapters._execute") as probe:
            probe.return_value = (0, str(self.root) + "\n", "")
            self.assertEqual(self.adapter.discover_binary(), str(binary))
            self.assertIn("Get-AppxPackage OpenAI.Codex", probe.call_args.args[0][-1])
        with self.assertRaises(HubError):
            get_adapter("openai_compat", self.root, {})

    def test_missing_capability_refuses_turn(self):
        (self.root / "help").write_text(HELP.replace("--ignore-rules", "--ignore-rules-other"))
        info = self.adapter.probe_capabilities(str(self.fake))
        self.assertFalse(info["ok"])
        self.assertIn("--ignore-rules", info["missing"])
        with self.assertRaisesRegex(HubError, "--ignore-rules"):
            self.turn("禁止运行")

    def test_prompt_via_stdin_flags_cache_cleanup(self):
        prompt = "<<<RT_PROMPT>>>\n中文🧪\n" * 5000
        answer = self.turn(prompt)
        args, text = json.loads(answer.raw_text)
        self.assertEqual(text, prompt)
        self.assertEqual(args[0], "exec")
        self.assertEqual(args[-1], "-")
        for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check"):
            self.assertIn(flag, args)
        for option, expected in (("--sandbox", "read-only"), ("--color", "never")):
            self.assertEqual(args[args.index(option) + 1], expected)
        for opt in ("-C", "-o"):
            self.assertFalse(Path(args[args.index(opt) + 1]).exists())
        self.assertLessEqual(len(answer.stderr_tail), 8192)
        self.assertIn("尾", answer.stderr_tail)
        self.turn("再来")
        self.assertEqual((self.root / "probes").read_text(), "1")

    def test_cancellation_kills_child(self):
        cancel = threading.Event()
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.turn, "hang", cancel)
            try:
                assert_gone = self.track_child()
            finally:
                cancel.set()
            with self.assertRaises(HubError):
                future.result(5)
            assert_gone()

    def test_timeout_and_lock_wait_cancellation(self):
        self.adapter.probe_capabilities(str(self.fake))
        self.adapter.timeout_s = 2.0
        with self.assertRaisesRegex(HubError, "超时"):
            self.turn("hang")
        self.assertTrue((self.root / "child").exists())
        self.adapter.timeout_s = 12
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.turn, "block")
            try:
                wait_file(self.root / "blocked")
                event = threading.Event()
                second = pool.submit(self.turn, "second", event)
                event.set()
                with self.assertRaises(HubError):
                    second.result(3)
                self.assertFalse((self.root / "second").exists())
            finally:
                (self.root / "release").touch()
            first.result(5)

    def test_two_adapters_serialized(self):
        other = CodexCliAdapter(self.root)
        entered = threading.Event()

        def another():
            entered.set()
            return other.run_turn(prompt="second", effort="fast", cancel_event=threading.Event())

        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.turn, "block")
            try:
                wait_file(self.root / "blocked")
                second = pool.submit(another)
                self.assertTrue(entered.wait(3))
                with self.assertRaises(TimeoutError):
                    second.result(.4)
                self.assertFalse((self.root / "second").exists())
            finally:
                (self.root / "release").touch()
            first.result(5)
            second.result(5)
            self.assertTrue((self.root / "second").exists())
            self.assertTrue((self.root / "data/roundtable_codex.lock").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows Job")
    def test_job_terminate_reaps_launcher_and_descendants(self):
        cwd = self.root / "empty"
        cwd.mkdir()
        with WinJobObject() as job:
            proc = job.spawn([self.fake, "exec", "-C", cwd, "-o", self.root / "out", "-"],
                             stdin=subprocess.PIPE, cwd=cwd)
            try:
                proc.stdin.write(b"hang")
                proc.stdin.close()
                assert_child_gone = self.track_child()
                assert_parent_gone = self.track_pid(proc.pid)
                job.terminate()
                assert_child_gone()
                assert_parent_gone()
            finally:
                job.terminate()
                proc.wait(5)
