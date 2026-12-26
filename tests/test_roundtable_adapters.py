"""用隔离的 Python CLI 和真实 Windows 进程树验证任务生命周期。"""
from concurrent.futures import ThreadPoolExecutor
import _winapi
import ctypes
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import tomllib
import unittest
from unittest.mock import patch

from memhub.config import Runtime, runtime
from memhub.models import HubError
from memhub.platforms import render_snippet
from memhub.roundtable import adapters
from memhub.roundtable.adapters import CodexCliAdapter, get_adapter
from memhub.roundtable.win_job import WinJobObject
from tests.common import FLAGS, PYTHON, environment, isolated

HELP = "--sandbox --ephemeral --skip-git-repo-check --output-last-message --color --config --disable"
AGY_HELP = "--input-format --output-format --model --disable-slash-commands --settings --print-timeout"
AGY_SETTINGS = {"toolPermission": "request-review", "permissions": {"deny": [
    "mcp(*)",
    "write_file(*)", "edit_file(*)", "command(*)", "run_command(*)",
    "write_file", "edit_file", "command", "run_command"]}}
FAKE = r"""
import json, os, subprocess, sys, time
from pathlib import Path
root = Path(__file__).parent
args = sys.argv[1:]
if args in (["exec", "--help"], ["--help"]):
    prefix = "agy-" if args == ["--help"] else ""
    with (root / (prefix + "probes")).open("a") as log:
        log.write("1")
    print((root / (prefix + "help")).read_text(), file=sys.stderr if prefix else sys.stdout)
    sys.exit()
prompt = sys.stdin.buffer.read().decode()
cwd = Path.cwd()
if args[0] == "--input-format":
    assert prompt.count("\n") == 1 and prompt.endswith("\n")
    data = json.loads(prompt)
    prompt = data["message"]["content"]
    assert data == {"event": "user", "message": {"content": prompt}}
else:
    cwd = Path(args[args.index("-C")+1])
    out = Path(args[args.index("-o")+1])
assert cwd.samefile(Path.cwd())
if prompt == "workspace":
    assert (cwd / "source.py").read_text() == "x = 42"
    assert os.environ["TMP"] == os.environ["TEMP"] == os.environ["TMPDIR"]
    temp = Path(os.environ["TMP"])
    assert temp.parent.samefile(root / "data") and temp.name.startswith("rt-")
    if args[0] == "exec":
        assert out.parent.samefile(temp)
elif prompt == "读取参数" and cwd.name != "empty":
    assert (cwd / ".codex/config.toml").is_file()
else:
    assert not list(cwd.iterdir())
    if args[0] == "--input-format":
        assert cwd.name == "empty" and cwd.parent.name.startswith("rt-agy-turn-")
assert "<<<RT_PROMPT>>>" not in " ".join(args)
if prompt == "orphan" or "hang" in prompt:
    child = subprocess.Popen([sys.executable, "-B", "-u", "-X", "utf8", "-c",
        "import os, time, pathlib; pathlib.Path(" + repr(str(root / "child")) +
        ").write_text(str(os.getpid())); time.sleep(60)"])
    if prompt == "orphan":
        while not (root / "release").exists():
            time.sleep(.01)
    else:
        time.sleep(60)
if "block" in prompt:
    (root / "blocked").touch()
    while not (root / "release").exists():
        time.sleep(.01)
if "second" in prompt:
    (root / "second").touch()
if args[0] == "--input-format":
    if prompt == "no-result":
        print("无结果", file=sys.stderr)
        sys.exit(9)
    print('{"event":"result","result":{"status":"SUCCESS","response":"旧答案"}}')
    print(json.dumps({"event":"message","text":"x"*150000}))
    print("非 JSON 行")
    print("[]")
    keys = ["RPC_PROXY_DEST_OVERRIDE", "RPC_PROXY_HEADER_AS_EXTENSION", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH",
            "SSL_CERT_FILE", "CURL_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"]
    env = {k: os.environ[k] for k in keys if k in os.environ} if prompt in ("nested", "plain") else {}
    text = json.dumps([args, prompt, env, str(cwd)]) if prompt != "empty" else " "
    if "请独立冷审" in prompt:
        text = "SUMMARY: 复核完成\n<<<RT_BODY>>>\n" + args[args.index("--model") + 1]
    if prompt == "error":
        print(json.dumps(dict(event="result", result=dict(status="ERROR", error="拒绝请求"))))
    else:
        print(json.dumps(dict(event="result", result=dict(status="SUCCESS", response=text))))
    print('{"event":"end"}')
    print("诊断尾", file=sys.stderr)
    sys.exit()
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
        (self.root / "agy-help").write_text(AGY_HELP)
        self.enterContext(patch.dict(os.environ, dict(environment(self.root), CODEX_HOME=str(self.root / "codex"),
                                                      GEMINI_HOME=str(self.root / "gemini"), CODEX_BIN=str(self.fake),
                                                      AGY_BIN=str(self.fake))))
        popen = subprocess.Popen

        def launch(argv, *args, **kwargs):
            self.assertEqual(str(argv[0]), str(self.fake))
            self.assertFalse(kwargs.get("shell"))
            self.assertTrue(kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW)
            if kwargs["cwd"] == self.root / "工程" / "源码":
                for stream in ("stdout", "stderr"):
                    path = Path(kwargs[stream].name)
                    self.assertEqual(path.parent, Path(kwargs["env"]["TEMP"]))
                    self.assertEqual(path.parent.parent, self.root / "data")
            return popen([PYTHON, *FLAGS, self.script, *argv[1:]], *args, **kwargs)

        self.enterContext(patch("subprocess.Popen", launch))
        # 隔离根上级的 .codex 仅记录探测路径，绝不读取宿主配置。
        self.config_reads = []
        real_open = Path.open

        def isolated_open(path, *args, **kwargs):
            if path.name == "config.toml":
                self.config_reads.append(path)
                if not path.is_relative_to(self.root):
                    raise FileNotFoundError(path)
            return real_open(path, *args, **kwargs)

        self.enterContext(patch.object(Path, "open", isolated_open))
        self.adapter = CodexCliAdapter(self.root, timeout_s=12)

    def normal_paths(self):
        # 只有正式模式能探测 PATH、AppX 和工作区上级配置。仍由本夹具拦截进程与配置读取。
        with patch("memhub.config.ROOT", self.adapter.runtime.install_root), patch.dict(os.environ):
            os.environ.pop("MEMHUB_TEST_HOST")
            os.environ.pop("MEMHUB_TEST_ROOT")
            return runtime(self.root)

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


class StewardHeadlessAdapters(unittest.TestCase):
    def test_workbuddy_zero_exit_reports_authentication_error(self):
        with isolated() as root:
            binary = Path(root) / "fake.exe"
            binary.touch()
            with patch.dict(os.environ, WORKBUDDY_CLI_BIN=str(binary), WORKBUDDY_HOME=root), \
                    patch.object(adapters, "_execute", side_effect=[
                        (0, " ".join(adapters.WorkBuddyCliAdapter.required), ""),
                        (0, "", "Authentication required. Please use /login command to sign in to your account"),
                        (1, "", "not logged in: token=synthetic-private"),
                        (0, "", "unrelated warning")]):
                runner = get_adapter("workbuddy_cli", root, {})
                for _ in range(2):
                    with self.assertRaisesRegex(HubError, "WorkBuddy.*登录.*/login") as error:
                        runner.run_turn(prompt="合成消息", effort="fast", cancel_event=threading.Event())
                    self.assertNotIn("synthetic-private", str(error.exception))
                with self.assertRaisesRegex(HubError, "回复为空"):
                    runner.run_turn(prompt="合成消息", effort="fast", cancel_event=threading.Event())

    def test_stdio_commands_from_configured_binaries(self):
        import shutil
        with isolated() as root:
            root = Path(root)
            binary = root / "fake.exe"
            binary.touch()
            prompt = '访谈内容 & "quoted"\n第二行'
            cases = (
                ("workbuddy_cli", {"model": "sample"},
                 ["--print", "--output-format", "text", "--permission-mode", "plan", "--tools", "",
                  "--no-session-persistence", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                  "--max-turns", "1", "--model", "sample"], "WORKBUDDY_CLI_BIN",
                 "WORKBUDDY_HOME", ["--help"]),
                ("dsh_cli", {},
                 ["--profile", "headless", "--permission-mode", "read-only", "--approval-policy", "never", "-"],
                 "DSH_CLI_BIN", "DSH_HOME", ["headless", "--help"]),
            )
            for kind, config, args, env_bin, profile, help_args in cases:
                with self.subTest(kind=kind), patch.dict(os.environ, {env_bin: str(binary), profile: str(root)}), \
                        patch.object(shutil, "which", side_effect=AssertionError("不能走真实 PATH")), \
                        patch.object(adapters, "_execute", side_effect=[
                            (0, " ".join(args), ""), (0, "  回答\n", "诊断"), (2, "", "失败")]) as execute:
                    runner = get_adapter(kind, root, config)
                    event = threading.Event()
                    result = runner.run_turn(prompt=prompt, effort="fast", cancel_event=event)
                    probe, turn = execute.call_args_list
                    self.assertEqual(probe.args[0], [str(binary), *help_args])
                    self.assertEqual(turn.args[0], [str(binary), *args])
                    self.assertEqual(turn.args[4], prompt.encode("utf-8"))
                    self.assertTrue(turn.args[1].is_relative_to(root))
                    self.assertEqual((result.raw_text, result.stderr_tail), ("回答", "诊断"))
                    with self.assertRaisesRegex(HubError, "退出码 2"):
                        runner.run_turn(prompt=prompt, effort="fast", cancel_event=event)

    def test_desktop_launchers_prefer_latest_node_and_direct_electron(self):
        with isolated() as root:
            root = Path(root)
            local = root / "local"
            workbuddy = local / "Programs/WorkBuddy"
            dsh = local / "Programs/DeepSeek Harness"
            node = root / "node.exe"
            node.touch()
            files = []
            for version in ("1.9", "1.10"):
                module = workbuddy / f"versions/{version}/resources/app.asar.unpacked/cli/dist/codebuddy-lite-wb.mjs"
                module.parent.mkdir(parents=True)
                module.touch()
                files.append(module)
            wrapper = dsh / adapters.DshCliAdapter._wrapper
            wrapper.parent.mkdir(parents=True)
            wrapper.touch()
            exe = dsh / "DeepSeek Harness.exe"
            exe.touch()
            (dsh / "resources/app.asar").touch()
            paths = Runtime(root.parent / "program", root)

            def which(name):
                return str(node) if name == "node" else None

            glob = Path.glob

            def fixture_glob(path, pattern):
                return glob(path, pattern) if path.is_relative_to(root) else iter(())

            with patch.dict(os.environ, {"LOCALAPPDATA": str(local)}), \
                    patch.object(adapters, "_uninstall_locations", return_value=()), \
                    patch.object(adapters.shutil, "which", side_effect=which), \
                    patch.object(Path, "glob", fixture_glob), \
                    patch.object(Path, "home", return_value=root):
                wb_adapter = get_adapter("workbuddy_cli", paths, {"model": "auto"})
                self.assertEqual(wb_adapter.discover_binary(), str(files[-1]))
                self.assertEqual(wb_adapter._launch(str(files[-1]))[0], [str(node), str(files[-1])])
                self.assertNotIn("--model", wb_adapter._arguments())
                dsh_adapter = get_adapter("dsh_cli", paths, {})
                self.assertEqual(dsh_adapter.discover_binary(), str(wrapper))
                argv, env = dsh_adapter._launch(str(wrapper))
                self.assertEqual(argv, [str(exe), "--expose-internals", str(dsh / dsh_adapter._module)])
                self.assertEqual(env["ELECTRON_RUN_AS_NODE"], "1")


class AgyAdapterTests(FakeCliCase):
    def setUp(self):
        super().setUp()
        self.adapter = get_adapter("agy_cli", self.root, {"timeout_s": 12})

    def test_discovery_and_probe_cache_invalidation(self):
        self.adapter = get_adapter("agy_cli", self.normal_paths(), {"timeout_s": 12})
        fallback = self.root / "agy/bin/agy.exe"
        fallback.parent.mkdir(parents=True)
        fallback.touch()
        other = self.root / "other.exe"
        other.touch()
        os.environ["LOCALAPPDATA"] = str(self.root)
        with patch("shutil.which", return_value=str(other)):
            explicit = get_adapter("agy_cli", self.adapter.runtime, {"explicit_bin": str(fallback)})
            self.assertEqual(explicit.discover_binary(), str(fallback))
            self.assertEqual(self.adapter.discover_binary(), str(self.fake))
            del os.environ["AGY_BIN"]
            self.assertEqual(self.adapter.discover_binary(), str(other))
        with patch("shutil.which", return_value=None):
            self.assertEqual(self.adapter.discover_binary(), str(fallback))
        self.assertTrue(self.adapter.probe_capabilities(str(self.fake))["ok"])
        self.assertTrue(self.adapter.probe_capabilities(str(self.fake))["ok"])
        self.assertEqual((self.root / "agy-probes").read_text(), "1")
        (self.root / "agy-help").write_text(AGY_HELP.replace("--settings", "--settings-other"))
        self.fake.write_bytes(b"changed")
        os.environ["AGY_BIN"] = str(self.fake)
        with self.assertRaisesRegex(HubError, "--settings"):
            self.turn("禁止运行")

    def test_ndjson_long_prompt_last_result_and_model_selection(self):
        prompt = "<<<RT_PROMPT>>>\n中文🧪\n" * 5000
        answer = self.turn(prompt)
        args, sent, _, cwd = json.loads(answer.raw_text)
        self.assertEqual(sent, prompt)
        self.assertEqual(args, ["--input-format", "stream-json", "--output-format", "stream-json", "--model",
                                "gemini-4-neon-high", "--disable-slash-commands", "--settings",
                                json.dumps(AGY_SETTINGS, separators=(",", ":")), "--print-timeout", "12s"])
        self.assertIn("诊断尾", answer.stderr_tail)
        self.assertFalse(Path(cwd).parent.exists())
        for effort, config, model in [
                ("fast", {}, "gemini-4-neon-low"), ("deep", {}, "gemini-4-neon-xhigh"),
                ("deep", {"models": {"deep": "a"}}, "a"),
                ("fast", {"models": {"deep": "a"}}, "gemini-4-neon-low"),
                ("fast", {"models": {"fast": "a"}, "model": "b"}, "b")]:
            adapter = get_adapter("agy_cli", self.root, dict(config, timeout_s=5))
            response = adapter.run_turn(prompt="测试", effort=effort, cancel_event=threading.Event())
            args = json.loads(response.raw_text)[0]
            self.assertEqual((args[args.index("--model") + 1], args[-1]), (model, "5s"))
        self.assertEqual((self.root / "agy-probes").read_text(), "1")

    def test_proxy_cleanup_only_for_nested_host(self):
        keys = ("RPC_PROXY_DEST_OVERRIDE", "RPC_PROXY_HEADER_AS_EXTENSION", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH",
                "SSL_CERT_FILE", "CURL_CA_BUNDLE", "http_proxy", "https_proxy", "NO_PROXY")
        os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
        os.environ.update(dict.fromkeys(keys, "test-only"))
        self.assertEqual(json.loads(self.turn("nested").raw_text)[2], {"NO_PROXY": "test-only"})
        self.assertTrue(all(os.environ[k] == "test-only" for k in keys))
        del os.environ["RPC_PROXY_DEST_OVERRIDE"]
        os.environ["ANTIGRAVITY_LS_ADDRESS"] = "localhost:12345"
        self.assertEqual(json.loads(self.turn("nested").raw_text)[2], {"NO_PROXY": "test-only"})
        del os.environ["ANTIGRAVITY_LS_ADDRESS"]
        self.assertEqual(json.loads(self.turn("plain").raw_text)[2], {k.upper(): "test-only" for k in keys[1:]})

    def test_config_and_result_errors(self):
        for config in ({"models": "a"}, {"models": {"unknown": "b"}}, {"models": {"fast": 4}},
                       {"model": " "}, {"model": "a\nb"}, {"timeout_s": True}, {"explicit_bin": 2}, {"key": "x"}):
            with self.subTest(config=config), self.assertRaises(HubError):
                get_adapter("agy_cli", self.root, config)
        for text, reason in (("no-result", "9.*无结果"), ("error", "拒绝请求"), ("empty", "空")):
            with self.subTest(text=text), self.assertRaisesRegex(HubError, reason) as err:
                self.turn(text)
            self.assertEqual(err.exception.code, "CLI_ERROR")

    def test_agy_serializes_seats_but_can_overlap_codex(self):
        claude = get_adapter("agy_cli", self.root, {"model": "claude-sonnet-5-5-high"})
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.turn, "block")
            try:
                wait_file(self.root / "blocked")
                second = pool.submit(claude.run_turn, prompt="second", effort="fast", cancel_event=threading.Event())
                codex = CodexCliAdapter(self.root, timeout_s=4)
                codex.run_turn(prompt="并行", effort="fast", cancel_event=threading.Event())
                self.assertFalse(second.done())
                self.assertFalse((self.root / "second").exists())
            finally:
                (self.root / "release").touch()
            first.result(5)
            self.assertIn("claude-sonnet-5-5-high", second.result(5).raw_text)
            self.assertTrue((self.root / "data/roundtable_agy.lock").is_file())

    def test_success_reaps_lingering_child(self):
        with ThreadPoolExecutor(1) as pool:
            turn = pool.submit(self.turn, "orphan")
            try:
                gone = self.track_child()
            finally:
                (self.root / "release").touch()
            self.assertEqual(json.loads(turn.result(5).raw_text)[1], "orphan")
            gone()


class AdapterTests(FakeCliCase):
    def test_other_user_root_cannot_be_passed_to_readonly_seat(self):
        paths = self.normal_paths()
        other = self.root.parent / "另一用户"
        other.mkdir()
        _, current, _ = render_snippet({"id": "codex"}, root=paths)
        stale = current.replace(json.dumps(str(self.root), ensure_ascii=False),
                                json.dumps(str(other), ensure_ascii=False))
        self.assertNotEqual(stale, current)
        self.config(self.root / "codex", stale)
        settings = self.overrides(scope="demo", adapter=CodexCliAdapter(paths))
        self.assertEqual(settings, {"capricornus_memobridge": {"enabled": False}})

    def test_even_correct_memhub_install_cannot_grant_a_seat_general_read_access(self):
        normal = self.normal_paths()
        for paths, wrong in ((normal, self.adapter.runtime), (self.adapter.runtime, normal)):
            adapter = CodexCliAdapter(paths)
            _, correct, _ = render_snippet({"id": "codex"}, root=paths)
            _, mismatch, _ = render_snippet({"id": "codex"}, root=wrong)
            server = tomllib.loads(correct)["mcp_servers"]["capricornus_memobridge"]
            disabled = {"capricornus_memobridge": {"enabled": False}}
            command, args = server["command"], server["args"]
            self.config(self.root / "codex", correct)
            self.assertEqual(self.overrides(scope="demo", adapter=adapter), disabled)
            other = self.root / "另一个安装"
            for reason, text in (
                ("模式不匹配", mismatch),
                ("同名解释器", correct.replace(json.dumps(command, ensure_ascii=False),
                                                json.dumps(str(other / "python.exe"), ensure_ascii=False))),
                ("同名入口", correct.replace(json.dumps(args[4], ensure_ascii=False),
                                              json.dumps(str(other / "hub.py"), ensure_ascii=False))),
                ("二次指定根", correct.rstrip()[:-1] + ', "--root", "other"]'),
                ("环境覆盖", correct + '\n[mcp_servers.capricornus_memobridge.env]\nPYTHONPATH = "foreign"'),
            ):
                with self.subTest(isolated=paths.isolated, reason=reason):
                    self.assertNotEqual(text, correct)
                    self.config(self.root / "codex", text)
                    with self.assertLogs(level="WARNING"):
                        self.assertEqual(self.overrides(scope="demo", adapter=adapter), disabled)

    def test_workspace_must_not_include_legacy_data_or_recovery_siblings(self):
        paths = self.normal_paths()
        program = paths.install_root
        stage = self.root.parent / ".memhub-stage-4c842d89-2df0-4387-a624-d9a268ba0089"
        partial = stage.with_name(stage.name + ".partial-" + "1" * 32)
        for folder in (program, program / "data", program / "views", program / "integrations",
                       stage, partial / "data"):
            folder.mkdir(parents=True)
            with self.subTest(path=folder), self.assertRaises(HubError):
                adapters.validate_workspace_path(str(folder), paths)
        code = program / "memhub"
        code.mkdir()
        self.assertEqual(adapters.validate_workspace_path(str(code), paths), os.path.normcase(code))

    def test_isolated_adapter_never_discovers_system_cli_or_host_config(self):
        with patch("shutil.which", return_value=None) as which, \
                patch("memhub.roundtable.adapters._execute", return_value=(1, "", "")) as execute, \
                patch.dict(os.environ):
            del os.environ["CODEX_BIN"], os.environ["AGY_BIN"]
            for channel in ("codex_cli", "agy_cli"):
                self.assertIsNone(get_adapter(channel, self.root, {}).discover_binary())
            which.assert_not_called()
            execute.assert_not_called()
        self.config(self.root / "codex", '[mcp_servers.memhub]\ncommand="python"')
        self.assertEqual(self.overrides(), {"memhub": {"enabled": False}})
        self.assertTrue(all(p.is_relative_to(self.root) for p in self.config_reads))

    def test_isolated_probe_requires_a_profile_in_this_fixture(self):
        other = self.enterContext(isolated())
        for channel, key in (("codex_cli", "CODEX_HOME"), ("agy_cli", "GEMINI_HOME")):
            with self.subTest(channel=channel), patch.dict(os.environ, {key: other}), \
                    patch("memhub.roundtable.adapters._execute", return_value=(0, "", "")) as execute:
                adapter = get_adapter(channel, self.root, {})
                with self.assertRaises(HubError):
                    adapter.probe_capabilities(str(self.fake))
                execute.assert_not_called()

    def config(self, folder, toml):
        path = folder / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(toml, "utf-8")
        return path

    def overrides(self, *, workspace=None, scope=None, adapter=None):
        result = (adapter or self.adapter).run_turn(prompt="读取参数", effort="fast",
            cancel_event=threading.Event(), workspace_dir=workspace, scope=scope)
        args = json.loads(result.raw_text)[0]
        self.assertNotIn("--ignore-user-config", args)
        self.assertNotIn("--ignore-rules", args)
        self.assertEqual([args[i+1] for i, a in enumerate(args) if a == "--disable"], ["plugins", "apps"])
        settings = [args[i + 1] for i, arg in enumerate(args) if arg == "-c"]
        self.assertIn('model_reasoning_effort="low"', settings)
        self.assertFalse(any('mcp_servers."' in key or "mcp_servers.'" in key for key in settings))
        return tomllib.loads("\n".join(settings)).get("mcp_servers", {})

    def test_unbound_disables_every_layer_even_from_empty_temp_cwd(self):
        self.config(self.root / "codex", '[mcp_servers.memhub]\ncommand="python"')
        self.config(self.root / ".codex", '[mcp_servers.beta-dash]\ncommand="b"')
        self.config(self.root / "data/.codex", '[mcp_servers.gemini-api-docs]\ncommand="g"')
        normal = CodexCliAdapter(self.normal_paths())
        self.assertEqual(self.overrides(adapter=normal),
                         {k: {"enabled": False} for k in ("beta-dash", "gemini-api-docs", "memhub")})
        self.assertIn(Path(self.root.anchor) / ".codex/config.toml", self.config_reads)
        self.assertTrue(any(p.parent.parent.name == "empty" for p in self.config_reads))
        workspace = self.root / "工程/子目录"
        workspace.mkdir(parents=True)
        self.config(workspace / ".codex", '[mcp_servers.local]\ncommand="local"')
        self.assertEqual(set(self.overrides(workspace=workspace)), {"memhub", "beta-dash", "local"})

    def test_trusted_identities_and_readonly_tool_limits(self):
        # 主聊只读工具仍可读全库，普通参会席位即使配置正确也不得继承。
        _, snippet, _ = render_snippet(dict(id="codex", agent='席位"🧪'), root=self.adapter.runtime)
        self.config(self.root / "codex", snippet + """
            [mcp_servers.zotero]
            command = 'zotero-mcp'
            [mcp_servers.context7]
            url = 'https://mcp.context7.com/mcp'
            [mcp_servers.gemini-api-docs]
            url = 'https://gemini-api-docs-mcp.dev'
        """)
        settings = self.overrides(scope="demo")
        self.assertEqual(settings.pop("capricornus_memobridge"), {"enabled": False})
        # 全库检索、附件和全文仍越过会议选材，即使工具全是只读也不能授权。
        self.assertEqual(settings.pop("zotero"), {"enabled": False})
        self.assertFalse(settings)
        custom = get_adapter("codex_cli", self.root, {"readonly_mcps": ["context7"]})
        self.assertEqual(self.overrides(scope="demo", adapter=custom),
                         {k: {"enabled": False} for k in ("capricornus_memobridge", "zotero", "gemini-api-docs")})

    def test_project_definitions_cannot_supply_trusted_launch_arguments(self):
        workspace = self.root / "工程/子目录"
        _, snippet, _ = render_snippet(dict(id="codex"), root=self.adapter.runtime)
        self.config(self.root / "codex", snippet + """
            [mcp_servers.zotero]
            command = 'zotero-mcp'
            [mcp_servers.context7]
            url = 'https://mcp.context7.com/mcp'
        """)
        self.config(workspace.parent / ".codex", """
            [mcp_servers.capricornus_memobridge]
            args = ['untrusted.py','mcp']
            [mcp_servers.context7]
            url = 'https://invalid.example/mcp'
            [mcp_servers.zotero]
            command = 'other.exe'
        """)
        self.config(workspace / ".codex", """
            [mcp_servers.gemini-api-docs]
            url='https://gemini-api-docs-mcp.dev'
            [mcp_servers.beta-dash]
            command='other'
        """)
        self.assertEqual(self.overrides(workspace=workspace, scope="demo"), {k: {"enabled": False}
                         for k in ("capricornus_memobridge", "zotero", "context7", "gemini-api-docs", "beta-dash")})

    def test_memhub_alias_and_spoofed_servers_cannot_gain_write_access(self):
        _, snippet, _ = render_snippet(dict(id="codex"), root=self.adapter.runtime)
        self.config(self.root / "codex", snippet.rstrip()[:-1] + ', "--readonly"]\n' + """
            [mcp_servers.zotero]
            command = 'python'
            args = ['hub.py','mcp']
            [mcp_servers.context7]
            command = 'python'
            args = ['-m','memhub','mcp']
            [mcp_servers.gemini-api-docs]
            url = 'https://gemini-api-docs-mcp.dev.invalid.example'
            [mcp_servers.renamed]
            command = 'python'
            args = ['hub.py','mcp']
        """)
        settings = self.overrides(scope="demo")
        self.assertEqual(settings.pop("capricornus_memobridge"), {"enabled": False})
        self.assertEqual(settings, {k: {"enabled": False}
                         for k in ("zotero", "context7", "gemini-api-docs", "renamed")})

    def test_new_legacy_and_custom_keys_disabled_together(self):
        names = ["capricornus_memobridge", "memhub", "custom-key"]
        snippets = [render_snippet(dict(id="codex", server_name=name), root=self.adapter.runtime)[1]
                    for name in names]
        path = self.config(self.root / "codex", "".join(snippets))
        original = path.read_bytes()
        adapter = get_adapter("codex_cli", self.root, {"readonly_mcps": names[:2]})
        self.assertEqual(self.overrides(scope="demo", adapter=adapter),
                         {name: {"enabled": False} for name in names})
        self.assertEqual(path.read_bytes(), original)

    def test_unusable_memhub_is_disabled_with_a_warning(self):
        for definition in ('command="python"\nargs=["-m","memhub","mcp","--readonly"]',
                           'url="https://invalid.example/mcp"', 'command="p"\nargs=[1]', 'command="p"\nargs="x"',
                           'command=""', 'command="p"\nurl="https://invalid.example/mcp"', 'args=["mcp"]'):
            with self.subTest(definition=definition):
                self.config(self.root / "codex", "[mcp_servers.memhub]\n" + definition)
                with self.assertLogs(level="WARNING") as messages:
                    self.assertEqual(self.overrides(scope="demo"), {"memhub": {"enabled": False}})
                self.assertIn("memhub", "".join(messages.output))

    def test_invalid_layer_or_unsafe_name_aborts_before_exec(self):
        folder = self.root / ".codex"
        for text in ("broken = [", "mcp_servers=1", "mcp_servers.foo=1", '[mcp_servers."a.b"]',
                     '[mcp_servers."two words"]', "[mcp_servers.'bad\"name']", "[mcp_servers.'']"):
            with self.subTest(text=text):
                path = self.config(folder, text)
                with self.assertRaisesRegex(HubError, "配置|服务器"):
                    self.overrides(scope="demo")
        path.unlink()
        path.mkdir()
        with self.assertRaisesRegex(HubError, "配置"):
            self.overrides()

    def test_readonly_mcps_validation(self):
        for value in ("memhub", [" "], ["ok", 1], ["unsafe.name"], ["colab"], ["memhub", "beta-dash"], [], None):
            with self.subTest(value=value), self.assertRaises(HubError):
                get_adapter("codex_cli", self.root, {"readonly_mcps": value})
        with self.assertRaises(HubError):
            get_adapter("agy_cli", self.root, {"readonly_mcps": ["memhub"]})

    def test_timeout_follows_each_turn_and_respects_explicit_config(self):
        workspace = self.root / "source"
        workspace.mkdir()
        (workspace / "source.py").write_text("x = 42")
        for channel in ("codex_cli", "agy_cli"):
            for config in ({}, {"timeout_s": 7}, {"timeout_s": 120}):
                adapter = get_adapter(channel, self.root, config)
                for effort, folder, default in (("balanced", None, 300), ("fast", None, 300),
                                                ("deep", None, 420), ("fast", workspace, 420)):
                    expected = config.get("timeout_s", default)
                    with patch.object(adapters, "monotonic", return_value=1000), \
                            patch.object(adapters, "_execute", wraps=adapters._execute) as run:
                        result = adapter.run_turn(prompt="workspace" if folder else "plain", effort=effort,
                                                  cancel_event=threading.Event(), workspace_dir=folder)
                    self.assertEqual(run.call_args.args[3], 1000 + expected)
                    if channel == "agy_cli":
                        args = json.loads(result.raw_text)[0]
                        self.assertEqual(args[args.index("--print-timeout") + 1], f"{expected}s")

    def test_workspace_cli_reads_source_with_private_temp_and_guard_flags(self):
        workspace = self.root / "工程" / "源码"
        workspace.mkdir(parents=True)
        source = workspace / "source.py"
        source.write_text("x = 42")
        timestamp = source.stat().st_mtime_ns
        for channel in ("codex_cli", "agy_cli"):
            with self.subTest(channel=channel):
                adapter = get_adapter(channel, self.root, {})
                result = adapter.run_turn(prompt="workspace", effort="balanced", cancel_event=threading.Event(),
                                          workspace_dir=workspace)
                data = json.loads(result.raw_text)
                args = data[0]
                if channel == "codex_cli":
                    self.assertEqual(Path(args[args.index("-C") + 1]), workspace)
                    self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
                    for flag in ("--ephemeral", "--skip-git-repo-check"):
                        self.assertIn(flag, args)
                    self.assertFalse(Path(args[args.index("-o") + 1]).parent.exists())
                else:
                    self.assertEqual(Path(data[3]), workspace)
                    self.assertIn("--disable-slash-commands", args)
                    self.assertEqual(json.loads(args[args.index("--settings") + 1]), AGY_SETTINGS)
                    self.assertNotIn("--mode", args)
                self.assertEqual(list(workspace.parent.rglob("*")), [workspace, source])
                self.assertEqual((source.read_text(), source.stat().st_mtime_ns), ("x = 42", timestamp))
                self.assertFalse(list(adapter.directory.glob("rt-*-turn-*")))

    def test_workspace_containing_temp_root_cannot_start_a_probe_or_turn(self):
        for path in (self.root, self.adapter.directory):
            with self.subTest(path=path), self.assertRaisesRegex(HubError, "数据目录"):
                self.adapter.run_turn(prompt="workspace", effort="fast", cancel_event=threading.Event(),
                                      workspace_dir=path)
        self.assertFalse((self.root / "probes").exists())

    def test_workspace_rechecked_if_directory_replaced_by_junction(self):
        workspace = self.root / "源码"
        workspace.mkdir()
        path = str(workspace)
        workspace.rmdir()
        target = self.root / "外部"
        target.mkdir()
        _winapi.CreateJunction(str(target), path)
        self.addCleanup(workspace.rmdir)
        for channel in ("agy_cli", "codex_cli"):
            with self.subTest(channel=channel), self.assertRaisesRegex(HubError, "工作区"):
                get_adapter(channel, self.root, {}).run_turn(prompt="workspace", effort="deep",
                    cancel_event=threading.Event(), workspace_dir=path)

    def test_discovery_precedence_and_unsupported_adapter(self):
        self.adapter = CodexCliAdapter(self.normal_paths())
        other = self.root / "other.exe"
        other.touch()
        self.assertEqual(CodexCliAdapter(self.adapter.runtime, explicit_bin=str(other)).discover_binary(), str(other))
        path_exe = self.root / "codex.exe"
        path_exe.touch()
        with patch("memhub.history_sources.test_host", return_value=None), \
                patch("os.get_exec_path", return_value=[str(self.root)]):
            self.assertEqual(self.adapter.discover_binary(), str(self.fake))
            del os.environ["CODEX_BIN"]
            self.assertEqual(self.adapter.discover_binary(), str(path_exe))
        binary = self.root / "app/resources/codex.exe"
        binary.parent.mkdir(parents=True)
        binary.touch()
        with patch("memhub.history_sources.test_host", return_value=None), patch("os.get_exec_path", return_value=[]), \
                patch("memhub.roundtable.adapters._execute") as probe:
            probe.return_value = (0, str(self.root) + "\n", "")
            self.assertEqual(self.adapter.discover_binary(), str(binary))
            self.assertIn("Get-AppxPackage OpenAI.Codex", probe.call_args.args[0][-1])
        with self.assertRaises(HubError):
            get_adapter("openai_compat", self.root, {})

    def test_missing_capability_refuses_turn(self):
        self.assertIn("--disable", self.adapter.required)
        (self.root / "help").write_text(HELP.replace("--sandbox", "--sandbox-other"))
        info = self.adapter.probe_capabilities(str(self.fake))
        self.assertFalse(info["ok"])
        self.assertIn("--sandbox", info["missing"])
        with self.assertRaisesRegex(HubError, "--sandbox"):
            self.turn("禁止运行")

    def test_patrol_models_use_distinct_ephemeral_turns(self):
        adapter = CodexCliAdapter(self.root, readonly_mcps=(), models={"fast": "lite", "deep": "strong"})
        for effort, model in (("fast", "lite"), ("deep", "strong")):
            reply = adapter.run_turn(prompt="模拟整理", effort=effort, cancel_event=threading.Event())
            args, text = json.loads(reply.raw_text)
            self.assertEqual(text, "模拟整理")
            self.assertIn("--ephemeral", args)
            self.assertIn('model="' + model + '"', args)
            self.assertIn("read-only", args)

    def test_prompt_via_stdin_flags_cache_cleanup(self):
        prompt = "<<<RT_PROMPT>>>\n中文🧪\n" * 5000
        answer = self.turn(prompt)
        args, text = json.loads(answer.raw_text)
        self.assertEqual(text, prompt)
        self.assertEqual(args[0], "exec")
        self.assertEqual(args[-1], "-")
        for flag in ("--ephemeral", "--skip-git-repo-check"):
            self.assertIn(flag, args)
        self.assertNotIn("--ignore-user-config", args)
        self.assertNotIn("--ignore-rules", args)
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
