"""CLI 和管理台入口在独立数据根目录进行端到端检查。"""

import http.client
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import tomllib
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from memhub import launcher
from memhub.config import runtime
from memhub.models import HubError
from memhub.web import make_server
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment


class CLITests(HubCase):
    def cli(self, *args, error=None):
        proc = subprocess.run(
            [PYTHON, *FLAGS, ENTRY, "--root", self.root, *map(str, args), "--json"],
            cwd=ROOT, env=environment(self.root), capture_output=True, encoding="utf-8", timeout=15,
        )
        if error:
            self.assertEqual(proc.returncode, 2, proc)
            self.assertEqual(proc.stdout, "")
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], error)
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_init_and_tools(self):
        self.root /= "全新项目"
        info = self.cli("init")
        self.assertTrue(Path(info["database"]).is_relative_to(self.root))
        self.assertTrue(Path(info["database"]).is_file())
        diagnosis = self.cli("doctor")
        self.assertTrue(diagnosis["ok"], diagnosis)
        self.assertEqual(Path(diagnosis["executable"]), PYTHON)
        first = self.cli("record", "--scope", "工程", "--kind", "decision", "--slot", "目录",
                         "--title", "部署", "--body", "多行\n脚本 🐉", "--tag", "中文",
                         "--actor", "A", "--request-id", "cli-1")
        self.assertEqual(first["sync_status"], "synced")
        args = ("supersede", "--mid", first["mid"], "--expected-vid", first["vid"],
                "--body", "新正文", "--actor", "B", "--reason", "变更")
        latest = self.cli(*args)
        self.cli(*args, error="VERSION_CONFLICT")
        task = ("handoff", "--scope", "工程", "--task", "Daily Build", "--title", "交接")
        start = self.cli(*task, "--body", "开始")
        end = self.cli(*task, "--expected-vid", start["vid"], "--body", "完成")
        self.assertEqual((end["mid"], end["rev"]), (start["mid"], 2))
        self.assertEqual(self.cli("rebuild-index")["indexed"], 2)
        found = self.cli("recall", "--scope", "工程", "--query", "新正文", "--kind", "decision",
                         "--tag", "中文", "--budget-mode", "estimated_tokens", "--token-budget", 512)
        self.assertEqual([r["vid"] for r in found["items"]], [latest["vid"]])
        self.assertLessEqual(found["used_budget"], 512)
        chain = self.cli("timeline", "--mid", first["mid"])["items"]
        self.assertEqual([r["actor"] for r in chain], ["B", "A"])
        self.assertEqual(chain[-1]["body"], "多行\n脚本 🐉")
        stream = self.cli("timeline", "--scope", "工程", "--kind", "handoff", "--limit", 1)
        self.assertEqual(stream["items"][0]["slot"], "task:daily-build")
        self.assertTrue(self.cli("verify")["ok"])

    def test_cold_readonly_commands_leave_no_state_or_sidecars(self):
        self.hub.record("工程", "fact", "标题", "原文")
        self.hub.db.initialize()  # 关闭最后一个写连接，收回此前发布视图时的空边车。
        path, = (self.root / "views").glob("*/*/*.md")
        path.write_bytes(path.read_bytes().replace("原文".encode(), b"manual"))
        for file in (self.hub.local_state.path, *self.hub.db.directory.glob("*.lock")):
            file.unlink()

        def snapshot():
            return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.root.rglob("*")}

        before = snapshot()
        self.assertFalse(any(p.name.endswith(("-wal", "-shm", ".lock")) for p in before))
        for args in (("recall", "--scope", "工程"), ("timeline", "--scope", "工程"), ("meta",),
                     ("conflicts", "list"), ("verify",), ("sync", "--check", "--workspace-path", self.root),
                     ("scope", "merge", "工程", "新", "--dry-run"), ("cloud", "status")):
            with self.subTest(args=args):
                result = self.cli(*args, error="INVALID_STATE" if args[0] == "cloud" else None)
                if args[0] == "sync":
                    self.assertEqual(result["imported"], 1)
                self.assertEqual(snapshot(), before)

    def test_sync_and_conflicts(self):
        for use in ("db", "file"):
            with self.subTest(use=use):
                first = self.hub.record("工程", "fact", "测试", "原内容")
                mid = first["mid"]
                path, = (self.root / "views").glob(f"*/*/{mid}.md")
                path.write_bytes(path.read_bytes().replace("原内容".encode(), b"file"))
                self.hub.supersede(mid, first["vid"], body="db", sync=False)
                preview = self.cli("sync", "--check")
                self.assertEqual((preview["new_conflicts"], preview["conflicts"]), (1, 0))
                self.assertEqual(self.cli("sync", "--apply")["conflicts"], 1)
                conflict, = self.cli("conflicts", "list")["items"]
                self.assertEqual(conflict["mid"], mid)
                self.cli("conflicts", "resolve", conflict["id"], "--use", use)
                self.assertEqual(self.hub.conflicts()["items"], [])
                self.assertEqual(self.hub.timeline(mid=mid)["items"][0]["body"], use)
                self.assertIn(f"\n{use}\n", path.read_text("utf-8"))

    def test_config_generate(self):
        ag = runtime(self.root).integration_output / "antigravity.json"
        codex = ag.with_name("codex.toml")
        result = self.cli("config", "generate")
        self.assertCountEqual([Path(s) for s in result["files"]], [ag, codex])
        (name, server), = json.loads(ag.read_text("utf-8"))["mcpServers"].items()
        self.assertEqual(name, "capricornus_memobridge")
        self.assertEqual(server["command"], PYTHON.drive.lower() + str(PYTHON)[2:])
        prefix = [*FLAGS, ENTRY.drive.lower() + str(ENTRY)[2:], "--root", str(self.root), "--isolated",
                  "mcp", "--agent"]
        self.assertEqual(server["args"], [*prefix, "antigravity", "--host-platform", "antigravity",
                                          "--host-surface", "desktop"])
        codex_servers = tomllib.loads(codex.read_text("utf-8"))["mcp_servers"]
        self.assertEqual(codex_servers, {"capricornus_memobridge": dict(server, args=[*prefix, "codex"])})

    def test_json_parse_errors(self):
        for args in (("unknown",), ("record", "--scope", "甲"),
                     ("timeline", "--scope", "甲", "--limit", "bad"),
                     ("sync", "--apply", "--check"), ("mcp", "--agent")):
            with self.subTest(args=args):
                self.cli(*args, error="INVALID_ARGUMENT")
        proc = subprocess.run([PYTHON, *FLAGS, ENTRY, "--json", "--unknown"],
                              cwd=ROOT, env=environment(self.root), capture_output=True,
                              encoding="utf-8", timeout=10)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stderr)["error"]["code"], "INVALID_ARGUMENT")


