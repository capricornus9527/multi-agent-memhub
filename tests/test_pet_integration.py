"""经顶层 CLI、真实 MCP stdio 和管理台 HTTP 验证桌宠接入。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import tomllib
import unittest
from unittest.mock import patch

from addons.pet import daemon
from addons.pet.daemon import stop_daemon
from addons.pet.hooks import render_hooks
from addons.pet.protocol import append_event, is_enabled, pet_dir, read_state_readonly, set_enabled, update_config
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment, isolated
from tests.test_interfaces import request
from tests.test_mcp import PipePeer, arguments
from tests.test_web_and_platforms import WebCase


def pet_environment(root):
    return dict(environment(root), HOME=str(root), USERPROFILE=str(root),
                APPDATA=str(root / "roaming"), LOCALAPPDATA=str(root / "local"),
                CODEX_HOME=str(root / ".codex"), CLAUDE_CONFIG_DIR=str(root / ".claude"))


class PetCLITests(unittest.TestCase):
    def test_optional_notify_warns_and_only_records_completion(self):
        root = Path(self.enterContext(isolated()))
        snippet = render_hooks(root)["codex"]
        for phrase in ("无需配置 notify", "可选即时提醒", "命令行", "不记录对话正文"):
            self.assertIn(phrase, snippet)
        argv = tomllib.loads(snippet)["notify"]
        set_enabled(root, True)
        update_config(root, {"permissions": {"sample": True}})
        private = "private-notification-body-42"
        for kind in ("unhandled", "agent-turn-complete"):
            notice = {"type": kind, "input-messages": [private], "last-assistant-message": private}
            result = subprocess.run([*argv, json.dumps(notice)], cwd=root, env=pet_environment(root),
                                    capture_output=True, timeout=15)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
        event, = (pet_dir(root) / "events").glob("*.json")
        item = json.loads(event.read_bytes())
        self.assertEqual((item["platform"], item["state"]), ("codex", "done"))
        for path in root.rglob("*"):
            if path.is_file():
                self.assertNotIn(private.encode(), path.read_bytes(), path)

    def test_top_level_commands_share_one_isolated_root(self):
        root = Path(self.enterContext(isolated()))
        sessions = root / ".codex" / "sessions"

        def cli(*args):
            result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", root, "pet", *args, "--json"],
                                    cwd=root, env=pet_environment(root), capture_output=True,
                                    encoding="utf-8", timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        self.assertFalse(cli("status", "--sessions-dir", sessions)["enabled"])
        self.assertEqual(set(cli("hooks")), {"antigravity", "claude", "codex", "qoder_cn", "cli"})
        self.assertEqual(set(cli("packs")), {"gemini", "gpt", "deepseek", "claude", "generic"})
        self.assertEqual(list(root.iterdir()), [])
        self.assertTrue(cli("enable")["enabled"])
        append_event(root, platform="codex", state="done", created_at=1, ttl_sec=1)
        self.assertTrue(cli("emit", "--platform", "codex", "--state", "waiting_input")["written"])
        self.assertTrue(cli("interact", "--from", "antigravity", "--to", "codex", "--script", "handoff")["written"])
        events = pet_dir(root) / "events"
        before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in events.iterdir()}
        status = cli("status", "--sessions-dir", sessions)
        self.assertEqual({p: (p.stat().st_mtime_ns, p.read_bytes()) for p in events.iterdir()}, before)
        self.assertEqual(next(p["state"] for p in status["platforms"] if p["id"] == "codex"), "waiting_input")
        event, = status["interactions"]
        self.assertEqual((event["script"], event["from_platform"], event["to_platform"]),
                         ("handoff", "antigravity", "codex"))
        self.assertFalse(cli("disable")["enabled"])
        self.assertFalse(cli("emit", "--platform", "codex", "--state", "done")["written"])
        # 桌宠先启用只登记模块身份，无需创建主库。随后 init 应接续同一份用户数据。
        self.assertCountEqual([p.name for p in (root / "data").iterdir()], ["pet", "write.lock", "installation.json"])
        marker = root / "data/installation.json"
        initial = json.loads(marker.read_bytes())
        self.assertFalse(initial["has_main"])
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", root, "--isolated", "init", "--json"],
                                cwd=root, env=pet_environment(root), capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(marker.read_bytes()), dict(initial, has_main=True))

    @unittest.skipUnless(os.name == "nt", "Windows 文件共享冲突")
    def test_startup_poll_cannot_block_child_registration(self):
        root = Path(self.enterContext(isolated()))
        set_enabled(root, True)
        update_config(root, {"permissions": {"sample": True}})
        self.addCleanup(stop_daemon, root)
        target = pet_dir(root) / "daemon.pid"
        original = Path.read_text
        delayed = False

        def slow_reader(path, *args, **kwargs):
            nonlocal delayed
            if path == target and not delayed and path.exists():
                with path.open("r", encoding="utf-8") as stream:
                    delayed = True
                    # 模拟启动方读 starting 时被调度暂停，期间真实子进程尝试登记。
                    time.sleep(2.5)
                    return stream.read()
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", slow_reader):
            status = daemon.start_daemon(root)
        self.assertTrue(delayed)
        self.assertEqual(status["phase"], "running")
        self.assertEqual(daemon.daemon_status(root)["pid"], status["pid"])

    def test_pid_cleanup_retries_temporary_sharing_violations(self):
        root = Path(self.enterContext(isolated()))
        set_enabled(root, True)
        pid = pet_dir(root) / "daemon.pid"
        pid.write_text("{}", encoding="utf-8")
        unlink = Path.unlink
        calls = []

        def sharing_violation(path, **kwargs):
            self.assertEqual(path, pid)
            calls.append(path)
            if len(calls) < 3:
                raise PermissionError(13, "文件被占用", str(path), 32)
            return unlink(path, **kwargs)

        with patch.object(Path, "unlink", sharing_violation), patch("addons.pet.daemon.time.sleep") as sleep:
            self.assertFalse(stop_daemon(root)["running"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertFalse(pid.exists())


class PetMCPTests(HubCase):
    def start_peer(self):
        with patch("tests.test_mcp.environment", return_value=pet_environment(self.root)):
            peer = PipePeer(self, "pet", agent="pet-test")
        peer.initialize()
        return peer

    def finish_peer(self, peer):
        peer.proc.stdin.close()
        self.assertEqual(peer.proc.wait(timeout=10), 0, peer.log.read_text("utf-8"))
        peer.assert_end()

    def test_readonly_call_then_enable_signals_in_same_process(self):
        from memhub.db import file_lock

        # 握手不再等待启动同步。等子进程消费待办并释放同步锁，再对只读调用取快照。
        self.hub.record("global", "fact", "启动同步", "待导出", sync=False)
        peer = self.start_peer()
        data = self.root / "data"
        deadline = time.monotonic() + 10
        while True:
            with self.hub.db.read() as conn:
                if not conn.execute("SELECT 1 FROM md_outbox LIMIT 1").fetchone():
                    break
            if time.monotonic() >= deadline:
                self.fail("MCP 启动同步未消费待办")
            time.sleep(0.025)
        with file_lock(data / "sync.lock"):
            pass

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in data.rglob("*")
                    if p.is_file() and not p.name.endswith("-shm")}

        with self.hub.db.read() as conn:
            conn.execute("SELECT count(*) FROM memory").fetchone()
            before = snapshot()
            result = peer.call(3, "memory_meta")
            self.assertEqual(snapshot(), before)
        self.assertFalse(pet_dir(self.root).exists())
        set_enabled(self.root, True)
        update_config(self.root, {"permissions": {"sample": True}})
        self.assertEqual(peer.call(4, "memory_meta"), result)
        peer.rejected(5, "memory_unknown", {}, "UNKNOWN_TOOL")
        self.assertFalse(list((pet_dir(self.root) / "events").glob("*.json")))
        peer.call(6, "memory_record", scope="global", kind="fact", title="合成事件", body="不进入活动")
        peer.rejected(7, "memory_record", {})
        events = [json.loads(p.read_text("utf-8")) for p in (pet_dir(self.root) / "events").glob("*.json")]
        self.assertNotIn("不进入活动", json.dumps(events, ensure_ascii=False))
        self.assertCountEqual([(e["platform"], e["tool_name"], e["state"]) for e in events], [
            ("pet-test", "memory_record", "working"), ("pet-test", "memory_record", "done"),
            ("pet-test", "memory_record", "working"), ("pet-test", "memory_record", "error")])
        from addons.pet.dialogue import social_summary
        self.assertEqual(social_summary(self.root)["characters"]["pet-test"]["rounds"], 1)
        self.finish_peer(peer)

    def test_raising_recorder_preserves_success_error_and_eof(self):
        set_enabled(self.root, True)
        update_config(self.root, {"permissions": {"sample": True}})
        # 在真实子进程抛出上报异常，并在 EOF 时确认成功、失败各尝试了首尾两次上报。
        bootstrap = """import runpy, sys
