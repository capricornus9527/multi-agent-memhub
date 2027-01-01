"""在独立项目上启动两对真实 Windows stdio 进程。"""

from contextlib import contextmanager
from unittest.mock import patch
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

from memhub.db import SCHEMA_VERSION
from memhub.models import KINDS, REQUIRED_SLOT, compact
from memhub.roundtable.win_job import WinJobObject
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment

TOOLS = {
    "memory_brief", "memory_recall", "memory_record", "memory_supersede", "memory_archive",
    "memory_handoff", "memory_timeline", "memory_sync_md", "memory_meta",
    "memory_idea_search", "memory_idea_save",
    "roundtable_read", "roundtable_act", "memory_relay",
    "recent_chats", "conversation_search", "conversation_chapter",
    "rule_propose_or_apply", "patrol_upsert_task",
}
SCOPE = "双进程共享"
TEXT = "第一行 🌏\n\n## 次级标题\n- 项目路径 E:\\测试\n- 标识符 memory_recall"
RECORD = dict(scope=SCOPE, kind="decision", slot="部署", title="发布流程", body=TEXT)


def expected_tools(agent):
    expected = TOOLS.copy()
    if (agent or "user").strip().lower() not in ("user", "codex", "antigravity", "workbuddy", "dsh"):
        expected.difference_update({"memory_idea_search", "memory_idea_save"})
    if agent in ("codex", "antigravity"):
        expected.add("memory_resolve_proposal")
    if (agent or "").lower() == "antigravity":
        expected.add("title_writeback_ack")
    return expected


def arguments(root):
    return [*FLAGS, str(ENTRY), "--root", str(root), "mcp"]


def frame(method, request_id=None, **params):
    obj = dict(jsonrpc="2.0", method=method, params=params)
    if request_id is not None:
        obj["id"] = request_id
    return (compact(obj) + "\n").encode()


