"""CLI 和本机只读审阅页在独立数据根目录进行端到端检查。"""

import html
import http.client
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import threading
import tomllib
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from memhub.service import Service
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
        ag = self.root / "integrations" / "antigravity.json"
        codex = ag.with_name("codex.toml")
        result = self.cli("config", "generate")
        self.assertCountEqual([Path(s) for s in result["files"]], [ag, codex])
        server = json.loads(ag.read_text("utf-8"))["mcpServers"]["memhub"]
        self.assertEqual(server["command"], PYTHON.drive.lower() + str(PYTHON)[2:])
        prefix = [*FLAGS, ENTRY.drive.lower() + str(ENTRY)[2:], "mcp", "--agent"]
        self.assertEqual(server["args"], [*prefix, "antigravity"])
        codex_server = tomllib.loads(codex.read_text("utf-8"))["mcp_servers"]["memhub"]
        self.assertEqual(codex_server, dict(server, args=[*prefix, "codex"]))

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


def request(url, *, method="GET", target=None, headers=None):
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    try:
        conn.request(method, target or "/?" + parts.query, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.headers, response.read().decode("utf-8")
    finally:
        conn.close()


class WebTests(HubCase):
    def test_cli_web_and_random_token(self):
        # stderr 上报告真实解释器的 PID，不能仅终止 venv 启动器。
        bootstrap = (
            "import os,sys,runpy; print(os.getpid(),file=sys.stderr,flush=True); "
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
                self.assertEqual(request(url)[0], 200)
                with make_server(self.hub) as other:
                    self.assertNotEqual(token, other.token)
                    self.assertEqual(other.server_address[0], "127.0.0.1")
            finally:
                guard.cancel()
                if proc.poll() is None:
                    os.kill(pid, signal.SIGTERM)
                proc.wait(timeout=5)

    def server(self):
        httpd = self.enterContext(make_server(Service(self.root, initialize=False)))
        thread = threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(httpd.shutdown)
        return httpd.url

    def test_auth_host_origin_and_no_write_routes(self):
        url = self.server()
        for options in (
            {"target": "/"}, {"target": "/?token=wrong"}, {"target": "/?token=%E8%AF%95"},
            {"headers": {"Host": "localhost:1234"}}, {"headers": {"Origin": "null"}},
            {"headers": {"Origin": "http://attacker.invalid"}},
        ):
            with self.subTest(options=options):
                self.assertEqual(request(url, **options)[0], 403)
        self.assertEqual(request(url + "&token=second")[0], 400)
        self.assertEqual(request(url + "&query=%FF")[0], 400)
        self.assertEqual(request(url, target="/record?" + urlsplit(url).query)[0], 400)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertIn(request(url, method=method)[0], (405, 501))
        self.assertEqual(self.hub.verify()["versions"], 0)

    def test_search_diff_xss_and_readonly_handles(self):
        scope = '项目 "甲" & 乙'
        title = "<script>alert('x')</script>"
        body = '<img src=x onerror="alert(1)">'
        first = self.hub.record(scope, "fact", title, "旧正文")
        mid = first["mid"]
        path, = (self.root / "views").glob(f"*/*/{mid}.md")
        path.write_bytes(path.read_bytes().replace("旧正文".encode(), b"human"))
        latest = self.hub.supersede(mid, first["vid"], body="新正文\n" + body, reason=title)
        self.assertEqual(latest["sync_status"], "pending")
        self.hub.record(scope, "pitfall", "类型排除", "新正文")
        self.hub.record("其他", "fact", "作用域排除", "新正文")
        self.hub.record(scope, "fact", "关键词排除", "苹果")
        url = self.server()
        search = url + "&" + urlencode(dict(scope=scope, kind="fact", query="新正文"))
        origin = "http://" + urlsplit(url).netloc
        # 记录本次 HTTP 请求实际打开的全部连接，不模拟 SQL 或结果。
        with patch("memhub.db.sqlite3.connect", wraps=sqlite3.connect) as connect:
            status, headers, page = request(search, headers={"Origin": origin})
            self.assertEqual(status, 200)
            self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn("冲突 1", page)
            self.assertIn("待同步 1", page)
            self.assertIn("md_conflict", page)
            self.assertIn("md_outbox", page)
            self.assertNotIn("排除", page)
            self.assertNotIn("旧正文", page)
            status, _, history = request(search + "&mid=" + mid)
            self.assertEqual(status, 200)
            self.assertIn("版本时间线", history)
            self.assertIn(f"--- v{first['vid']}\n+++ v{latest['vid']}", history)
            self.assertIn("-旧正文\n+新正文", history)
            for text in (page, history):
                for unsafe in (title, body, scope):
                    self.assertNotIn(unsafe, text)
                    self.assertIn(html.escape(unsafe), text)
                self.assertNotIn("<script", text)
                self.assertNotIn("<link", text)
            self.assertGreaterEqual(connect.call_count, 2)
            for call in connect.call_args_list:
                self.assertTrue(call.kwargs["uri"])
                self.assertEqual(call.args[0], self.hub.db.path.as_uri() + "?mode=ro")
        with self.hub.db.read() as conn:
            conn.execute("PRAGMA query_only=OFF")
            with self.assertRaises(sqlite3.OperationalError) as denied:
                conn.execute("DELETE FROM request_log WHERE 0")
            self.assertEqual(denied.exception.sqlite_errorcode, sqlite3.SQLITE_READONLY)
        self.assertEqual(self.hub.verify()["versions"], 5)