from unittest.mock import patch
sys.argv.pop(0)
with patch('addons.pet.protocol.record_mcp_activity', side_effect=RuntimeError('test fault')) as recorder:
    try:
        runpy.run_path(sys.argv[0], run_name='__main__')
    finally:
        assert recorder.call_count == 4, recorder.call_args_list
"""
        args = arguments(self.root)
        args[len(FLAGS):len(FLAGS)] = ["-c", bootstrap]
        with patch("tests.test_mcp.arguments", return_value=args):
            peer = self.start_peer()
        self.assertIn("schema_version", peer.call(3, "memory_meta"))
        peer.rejected(4, "memory_unknown", {}, "UNKNOWN_TOOL")
        peer.call(5, "memory_record", scope="global", kind="fact", title="不中断", body="确认")
        peer.rejected(6, "memory_record", {})
        self.finish_peer(peer)


class PetHTTPTests(WebCase):
    def test_pet_tool_navigation(self):
        self.start()
        status, _, body = request(self.server.url, target="/", headers=self.auth)
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertEqual(re.findall(r'data-tool="([^"]+)"', html), ["catalog", "inbox", "portfolio", "roundtable", "pet"])
        self.assertIn('<article id="tool-pet" class="card stack" hidden></article>', html)
        ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)))

    def test_foreground_registration_waits_for_web_disable(self):
        self.start()
        update_config(self.root, {"permissions": {"sample": True}})
        set_enabled(self.root, True)
        stopping, resume, checked, registered = (threading.Event() for _ in range(4))
        stop = daemon._stop_daemon
        save = daemon._save

        def hold_stop(root):
            stopping.set()
            if not resume.wait(5):
                raise AssertionError("等待前台登记超时")
            return stop(root)

        def notify_check(root):
            enabled = is_enabled(root)
            checked.set()
            return enabled

        def notify_registration(*args):
            registered.set()
            return save(*args)

        with ThreadPoolExecutor(2) as pool, patch.object(daemon, "_stop_daemon", hold_stop):
            disable = pool.submit(self.api, "/api/pet", {"action": "disable"})
            try:
                self.assertTrue(stopping.wait(5))
                with patch.object(daemon, "is_enabled", notify_check), patch.object(daemon, "_save", notify_registration):
                    run = pool.submit(daemon.run_daemon_loop, self.root)
                    self.assertTrue(checked.wait(5))
                    self.assertFalse(registered.wait(0.2))
                    resume.set()
                    self.assertFalse(disable.result(5)["enabled"])
                    run.result(5)
            finally:
                resume.set()
        self.assertFalse(registered.is_set())
        self.assertFalse((pet_dir(self.root) / "daemon.pid").exists())

    def test_failed_web_start_cannot_undo_concurrent_cli_enable(self):
        self.start()
        update_config(self.root, {"permissions": {"sample": True}})
        starting, resume = threading.Event(), threading.Event()
        spawn = subprocess.Popen

        def fail_start(*args, **kwargs):
            starting.set()
            if not resume.wait(timeout=5):
                raise AssertionError("未收到恢复信号")
            raise OSError("模拟启动失败")

        # 子进程报告进入启用命令的时机，再从真正的 CLI 分派入口继续。
        boot = ('import sys; from memhub.cli import main; '
                'print("ready", flush=True); raise SystemExit(main(sys.argv[1:]))')
        args = [PYTHON, *FLAGS, "-c", boot, "--root", self.root, "pet", "enable", "--json"]
        with ThreadPoolExecutor(1) as pool, patch("addons.pet.daemon.subprocess.Popen", side_effect=fail_start):
            failed = pool.submit(self.api, "/api/pet", {"action": "enable"}, status=503)
            try:
                self.assertTrue(starting.wait(timeout=5))
                with spawn(args, cwd=ROOT, env=pet_environment(self.root), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, encoding="utf-8") as cli:
                    try:
                        self.assertEqual(cli.stdout.readline().strip(), "ready")
                        with self.assertRaises(subprocess.TimeoutExpired):
                            cli.wait(timeout=0.4)
                    finally:
                        resume.set()
                    out, err = cli.communicate(timeout=5)
                    self.assertEqual(cli.returncode, 0, err)
                    self.assertTrue(json.loads(out)["enabled"])
            finally:
                resume.set()
            self.assertEqual(failed.result(timeout=5)["code"], "IO_ERROR")
        self.assertTrue(is_enabled(self.root))
        self.assertFalse((pet_dir(self.root) / "daemon.pid").exists())

    def test_host_and_pack_asset_boundaries(self):
        self.start()
        for method, headers, body in (("GET", self.auth, None),
                                      ("POST", self.write_headers, b'{"action":"prepare_packs_dir"}')):
            status, _, _ = request(self.server.url, target="/api/pet", method=method,
                                   headers=dict(headers, Host="example.invalid"), body=body)
            self.assertEqual(status, 403)
        self.assertFalse(pet_dir(self.root).exists())
        directory = Path(self.api("/api/pet", {"action": "prepare_packs_dir"})["custom_packs_dir"])
        self.assertEqual(directory, self.root / "data" / "pet" / "custom_packs")
        pack = directory / "codex"
        pack.mkdir()
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"/>'
        (pack / "idle.svg").write_bytes(svg)
        packs = self.api("/api/pet", {"action": "refresh_packs"})["packs"]
        self.assertEqual(packs["codex"]["source"], "custom")
        base = "/api/pet/asset/custom/"
        status, headers, content = request(self.server.url, target=base + "codex/idle.svg", headers=self.auth)
        self.assertEqual((status, content, headers.get_content_type()), (200, svg, "image/svg+xml"))
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", " ".join(headers.get_all("Content-Security-Policy")))
        for path in ("codex/../codex/idle.svg", "codex/%2E%2E/codex/idle.svg", "codex/..%5Ccodex%5Cidle.svg"):
            with self.subTest(path=path):
                self.api(base + path, status=404)

    def test_switch_runs_an_independent_sampler_and_publishes_interaction(self):
        self.enterContext(patch.dict(os.environ, pet_environment(self.root)))
        update_config(self.root, {"permissions": {"sample": True, "sessions": True, "session_sources": ["codex"]}})
        self.start()
        spawn = subprocess.Popen
        launchers = []

        def track_launcher(argv, **options):
            process = spawn(argv, **options)
            launchers.append(process)
            self.addCleanup(process.wait, timeout=10)
            self.addCleanup(stop_daemon, self.root)
            return process

        self.api("/api/pet", dict(action="config", config={"poll_interval_sec": 0.5}))
        sessions = pet_dir(self.root) / "codex_sessions"
        sessions.mkdir()
        (sessions / "rollout-sample.jsonl").write_text(json.dumps({
            "type": "event_msg", "timestamp": time.time(),
            "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": 17}}},
        }), encoding="utf-8")
        with patch("addons.pet.daemon.subprocess.Popen", side_effect=track_launcher):
            enabled = self.api("/api/pet", {"action": "enable"})
        launcher, = launchers
        daemon = enabled["daemon"]
        self.assertTrue(enabled["enabled"] and daemon["running"])
        self.assertNotEqual(daemon["pid"], os.getpid())
        self.api("/api/pet", dict(action="interact", script="cheer", from_platform="codex", to_platform="claude"))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            snapshot = read_state_readonly(self.root)
            if any(e["script"] == "cheer" for e in snapshot.get("interactions", [])):
                break
            time.sleep(0.05)
        else:
            self.fail("独立采样器未发布联动快照")
        self.assertEqual(snapshot["daemon"], daemon)
        overview = self.api("/api/pet")
        self.assertTrue(overview["enabled"])
        for sample in (snapshot, overview["snapshot"]):
            card = next(p for p in sample["platforms"] if p["id"] == "codex")
            self.assertEqual(card["quota"]["primary"]["used_percent"], 17)
        self.assertIn("cheer", [e["script"] for e in overview["snapshot"]["interactions"]])
        stopped = self.api("/api/pet", {"action": "disable"})
        self.assertFalse(stopped["enabled"])
        self.assertFalse(stopped["daemon"]["running"])
        self.assertEqual(launcher.wait(timeout=10), 0)
        self.assertFalse((pet_dir(self.root) / "daemon.pid").exists())
        self.assertFalse(self.api("/api/pet")["enabled"])
