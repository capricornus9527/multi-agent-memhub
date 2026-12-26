"""用项目内真实管道回放两类只读宿主的合成帧。"""
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from memhub.history_sources import open_source
from memhub.models import HubError
from tests.common import FLAGS, PYTHON, isolated


FAKE = r"""
import json, os, sys
from pathlib import Path

codex = sys.argv[1] == "app-server"
p = Path(os.environ["CODEX_HOME" if codex else "USERPROFILE"])
assert "OPENAI_API_KEY" not in os.environ and p == Path(__file__).parent
assert Path.cwd() != p and Path.cwd() != p.parent / "工程"
assert codex or "--disable-telemetry" in sys.argv
rev = 1
def send(**data):
    print(json.dumps(data), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    method, args = request["method"], request.get("params", {})
    if method == "initialize":
        result = {"agentCapabilities":{"loadSession":True, "sessionCapabilities":{"list":{}}}}
    elif codex and method == "initialized":
        continue
    elif codex and method == "account/rateLimits/read":
        assert args == {}
        if (p / "hang-quota").exists():
            sys.stdin.readline()
        result = dict(rateLimits=dict(primary=dict(usedPercent=12)))
    elif method == ("thread/list" if codex else "session/list"):
        if (p / "unsupported").exists():
            send(id=request["id"], error={"code":-32601, "message":"private conversation and token"})
            continue
        if (p / "login-required").exists():
            print("authentication failed: private conversation and token", file=sys.stderr, flush=True)
            sys.exit(2)
        assert Path(args["cwd"]) == p.parent / "工程"
        if (p / "hang").exists():
            sys.stdin.readline()
        rows = [dict(id="A", sessionId="A", cwd=args["cwd"], updatedAt=str(rev), preview="不可作为标题"),
                dict(id="B", sessionId="B", cwd=str(p.parent / "其他"), updatedAt="2")]
        if not codex:
            uri = Path(args["cwd"]).as_uri().removeprefix("file://")
            if (p / "desktop").exists():
                assert "--app-data-dir=antigravity" in sys.argv
                uri = uri.replace(":", "%3A")
            else:
                assert "--app-data-dir=antigravity-cli" in sys.argv
            if (p / "retitled").exists():
                rows[0]["title"] = ("x" * 256) + str(rev)
            rows[0]["cwd"] = uri
            rows.append(dict(sessionId="C", cwd=uri.replace("/repo/", "/repo%2F"), updatedAt="3"))
        if (p / "duplicate").exists():
            rows[1].update(id="A", sessionId="A")
        result = {"data" if codex else "sessions":rows}
    elif codex and method == "thread/items/list":
        assert args["threadId"] == "A" and args["sortDirection"] == "desc"
        result = {"data":[{"item":{"type":"agentMessage","text":"完成"}},
                          {"item":{"type":"reasoning","text":"不可读取"}},
                          {"item":{"type":"userMessage","content":[{"type":"text","text":"改动"}]}}]}
    elif not codex and method == "session/load":
        assert args["sessionId"] == "A" and args["mcpServers"] == [] and Path(args["cwd"]) == p.parent / "工程"
        for kind, text in (("user_message_chunk","改动"), ("agent_thought_chunk","不可读取"),
                           ("agent_message_chunk","完"), ("agent_message_chunk","成")):
            send(method="session/update", params={"sessionId":"A","update":{"sessionUpdate":kind,
                 "content":{"type":"text","text":text}}})
        result = {}
    else:
        raise AssertionError(method)
    if method in ("thread/items/list", "session/load"):
        if (p / "callback").exists():
            send(id=99, method="fs/read_text_file", params={"path":"拒绝"})
        if (p / "retitled").exists():
            rev = 2
        if (p / "changed").exists():
            rev += 1
    send(id=request["id"], result=result)
"""


class HistorySourceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.workspace = self.root / "工程"
        self.workspace.mkdir()
        self.profile = self.root / "模拟宿主"
        self.profile.mkdir()
        script = self.profile / "server.py"
        script.write_text(FAKE, "utf-8")
        self.binary = self.root / "fake.exe"
        self.binary.touch()
        self.enterContext(patch.dict(os.environ, OPENAI_API_KEY="SYNTHETIC"))
        popen = subprocess.Popen

        def start(argv, **kwargs):
            self.assertEqual(Path(argv[0]), self.binary)
            return popen([PYTHON, *FLAGS, script, *argv[1:]], **kwargs)

        self.enterContext(patch("subprocess.Popen", start))

    def source(self, platform):
        return open_source(platform, self.profile, self.workspace, binary=self.binary,
                           isolated=True, scratch_root=self.root)

    def test_store_update_requires_refresh_and_roundtable_uses_same_candidates(self):
        from memhub.config import runtime
        from memhub.history_sources import executable
        from memhub.roundtable.adapters import CodexCliAdapter
        paths = runtime(self.root)
        # 模拟正式入口，所有 PATH 和 AppX 位置仍是项目内夹具。
        normal = SimpleNamespace(user_root=paths.user_root, isolated=False)
        old, new = (self.root / f"OpenAI.Codex_{version}" for version in ("1.0", "2.0"))
        installed = [old]
        for location in old, new:
            binary = location / "app/resources/codex.exe"
            binary.parent.mkdir(parents=True)
            binary.touch()
        with patch("memhub.history_sources.test_host", return_value=None), \
                patch.dict(os.environ, CODEX_BIN=""), patch("os.get_exec_path", return_value=[]), \
                patch("memhub.roundtable.adapters._execute", side_effect=lambda *a, **k: (0, str(installed[0]), "")) as appx:
            previous = executable(normal, "codex")
            previous.unlink()
            previous.parent.rmdir()
            previous.parent.parent.rmdir()
            old.rmdir()
            installed[0] = new
            with self.assertRaisesRegex(HubError, "Codex.*重新核验 CLI") as failure:
                executable(normal, "codex")
            self.assertEqual(failure.exception.code, "CLI_REVERIFY_REQUIRED")
            self.assertEqual(appx.call_count, 1)
            current = executable(normal, "codex", refresh=True)
            self.assertEqual(current, new / "app/resources/codex.exe")
            self.assertEqual(executable(normal, "codex"), current)
            adapter = CodexCliAdapter(paths)
            adapter.runtime = normal
            self.assertEqual(adapter.discover_binary(), str(current))

    def test_rpc_and_stderr_report_safe_specific_reason(self):
        for marker, reason in (("unsupported", "宿主版本不支持此查询"), ("login-required", "请检查宿主登录状态")):
            with self.subTest(marker=marker), self.source("codex") as client:
                flag = self.profile / marker
                flag.touch()
                try:
                    with self.assertRaisesRegex(HubError, reason) as failure:
                        client.recent()
                    self.assertEqual(failure.exception.code, "CLI_ERROR")
                    self.assertNotIn("private conversation", failure.exception.message)
                finally:
                    flag.unlink()

    def test_executable_cache_checks_file_identity_and_never_searches_host(self):
        from memhub.config import runtime
        from memhub.history_sources import executable
        paths = runtime(self.root)
        (self.root / "data").mkdir()
        with patch("os.get_exec_path", side_effect=AssertionError("禁止搜索 PATH")):
            for source in ("codex", "antigravity"):
                with self.assertRaisesRegex(HubError, "显式注入"):
                    executable(paths, source)
                self.assertEqual(executable(paths, source, injected=self.binary), self.binary)
                with self.assertRaisesRegex(HubError, "显式注入"):
                    executable(paths, source)
            self.binary.write_bytes(b"changed")
            with self.assertRaisesRegex(HubError, "缓存路径失效"):
                executable(paths, "codex", injected=self.binary)
            self.assertEqual(executable(paths, "codex", injected=self.binary, refresh=True), self.binary)
            self.binary.unlink()
            with self.assertRaisesRegex(HubError, "缓存路径失效"):
                executable(paths, "codex", injected=self.binary)
            with isolated() as other, self.assertRaises(HubError):
                executable(paths, "codex", injected=Path(other) / "fake.exe")

    def test_two_actual_protocols_and_account_change_without_host_launch(self):
        from memhub.history import History
        from memhub.service import Service
        hub = Service(self.root)
        scope = hub.create_project("工程", str(self.workspace))["scope"]
        history = History(hub, executables=dict(codex=self.binary, antigravity=self.binary),
                          profiles=dict(codex=self.profile, antigravity=self.profile))
        directions = history.refresh(scope=scope, force=True)["projects"][0]["directions"]
        self.assertEqual([d["status"] for d in directions], ["enabled", "enabled"])
        self.assertEqual(history.relay(workspace_path=str(self.workspace), agent="codex")["status"], "matched")
        (self.profile / "auth.json").touch()
        with patch("subprocess.Popen", side_effect=AssertionError("不应启动来源")):
            self.assertNotIn("relay_hint", hub.meta(workspace_path=str(self.workspace), _agent="antigravity"))
            directions = history.refresh(scope=scope)["projects"][0]["directions"]
            self.assertEqual([d["status"] for d in directions], ["suspended", "enabled"])
            self.assertEqual(history.relay(workspace_path=str(self.workspace), agent="antigravity")["status"],
                             "unavailable")

    def test_desktop_uses_separate_source_and_encoded_drive(self):
        with self.source("antigravity") as cli:
            identity = cli.identity()
        (self.profile / "desktop").touch()
        with open_source("antigravity", self.profile, self.workspace, binary=self.binary,
                         isolated=True, scratch_root=self.root, desktop=True) as client:
            self.assertNotEqual(identity, client.identity())
            row, = client.recent()
            self.assertEqual(row["cwd"], str(self.workspace))
            self.assertEqual(client.read(row)["messages"][0]["text"], "改动")

    def test_changed_long_title_cannot_be_treated_as_time_correction(self):
        from memhub.history import History
        from memhub.service import Service
        hub = Service(self.root)
        hub.create_project("工程", str(self.workspace))
        source = History(hub, executables={"antigravity": self.binary})
        (self.profile / "desktop").touch()
        (self.profile / "retitled").touch()
        with self.assertRaises(HubError) as error:
            source.grant(source="antigravity", reader="codex", workspace_path=str(self.workspace),
                         profile=self.profile, confirm=True, desktop=True)
        self.assertEqual(error.exception.code, "VERSION_CONFLICT")
        self.assertFalse(source.enabled("codex"))

    def test_encoded_drive_in_desktop_uri(self):
        from memhub.history_sources import _workspace
        raw = "/e%3A/codex/%E6%9D%82%E8%B0%88/Example"
        self.assertEqual(_workspace(raw, False), Path("E:/codex/杂谈/Example"))
        for value in (raw.replace("%3A", "%253A"), raw.replace("codex", "a%2Fb"),
                      raw.replace("codex", "a%5Cb"), raw.replace("codex", "%2e%2e")):
            self.assertIsNone(_workspace(value, False))
        self.assertIsNone(_workspace(raw, True))

    def test_scoped_history_and_revision_changed_during_read(self):
        for platform in ("codex", "antigravity"):
            with self.subTest(platform=platform), self.source(platform) as client:
                candidate, = client.recent()
                self.assertEqual(candidate["id"], "A")
                self.assertNotIn("不可作为标题", str(candidate))
                with self.assertRaises(HubError):
                    client.read(dict(candidate, id="B"))
                result = client.read(candidate)
                self.assertEqual([(m["role"], m["text"]) for m in result["messages"]],
                                 [("user", "改动"), ("assistant", "完成")])
                short = client.read(candidate, limit=2)
                self.assertTrue(short["truncated"])
                self.assertEqual([m["text"] for m in short["messages"]], ["完成"])
                changed = self.profile / "changed"
                changed.touch()
                with self.assertRaises(HubError) as error:
                    client.read(candidate)
                self.assertEqual(error.exception.code, "VERSION_CONFLICT")
                changed.unlink()
                duplicate = self.profile / "duplicate"
                duplicate.touch()
                with self.assertRaises(HubError):
                    client.recent()
                duplicate.unlink()

    def test_blocked_host_times_out_and_temp_is_released(self):
        (self.profile / "hang").touch()
        with self.assertRaises(HubError) as error, self.source("codex") as client:
            with patch("memhub.history_sources._TIMEOUT", .2):
                client.recent()
        self.assertEqual(error.exception.code, "TIMEOUT")
        self.assertFalse(list(self.root.glob(".history-*")))

    def test_codex_quota_reports_rpc_timeout_over_real_pipe(self):
        from memhub import model_catalog, steward
        from memhub.service import Service

        hub = Service(self.root)
        steward.configure_groups(hub, models={"L2": dict(enabled=True)})
        runner = steward._Codex(hub, dict(light_model="", strong_model=""))
        with (patch("memhub.history_sources.default_profile", return_value=self.profile),
              patch.object(runner.adapter, "discover_binary", return_value=str(self.binary)),
              patch.object(runner, "check_execution"), patch("memhub.steward._executor", return_value=runner)):
            result = steward.probe_model(hub, "L2")
            self.assertEqual(result["quota_state"], "ok")
            self.assertEqual(model_catalog.codex_quota(hub, self.binary)["remaining"], 88)
            (self.profile / "hang-quota").touch()
            with patch("memhub.history_sources._TIMEOUT", 0.5):
                result = steward.probe_model(hub, "L2")
            self.assertEqual(result["quota_state"], "quota_error")
            self.assertIn("查询超时（RPC 超时）", result["reason"])
        self.assertFalse(list(hub.db.directory.glob(".history-*")))

    def test_server_requests_are_never_executed(self):
        (self.profile / "callback").touch()
        with self.source("antigravity") as client:
            with self.assertRaises(HubError) as error:
                client.read(client.recent()[0])
            self.assertEqual(error.exception.code, "FORBIDDEN")