def request(url, *, method="GET", target=None, headers=None, body=None, timeout=5):
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    try:
        target = target or "/?" + parts.query
        if isinstance(headers, list):
            # 手动发头，保留重复项、缺失项及原始 Content-Length。
            conn.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
            for name, value in headers:
                conn.putheader(name, value)
            conn.endheaders(body)
        else:
            conn.request(method, target, body=body, headers=headers or {})
        with conn.getresponse() as response:
            return response.status, response.headers, response.read()
    finally:
        conn.close()


def start_server(case, **options):
    httpd = case.enterContext(make_server(case.hub, **options))
    ready = threading.Event()
    errors = []
    # 首次轮询后才可安全调用 shutdown；初始化异常时循环根本没有开始。
    httpd.service_actions = ready.set

    def run():
        try:
            httpd.serve_forever(0.02)
        except BaseException as exc:
            errors.append(exc)
        finally:
            ready.set()

    def stop():
        if thread.is_alive():
            httpd.shutdown()
        thread.join(2)
        case.assertFalse(thread.is_alive(), "管理台线程没有退出")
        if errors:
            raise errors[0]

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    case.assertTrue(ready.wait(5), "管理台启动超时")
    if errors:
        raise errors[0]
    case.assertTrue(thread.is_alive(), "管理台在就绪前退出")
    case.addCleanup(stop)
    return httpd, thread


