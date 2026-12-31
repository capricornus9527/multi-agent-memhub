"""使用项目内的短命子进程验证采样器停止及超时后的回收。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import time
import unittest

from addons.pet import daemon, provider_runner
from addons.pet.protocol import pet_dir, set_enabled
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, environment, isolated
from tests.pet_provider_codex_agy_cases import grant_sampling


class ProviderLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        grant_sampling(self.root, background=True, sources=["slow", "tree", "last", *(f"busy{i}" for i in range(7))])
        # 若回归发生，测试子进程也会自行退出。
        script = self.root / "probe_tree.py"
        script.write_text(
            "import os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "if len(sys.argv) == 1:\n"
            "    subprocess.Popen([sys.executable, '-B', '-u', '-X', 'utf8', __file__, 'child'])\n"
            "    Path('parent.pid').write_text(str(os.getpid()))\n"
            "else:\n"
            "    Path('child.pid').write_text(str(os.getpid()))\n"
            "time.sleep(8)\n", encoding="utf-8")
        self.cmd = ("{python}", *FLAGS, str(script))

    def wait_until(self, check, message):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(.025)
        self.fail(message)

    def assert_tree_reaped(self):
        for name in ("parent", "child"):
            pid = int((self.root / f"{name}.pid").read_text())
            self.wait_until(lambda: daemon._birth(pid) is None, f"{name} 探针进程未退出")

    def test_timeout_reaps_probe_and_grandchild(self):
        provider = provider_runner.Provider("slow", "测试", status_cmd=self.cmd, timeout_sec=1.2)
        self.assertIsNone(provider_runner.probe_provider(self.root, provider, "status", force=True))
        self.assert_tree_reaped()

    @unittest.skipUnless(os.name == "nt", "验证 Windows Job 的进程退出语义")
    def test_windows_sampler_abrupt_exit_reaps_probe_tree(self):
        code = (
            "from pathlib import Path\nimport os, sys, time\n"
            "import tests\n"  # 采样器还会启动子探针，沿用本轮测试解释器。
            "from addons.pet.provider_runner import Provider, probe_provider\n"
            "root = Path(sys.argv[1])\n"
            "cmd = ('{python}', '-B', '-u', '-X', 'utf8', str(root / 'probe_tree.py'))\n"
            "probe_provider(root, Provider('slow', 'slow', status_cmd=cmd), 'status')\n"
            "deadline = time.monotonic() + 5\n"
            "while not (root / 'child.pid').exists():\n"
            "    if time.monotonic() >= deadline: os._exit(2)\n"
            "    time.sleep(.01)\n"
            "os._exit(0)\n")
        subprocess.run([PYTHON, *FLAGS, "-c", code, str(self.root)], cwd=ROOT,
                       env=environment(self.root), check=True, timeout=8)
        self.assert_tree_reaped()

    def test_daemon_stop_cancels_running_tree_and_queued_probes(self):
        set_enabled(self.root, True)
        # 占满 8 个工作线程，再排入一个会写标记的探针。后者不应启动。
        wait = ["{python}", *FLAGS, "-c", "import time; time.sleep(8)"]
        queued = ["{python}", *FLAGS, "-c", "from pathlib import Path; Path('queued').touch()"]
        providers = {"tree": {"status_cmd": self.cmd, "timeout_sec": 30}}
        providers.update({f"busy{i}": {"status_cmd": wait, "timeout_sec": 30} for i in range(7)})
        providers["last"] = {"status_cmd": queued}
        (pet_dir(self.root) / "providers.json").write_text(json.dumps({"providers": providers}), encoding="utf-8")
        with subprocess.Popen([PYTHON, *FLAGS, ENTRY, "--root", self.root, "pet", "daemon", "run"],
                              cwd=ROOT, env=environment(self.root), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
            try:
                self.wait_until((self.root / "child.pid").exists, "守护进程未启动测试探针")
                start = time.monotonic()
                self.assertFalse(daemon.stop_daemon(self.root)["running"])
                self.assertEqual(process.wait(timeout=5), 0, process.stderr.read(500))
                self.assertLess(time.monotonic() - start, 5)
            finally:
                if process.poll() is None:
                    daemon.stop_daemon(self.root)
                    process.kill()
        self.assert_tree_reaped()
        self.assertFalse((self.root / "queued").exists())

    def test_other_root_shared_reader_survives_daemon_session_shutdown(self):
        other = Path(self.enterContext(isolated()))
        grant_sampling(other, sources=["shared"])
        code = ("from pathlib import Path\nimport time\nPath('started').touch()\n"
                "while not Path('release').exists(): time.sleep(.01)\n"
                "print('{ \"platform\": \"shared\", \"ok\": true, \"updated_at\": 1, \"runs\": [] }')")
        shared = provider_runner.Provider("shared", "共享读者", status_cmd=("{python}", *FLAGS, "-c", code))
        slow = provider_runner.Provider("slow", "测试", status_cmd=self.cmd, timeout_sec=30)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(provider_runner.probe_provider, other, shared, "status", force=True)
            try:
                self.wait_until((other / "started").exists, "独立读者未启动")
                with provider_runner.provider_session(self.root):
                    provider_runner.probe_provider(self.root, slow, "status")
                    self.wait_until((self.root / "child.pid").exists, "会话探针未启动")
                self.assert_tree_reaped()
                self.assertFalse(future.done())
            finally:
                (other / "release").touch()
            self.assertTrue(future.result(timeout=5)["ok"])
