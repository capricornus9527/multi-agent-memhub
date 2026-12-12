"""在独立项目上启动两对真实 Windows stdio 进程。"""

import asyncio
import json
import os
import queue
import signal
import subprocess
import threading
import time

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from memhub.models import compact
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment

TOOLS = {
    "memory_recall", "memory_record", "memory_supersede",
    "memory_handoff", "memory_timeline", "memory_sync_md",
}
SCOPE = "双进程共享"
TEXT = "第一行 🌏\n\n## 次级标题\n- 项目路径 E:\\测试\n- 标识符 memory_recall"
RECORD = dict(scope=SCOPE, kind="decision", slot="部署", title="发布流程", body=TEXT)


def arguments(root):
    return [*FLAGS, str(ENTRY), "--root", str(root), "mcp"]


def frame(method, request_id=None, **params):
    obj = dict(jsonrpc="2.0", method=method, params=params)
    if request_id is not None:
        obj["id"] = request_id
    return (compact(obj) + "\n").encode()


class PipePeer:
    """按字节驱动 stdin，独立读线程为 stdout 的逐帧校验提供超时。"""

    def __init__(self, case, name, *, killable=False, agent=None):
        self.case = case
        self.log = case.root / f"{name}.stderr"
        args = arguments(case.root)
        if agent is not None:
            args += ["--agent", agent]
        if killable:
            # Windows venv 的 Popen.pid 可能仅指向启动器。让实际运行 hub.py
            # 的解释器在 stderr 上报告 PID，强杀不依赖关闭 stdin。
            bootstrap = (
                "import os,sys,runpy; print(os.getpid(),file=sys.stderr,flush=True); "
                "sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name='__main__')"
            )
            args[len(FLAGS):len(FLAGS)] = ["-c", bootstrap]
        with self.log.open("wb") as err:
            self.proc = subprocess.Popen(
                [PYTHON, *args], cwd=ROOT, env=environment(case.root),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
            )
        case.addCleanup(self.close)
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(b"")

    def send(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def receive(self, request_id):
        try:
            data = self.lines.get(timeout=15)
        except queue.Empty:
            self.case.fail(f"请求 {request_id} 超时：{self.log.read_text('utf-8')}")
        self.case.assertTrue(data.startswith(b"{") and data.endswith(b"\n"),
                             (data, self.log.read_text("utf-8")))
        obj = json.loads(data.decode("utf-8"))
        self.case.assertEqual(obj["jsonrpc"], "2.0")
        self.case.assertEqual(obj["id"], request_id)
        self.case.assertNotIn("error", obj)
        return obj["result"]

    def initialize(self):
        self.send(frame(
            "initialize", 1, protocolVersion="2025-11-25", capabilities={},
            clientInfo=dict(name="memhub-pipe", version="1"),
        ))
        self.case.assertEqual(self.receive(1)["protocolVersion"], "2025-11-25")
        # 粘包，一次写两个完整帧。
        self.send(frame("notifications/initialized") + frame("tools/list", 2))
        tools = self.receive(2)["tools"]
        self.case.assertCountEqual([t["name"] for t in tools], TOOLS)
        return {t["name"]: t["inputSchema"] for t in tools}

    def rejected(self, request_id, name, params, code="INVALID_ARGUMENT"):
        self.send(frame("tools/call", request_id, name=name, arguments=params))
        result = self.receive(request_id)
        self.case.assertIs(result["isError"], True)
        block, = result["content"]
        self.case.assertEqual(block["type"], "text")
        payload = json.loads(block["text"])
        self.case.assertEqual(block["text"], compact(payload))
        self.case.assertEqual(payload["error"]["code"], code)

    def call(self, request_id, name, /, **params):
        self.send(frame("tools/call", request_id, name=name, arguments=params))
        return self.payload(request_id)

    def payload(self, request_id):
        result = self.receive(request_id)
        self.case.assertFalse(result.get("isError"), result)
        block, = result["content"]
        self.case.assertEqual(block["type"], "text")
        return json.loads(block["text"])

    def assert_end(self):
        self.case.assertEqual(self.lines.get(timeout=2), b"", "stdout 存在额外输出")

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self.reader.join(timeout=2)
        self.proc.stdout.close()


class MCPTests(HubCase):
    def test_raw_validation_and_json_errors(self):
        peer = PipePeer(self, "strict")
        schemas = peer.initialize()
        first = self.hub.record(**RECORD)
        self.hub.record("隔离", "fact", "尚未发布", "", sync=False)
        ref = dict(mid=first["mid"], expected_vid=first["vid"])
        valid = dict(memory_record=dict(scope=SCOPE, kind="fact", title="x", body="y"),
                     memory_recall=dict(scope=SCOPE), memory_supersede=ref,
                     memory_handoff=dict(scope=SCOPE, task="abc", title="x", body="y"),
                     memory_sync_md={}, memory_timeline=dict(scope=SCOPE))
        for i, (name, params) in enumerate(valid.items(), 3):
            with self.subTest(name=name):
                peer.rejected(i, name, dict(params, check_only=True))
                self.assertIs(schemas[name]["additionalProperties"], False)
                self.assertEqual(schemas[name]["type"], "object")
        cases = [
            ("memory_recall", []), ("memory_sync_md", None), ("memory_sync_md", "null"),
            ("memory_recall", {}), ("memory_recall", dict(scope=SCOPE, include_global=1)),
            ("memory_recall", dict(scope=SCOPE, tags='["x"]')),
            ("memory_recall", dict(scope=SCOPE, kinds=[True])),
            ("memory_record", dict(valid["memory_record"], importance=True)),
            ("memory_record", dict(valid["memory_record"], body=None)),
            ("memory_supersede", dict(ref, expected_vid=True)),
            ("memory_supersede", dict(ref, expected_vid="1")),
            ("memory_handoff", dict(valid["memory_handoff"], expected_vid=False)),
            ("memory_timeline", dict(scope=SCOPE, limit=True)),
            ("memory_timeline", dict(mid=first["mid"], scope=SCOPE)),
            ("memory_sync_md", dict(mid="null")), ("memory_sync_md", dict(mid=None)),
            ("memory_sync_md", dict(check="false")), ("memory_sync_md", dict(limit=1.0)),
        ]
        for i, (name, params) in enumerate(cases, 20):
            with self.subTest(name=name, params=params):
                peer.rejected(i, name, params)
        peer.rejected(50, "memory_unknown", {}, "UNKNOWN_TOOL")
        peer.rejected(51, "memory_record", RECORD, "SLOT_CONFLICT")
        self.assertEqual(self.hub.verify()["versions"], 2)
        self.assertEqual(self.hub.sync(check=True)["pending"], 1)

    def test_literal_null_and_agent_identity(self):
        a = PipePeer(self, "default")
        b = PipePeer(self, "custom", agent="codex")
        a.initialize()
        args = dict(scope=SCOPE, kind="fact", title="null", body="null", request_id="null")
        first = a.call(3, "memory_record", **args)
        self.assertEqual(a.call(4, "memory_record", **args), first)
        a.rejected(5, "memory_record", dict(args, body="false"), "IDEMPOTENCY_CONFLICT")
        schemas = b.initialize()
        for op in ("memory_record", "memory_supersede", "memory_handoff"):
            self.assertEqual(schemas[op]["properties"]["actor"]["default"], "codex")
        second = b.call(3, "memory_supersede", mid=first["mid"], expected_vid=first["vid"],
                        title="true", body="null")
        b.call(4, "memory_supersede", mid=first["mid"], expected_vid=second["vid"],
               actor="explicit", body="[]")
        chain = a.call(6, "memory_timeline", mid=first["mid"])["items"]
        self.assertEqual([v["actor"] for v in chain], ["explicit", "codex", "user"])
        self.assertEqual([v["body"] for v in chain], ["[]", "null", "null"])
        self.assertEqual([v["title"] for v in chain], ["true", "true", "null"])

    def test_official_auto_and_legacy(self):
        for i in range(33):
            self.hub.record(SCOPE, "fact", f"启动排空 {i}", "待同步", sync=False)
        # Windows 沙箱拒绝 Proactor 创建重叠命名管道。Selector 让 SDK
        # 自动采用其官方 Popen 传输，仍通过真实的 stdio 客户端协商。
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(self._official())

    async def _official(self):
        params = StdioServerParameters(
            command=str(PYTHON), args=arguments(self.root), cwd=ROOT,
            env={"TEMP": str(self.root), "TMP": str(self.root)},
        )

        async def call(client, name, *, error=None, **kw):
            result = await client.call_tool(name, kw)
            self.assertEqual(result.is_error, error is not None, result)
            self.assertIsNone(result.structured_content)
            block, = result.content
            self.assertEqual(block.type, "text")
            payload = json.loads(block.text)
            self.assertEqual(compact(payload), block.text)
            if error:
                self.assertEqual(payload["error"]["code"], error)
            if name == "memory_recall":
                self.assertEqual(payload["utf8_bytes"], len(block.text.encode()))
            return payload

        async with (
            Client(params, mode="auto", read_timeout_seconds=15) as a,
            Client(params, mode="legacy", read_timeout_seconds=15) as b,
        ):
            with self.hub.db.read() as conn:
                # 两个新进程各自最多消费 16 条，不在启动时扫描导入全部视图。
                self.assertEqual(conn.execute("SELECT count(*) FROM md_outbox").fetchone()[0], 1)
            for peer in (a, b):
                tools = (await peer.list_tools()).tools
                self.assertCountEqual([t.name for t in tools], TOOLS)
                self.assertTrue(all(t.output_schema is None for t in tools))
                await call(peer, "memory_sync_md", check_only=True, error="INVALID_ARGUMENT")
                await call(peer, "memory_unknown", error="UNKNOWN_TOOL")

            first = await call(a, "memory_record", **RECORD, request_id="record-A")
            self.assertEqual(first["sync_status"], "synced")
            replay = await call(b, "memory_record", **RECORD, request_id="record-A")
            self.assertEqual(first, replay)
            await call(a, "memory_record", **RECORD, error="SLOT_CONFLICT")
            result = await call(b, "memory_recall", scope=SCOPE, query="发布流程")
            self.assertEqual(result["items"][0]["body"], TEXT)
            change = dict(mid=first["mid"], expected_vid=first["vid"], body="新版 🐦")
            latest = await call(b, "memory_supersede", **change, request_id="update-B")
            retry = await call(a, "memory_supersede", **change, request_id="update-B")
            self.assertEqual(retry, latest)
            await call(a, "memory_supersede", **change, request_id="update-B",
                       reason="变更", error="IDEMPOTENCY_CONFLICT")
            await call(a, "memory_supersede", **change, error="VERSION_CONFLICT")
            result = await call(a, "memory_recall", scope=SCOPE, query="发布流程")
            self.assertEqual(result["items"][0]["vid"], latest["vid"])
            self.assertEqual(result["items"][0]["body"], "新版 🐦")
            chain = await call(b, "memory_timeline", mid=first["mid"])
            stream = await call(a, "memory_timeline", scope=SCOPE, kind="decision")
            for data in (chain, stream):
                self.assertCountEqual([v["rev"] for v in data["items"]], [1, 2])

            task = dict(scope=SCOPE, task="daily build", title="交接")
            start = await call(a, "memory_handoff", **task, body="开始")
            end = await call(b, "memory_handoff", **task, expected_vid=start["vid"], body="结束")
            self.assertEqual((end["mid"], end["rev"]), (start["mid"], 2))
            report = await call(b, "memory_sync_md", check=True)
            self.assertEqual(report["pending"], 1)
            report = await call(a, "memory_sync_md")
            self.assertEqual(report["pending"], 0)

    def test_raw_pipes_framing_recovery_kill_and_eof(self):
        a = PipePeer(self, "A", killable=True)
        b = PipePeer(self, "B")
        a.initialize()
        b.initialize()
        # 从四字节 Emoji 中间断开，夹入非法 JSON 后在同一会话继续。
        data = frame("tools/call", 3, name="memory_record", arguments=RECORD)
        pos = data.index("🌏".encode()) + 2
        a.send(data[:pos])
        time.sleep(0.03)
        self.assertTrue(a.lines.empty())
        a.send(data[pos:])
        first = a.payload(3)
        b.send(b'{bad json}\n' + frame("tools/call", 3, name="memory_recall",
                                       arguments=dict(scope=SCOPE, query="发布流程")))
        self.assertEqual(b.payload(3)["items"][0]["body"], TEXT)
        latest = b.call(4, "memory_supersede", mid=first["mid"], expected_vid=first["vid"],
                        body="进程 B 覆写")
        seen = a.call(4, "memory_recall", scope=SCOPE, query="发布流程")
        self.assertEqual(seen["items"][0]["vid"], latest["vid"])

        os.kill(int(a.log.read_text("utf-8").splitlines()[0]), signal.SIGTERM)
        self.assertNotEqual(a.proc.wait(timeout=5), 0)
        a.assert_end()
        self.assertFalse(a.proc.stdin.closed)
        last = b.call(5, "memory_supersede", mid=first["mid"], expected_vid=latest["vid"],
                      body="进程 A 退出后继续")
        result = b.call(6, "memory_recall", scope=SCOPE, query="发布流程")
        self.assertEqual(result["items"][0]["vid"], last["vid"])
        started = time.perf_counter()
        b.proc.stdin.close()
        self.assertEqual(b.proc.wait(timeout=2), 0)
        b.assert_end()
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2)
        print(f"Windows stdio 空闲 EOF 退出 {elapsed:.3f} s")