class WebTests(HubCase):
    def test_picker_child_protocol_and_exclusion(self):
        path = self.root / "中文-MyWork"
        path.mkdir()
        title = '选择 "工作区"'
        run = subprocess.run
        # 在真实隔离子进程执行选择器脚本，只替换 Tk，避免创建任何桌面窗口。
        fake_tk = """
import os, sys, types
from unittest.mock import Mock
window = Mock()
def askdirectory(*, parent, initialdir, title, mustexist):
    assert parent is window and mustexist
    assert initialdir == os.getcwd() and title == '选择 "工作区"'
    window.withdraw.assert_called_once_with()
    window.attributes.assert_called_once_with('-topmost', True)
    window.update.assert_called_once_with()
    return os.environ['PICK']
sys.modules['tkinter'] = types.SimpleNamespace(Tk=lambda: window, filedialog=types.SimpleNamespace(
    askdirectory=askdirectory))
"""

        def child(args, **kwargs):
            self.assertEqual(args[:-1], [str(PYTHON), *FLAGS, "-c"])
            self.assertEqual(kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
            self.assertEqual(json.loads(kwargs["input"]), dict(title=title, initial_dir=str(self.root)))
            self.assertNotIn(title, args[-1])
            with self.assertRaises(HubError) as busy:
                launcher.pick_directory()
            self.assertEqual(busy.exception.code, "CONFLICT")
            args[-1] = fake_tk + args[-1] + "\nwindow.destroy.assert_called_once_with()"
            return run(args, cwd=self.root, env=dict(environment(self.root), PICK=os.path.normcase(path)),
                       timeout=10, **kwargs)

        with patch("memhub.launcher.subprocess.run", side_effect=child):
            self.assertEqual(launcher.pick_directory(initial_dir=str(self.root), title=title), str(path))
        with patch("memhub.launcher.subprocess.run", side_effect=[OSError(), subprocess.CompletedProcess(
                [], 0, '{"path":null}')]):
            with self.assertRaises(HubError):
                launcher.pick_directory()
            self.assertIsNone(launcher.pick_directory())

    def test_cli_web_and_random_token(self):
        # stderr 上报告真实解释器的 PID，不能仅终止 venv 启动器。
        bootstrap = (
            "import ctypes,os,sys,runpy; print(os.getpid(),file=sys.stderr,flush=True); "
            "ctypes.windll.shell32.SHGetFolderPathW=lambda *args: 1; "
            "sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name='__main__')"
        )
        with subprocess.Popen(
            [PYTHON, *FLAGS, "-c", bootstrap, ENTRY, "--root", self.root, "web", "--port", "0"],
            cwd=ROOT, env=environment(self.root), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, encoding="utf-8",
        ) as proc:
            pid = int(proc.stderr.readline())
            guard = threading.Timer(15, os.kill, args=(pid, signal.SIGTERM))
            guard.start()
            try:
                url = proc.stdout.readline().strip()
                parts = urlsplit(url)
                self.assertEqual((parts.scheme, parts.hostname, parts.path), ("http", "127.0.0.1", "/"))
                self.assertGreater(parts.port, 0)
                token, = parse_qs(parts.query)["token"]
                status, headers, _ = request(url)
                self.assertEqual((status, headers["Location"]), (303, "/"))
                cookie = headers["Set-Cookie"].split(";", 1)[0]
                status, _, page = request(url, target="/", headers={"Cookie": cookie})
                self.assertEqual(status, 200)
                self.assertIn(b'data-app-mode="false"', page)
                status, _, error = request(url, target="/api/inbox/scan", headers={"Cookie": cookie})
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(error)["error"]["code"], "FORBIDDEN")
                with make_server(self.hub) as other:
                    self.assertNotEqual(token, other.token)
                    self.assertEqual(other.server_address[0], "127.0.0.1")
            finally:
                guard.cancel()
                if proc.poll() is None:
                    os.kill(pid, signal.SIGTERM)
                proc.wait(timeout=5)
            self.assertNotIn(token, proc.stderr.read())

    def test_launch_cookie_and_offline_page(self):
        server, _ = start_server(self)
        self.assertEqual(len({server.token, server.session_token, server.csrf_token}), 3)
        self.assertEqual(server.cookie_name, f"memhub_session_{server.server_port}")
        for options in (
            {"target": "/"}, {"target": "/?token=wrong"}, {"target": "/?token=%E8%AF%95"},
            {"headers": {"Host": "localhost:1234"}}, {"headers": {"Origin": "null"}},
            {"headers": {"Origin": "http://attacker.invalid"}},
        ):
            with self.subTest(options=options):
                self.assertEqual(request(server.url, **options)[0], 403)
        self.assertEqual(request(server.url + "&token=second")[0], 400)
        self.assertEqual(request(server.url + "&query=%FF")[0], 400)

        status, headers, _ = request(server.url)
        self.assertEqual((status, headers["Location"]), (303, "/"))
        cookie, *attributes = headers["Set-Cookie"].split("; ")
        self.assertEqual(cookie, f"{server.cookie_name}={server.session_token}")
        self.assertCountEqual(attributes, ["HttpOnly", "SameSite=Strict", "Path=/"])
        self.hub.record("测试", "fact", "<script>恶意标题</script>", "私密正文", sync=False)
        auth = {"Cookie": cookie}
        status, headers, body = request(server.url, target="/", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "text/html")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertCountEqual([s.strip() for s in headers["Content-Security-Policy"].split(";") if s],
                              ["default-src 'self'", "script-src 'self'", "style-src 'self'",
                               "img-src 'self' data:", "connect-src 'self'", "base-uri 'none'",
                               "form-action 'self'", "frame-ancestors 'none'"])
        page = body.decode("utf-8")
        ids = re.findall(r'\bid="([^"]+)"', page)
        self.assertEqual(len(ids), len(set(ids)), "导航目标与图标 ID 不能重复")
        for value in (server.token, server.session_token, server.csrf_token, "恶意标题", "私密正文"):
            self.assertNotIn(value, page)
        self.assertNotRegex(page, r"(?i)<script(?![^>]*\bsrc=)|\son\w+\s*=|<style\b|(?:src|href)=.https?://")
        for name in ("app.css", "app.js", "icon.ico"):
            path = "/assets/" + name
            self.assertIn(path, page)
            status, headers, asset = request(server.url, target=path, headers=auth)
            self.assertEqual(status, 200)
            self.assertEqual(asset, (ROOT / "memhub/web_assets" / name).read_bytes())
            if name == "app.js":
                script = asset.decode("utf-8")
                self.assertNotRegex(script, r"innerHTML|outerHTML|insertAdjacentHTML|\b(?:alert|confirm)\s*\(")
                self.assertIn("/api/lifecycle", script)
        for target in ("/assets/index.html", "/assets/other.js", "/assets/../web.py",
                       "/assets/%2e%2e%2fweb.py", "/assets/app.js.bak"):
            self.assertEqual(request(server.url, target=target, headers=auth)[0], 404)
