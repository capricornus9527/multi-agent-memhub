"""受限预热管道、真实 CLI 进程与独立协议会话。"""
import ctypes
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import _overlapped
import _winapi

from tests.common import ENTRY, FLAGS, PYTHON, HubCase, environment
from tests.test_mcp import PipePeer, frame
from tools.bench_mcp_startup import child, worker, _line


class StartupTests(HubCase):
    def start_worker(self, **extra):
        self.env = dict(environment(self.root), MEMHUB_MCP_WARM_KEY=os.urandom(32).hex(), **extra)
        self.enterContext(worker(self.root, self.env))

    def controlled_worker(self, setup="", *, expected=0):
        self.env = dict(environment(self.root), MEMHUB_MCP_WARM_KEY=os.urandom(32).hex())
        boot = setup + "\nfrom memhub.cli import main\nraise SystemExit(main())"
        proc = self.enterContext(child([PYTHON, *FLAGS, "-c", boot, "--root", self.root, "mcp-worker"],
                                       self.env, expected=expected))
        self.assertEqual(_line(proc.stderr).strip(), b"MCP_WORKER_READY")
        return proc

    def test_slow_startup_keeps_migration_registration_after_eof(self):
        from memhub.coordination import access
        from memhub.models import HubError
        name = "Local\\MemoBridge-start-" + os.urandom(16).hex()
        gate = _overlapped.CreateEvent(None, True, False, name)
        self.addCleanup(_winapi.CloseHandle, gate)
        proc = self.controlled_worker(f"""
import sys, _winapi, _overlapped
from memhub import mcp_server
def slow(hub):
    gate = _overlapped.CreateEvent(None, True, False, {name!r})
    print("sync-start", file=sys.stderr)
    try:
        if _winapi.WaitForSingleObject(gate, 15000) == 0:
            hub.sync(limit=16)
            print("sync-end", file=sys.stderr)
    finally:
        _winapi.CloseHandle(gate)
mcp_server._startup = slow
""")
        peer, _ = self.connect("slow")
        self.assertEqual(_line(proc.stderr).strip(), b"sync-start")
        try:
            peer.proc.stdin.close()
            try:
                peer.proc.wait(timeout=1.7)
            except subprocess.TimeoutExpired:
                pass  # 实现可以等待后台任务，也可以给它单独登记。
            with self.assertRaises(HubError) as busy, access(self.hub.runtime, exclusive=True):
                self.fail("后台同步未结束时独占迁移已获准")
            self.assertEqual(busy.exception.code, "MIGRATION_BUSY")
        finally:
            _overlapped.SetEvent(gate)
        self.assertEqual(_line(proc.stderr).strip(), b"sync-end")
        peer.close()
        with access(self.hub.runtime, exclusive=True):
            pass

    def test_worker_eof_interrupts_active_connection(self):
        proc = self.controlled_worker()
        peer, _ = self.connect("active", "--readonly")
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=7), 0)
        self.assertEqual(peer.proc.wait(timeout=5), 2)
        peer.close(expected=2)
        peer.assert_end()
        self.assertNotIn("回退独立", peer.log.read_text("utf8"))
        self.assertEqual(proc.stdout.read(), b"")

    def test_worker_shutdown_deadline_keeps_lock_until_process_exit(self):
        from memhub.coordination import access
        from memhub.models import HubError
        proc = self.controlled_worker("""
import sys, time
from memhub import mcp_server
def blocked(hub):
    print("blocked", file=sys.stderr)
    time.sleep(30)
mcp_server._startup = blocked
""", expected=2)
        peer, _ = self.connect("blocked")
        self.assertEqual(_line(proc.stderr).strip(), b"blocked")
        proc.stdin.close()
        peer.close(expected=2)
        with self.assertRaises(HubError) as busy, access(self.hub.runtime, exclusive=True):
            self.fail("关闭宽限期内不能释放登记")
        self.assertEqual(busy.exception.code, "MIGRATION_BUSY")
        self.assertEqual(proc.wait(timeout=8), 2)
        self.assertIn("关闭超时", proc.stderr.read().decode())
        with access(self.hub.runtime, exclusive=True):
            pass

    def test_client_disconnect_does_not_stop_other_sessions(self):
        self.start_worker()
        lost, _ = self.connect("lost", "--readonly")
        survivor, _ = self.connect("survivor", "--readonly")
        lost.job.terminate()
        lost.close(expected=1)
        lost.assert_end()
        survivor.call(3, "memory_meta", scope="global")
        self.connect("reconnect", "--readonly")

    def test_relay_input_error_cancels_pending_read_without_replay(self):
        self.start_worker()
        boot = """
from memhub import cli
def fail(*args, **kwargs):
    raise OSError("fixture input closed")
cli.open = fail
raise SystemExit(cli.main())
"""
        with child([PYTHON, *FLAGS, "-c", boot, "--root", self.root, "mcp", "--warm", "--readonly"],
                   self.env, expected=2) as proc:
            self.assertEqual(proc.wait(timeout=6), 2)
            self.assertEqual(proc.stdout.read(), b"")
            err = proc.stderr.read().decode()
            self.assertIn("未自动重放", err)
            self.assertNotIn("回退独立", err)
        self.connect("healthy", "--readonly")

    def test_concurrent_clients_use_independent_request_ids(self):
        self.start_worker()
        profiles = (("--readonly",), ("--tool-profile", "daily"), ("--profile", "read"))
        barrier = Barrier(len(profiles), timeout=15)

        def session(index):
            barrier.wait()
            peer, names = self.connect(f"parallel-{index}", *profiles[index])
            barrier.wait()
            for request in range(3, 7):
                peer.send(frame("tools/list", request))
                barrier.wait()
                self.assertEqual({t["name"] for t in peer.receive(request)["tools"]}, names)
            return names

        with ThreadPoolExecutor(max_workers=len(profiles)) as pool:
            readonly, daily, slim = pool.map(session, range(len(profiles)))
        self.assertEqual(slim, {"memory_timeline", "memory_recall", "memory_meta"})
        self.assertEqual(readonly, slim | {"roundtable_read"})
        self.assertIn("memory_record", daily)

    def connect(self, name, *args, env=None, agent="codex", fallback=False, root=None):
        peer = PipePeer(self, name, agent=agent, env=env or self.env, extra_args=("--warm", *args), root=root)
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo=dict(name=name, version="1")))
        self.assertEqual(peer.receive(1)["protocolVersion"], "2025-11-25")
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        tools = {t["name"] for t in peer.receive(2)["tools"]}
        log = peer.log.read_text("utf8")
        if fallback:
            self.assertIn("回退独立冷进程", log)
        else:
            self.assertEqual(log, "")
        return peer, tools

    def test_parallel_host_profile_readonly_and_work(self):
        self.start_worker(MEMHUB_WORK_CONNECTION_ID="fixture", MEMHUB_WORK_ACCOUNT_ID="personal")
        full, all_tools = self.connect("trusted", "--host-platform", "antigravity", "--host-surface", "cli")
        readonly, read = self.connect("readonly", "--readonly", "--host-platform", "codex")
        slim, limited = self.connect("slim", "--tool-profile", "slim")
        work, work_tools = self.connect("participant", "--work")
        other, other_tools = self.connect("other", "--host-platform", "codex", agent="user")
        self.assertIn("memory_record", all_tools)
        self.assertIn("title_writeback_ack", all_tools)
        self.assertIn("memory_resolve_proposal", all_tools)
        self.assertNotIn("title_writeback_ack", other_tools)
        self.assertNotIn("memory_resolve_proposal", other_tools)
        self.assertEqual(limited, {"memory_meta", "memory_timeline", "memory_recall"})
        self.assertEqual(read, limited | {"roundtable_read"})
        self.assertEqual(work_tools, {"work_read", "work_post"})
        for peer in (readonly, slim, work):
            peer.rejected(3, "memory_record", {}, "UNKNOWN_TOOL")
        other.rejected(3, "title_writeback_ack", {}, "UNKNOWN_TOOL")
        full.call(3, "memory_record", scope="global", kind="fact", title="fixture", body="startupbench")
        result = readonly.call(4, "memory_recall", scope="global", query="startupbench")
        self.assertIn("startupbench", json.dumps(result))
        # 单条请求和响应均跨越管道的 64 KiB 缓冲区，后续请求不能错帧。
        body = "跨帧\n" * 9600
        row = full.call(4, "memory_record", scope="global", kind="fact", title="large", body=body)
        timeline = readonly.call(5, "memory_timeline", mid=row["mid"])
        self.assertGreater(len(readonly.last_frame), 65536)
        self.assertEqual(timeline["items"][0]["body"], body)
        readonly.rejected(6, "memory_record", {}, "UNKNOWN_TOOL")
        # 相同的密钥也不能借用另一个账号的 Work 身份。
        changed = dict(self.env, MEMHUB_WORK_ACCOUNT_ID="different")
        self.connect("account", "--readonly", env=changed, fallback=True)

    def test_external_grant_revocation_and_unrelated_session(self):
        from memhub.external_agent import save_agent
        save_agent(self.hub, "guest", dict(enabled=True, allowed_scopes=["global"],
                                         capabilities=dict(read=True, propose=True)))
        self.start_worker()
        guest, tools = self.connect("guest", "--propose-only", agent="guest")
        trusted, daily = self.connect("daily", "--tool-profile", "daily")
        self.assertIn("memory_propose", tools)
        self.assertNotIn("memory_record", tools)
        self.assertIn("memory_record", daily)
        self.assertNotIn("memory_propose", daily)
        guest.rejected(3, "memory_record", {}, "UNKNOWN_TOOL")
        save_agent(self.hub, "guest", dict(enabled=False))
        guest.send(frame("tools/list", 4))
        self.assertEqual(guest.receive(4)["tools"], [])
        guest.rejected(5, "memory_recall", {"scope": "global"}, "NOT_ENABLED")
        trusted.call(3, "memory_meta", scope="global")
        with child([PYTHON, *FLAGS, ENTRY, "--root", self.root, "mcp", "--warm",
                    "--propose-only", "--agent", "guest"], self.env, expected=2) as proc:
            output, err = proc.communicate(input=b"", timeout=25)
            self.assertEqual(output, b"")
            self.assertIn(b"NOT_ENABLED", err)

    def test_root_mismatch_and_unavailable_fall_back_before_stdin(self):
        self.start_worker()
        self.hub.record("global", "fact", "rootboundary", "rootboundary")
        nested = self.root / "another"
        nested.mkdir()
        from memhub.service import Service
        Service(nested)
        child, _ = self.connect("nested", "--readonly", root=nested, fallback=True)
        result = child.call(3, "memory_recall", scope="global", query="rootboundary")
        self.assertEqual(result["items"], [])
        env = dict(self.env, MEMHUB_MCP_WARM_KEY=os.urandom(32).hex())
        peer, _ = self.connect("offline", "--readonly", env=env, fallback=True)
        peer.close()
        peer.assert_end()

    def test_logon_acl_and_idle_worker_without_data_access(self):
        from memhub.mcp_server import _local_listener
        listener = _local_listener(r"\\.\pipe\MemoBridge-test-" + os.urandom(16).hex())
        try:
            api = ctypes.windll.advapi32
            descriptor = ctypes.create_string_buffer(4096)
            sid = ctypes.c_wchar_p()
            self.assertTrue(api.GetKernelObjectSecurity(ctypes.c_void_p(listener._handle_queue[0]), 4,
                                                        descriptor, len(descriptor), ctypes.byref(ctypes.c_ulong())))
            self.assertTrue(api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor, 1, 4, ctypes.byref(sid), None))
            try:
                self.assertRegex(sid.value, r"^D:P\(A;;0x12019f;;;S-1-5-5-\d+-\d+\)$")
                # Windows 内核始终向对象创建者隐式授予 WRITE_DAC；上方 SDDL 已断言 DACL 掩码 0x12019f 不含 DELETE/WRITE_DAC/WRITE_OWNER。
                for access in (0x10000, 0x80000):  # DELETE、WRITE_OWNER
                    with self.assertRaises(PermissionError):
                        handle = _winapi.CreateFile(listener._address, access, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
                        _winapi.CloseHandle(handle)
                with self.assertRaises(PermissionError):
                    _local_listener(listener._address).close()
            finally:
                ctypes.windll.kernel32.LocalFree(sid)
        finally:
            listener.close()
        empty = self.root / "unused"
        empty.mkdir()
        env = dict(environment(self.root), MEMHUB_MCP_WARM_KEY=os.urandom(32).hex())
        with worker(empty, env):
            self.assertEqual(list(empty.iterdir()), [])

    def test_deferred_imports_and_offline_cold_start(self):
        code = """
import sys
def offline(event, args):
    # Windows ProactorEventLoop 的自唤醒 socketpair 使用本机环回。
    if event == 'socket.connect' and args[1][0] == '127.0.0.1' and sys._getframe(1).f_code.co_name == 'socketpair':
        return
    if event in ('socket.connect', 'socket.getaddrinfo', 'urllib.Request', 'subprocess.Popen'):
        print('NETWORK_OR_DOWNLOAD', file=sys.stderr)
        raise RuntimeError(event)
sys.addaudithook(offline)
import memhub.cli as cli
assert 'memhub.service' not in sys.modules and 'mcp' not in sys.modules
assert cli.main() == 0
assert 'memhub.prompt_drift' not in sys.modules and 'memhub.updates' not in sys.modules
"""
        with child([PYTHON, *FLAGS, "-c", code, "--root", self.root, "mcp", "--readonly"],
                   environment(self.root)) as proc:
            self.assertEqual(proc.communicate(input=b"", timeout=30), (b"", b""))