class PipePeer:
    """按字节驱动 stdin，独立读线程为 stdout 的逐帧校验提供超时。"""

    def __init__(self, case, name, *, killable=False, agent=None, cwd=ROOT, extra_args=(), env=None, root=None):
        self.case = case
        self.agent = agent
        self.log = case.root / f"{name}.stderr"
        args = arguments(root or case.root)
        if agent is not None:
            args += ["--agent", agent]
        args.extend(extra_args)
        if killable:
            # Windows venv 的 Popen.pid 可能仅指向启动器。让实际运行 hub.py
            # 的解释器在 stderr 上报告 PID，强杀不依赖关闭 stdin。
            bootstrap = (
                "import os,sys,runpy; print(os.getpid(),file=sys.stderr,flush=True); "
                "sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name='__main__')"
            )
            args[len(FLAGS):len(FLAGS)] = ["-c", bootstrap]
        self.job = case.enterContext(WinJobObject())
        with self.log.open("wb") as err:
            self.proc = self.job.spawn(
                [PYTHON, *args], cwd=cwd, env=environment(case.root) if env is None else env,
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
            self.job.terminate()
            self.close(expected=None)
            self.case.fail(f"请求 {request_id} 超时：{self.log.read_text('utf-8')}")
        self.case.assertTrue(data.startswith(b"{") and data.endswith(b"\n"),
                             (data, self.log.read_text("utf-8")))
        self.last_frame = data
        obj = json.loads(data.decode("utf-8"))
        self.case.assertEqual(obj["jsonrpc"], "2.0")
        self.case.assertEqual(obj["id"], request_id)
        self.case.assertNotIn("error", obj)
        return obj["result"]

    def list_on_start(self):
        self.send(frame(
            "initialize", 1, protocolVersion="2025-11-25", capabilities={},
            clientInfo=dict(name="memhub-pipe", version="1"),
        ))
        self.case.assertEqual(self.receive(1)["protocolVersion"], "2025-11-25")
        # 粘包，一次写两个完整帧。
        self.send(frame("notifications/initialized") + frame("tools/list", 2))
        return self.receive(2)["tools"]

    def initialize(self):
        tools = self.list_on_start()
        self.case.assertCountEqual([t["name"] for t in tools], expected_tools(self.agent))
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
        return payload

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

    def close(self, timeout=5, *, expected=0):
        if self.proc.stdout.closed:
            return
        try:
            self.proc.stdin.close()
            code = self.proc.wait(timeout=timeout)
            if expected is not None:
                self.case.assertEqual(code, expected, self.log.read_text("utf-8"))
        except subprocess.TimeoutExpired:
            self.job.terminate()
            self.proc.wait(timeout=5)
            raise
        finally:
            self.job.close()
            self.reader.join(timeout=2)
            self.proc.stdout.close()


class FixtureSource:
    """由测试进程和长连接子进程显式注入，同一夹具内记录每次来源访问。"""
    def __init__(self, hub):
        self.root = hub.root

    @contextmanager
    def open(self, source, profile, workspace, **kwargs):
        self.workspace = workspace
        with (self.root / "access").open("a") as stream:
            stream.write("open\n")
        yield self

    def identity(self):
        return "fixture"

    def recent(self, limit):
        return [dict(id="case", title="测试会话", cwd=str(self.workspace), updated="1", revision="r")]

    def read(self, candidate, limit, before_read):
        before_read()
        return dict(messages=[dict(role="user", text="隔离片段")], truncated=False)


class MCPTests(HubCase):
    def test_benchmark_cold_entry_and_instrumentation_have_separate_gates(self):
        from tools.bench_mcp_startup import benchmark, _cold_gate
        report = benchmark(2)
        self.assertNotIn("sdk_import", report["cold"])
        self.assertGreater(report["cold"]["process_to_list"]["p50"], 0)
        self.assertGreater(report["cold_instrumented"]["sdk_import"]["p50"], 0)
        self.assertEqual(report["gates"]["cold_regression"]["status"], "not_evaluated")
        self.assertIsNot(report["passed"], True)
        baseline = dict(report, cold={"process_to_list": {"p50": 0.1, "p95": 0.2}})
        self.assertEqual(_cold_gate(report, baseline)["status"], "failed")
        with self.assertRaises(ValueError):
            _cold_gate(report, dict(baseline, cold_method="instrumented"))

    def test_benchmark_timeout_reaps_real_interpreter(self):
        import _winapi as win
        from tools.bench_mcp_startup import child, _line
        args = [PYTHON, *FLAGS, "-c", "import os,time; print(os.getpid(),flush=True); time.sleep(30)"]
        with self.assertRaises(subprocess.TimeoutExpired):
            with child(args, environment(self.root), timeout=0.1) as proc:
                pid = int(_line(proc.stdout))
                handle = win.OpenProcess(win.SYNCHRONIZE, False, pid)
                self.addCleanup(win.CloseHandle, handle)
        self.assertIsNotNone(proc.returncode)
        self.assertEqual(win.WaitForSingleObject(handle, 2000), win.WAIT_OBJECT_0)

    def test_pipe_peer_does_not_mistake_failed_exit_for_clean_eof(self):
        with patch("tests.test_mcp.arguments", return_value=[*FLAGS, "-c", "raise SystemExit(7)"]):
            peer = PipePeer(self, "failed")
        with self.assertRaises(AssertionError):
            peer.close()
        with patch("tests.test_mcp.arguments", return_value=[*FLAGS, "-c", "import time;time.sleep(30)"]):
            stuck = PipePeer(self, "stuck")
        with self.assertRaises(subprocess.TimeoutExpired):
            stuck.close(timeout=0.1)
        self.assertIsNotNone(stuck.proc.returncode)

    def test_lazy_roundtable_import_and_nonblocking_startup(self):
        from memhub.db import file_lock
        from tools.bench_mcp_startup import child
        command = ("import sys,memhub.mcp_server as m; m._tools('codex'); "
                   "assert 'memhub.roundtable.web_api' not in sys.modules; "
                   "assert 'memhub.roundtable.adapters' not in sys.modules")
        with child([PYTHON, *FLAGS, "-c", command], environment(self.root)) as proc:
            out, err = proc.communicate(timeout=30)
            self.assertEqual(out, b"", err)
        self.hub.record(SCOPE, "fact", "同步等待测试", "待导出", sync=False)
        with file_lock(self.hub.db.directory / "sync.lock"):
            peer = PipePeer(self, "startup")
            peer.initialize()
            self.assertEqual(self.hub.sync(check=True)["pending"], 1)
        peer.proc.stdin.close()
        self.assertEqual(peer.proc.wait(timeout=5), 0)
        self.assertEqual(self.hub.sync(check=True)["pending"], 0)

    def test_relay_live_permission_and_hint_read_boundary(self):
        from memhub.history import History
        workspace = self.root / "项目"
        workspace.mkdir()
        self.hub.create_project(SCOPE, str(workspace))
        args = dict(workspace_path=str(workspace))
        grant = dict(**args, source="codex", reader="antigravity")
        service = History(self.hub, opener=FixtureSource(self.hub).open, executables={"codex": self.root / "fake.exe"})
        bootstrap = """
import sys, runpy
import memhub.history as history
from tests.test_mcp import FixtureSource
original = history.History
history.History = lambda hub: original(hub, opener=FixtureSource(hub).open, executables={"codex":hub.root/"fake.exe"})
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        command = arguments(self.root)
        command[len(FLAGS):len(FLAGS)] = ["-c", bootstrap]
        with patch("tests.test_mcp.arguments", return_value=command):
            peer = PipePeer(self, "dynamic", agent="Antigravity")
        peer.initialize()
        access = self.root / "access"
        self.assertEqual(peer.call(3, "memory_relay", **args)["status"], "unavailable")
        self.assertFalse(access.exists())
        service.grant(**grant, profile=self.root, confirm=True)
        before = access.read_bytes()
        hint = dict(available=True, sources=["codex"])
        self.assertEqual(peer.call(4, "memory_meta", **args)["relay_hint"], hint)
        self.assertEqual(peer.call(5, "memory_meta", detail="compact", **args)["relay_hint"], hint)
        self.assertEqual(peer.call(6, "memory_recall", **args)["relay_hint"], hint)
        self.assertNotIn("relay_hint", peer.call(7, "memory_recall", mode="independent", **args))
        self.hub.record(SCOPE, "fact", "记录", "普通记忆")
        self.assertEqual(peer.call(8, "memory_recall", **args)["relay_hint"], hint)
        self.hub.handoff(SCOPE, "交接", "有待办", "继续测试")
        self.assertNotIn("relay_hint", peer.call(9, "memory_recall", **args))
        self.assertNotIn("relay_hint", peer.call(10, "memory_meta", **args))
        self.assertEqual(peer.call(11, "memory_recall", query="不存在的精确文本", **args)["relay_hint"], hint)
        self.assertEqual(peer.call(12, "memory_relay", source="antigravity", **args)["status"], "unavailable")
        self.assertEqual(access.read_bytes(), before)
        self.assertEqual(peer.call(13, "memory_relay", **args)["messages"][0]["text"], "隔离片段")
        service.revoke(**grant)
        before = access.read_bytes()
        self.assertEqual(peer.call(14, "memory_relay", **args)["status"], "unavailable")
        self.assertNotIn("relay_hint", peer.call(15, "memory_recall", query="不存在的精确文本", **args))
        self.assertEqual(access.read_bytes(), before)


    def test_archived_handoff_canonical_scope_replay_and_recall_budget(self):
        self.hub.create_project("旧名")
        self.hub.merge_scope("旧名", SCOPE)
        self.hub.handoff("其他项目", "next", "不应命中", "其他")
        self.hub.record("global", "fact", "公共", "规则")
        stamp = self.hub.update_project_prefs(SCOPE, archived=True)["archived_at"]
        peer = PipePeer(self, "archive")
        peer.initialize()
        args = dict(scope="旧名", task="next", title="接力", body="继续工作" * 500)
        first = peer.call(3, "memory_handoff", **args, request_id="archived")
        self.assertTrue(first["scope_archived"])
        self.assertIn(SCOPE, self.hub.local_state.project_snapshot()["archived_scopes"])
        with self.hub.db.read_strict() as conn:
            saved, = conn.execute("SELECT result_json FROM request_log WHERE request_id='archived'").fetchone()
            self.assertEqual(json.loads(saved), first)
        peer.rejected(4, "memory_handoff", args, "SLOT_CONFLICT")
        peer.rejected(5, "memory_handoff", dict(args, expected_vid=first["vid"] + 1), "VERSION_CONFLICT")
        result = peer.call(6, "memory_recall", scope="旧名", token_budget=1024)
        self.assertFalse(result["items"])
        rows = peer.call(7, "memory_recall", scope=SCOPE, include_global=True, token_budget=16384)["items"]
        self.assertEqual([r["scope"] for r in rows], ["global"])
        self.hub.update_project_prefs(SCOPE, archived=False, expected_archived_at=stamp)
        self.assertEqual(peer.call(8, "memory_handoff", **args, request_id="archived"), first)
        result = peer.call(9, "memory_recall", scope="旧名", token_budget=1024)
        item, = result["items"]
        self.assertEqual(item["scope"], SCOPE)
        self.assertFalse(item.get("scope_archived"))
        self.assertTrue(result["truncated"])
        self.assertEqual(len(compact(result).encode()), result["utf8_bytes"])
        self.assertLessEqual(result["utf8_bytes"], 1024)
        rows = peer.call(10, "memory_recall", scope=SCOPE, include_global=True, token_budget=16384)["items"]
        self.assertEqual({r["scope"] for r in rows}, {SCOPE, "global"})

    def test_raw_validation_and_json_errors(self):
        peer = PipePeer(self, "strict")
        schemas = peer.initialize()
        first = self.hub.record(**RECORD)
        self.hub.record("隔离", "fact", "尚未发布", "", sync=False)
        ref = dict(mid=first["mid"], expected_vid=first["vid"])
        valid = dict(memory_record=dict(scope=SCOPE, kind="fact", title="x", body="y"),
                     memory_recall=dict(scope=SCOPE), memory_supersede=ref,
                     memory_handoff=dict(scope=SCOPE, task="abc", title="x", body="y"),
                     memory_sync_md={}, memory_timeline=dict(scope=SCOPE), memory_meta={})
        for i, (name, params) in enumerate(valid.items(), 3):
            with self.subTest(name=name):
                peer.rejected(i, name, dict(params, check_only=True))
                self.assertIs(schemas[name]["additionalProperties"], False)
                self.assertEqual(schemas[name]["type"], "object")
                self.assertNotIn("workspace_path", schemas[name]["required"])
                self.assertEqual(schemas[name]["properties"]["workspace_path"],
                                 dict(type="string", minLength=1, maxLength=1024))
                peer.rejected(i + 10, name, dict(params, workspace_path=False))
        self.assertEqual(schemas["memory_recall"]["required"], [])
        self.assertEqual(schemas["memory_record"]["required"], ["kind", "title", "body"])
        self.assertEqual(schemas["memory_handoff"]["required"], ["task", "title", "body"])
        self.assertEqual(schemas["memory_supersede"]["required"], ["mid"])
        self.assertEqual(schemas["memory_supersede"]["anyOf"],
                         [{"required": ["expected_vid"]}, {"required": ["expected_vuid"]}])
        by_mid, by_scope = schemas["memory_timeline"]["oneOf"]
        self.assertEqual(by_mid["required"], ["mid"])
        self.assertCountEqual(by_mid["not"]["anyOf"], [{"required": ["scope"]}, {"required": ["kind"]}])
        self.assertEqual(by_scope["not"], {"required": ["mid"]})
        record = schemas["memory_record"]["properties"]
        for key in ("force", "pinned"):
            self.assertEqual(record[key], dict(type="boolean", default=False))
        self.assertEqual(record["visibility"]["enum"], ["shareable", "private"])
        cases = [
            ("memory_recall", []), ("memory_sync_md", None), ("memory_sync_md", "null"),
            ("memory_recall", {}), ("memory_recall", dict(scope=SCOPE, include_global=1)),
            ("memory_recall", dict(scope=SCOPE, tags='["x"]')),
            ("memory_recall", dict(scope=SCOPE, kinds=[True])),
            ("memory_record", dict(valid["memory_record"], importance=True)),
            ("memory_record", dict(valid["memory_record"], body=None)),
            ("memory_record", dict(valid["memory_record"], pinned=1)),
            ("memory_record", dict(valid["memory_record"], force="true")),
            ("memory_record", dict(valid["memory_record"], visibility="public")),
            ("memory_supersede", dict(mid="0" * 32)),
            ("memory_supersede", dict(ref, expected_vid=True)),
            ("memory_supersede", dict(ref, expected_vid="1")),
            ("memory_handoff", dict(valid["memory_handoff"], expected_vid=False)),
            ("memory_timeline", dict(scope=SCOPE, limit=True)),
            ("memory_timeline", dict(mid=first["mid"], scope=SCOPE)),
            ("memory_timeline", dict(mid=first["mid"], kind="decision")),
            ("memory_timeline", dict(kind="decision")),
            ("memory_meta", dict(workspace_path="")),
            ("memory_sync_md", dict(workspace_path="x" * 1025)),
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

    def test_meta_only_shows_consented_local_version(self):
        from io import BytesIO
        from memhub.updates import run

        def release(req, timeout):
            stream = BytesIO(b'[{"tag_name":"v1.5.0","draft":false,"prerelease":false,"assets":[{"name":"MemoBridge-portable.zip"}],"body":"REMOTE_SENTINEL","published_at":"2026-12-15T03:00:00Z"}]')
            stream.status = 200
            return stream
        run(self.hub.runtime, "check", opener=release)
        run(self.hub.runtime, "mcp_enable", confirm=True)
        peer = PipePeer(self, "local-version")
        peer.initialize()
        report = peer.call(3, "memory_meta")
        self.assertEqual(report["stable_version"], "v1.5.0")
        self.assertNotIn("REMOTE_SENTINEL", str(report))
        run(self.hub.runtime, "mcp_disable")
        self.assertNotIn("stable_version", peer.call(4, "memory_meta"))

    def test_meta_readonly_after_startup(self):
        task = self.hub.handoff(SCOPE, "发布", "交接", "待验收")
        peer = PipePeer(self, "meta")
        peer.initialize()
        # 启动会初始化设备并排空部分待办。单独观测工具调用，缺失的本机状态不能被重建。
        state = self.hub.local_state
        state.path.unlink()
        state.lock.unlink()
        (self.root / ".memhub.json").write_text(compact(dict(scope=SCOPE)), encoding="utf-8")
        path = self.hub.db.path

        def snapshot():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                    for p in (path, path.with_name(path.name + "-wal")) if p.exists()}

        # 保持读快照，防止写入 WAL 后关闭连接又将其清理。
        with self.hub.db.read() as conn:
            conn.execute("SELECT count(*) FROM memory").fetchone()
            before = snapshot()
            overview = peer.call(3, "memory_meta")
            self.assertEqual(overview["schema_version"], SCHEMA_VERSION)
            self.assertCountEqual(overview["kinds"], KINDS)
            self.assertCountEqual(overview["required_slot_kinds"], REQUIRED_SLOT)
            scope, = overview["scopes"]
            self.assertEqual((scope["scope"], scope["total"], scope["active"]), (SCOPE, 1, 1))
            info = peer.call(4, "memory_meta", workspace_path=str(self.root))
            self.assertEqual(info["resolved_scope"], SCOPE)
            self.assertEqual(info["scope_resolution"]["source"], ".memhub.json")
            self.assertEqual(info["kind_counts"]["handoff"], 1)
            self.assertEqual(info["active_handoffs"][0]["vuid"], task["vuid"])
            self.assertEqual(info["slots"][0]["mid"], task["mid"])
            self.assertEqual(snapshot(), before)
        self.assertFalse(state.path.exists())
        self.assertFalse(state.lock.exists())

    def test_expected_vuid_and_version_pairs(self):
        peer = PipePeer(self, "versions")
        peer.initialize()
        first = peer.call(3, "memory_record", **RECORD)
        task = dict(scope=SCOPE, task="部署", title="交接")
        start = peer.call(4, "memory_handoff", **task, body="开始", pinned=True, visibility="private")
        for i, (name, args, old, other) in enumerate((
            ("memory_supersede", dict(mid=first["mid"]), first, start),
            ("memory_handoff", task, start, first),
        )):
            with self.subTest(name=name):
                base = 10 + i * 10
                change = dict(args, body="续写")
                both = dict(change, expected_vid=old["vid"])
                peer.rejected(base, name, dict(change, expected_vuid="bad"))
                peer.rejected(base + 1, name, dict(both, expected_vuid="00000000-0000-1000-8000-000000000000"))
                peer.rejected(base + 2, name, dict(both, expected_vuid=other["vuid"]), "VERSION_CONFLICT")
                peer.rejected(base + 3, name, dict(change, expected_vid=other["vid"],
                                                  expected_vuid=old["vuid"]), "VERSION_CONFLICT")
                new = peer.call(base + 4, name, **change, expected_vuid=old["vuid"])
                self.assertEqual((new["rev"], new["parent_vuid"]), (2, old["vuid"]))
                peer.rejected(base + 5, name, dict(change, expected_vuid=old["vuid"]), "VERSION_CONFLICT")
                latest = peer.call(base + 6, name, **change, expected_vid=new["vid"], expected_vuid=new["vuid"])
                chain = peer.call(base + 7, "memory_timeline", mid=old["mid"])["items"]
                self.assertEqual([(v["vid"], v["vuid"]) for v in chain],
                                 [(v["vid"], v["vuid"]) for v in (latest, new, old)])
                items = peer.call(base + 8, "memory_recall", scope=SCOPE)["items"]
                current = next(v for v in items if v["mid"] == old["mid"])
                self.assertEqual((current["vid"], current["vuid"]), (latest["vid"], latest["vuid"]))
                if name == "memory_handoff":
                    self.assertEqual((current["pinned"], current["visibility"]), (1, "private"))

    def test_near_duplicate_force_same_request(self):
        peer = PipePeer(self, "duplicate")
        peer.initialize()
        for i, kind in enumerate(("fact", "pitfall")):
            with self.subTest(kind=kind):
                base = 10 + i * 10
                args = dict(scope=kind, kind=kind, title="SQLite WAL 检查点",
                            body="数据库写锁必须覆盖连接关闭和手动检查点。")
                first = peer.call(base, "memory_record", **args)
                retry = dict(args, request_id="retry-" + kind, title="ＳＱＬｉｔｅ WAL 检查点",
                             visibility="private", pinned=True)
                warning = peer.call(base + 1, "memory_record", **retry)
                self.assertEqual(warning["status"], "near_duplicate")
                candidate, = warning["candidates"]
                self.assertEqual((candidate["mid"], candidate["title"], candidate["snippet"]),
                                 (first["mid"], args["title"], args["body"]))
                with self.hub.db.read() as conn:
                    self.assertIsNone(conn.execute("SELECT 1 FROM request_log WHERE request_id=?",
                                                   (retry["request_id"],)).fetchone())
                saved = peer.call(base + 2, "memory_record", **retry, force=True)
                self.assertNotEqual(saved["mid"], first["mid"])
                self.assertEqual(peer.call(base + 3, "memory_record", **retry, force=True), saved)
                latest, original = peer.call(base + 4, "memory_timeline", scope=kind)["items"]
                self.assertEqual((latest["mid"], original["mid"]), (saved["mid"], first["mid"]))
                self.assertEqual((latest["visibility"], latest["pinned"]), ("private", 1))

    def test_workspace_alignment_and_conflicts(self):
        repo = self.root / "项目"
        workspace = repo / "src"
        workspace.mkdir(parents=True)
        (repo / ".git").mkdir()
        config = repo / ".memhub.json"
        config.write_text(compact(dict(scope=SCOPE)), encoding="utf-8")
        path = str(workspace)
        peer = PipePeer(self, "alignment")
        peer.initialize()
        note = dict(kind="fact", title="平台", body="本机")
        task = dict(task="验收", title="交接", body="下一步")
        first = peer.call(3, "memory_record", workspace_path=path, **note)
        state = self.hub.local_state
        binding = state.read_readonly()
        self.assertEqual(binding["path_to_scope"], {os.path.normcase(path): SCOPE})
        self.assertEqual(binding["dir_hints"], {SCOPE: [os.path.normcase(path)]})
        handoff = peer.call(4, "memory_handoff", workspace_path=path, **task)
        items = peer.call(5, "memory_recall", workspace_path=path)["items"]
        self.assertCountEqual([v["mid"] for v in items], [first["mid"], handoff["mid"]])
        item, = peer.call(6, "memory_timeline", workspace_path=path, kind="handoff")["items"]
        self.assertEqual((item["scope"], item["vuid"]), (SCOPE, handoff["vuid"]))

        explicit = dict(scope="临时", workspace_path=path)
        saved = peer.call(7, "memory_record", **explicit, **note)
        self.assertEqual(saved["scope_alignment"]["source"], ".memhub.json")
        config.unlink()  # 后续只靠本机绑定给出建议。
        info = peer.call(8, "memory_meta", workspace_path=path)
        self.assertEqual(info["resolved_scope"], SCOPE)
        self.assertEqual(info["scope_resolution"]["source"], "path_to_scope")
        calls = [
            ("memory_meta", explicit),
            ("memory_recall", explicit),
            ("memory_timeline", dict(explicit, kind="fact")),
            ("memory_timeline", dict(mid=saved["mid"], workspace_path=path)),
            ("memory_handoff", dict(explicit, **task)),
            ("memory_supersede", dict(mid=saved["mid"], expected_vuid=saved["vuid"],
                                      workspace_path=path, body="更新")),
            ("memory_sync_md", dict(mid=saved["mid"], workspace_path=path, check=True)),
        ]
        for i, (name, args) in enumerate(calls, 9):
            with self.subTest(name=name):
                result = peer.call(i, name, **args)
                hint = result["scope_alignment"]
                self.assertEqual((hint["status"], hint["source"]), ("conflict", "path_to_scope"))
                self.assertEqual((hint["used_scope"], hint["suggested_scope"]), ("临时", SCOPE))
                if name in ("memory_recall", "memory_timeline"):
                    self.assertEqual(result["items"][0]["mid"], saved["mid"])
                self.assertEqual(state.read_readonly(), binding)
        for i, scope in enumerate(("global", "domain:python")):
            result = peer.call(20 + i, "memory_record", scope=scope, workspace_path=path, **note)
            self.assertNotIn("scope_alignment", result)
            item, = peer.call(22 + i, "memory_timeline", mid=result["mid"])["items"]
            self.assertEqual(item["scope"], scope)
        self.assertEqual(state.read_readonly(), binding)

    def test_no_workspace_fallback_to_cwd(self):
        # MCP 进程 cwd 有有效配置，缺参、相对路径或不存在的目录均不得命中它。
        config = self.root / ".memhub.json"
        config.write_text(compact(dict(scope="进程目录")), encoding="utf-8")
        peer = PipePeer(self, "no-fallback", cwd=self.root)
        peer.initialize()
        self.assertEqual(peer.call(3, "memory_meta", workspace_path=str(self.root))["resolved_scope"],
                         "进程目录")
        self.assertNotIn("resolved_scope", peer.call(4, "memory_meta"))
        repo = self.root / "独立项目"
        (repo / ".git").mkdir(parents=True)
        note = dict(kind="fact", title="测试", body="正文")
        for i, path in enumerate((".", str(self.root / "不存在"), str(config), str(repo))):
            with self.subTest(path=path):
                base = 10 + i * 10
                info = peer.call(base, "memory_meta", workspace_path=path)
                self.assertIsNone(info["resolved_scope"])
                peer.rejected(base + 1, "memory_recall", dict(workspace_path=path))
                peer.rejected(base + 2, "memory_timeline", dict(workspace_path=path))
                peer.rejected(base + 3, "memory_record", dict(note, workspace_path=path))
                peer.rejected(base + 4, "memory_handoff",
                              dict(task="发布", title="交接", body="正文", workspace_path=path))
                saved = peer.call(base + 5, "memory_record", **note, scope=SCOPE, workspace_path=path)
                self.assertNotIn("scope_alignment", saved)
                synced = peer.call(base + 6, "memory_sync_md", mid=saved["mid"], check=True, workspace_path=path)
                self.assertNotIn("scope_alignment", synced)
        peer.rejected(50, "memory_record", note)
        peer.rejected(51, "memory_recall", {})
        state = self.hub.local_state.read_readonly()
        self.assertEqual(state["path_to_scope"], {})
        self.assertEqual(state["dir_hints"], {})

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
            env=environment(self.root),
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
            for peer in (a, b):
                tools = (await peer.list_tools()).tools
                self.assertEqual(len(tools), len(TOOLS))
                self.assertCountEqual([t.name for t in tools], TOOLS)
                self.assertTrue(all(t.output_schema is None for t in tools))
                await call(peer, "memory_sync_md", check_only=True, error="INVALID_ARGUMENT")
                await call(peer, "memory_unknown", error="UNKNOWN_TOOL")

            # 后台同步与握手解耦。两个进程各自最多消费 16 条。
            async with asyncio.timeout(10):
                while True:
                    with self.hub.db.read() as conn:
                        if conn.execute("SELECT count(*) FROM md_outbox").fetchone()[0] == 1:
                            break
                    await asyncio.sleep(.025)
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
            chain = await call(b, "memory_timeline", mid=first["mid"], workspace_path=str(self.root))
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
        a.close(expected=None)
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
