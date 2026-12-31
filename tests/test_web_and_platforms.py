"""管理台后端、平台片段及 Windows 启动器，所有写操作只在隔离根执行。"""
import base64
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import threading
import tomllib
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode, urlsplit

from memhub import cli, launcher, platforms, sync, web
from memhub.config import runtime
from memhub.models import HubError
from memhub.search import browse
from memhub.service import Service
from memhub.sync import parse_conflict_snapshot
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment, isolated
from tests.test_interfaces import request, start_server


class BrowseTests(HubCase):
    def test_scopes_expiry_and_full_fields(self):
        body = "正文" * 13000 + "尾部"
        first = self.hub.record("__all__", "fact", "needle", body, actor="甲",
                                reason="验证长文本", tags=["测试"], sync=False)
        self.hub.record("项目", "pitfall", "needle", "内容", sync=False)
        self.hub.record("global", "fact", "needle", "过期", sync=False,
                        expires_at="2000-01-01T00:00:00Z")
        old = self.hub.record("项目", "fact", "needle", "旧", sync=False)
        latest = self.hub.supersede(old["mid"], old["vid"], title="其他", body="新", sync=False)
        for query, count in (("", 3), ("needle", 2)):
            with self.subTest(query=query), patch("memhub.db.sqlite3.connect",
                                                  wraps=sqlite3.connect) as connect:
                result = self.hub.browse(query=query)
                connect.assert_called_once()
                self.assertEqual(connect.call_args.args, (self.hub.db.path.as_uri() + "?mode=ro",))
                self.assertIs(connect.call_args.kwargs["uri"], True)
                self.assertIs(connect.call_args.kwargs["autocommit"], True)
                self.assertFalse(list(self.hub.db.directory.glob("hub.sqlite3-*")))
                self.assertEqual(result["total_matched"], count)
                self.assertEqual({r["scope"] for r in result["items"]}, {"项目", "__all__"})
                row, = self.hub.browse(query=query, scope="__all__")["items"]
                self.assertEqual(row["vid"], first["vid"])
                self.assertEqual((row["body"], row["actor"], row["reason"], row["tags"]),
                                 (body, "甲", "验证长文本", ["测试"]))
                self.assertEqual(self.hub.browse(query=query, scope="global")["items"], [])
                expired, = self.hub.browse(query=query, scope="global", include_expired=True)["items"]
                self.assertEqual(expired["body"], "过期")
                self.assertEqual(self.hub.browse(query=query, include_expired=True,
                                                 limit=1)["total_matched"], count + 1)
        self.assertEqual(self.hub.browse(limit=1)["items"][0]["vid"], latest["vid"])
        hit, = self.hub.browse(query="needle", kinds=["pitfall"])["items"]
        self.assertEqual(hit["scope"], "项目")
        with self.hub.db.read() as conn:
            for clock, count in (("1999-12-31T23:59:59Z", 1), ("2000-01-01T00:00:00Z", 0)):
                self.assertEqual(browse(conn, scope="global", reference_time=clock)["total_matched"],
                                 count)

    def test_unified_rrf_and_exact_total_beyond_recall_candidates(self):
        # 两路文本完全相同，V1.4 各路按跨设备稳定的版本标识打破同分。
        versions = [self.hub.record(str(i % 3), "fact", "alpha", "beta", sync=False, force=True)
                    for i in range(205)]
        result = self.hub.browse(query="alpha beta", limit=2)
        self.assertEqual(result["total_matched"], 205)
        self.assertEqual([item["vuid"] for item in result["items"]], sorted(v["vuid"] for v in versions)[:2])
        self.assertEqual(self.hub.browse(query="absent"), {"items": [], "total_matched": 0})

    def test_invalid_filters(self):
        for options in (dict(scope=" "), dict(query="a" * 513), dict(kinds=["other"]),
                        dict(limit=True), dict(limit=101), dict(include_expired=1)):
            with self.subTest(options=options), self.assertRaises(HubError) as exc:
                self.hub.browse(**options)
            self.assertEqual(exc.exception.code, "INVALID_ARGUMENT")


class ConflictTests(HubCase):
    def setUp(self):
        super().setUp()
        first = self.hub.record("测试", "fact", "标题", "original")
        self.mid = first["mid"]
        self.path, = (self.root / "views").glob("*/*/*.md")
        self.path.write_bytes(self.path.read_bytes().replace(b"original", b"file"))
        self.hub.supersede(self.mid, first["vid"], body="db", sync=False)
        self.assertEqual(self.hub.sync(check=True)["new_conflicts"], 1)
        self.assertEqual(self.hub.conflicts()["items"], [])
        self.assertEqual(self.hub.sync()["conflicts"], 1)
        self.conflict, = self.hub.conflicts()["items"]
        self.cid = self.conflict["id"]
        self.current = self.hub.timeline(mid=self.mid)["items"][0]

    def test_concurrent_commit_before_db_resolution_intent(self):
        self._check_publish_race("db")

    def test_concurrent_commit_after_human_version(self):
        self._check_publish_race("file")

    def _check_publish_race(self, use):
        original = self.path.read_bytes()
        flush = sync._flush
        other = Service(self.root, initialize=False)

        def advance(temp, data):
            flush(temp, data)
            # 此时已选定待发布版本（采用文件时已追加人工版本），尚未登记发布意图。
            current = other.timeline(mid=self.mid)["items"][0]
            self.assertEqual(current["body"], use)
            pool.submit(other.supersede, self.mid, current["vid"], body="并发更新",
                        sync=False).result(timeout=5)

        with ThreadPoolExecutor(1) as pool, patch("memhub.sync._flush", side_effect=advance):
            with self.assertRaises(HubError) as exc:
                self.hub.resolve(self.cid, use, expected_vid=self.current["vid"])
        self.assertEqual(exc.exception.code, "VERSION_CONFLICT")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(list(self.path.parent.glob("*.tmp")))
        self.assertEqual(self.hub.conflicts()["items"], [self.conflict])
        with self.hub.db.read() as conn:
            self.assertIsNone(conn.execute("SELECT * FROM md_intent").fetchone())
            pending = conn.execute("SELECT vid FROM md_outbox WHERE mid=?", (self.mid,)).fetchone()
            latest = conn.execute("SELECT vid,body FROM current_version WHERE mid=?", (self.mid,)).fetchone()
            self.assertEqual(tuple(latest), (pending[0], "并发更新"))

    def test_snapshot_requires_positive_integer_base(self):
        for base in (0, -1, True, "1", 1.5):
            with self.subTest(base=base):
                text = self.conflict["file_text"].replace(f"base={self.conflict['base_vid']}", f"base={base}")
                forged = dict(self.conflict, base_vid=base, file_text=text)
                fields, error = parse_conflict_snapshot(self.current, forged)
                self.assertIsNone(fields)
                self.assertTrue(error)

    def test_invalid_snapshots_stay_frozen(self):
        base = self.conflict["base_vid"]
        forged = self.conflict["file_text"].replace(f"base={base}", "base=None")
        for vid, text in ((None, forged), (base, None), (base, ""), (base, "base64:/w=="),
                          (base, "损坏"), (base, forged)):
            with self.subTest(vid=vid, text=text):
                with self.hub.db.write() as conn:
                    conn.execute("UPDATE md_conflict SET base_vid=?, file_text=? WHERE id=?",
                                 (vid, text, self.cid))
                conflict, = self.hub.conflicts()["items"]
                values, error = parse_conflict_snapshot(self.current, conflict)
                self.assertIsNone(values)
                self.assertTrue(error)
                with self.assertRaises(HubError) as exc:
                    self.hub.resolve(self.cid, "file")
                self.assertEqual(exc.exception.code, "INVALID_MD")
                self.assertEqual(self.hub.conflicts()["items"], [conflict])
                self.assertEqual(self.hub.timeline(mid=self.mid)["items"][0], self.current)
        self.hub.resolve(self.cid, "db", expected_vid=self.current["vid"])
        self.assertIn("\ndb\n", self.path.read_text("utf-8"))

    def test_stale_preview_and_valid_resolution(self):
        values, error = parse_conflict_snapshot(self.current, self.conflict)
        self.assertIsNone(error)
        self.assertEqual(values["body"], "file")
        old = self.current["vid"]
        new = self.hub.supersede(self.mid, old, body="更新", sync=False)
        for use in ("file", "db"):
            for vid in (True, -1, 0, "1", old):
                with self.subTest(use=use, vid=vid), self.assertRaises(HubError) as exc:
                    self.hub.resolve(self.cid, use, expected_vid=vid)
                self.assertEqual(exc.exception.code,
                                 "VERSION_CONFLICT" if vid == old else "INVALID_ARGUMENT")
        self.assertEqual(self.hub.conflicts()["items"], [self.conflict])
        self.hub.resolve(self.cid, "file", expected_vid=new["vid"])
        self.assertEqual(self.hub.conflicts()["items"], [])
        self.assertEqual(self.hub.browse()["items"][0]["body"], "file")


class IsolatedCLI(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))

    def run_cli(self, *args, error=None):
        proc = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, *args, "--json"],
                              cwd=ROOT, env=environment(self.root), capture_output=True,
                              encoding="utf-8", timeout=30)
        if error:
            self.assertEqual(proc.returncode, 2, proc)
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], error)
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def powershell(self, script, *, shell="powershell.exe", **variables):
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        proc = subprocess.run([shell, "-NoProfile", "-NonInteractive",
                               "-EncodedCommand", encoded], env=dict(environment(self.root), **variables),
                              cwd=self.root, capture_output=True, encoding="utf-8", timeout=20,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)


class UpdateCliTests(IsolatedCLI):
    def test_preflight_uses_cached_release_and_never_fetches(self):
        from memhub.version import CHANNEL, VERSION
        program = runtime(self.root).install_root
        program.mkdir()
        subprocess.run(["git", "init", "--initial-branch=main"], cwd=program, env=environment(self.root),
                       capture_output=True, check=True, timeout=10)
        self.run_cli("updates", "preflight", error="INVALID_ARGUMENT")
        state = self.root / "updates" / "state.json"
        state.parent.mkdir()
        data = dict(current=VERSION, channel=CHANNEL, enabled=False, consent=2, status="available",
                    release=dict(version="v9.9.9", source_versions=VERSION, summary="变更", risk="检查"))
        state.write_text(json.dumps(data), "utf-8")
        before = state.stat().st_mtime_ns
        report = self.run_cli("updates", "preflight")
        self.assertEqual((report["version"], report["mode"]), ("v9.9.9", "git"))
        self.assertTrue(report["guidance"])
        self.assertEqual(state.stat().st_mtime_ns, before)


class LauncherTests(IsolatedCLI):
    def test_launcher_preserves_modified_shortcut(self):
        first = Path(launcher.create_shortcut(self.root)["shortcut"])
        self.powershell("""
            [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
            $link = (New-Object -ComObject WScript.Shell).CreateShortcut($env:TEST_LINK)
            $link.Arguments = '--no-pet'
            $link.Save()
            'true'
        """, TEST_LINK=str(first))
        before = first.read_bytes()
        alternate = Path(launcher.create_shortcut(self.root)["shortcut"])
        self.assertNotEqual(first, alternate)
        self.assertEqual(before, first.read_bytes())
        self.assertEqual(launcher.create_shortcut(self.root)["shortcut"], str(alternate))

    def test_real_shortcut_and_icon(self):
        self.root /= "含 空格 ' # % 与中文"
        self.root.mkdir()
        result = self.run_cli("launcher")
        install = runtime(self.root).install_root
        link = install / "MemoBridge 管理台.lnk"
        self.assertEqual(Path(result["shortcut"]), link)
        self.assertEqual(list(install.iterdir()), [link])
        self.assertEqual(list(self.root.iterdir()), [])
        actual = self.powershell("""
            $ErrorActionPreference = 'Stop'
            [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
            $s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:TEST_LINK)
            $s | Select-Object TargetPath, Arguments, WorkingDirectory, IconLocation | ConvertTo-Json
        """, TEST_LINK=str(link))
        target = PYTHON.with_name("pythonw.exe")
        args = subprocess.list2cmdline([*FLAGS, str(ENTRY), "--root", str(self.root), "--isolated", "web", "--app"])
        self.assertEqual(Path(actual["TargetPath"]), target)
        self.assertEqual(Path(result["target"]), target)
        self.assertEqual(actual["Arguments"], args)
        self.assertEqual(result["arguments"], args)
        self.assertEqual(Path(actual["WorkingDirectory"]), install)
        icon = ROOT / "memhub" / "web_assets" / "icon.ico"
        self.assertEqual(Path(actual["IconLocation"].rsplit(",", 1)[0]), icon)
        data = icon.read_bytes()
        reserved, kind, count = struct.unpack_from("<3H", data)
        self.assertEqual((reserved, kind), (0, 1))
        self.assertGreater(count, 0)
        for i in range(count):
            size, offset = struct.unpack_from("<II", data, 6 + i * 16 + 8)
            self.assertTrue(data[offset:offset + size].startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertLessEqual(offset + size, len(data))

    def test_invalid_names_and_escape(self):
        for name in ("", ".", "..", "../a", "a\\b", "C:test", 'a"b', "a*", "a?", "a|", "a>",
                     "a<", "a.", "a ", "a\n", "a\x7f", "CON.txt", "aux", "nUl", "PRN", "com1", "lPt9.x"):
            with self.subTest(name=name), self.assertRaises(HubError) as exc:
                launcher.create_shortcut(self.root, name=name)
            self.assertEqual(exc.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(HubError):
            launcher.create_shortcut(ROOT.parent)
        self.run_cli("launcher", "--name", "..\\escape", error="INVALID_ARGUMENT")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_shortcut_script_for_explicit_root(self):
        from tests import SHARED_VENV
        script = ROOT / "创建管理台快捷方式.ps1"
        link = runtime(self.root).install_root / "MemoBridge 管理台.lnk"
        # 仅将源码脚本对缺失 .venv 的一次寻址映射到本轮解释器。仍运行原脚本和 COM。
        binding = r"""
            function Join-Path($Path, $ChildPath) {
                $full = Microsoft.PowerShell.Management\Join-Path $Path $ChildPath
                if ($full -eq $env:TEST_MISSING) { return $env:TEST_PYTHON }
                return $full
            }
        """ if SHARED_VENV else ""
        result = self.powershell(binding + """
            $ErrorActionPreference = 'Stop'
            [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
            & $env:TEST_SCRIPT -Root $env:MEMHUB_TEST_ROOT -Isolated | Out-Null
            $s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:TEST_LINK)
            $s.Arguments | ConvertTo-Json
        """, shell=shutil.which("pwsh.exe") or "powershell.exe", TEST_SCRIPT=str(script), TEST_LINK=str(link),
            TEST_MISSING=str(ROOT / ".venv/Scripts/python.exe"), TEST_PYTHON=str(PYTHON))
        self.assertEqual(result, subprocess.list2cmdline(
            [*FLAGS, str(ENTRY), "--root", str(self.root), "--isolated", "web", "--app"]))

    def test_browser_priority_and_fallback(self):
        edge = self.root / "Microsoft/Edge/Application/msedge.exe"
        chrome = self.root / "Google/Chrome/Application/chrome.exe"
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}, clear=True), \
                patch("memhub.launcher.shutil.which", return_value=None):
            self.assertIsNone(launcher.find_app_browser())
            for exe in (chrome, edge):
                exe.parent.mkdir(parents=True)
                exe.touch()
                self.assertEqual(launcher.find_app_browser(), exe)
            start = Mock(side_effect=[OSError("Edge 不可用"), None])
            fallback = Mock()
            result = launcher.open_window("http://127.0.0.1:12345/", popen=start, webbrowser_open=fallback)
            self.assertEqual([Path(c.args[0][0]) for c in start.call_args_list], [edge, chrome])
            self.assertEqual(result["browser"], str(chrome))
            fallback.assert_not_called()
        url = "http://127.0.0.1:12345/"
        start, fallback = Mock(), Mock(return_value=True)
        launcher.open_window(url, browser_finder=lambda: edge, popen=start, webbrowser_open=fallback)
        start.assert_called_once_with([str(edge), "--app=" + url, "--window-size=1220,820"])
        fallback.assert_not_called()
        start.side_effect = OSError
        for app, finder in ((True, lambda: chrome), (True, lambda: None), (False, self.fail)):
            result = launcher.open_window(url, app_mode=app, browser_finder=finder, popen=start,
                                          webbrowser_open=fallback)
            self.assertTrue(result["opened"])
            fallback.assert_called_once_with(url)
            fallback.reset_mock()

    def test_web_compatibility_and_windowless_errors(self):
        with patch("memhub.web.serve", return_value=None) as serve:
            for flags in ([], ["--open"], ["--app"]):
                self.assertEqual(cli.main(["--root", str(self.root), "web", *flags]), 0)
                hub, port = serve.call_args.args
                self.assertEqual(port, 0)
                self.assertEqual(hub.db.path.exists(), "--app" in flags)
                self.assertEqual(serve.call_args.kwargs,
                                 {"open_browser": "--open" in flags, "app_mode": "--app" in flags})
        with patch("memhub.launcher.ctypes.windll.user32.MessageBoxW") as popup:
            launcher.notify_error("标题", "消息")
            popup.assert_not_called()
            with patch("sys.stderr", None):
                self.assertEqual(cli.main(["--root", str(self.root), "web", "--port", "-1"]), 2)
            popup.assert_called_once()

    def test_web_rejects_old_and_future_schema_without_writing(self):
        for version, code in ((2, "NOT_FOUND"), (3, "NOT_FOUND"), (99, "INVALID_ARGUMENT")):
            with self.subTest(version=version):
                hub = Service(self.root / str(version))
                with hub.db.write() as conn:
                    conn.execute(f"PRAGMA user_version={version}")
                with patch.object(hub.db, "write", side_effect=AssertionError), self.assertRaises(HubError) as exc:
                    with web.make_server(hub):
                        self.fail("不兼容的数据库不能启动管理台")
                self.assertEqual(exc.exception.code, code)
                if version < 4:
                    self.assertIn("init", str(exc.exception))
                with hub.db.inspect_schema() as conn:
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], version)

    def test_web_startup_requires_initialized_database(self):
        hub = Service(self.root, initialize=False)
        with patch("memhub.db.sqlite3.connect", wraps=sqlite3.connect) as connect:
            for empty_file in (False, True):
                if empty_file:
                    hub.db.directory.mkdir()
                    hub.db.path.touch()
                with self.assertRaises(HubError) as exc:
                    with web.make_server(hub):
                        self.fail("未初始化数据库不能启动服务")
                self.assertEqual(exc.exception.code, "NOT_FOUND")
                self.assertEqual(hub.db.path.exists(), empty_file)
            self.assertTrue(connect.called)
            for call in connect.call_args_list:
                self.assertEqual(call.args[0], hub.db.path.as_uri() + "?mode=ro")
                self.assertTrue(call.kwargs["uri"])


class PlatformTests(IsolatedCLI):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "integrations"
        self.registry = self.directory / "platforms.json"
        self.output = runtime(self.root).integration_output

    def test_generate_refuses_partial_batch_on_manual_edit(self):
        self.output.mkdir(parents=True)
        edited = self.output / "codex.toml"
        edited.write_bytes(b"manual")
        self.run_cli("config", "generate", error="CONFLICT")
        self.assertEqual(edited.read_bytes(), b"manual")
        self.assertFalse((self.output / "antigravity.json").exists())
        self.assertFalse((self.directory / "codex.toml").exists())

    def test_rollback_disables_only_unchanged_files_published_by_this_batch(self):
        batch = "312ad776-3ced-4ea2-b24e-55cb91eedfd8"
        existing = Path(platforms.export_platform("codex", root=self.root)["path"])
        for key in ("edited", "replaced"):
            platforms.save_platform(dict(id=key, name=key), root=self.root)
        created = {}

        def register(name, proof):
            self.assertFalse((self.output / name).exists())
            created[name] = proof

        platforms.generate_configs(self.root, all_platforms=True, on_create=register)
        self.assertCountEqual(created, ["antigravity.json", "edited.json", "replaced.json"])
        edited = self.output / "edited.json"
        edited.write_bytes(b"manual")
        replaced = self.output / "replaced.json"
        saved = replaced.rename(self.output / "kept")
        replaced.write_bytes(saved.read_bytes())
        original = self.output / "antigravity.json"
        expected = original.read_bytes()
        self.assertEqual(platforms.rollback_generated(self.root, batch, created), [original.name])
        self.assertFalse(original.exists())
        self.assertEqual((self.output / f".{batch}.{original.name}.disabled").read_bytes(), expected)
        self.assertEqual(platforms.rollback_generated(self.root, batch, created), [])
        self.assertTrue(existing.exists())
        self.assertEqual(edited.read_bytes(), b"manual")
        self.assertEqual(replaced.read_bytes(), saved.read_bytes())

    def test_normal_install_keeps_registration_outside_program(self):
        install = self.root / "程序"
        local = self.root / "模拟用户"
        user = local / "MemHub"
        old = install / "integrations" / "codex.toml"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"preserve legacy value")
        with patch.dict(os.environ, LOCALAPPDATA=str(local)), patch("memhub.config.ROOT", install):
            os.environ.pop("MEMHUB_TEST_HOST")
            platforms.save_platform(dict(id="demo", name="示例"))
            files = list(map(Path, platforms.generate_configs(all_platforms=True)["files"]))
            link = launcher.create_shortcut()
        self.assertEqual(Path(link["shortcut"]), install / "MemoBridge 管理台.lnk")
        self.assertEqual(link["arguments"], subprocess.list2cmdline(
            [*FLAGS, str(ENTRY), "--root", str(user), "web", "--app"]))
        self.assertEqual(old.read_bytes(), b"preserve legacy value")
        self.assertEqual({p.parent for p in files}, {install / "integrations" / "generated"})
        self.assertFalse((old.parent / "platforms.json").exists())
        self.assertTrue((user / "integrations" / "platforms.json").is_file())
        demo, = [f for f in files if f.name == "demo.json"]
        args = json.loads(demo.read_bytes())["mcpServers"]["capricornus_memobridge"]["args"]
        self.assertEqual(args[5:], ["--root", str(user), "mcp", "--agent", "demo"])

    def test_reject_redirected_registry_output_and_launcher(self):
        import _winapi

        target = self.root / "诱饵"
        target.mkdir()
        cases = (
            (self.directory, lambda: platforms.save_platform(dict(id="demo", name="示例"), root=self.root)),
            (runtime(self.root).install_root, lambda: launcher.create_shortcut(self.root)),
            (self.output, lambda: platforms.generate_configs(self.root)),
        )
        for link, generate in cases:
            with self.subTest(link=link):
                link.parent.mkdir(parents=True, exist_ok=True)
                _winapi.CreateJunction(str(target), str(link))
                try:
                    with self.assertRaises(HubError):
                        generate()
                    self.assertEqual(list(target.iterdir()), [])
                finally:
                    link.rmdir()

    def test_two_user_roots_cannot_overwrite_shared_output(self):
        gate = threading.Barrier(2)
        users = [self.root / "甲", self.root / "乙"]

        def write(user):
            gate.wait(5)
            try:
                platforms.generate_configs(user)
                return True
            except HubError as exc:
                self.assertEqual(exc.code, "CONFLICT")
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(write, users))
        self.assertCountEqual(results, [True, False])
        for user, success in zip(users, results):
            cards = platforms.list_platforms(user)
            self.assertEqual([c["exported"]["exists"] for c in cards], [success, success])
        codex = self.output / "codex.toml"
        unchanged = codex.stat().st_mtime_ns
        platforms.generate_configs(users[results.index(True)])
        self.assertEqual(codex.stat().st_mtime_ns, unchanged)

    def test_lock_free_read_and_previews(self):
        with patch("memhub.platforms.file_lock", side_effect=AssertionError):
            cards = platforms.list_platforms(self.root)
            self.assertFalse(self.directory.exists())
            self.assertEqual([c["id"] for c in cards], ["antigravity", "codex"])
            for card in cards:
                self.assertEqual(card["category"], "builtin")
                self.assertIn(".memhub/ACTIVE_BRIEF.md", card["rules_template"])
                self.assertNotIn(".memhub.json", card["rules_template"])
                self.assertTrue(card["builtin"])
                self.assertFalse(card["customized"])
                self.assertFalse(card["exported"]["exists"])
                self.assertEqual(tuple(card["previews"]), platforms.FORMATS)
            self.directory.mkdir()
            self.registry.write_text('{"overrides":{"dsh":{"agent":"other"}}}', encoding="utf-8")
            before = self.registry.stat()
            dsh = platforms.list_platforms(self.root)[2]
            self.assertEqual(dsh["agent"], "other")
            self.assertFalse(dsh["builtin"])
            self.assertFalse(dsh["customized"])
            self.assertEqual(list(self.directory.iterdir()), [self.registry])
            self.assertEqual(self.registry.stat().st_mtime_ns, before.st_mtime_ns)

    def test_retired_overrides_migrate_only_on_save(self):
        self.directory.mkdir()
        raw = b'{"overrides":{"codex":{"format":"cli"},"dsh":{"agent":"other"},"workbuddy":{"notes":"hi"}}}'
        self.registry.write_bytes(raw)
        items = platforms._read(self.root)
        expected = [
            dict(id="dsh", name="DSH", agent="other", format="mcp_json", server_name="memhub",
                 category="custom", notes="预留接入槽位，可切换模板或按平台要求适配。"),
            dict(id="workbuddy", name="WorkBuddy", agent="workbuddy", format="mcp_json",
                 server_name="memhub", category="custom", notes="hi"),
        ]
        self.assertEqual([items["dsh"], items["workbuddy"]], expected)
        self.assertEqual(self.registry.read_bytes(), raw)
        platforms.save_platform(dict(id="codex", name="编辑"), root=self.root)
        saved = json.loads(self.registry.read_bytes())
        self.assertEqual(saved["overrides"], {"codex": {"format": "cli", "name": "编辑"}})
        self.assertEqual(saved["custom"], expected)
        platforms.delete_platform("workbuddy", root=self.root)
        self.assertNotIn("workbuddy", platforms._read(self.root))

    def test_registry_rejects_unknown_keys_and_collisions_before_saving(self):
        self.directory.mkdir()
        for raw in (b'{"other":{}}', b'{"overrides":{"unknown":{}}}',
                    b'{"overrides":{"dsh":{"extra":1}}}', b'{"overrides":{"workbuddy":{"id":"other"}}}',
                    b'{"overrides":{"dsh":{},"dsh":{"name":"second"}}}',
                    b'{"custom":[{"id":"demo","name":"Demo","extra":1}]}',
                    b'{"custom":[{"id":"codex","name":"other"}]}',
                    b'{"custom":[{"id":"x","name":"A"},{"id":"x","name":"B"}]}',
                    b'{"overrides":{"dsh":{}},"custom":[{"id":"dsh","name":"other"}]}'):
            with self.subTest(raw=raw):
                self.registry.write_bytes(raw)
                with self.assertRaises(HubError) as caught:
                    platforms.save_platform(dict(id="codex", name="编辑"), root=self.root)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
                self.assertEqual(self.registry.read_bytes(), raw)

    def test_templates_and_literal_powershell(self):
        root = self.root / "中文 '‘’‚‛ $x"
        agent = "a'b‘c’d‚e‛f;$x"
        card = platforms.save_platform(dict(id="demo", name="示例", server_name="other",
                                            agent=agent, format="cli"), root=root)
        previews = card["previews"]
        json_server = json.loads(previews["mcp_json"])["mcpServers"]["other"]
        toml_server = tomllib.loads(previews["mcp_toml"])["mcp_servers"]["other"]
        self.assertEqual(json_server, toml_server)
        self.assertEqual(json_server["command"], PYTHON.drive.lower() + str(PYTHON)[2:])
        args = json_server["args"]
        self.assertEqual(args[:5], [*FLAGS, ENTRY.drive.lower() + str(ENTRY)[2:]])
        self.assertEqual(args[5], "--root")
        self.assertEqual(Path(args[6]), root)
        self.assertEqual(args[7:], ["--isolated", "mcp", "--agent", agent])
        ps = previews["cli"]
        self.assertIn("a''b‘‘c’’d‚‚e‛‛f;$x", ps)
        for command in ("record", "handoff", "sync", "recall"):
            cmd, = [s for s in ps.splitlines() if f" {command} " in s]
            self.assertEqual(cmd.startswith("# "), command != "recall")
            self.assertIn("& $py -B -u -X utf8 $hub --root ", cmd)
            self.assertIn(f" --isolated {command} ", cmd)
        result = platforms.export_platform("demo", root=root)
        path = Path(result["path"])
        self.assertEqual(path, self.output / "demo.ps1")
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertEqual(path.read_text("utf-8-sig"), ps)
        # 由本机 PowerShell 解析字面量，不执行模板中的忆桥命令。
        actual = self.powershell("""
            $ErrorActionPreference = 'Stop'
            [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
            $ast = [System.Management.Automation.Language.Parser]::ParseFile($env:TEST_PS,
                [ref]$null, [ref]$null)
            $s = $ast.EndBlock.Statements
            @($s.Count, $s[2].Right.Expression.Value, $s[3].PipelineElements[0].CommandElements[7].Value) |
                ConvertTo-Json
        """, TEST_PS=str(path))
        self.assertEqual(actual[:2], [4, agent])
        self.assertEqual(Path(actual[2]), root)
        self.assertTrue(platforms.list_platforms(root)[-1]["exported"]["exists"])
        override = platforms.export_platform("demo", root=root, fmt="mcp_toml")
        self.assertEqual(Path(override["path"]).read_text("utf-8"), previews["mcp_toml"])
        card = platforms.list_platforms(root)[-1]
        self.assertEqual(card["exported_formats"], {"mcp_json": False, "mcp_toml": True, "cli": True})
        self.assertEqual(card["exported"]["format"], "cli")

    def test_differences_reset_and_delete(self):
        platforms.save_platform(dict(id="codex", format="cli"), root=self.root)
        platforms.save_platform(dict(id="dsh", name="自定义"), root=self.root)
        platforms.save_platform(dict(id="local", name="本机"), root=self.root)
        card = platforms.save_platform(dict(id="local", notes="说明"), root=self.root)
        self.assertFalse(card["builtin"])
        self.assertEqual((card["name"], card["agent"], card["category"]), ("本机", "local", "custom"))
        data = json.loads(self.registry.read_text("utf-8"))
        self.assertEqual(data["overrides"], {"codex": {"format": "cli"}})
        dsh, local = data["custom"]
        self.assertEqual((dsh["id"], dsh["category"], dsh["notes"]), ("dsh", "custom", ""))
        self.assertEqual(local["notes"], "说明")
        self.assertFalse({"previews", "builtin", "customized", "exported"} & local.keys())
        for func, key in ((platforms.delete_platform, "codex"), (platforms.reset_platform, "dsh"),
                          (platforms.reset_platform, "antigravity")):
            with self.assertRaises(HubError):
                func(key, root=self.root)
        self.assertFalse(platforms.reset_platform("codex", root=self.root)["customized"])
        platforms.delete_platform("dsh", root=self.root)
        platforms.delete_platform("local", root=self.root)
        self.assertEqual(json.loads(self.registry.read_text("utf-8")), {"overrides": {}, "custom": []})
        with self.assertRaises(HubError) as exc:
            platforms.export_platform("local", root=self.root)
        self.assertEqual(exc.exception.code, "NOT_FOUND")

    def test_reserved_and_invalid_fields(self):
        for key in (*platforms.RESERVED_NAMES, "../x", "UPPER", "-bad", "a" * 49, "", "a.b"):
            with self.subTest(key=key), self.assertRaises(HubError):
                platforms.save_platform(dict(id=key, name="测试"), root=self.root)
        for agent in ("", "-x", "a b", " a", "a\x7f", "a\nb", "\0", "a" * 65):
            with self.subTest(agent=agent), self.assertRaises(HubError):
                platforms.save_platform(dict(id="codex", agent=agent), root=self.root)
        for item in (dict(name=""), dict(name="a\nb"), dict(format="yaml"),
                     dict(server_name="a.b"), dict(notes="a" * 501)):
            with self.assertRaises(HubError):
                platforms.save_platform(dict(id="codex", **item), root=self.root)
        self.assertFalse(self.registry.exists())

    def test_cli_builtin_and_selected_platforms(self):
        for key in ("antigravity", "codex"):
            platforms.save_platform(dict(id=key, format="cli", agent="changed", server_name="alt"),
                                    root=self.root)
        platforms.save_platform(dict(id="demo", name="示例"), root=self.root)
        result = self.run_cli("config", "generate")
        ag, codex = map(Path, result["files"])
        self.assertEqual([ag.name, codex.name], ["antigravity.json", "codex.toml"])
        self.assertEqual({ag.parent, codex.parent}, {self.output})
        for key, config in (("antigravity", json.loads(ag.read_text("utf-8"))["mcpServers"]),
                            ("codex", tomllib.loads(codex.read_text("utf-8"))["mcp_servers"])):
            self.assertEqual(config, {"capricornus_memobridge": {
                "command": PYTHON.drive.lower() + str(PYTHON)[2:],
                "args": [*FLAGS, ENTRY.drive.lower() + str(ENTRY)[2:], "--root", str(self.root), "--isolated",
                         "mcp", "--agent", key] + (["--host-platform", "antigravity", "--host-surface", "desktop"]
                                                   if key == "antigravity" else [])}})
        same = platforms.export_platform("codex", root=self.root, use_builtin_default=True)
        self.assertEqual(Path(same["path"]), codex)
        result = self.run_cli("config", "generate", "--platform", "codex", "--platform", "demo")
        ps, demo = map(Path, result["files"])
        self.assertEqual([ps.name, demo.name], ["codex.ps1", "demo.json"])
        self.assertIn("'changed'", ps.read_text("utf-8-sig"))
        self.assertIn("--root", demo.read_text("utf-8"))
        result = self.run_cli("config", "generate", "--all")
        self.assertCountEqual([Path(f).name for f in result["files"]],
                              ["antigravity.ps1", "codex.ps1", "demo.json"])
        self.run_cli("config", "generate", "--platform", "demo", "--all", error="INVALID_ARGUMENT")
        self.assertFalse((self.root / "data").exists())

    def test_concurrent_writes_and_failed_replace(self):
        def write(i):
            platforms.save_platform(dict(id=f"demo{i}", name=f"平台{i}"), root=self.root)
            platforms.export_platform("codex", root=self.root)
            return len(platforms.list_platforms(self.root))

        with ThreadPoolExecutor(max_workers=4) as pool:
            counts = list(pool.map(write, range(8)))
        self.assertEqual(max(counts), 10)
        data = json.loads(self.registry.read_text("utf-8"))
        self.assertEqual({p["id"] for p in data["custom"]}, {f"demo{i}" for i in range(8)})
        toml = self.output / "codex.toml"
        self.assertEqual(toml.read_text("utf-8"),
                         platforms.list_platforms(self.root)[1]["previews"]["mcp_toml"])
        with patch("memhub.platforms.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                platforms.delete_platform("demo0", root=self.root)
        self.assertEqual(json.loads(self.registry.read_text("utf-8")), data)
        self.assertTrue((self.directory / ".platforms.lock").exists())
        self.assertFalse(list(self.directory.glob("*.tmp")))


class WebCase(HubCase):
    def start(self, **options):
        self.server, self.thread = start_server(self, **options)
        self.origin = "http://" + urlsplit(self.server.url).netloc
        status, headers, _ = request(self.server.url)
        self.assertEqual(status, 303)
        self.auth = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        overview = self.api("/api/overview")
        self.assertEqual(overview["csrf_token"], self.server.csrf_token)
        self.assertEqual(overview["app_mode"], options.get("auto_exit", False))
        self.write_headers = {**self.auth, "Origin": self.origin, "X-MemHub-CSRF": overview["csrf_token"],
                              "Content-Type": "application/json"}

    def api(self, path, payload=None, *, method=None, status=200, timeout=5):
        method = method or ("GET" if payload is None else "POST")
        auth = self.auth if method == "GET" else self.write_headers
        body = None if payload is None else json.dumps(payload).encode()
        actual, headers, raw = request(self.server.url, target=path, method=method, headers=auth, body=body,
                                       timeout=timeout)
        self.assertEqual(actual, status, (path, raw[:300]))
        self.assertEqual(headers.get_content_type(), "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        result = json.loads(raw)
        self.assertIs(result["ok"], status == 200)
        if result["ok"]:
            return result["data"]
        error = result["error"]
        self.assertTrue(error["code"])
        self.assertTrue(error["message"])
        self.assertIs(type(error["retryable"]), bool)
        return error


class PlatformOverviewTests(WebCase):
    def test_root_registration_conflict_offline_and_removal(self):
        from memhub import prompts, rules_writer, steward
        from memhub.briefing import render_l0_pointer
        from memhub.coordination import save_state

        self.start()
        original = self.root.parent / "codex-original"
        replacement = self.root.parent / "codex-replacement"
        original.mkdir()
        replacement.mkdir()
        path = "/api/platforms/roots"
        overview = "/api/platforms/overview"
        initial = self.api(overview)
        self.assertEqual(set(initial["platforms"]), {"codex", "antigravity", "workbuddy", "dsh"})
        self.assertTrue(all(row["root_status"] == "not_found" for row in initial["platforms"].values()))
        self.api("/api/platforms", dict(id="custom", name="Custom", format="cli"))
        self.assertIn("custom", self.api(overview)["platforms"])
        antigravity = self.root.parent / "antigravity-existing"
        antigravity.mkdir()
        prompts.set_host_root(self.root, "antigravity", str(antigravity))
        body = dict(action="set", confirm=True, platform_id="codex", path=str(original), expected_path=None)
        # 旧配置可以残留未登记宿主的授权，首次绑定时也必须撤权。
        settings = steward._group_path(self.hub)
        settings.parent.mkdir(parents=True, exist_ok=True)
        save_state(settings, {"builtin": {"live_brief_sync": {"enabled": True, "hosts": ["codex", "antigravity"]}}})
        self.api(path, body)
        self.assertEqual(steward.builtin_config(self.hub)["live_brief_sync"]["hosts"], ["antigravity"])
        self.assertEqual(self.api(path, body, status=409)["code"], "VERSION_CONFLICT")
        self.assertEqual(self.api(overview)["platforms"]["codex"]["root_status"], "unconfigured")
        original.rmdir()
        self.assertEqual(self.api(overview)["platforms"]["codex"]["root_status"], "offline")
        snapshot = steward.groups(self.hub)["builtin"]["live_brief_sync"]["host_roots_snapshot"]
        steward.configure_groups(self.hub, builtin={"live_brief_sync": {
            "hosts": ["codex", "antigravity"], "host_roots_snapshot": snapshot}})
        self.api(path, body | {"path": str(replacement), "expected_path": str(original)})
        self.assertEqual(steward.builtin_config(self.hub)["live_brief_sync"]["hosts"], ["antigravity"])
        conflict = self.api("/api/steward", dict(action="configure_groups", confirm=True, builtin={
            "live_brief_sync": {"hosts": ["codex"], "tier": "rich", "host_roots_snapshot": snapshot},
        }), status=409)
        self.assertEqual(conflict["code"], "VERSION_CONFLICT")
        self.assertEqual(rules_writer.propose_or_apply(self.hub, host_id="codex", zone="l0",
                         change="routine", reason="旧任务已排队", content=render_l0_pointer(self.hub),
                         automatic=True)["status"], "skipped")
        (replacement / "config.toml").write_text('[mcp_servers.sample]\ncommand="runner"\n', encoding="utf-8")
        card = self.api(overview)["platforms"]["codex"]
        self.assertEqual((card["root_status"], card["mcp"]), ("registered", "configured"))
        probe = self.api("/api/platforms/probe", dict(platform_id="codex", refresh=True))
        self.assertEqual(probe["cli"]["status"], "isolated")
        self.api(path, dict(action="remove", confirm=True, platform_id="codex", expected_path=str(replacement)))
        self.assertNotIn("codex", prompts.get_prompt_roots(self.root)["host_roots"])
        self.assertEqual(tuple(p.name for p in replacement.iterdir()), ("config.toml",))
        prompts.remove_host_root(self.root, "antigravity", expected_path=str(antigravity))
        for host in ("antigravity", "workbuddy", "dsh"):
            target = self.root.parent / host
            target.mkdir()
            args = dict(confirm=True, platform_id=host)
            self.api(path, args | dict(action="set", path=str(target), expected_path=None))
            self.assertEqual(self.api(overview)["platforms"][host]["root"], str(target))
            if host == "dsh":
                (target / "AGENTS.md").write_text("本项目路径只供 DSH 使用\n", encoding="utf-8")
                diff = self.api("/api/config-diff")
                self.assertEqual(diff["portable"]["file_count"], 1)
                asset, = diff["assets"]
                self.assertEqual(asset["asset_id"], "global_rules")
                self.assertIn("sha256", asset["hosts"]["dsh"])
                self.assertEqual(self.api("/api/config-diff/slim")["unavailable"], [])
            self.api(path, args | dict(action="remove", expected_path=str(target)))
        self.assertFalse(self.hub.archive.grants())


class UpdatePanelTests(WebCase):
    def test_auto_runs_local_cleanup_with_network_off_but_status_is_read_only(self):
        from dataclasses import replace
        from memhub.version import VERSION
        version = self.hub.runtime.install_root / "versions" / VERSION
        version.mkdir(parents=True)
        (version / "MANIFEST.json").write_text("{}", "utf-8")
        (version / "MemoBridgeWindow.exe").touch()
        self.hub = Service(replace(self.hub.runtime, install_root=version))
        self.start(desktop_host=True)
        path = "/api/updates"
        self.api(path, dict(action="disable"))
        with patch("memhub.updates.cleanup_versions", side_effect=[dict(message="旧版 MCP"), dict(message="")]) as clean:
            self.assertEqual(self.api(path)["mode"], "desktop")
            clean.assert_not_called()
            first = self.api(path, dict(action="auto"))
            self.assertEqual(first["cleanup_message"], "旧版 MCP")
            self.assertFalse(first["enabled"])
            self.assertIsNone(first["last_attempt"])
            self.assertEqual(self.api(path)["cleanup_message"], "旧版 MCP")
            self.assertEqual(self.api(path, dict(action="auto"))["cleanup_message"], "")
            self.assertEqual(clean.call_count, 2)

    def test_preflight_is_local_and_download_needs_desktop_host(self):
        self.start()
        path = "/api/updates"
        version = "v9.9.9"
        install = self.hub.runtime.install_root
        install.mkdir()
        subprocess.run(["git", "init", "--initial-branch=main"], cwd=install, env=environment(self.root),
                       capture_output=True, check=True, timeout=10)
        self.assertEqual(self.api(path)["mode"], "git")
        payload = dict(action="preflight", version=version)
        self.api(path, dict(payload, target=str(self.root)), status=400)
        before = {p: p.stat().st_mtime_ns for p in install.rglob("*")}
        report = self.api(path, payload)
        self.assertEqual(report["mode"], "git")
        self.assertEqual(report["status"], "blocked")
        self.assertTrue(report["guidance"])
        self.assertEqual({p: p.stat().st_mtime_ns for p in install.rglob("*")}, before)
        self.assertFalse((self.root / "updates").exists())
        self.api(path, dict(action="install", confirm=True, version=version), status=403)

    def test_only_one_verified_package_is_sent_to_window(self):
        from io import StringIO
        self.start(desktop_host=True)
        path = "/api/updates"
        body = dict(action="install", version="v9.9.9", confirm=True)
        staged = dict(stage=str(self.root / "暂存"), version=body["version"], digest="a" * 64)
        entered, release = threading.Event(), threading.Event()

        def verified(paths, version, *, progress):
            progress(dict(stage="verifying", downloaded_bytes=55, total_bytes=55, percent=100, speed_bps=0,
                          error_detail=None, asset_url="https://example.test/package", release_url="https://example.test/release"))
            entered.set()
            self.assertTrue(release.wait(5))
            return staged

        with patch("sys.stdout", new_callable=StringIO) as pipe, \
                patch("memhub.updates.stage_update", side_effect=HubError("INVALID_STATE", "校验失败")) as stage:
            for invalid in (dict(body, confirm=1), dict(body, stage="x"), dict(body, url="http://127.0.0.1/")):
                self.api(path, invalid, status=400)
            stage.assert_not_called()
            self.api(path, body, status=409)
            failed = self.api(path)
            self.assertEqual((failed["stage"], failed["error_detail"]), ("failed", "校验失败"))
            self.assertEqual(pipe.getvalue(), "")
            stage.side_effect = verified
            with ThreadPoolExecutor(1) as pool:
                pending = pool.submit(self.api, path, body)
                try:
                    self.assertTrue(entered.wait(3))
                    status = self.api(path)
                    self.assertEqual((status["update_phase"], status["stage"], status["percent"]),
                                     ("verify", "verifying", 100))
                    self.assertEqual((status["downloaded_bytes"], status["total_bytes"], status["speed_bps"]), (55, 55, 0))
                    self.api(path, body, status=409)
                finally:
                    release.set()
                self.assertTrue(pending.result(timeout=3)["restarting"])
            self.api(path, body, status=409)
            self.assertEqual(stage.call_count, 2)
            self.assertEqual(pipe.getvalue().count("\n"), 1)
            self.assertEqual(json.loads(pipe.getvalue()), staged)

    def test_offline_update_is_confirmed_and_handed_to_same_window(self):
        from io import StringIO
        self.start(desktop_host=True)
        path = "/api/updates"
        source = str(self.hub.runtime.sandbox / "MemoBridge-portable.zip")
        staged = dict(stage=str(self.root / "暂存"), version="v1.2.3", digest="a" * 64)
        with patch("sys.stdout", new_callable=StringIO) as pipe, \
                patch("memhub.updates.stage_local_update", return_value=staged) as local:
            body = dict(action="install_local", path=source, confirm=True, sha256="b" * 64)
            self.api(path, dict(body, confirm=False), status=400)
            self.api(path, dict(body, version="v9.0.0"), status=400)
            self.api(path, dict(body, sha256=None), status=400)
            local.assert_not_called()
            self.assertTrue(self.api(path, body)["restarting"])
            self.assertEqual(self.api(path)["stage"], "switching")
            self.assertEqual(local.call_args.args, (self.hub.runtime, source))
            self.assertEqual(local.call_args.kwargs["sha256_digest"], "b" * 64)
            self.assertEqual(json.loads(pipe.getvalue()), staged)

    def test_startup_waits_for_update_confirmation_and_leaves_daemon_only_window_closed(self):
        from memhub.web import _autostart
        self.start(desktop_host=True)
        self.server.startup_update_cleanup = True
        steps = [dict(deferred=True), dict(deferred=False, active=True, pet_detected=True, retry_pet=True),
                 dict(deferred=False, active=True, pet_detected=False)]
        with patch.object(self.server, "_cleanup_versions", side_effect=steps) as clean, \
                patch.object(self.server.stop_event, "wait", return_value=False), patch("memhub.web._start_pet_desktop") as start:
            _autostart(self.server, self.root)
        self.assertFalse(self.server.startup_update_cleanup)
        self.assertEqual(clean.call_count, 3)
        start.assert_not_called()

    def test_desktop_handoff_rejection_updates_progress_and_releases_install_slot(self):
        from io import BytesIO
        from types import SimpleNamespace
        from unittest.mock import Mock
        from memhub.web import _Server

        server = SimpleNamespace(condition=threading.Condition(), update_progress=dict(stage="switching"),
                                 update_pending=True, stopping=False, _drain=Mock(), shutdown=Mock())
        _Server._watch_host(server, BytesIO(b"F"))
        self.assertEqual((server.update_progress["stage"], server.update_progress["error_code"]),
                         ("failed", "UPDATE_SWITCH"))
        self.assertFalse(server.update_pending)

    def test_release_actions_are_specific_to_installation_and_confirmed_version(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {calls:[]};
            state.overview.csrf_token = 'ok';
            const release = {version:'v1.2.3', manifest_sha256:'1'.repeat(64), package_sha256:'2'.repeat(64)};
            const report = {mode:'git', status:'available', release:release};
            api = async (path, body) => {
              result.calls.push(body);
              return {message:'预检完成', guidance:'git merge --ff-only', restarting:true};
            };
            (async function () {
              renderUpdates(report);
              result.git = !$('preflightUpdates').hidden && $('installUpdates').hidden;
              await $('preflightUpdates').onclick();
              result.text = nodeText($('upgradeResult'));
              report.mode = 'desktop';
              renderUpdates(report);
              result.browser = $('preflightUpdates').hidden && $('installUpdates').hidden;
              report.desktop_host = true;
              renderUpdates(report);
              result.canInstall = !$('installUpdates').hidden;
              $('installUpdates').onclick();
              result.before = result.calls.length;
              report.release = {version:'v1.2.4'};
              await $('modalForm').onsubmit({preventDefault() {}});
            })();
        """)
        self.assertTrue(result["git"] and result["browser"] and result["canInstall"])
        self.assertIn("git merge --ff-only", result["text"])
        self.assertEqual(result["before"], 1)
        self.assertEqual(result["calls"], [dict(action="preflight", version="v1.2.3"),
                                           dict(action="install", version="v1.2.3", confirm=True)])

    def test_cleanup_poll_on_start_and_idle_when_network_checks_disabled(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {calls:[]};
            state.overview.csrf_token = 'ok';
            let tick, now = 4000000, pending = true;
            Date.now = () => now;
            window.setTimeout = (task) => { tick = task; return 1; };
            window.addEventListener = () => {};
            api = async (path, body) => {
              if (path !== '/api/updates') return {};
              result.calls.push(body ? body.action : 'status');
              return {mode:'desktop', enabled:false, cleanup_message:body && pending ? '旧版 MCP' : ''};
            };
            (async function () {
              schedulePatrol();
              await loadUpdates('status');
              result.notice = $('oldVersionNotice').textContent;
              pending = false;
              await tick();
              result.early = result.calls.length;
              now += 3600000;
              await tick();
              result.cleared = $('oldVersionNotice').hidden;
            })();
        """)
        self.assertEqual(result["calls"], ["status", "auto", "auto"])
        self.assertEqual(result["early"], 2)
        self.assertEqual(result["notice"], "旧版 MCP")
        self.assertTrue(result["cleared"])


class WebSecurityTests(WebCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_cookie_isolation_and_no_token_auth_for_api(self):
        other, _ = start_server(self)
        status, headers, _ = request(other.url)
        self.assertEqual(status, 303)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertNotEqual(self.server.cookie_name, other.cookie_name)
        self.assertNotEqual(self.server.session_token, other.session_token)
        self.assertNotEqual(self.server.csrf_token, other.csrf_token)
        path = "/api/overview"
        for server, foreign in ((self.server, cookie), (other, self.auth["Cookie"])):
            with self.subTest(server=server.server_port):
                for bad in ({}, {"Cookie": foreign}, {"Cookie": f"{server.cookie_name}=wrong"},
                            {"X-MemHub-Token": server.token}):
                    self.assertEqual(request(server.url, target=path, headers=bad)[0], 403)
                self.assertEqual(request(server.url, target=path + "?token=" + server.token)[0], 403)
                both = {"Cookie": cookie + "; " + self.auth["Cookie"]}
                status, _, body = request(server.url, target=path, headers=both)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["data"]["csrf_token"], server.csrf_token)

    def test_loopback_rejections_and_early_disconnects(self):
        import socket
        host = urlsplit(self.server.url)
        for i in range(80):
            if i % 4 == 0:
                with socket.create_connection((host.hostname, host.port), timeout=5) as peer:
                    peer.sendall(b"GET /api/overview HTTP/1.1\r\nHost: " + host.netloc.encode("ascii") + b"\r\n")
            status, _, _ = request(self.server.url, target="/api/overview")
            self.assertEqual(status, 403)
        self.assertEqual(self.api("/api/overview")["memories"], 0)
        self.assertTrue(self.thread.is_alive())

    def test_unique_headers_and_same_origin(self):
        host = urlsplit(self.server.url).netloc
        for method, path in (("GET", "/api/overview"), ("POST", "/api/sync"),
                             ("DELETE", "/api/platforms/demo")):
            # 鉴权在读取正文前完成，避免 Windows 端对已拒绝的请求继续发送正文。
            headers = {"Host": host, **self.write_headers, "Content-Length": "0"}
            changes = {"Host": (None, "localhost:1234", host),
                       "Origin": ("null", "https://other.invalid", self.origin),
                       "Cookie": (None, self.server.cookie_name + "=bad", self.auth["Cookie"],
                                  self.auth["Cookie"] + "; " + self.auth["Cookie"])}
            if method != "GET":
                changes["Origin"] += (None,)
                changes["X-MemHub-CSRF"] = (None, "bad", self.server.csrf_token)
            for key, values in changes.items():
                for value in values:
                    with self.subTest(method=method, key=key, value=value):
                        pairs = [(k, v) for k, v in headers.items() if k != key]
                        if value is not None:
                            pairs.append((key, value))
                        if value == headers[key]:
                            pairs.append((key.lower(), value))
                        status, _, _ = request(self.server.url, target=path, method=method, headers=pairs)
                        self.assertEqual(status, 403)

    def test_body_framing_and_json_validation(self):
        auth = [("Host", urlsplit(self.server.url).netloc),
                *((k, v) for k, v in self.write_headers.items() if k != "Content-Type")]
        ct, size = ("Content-Type", "application/json"), ("Content-Length", "2")
        for status, extra in (
            (411, [ct]), (400, [ct, size, size]), (400, [ct, ("Content-Length", "-1")]),
            (400, [ct, ("Content-Length", "+2")]), (400, [ct, size, ("Transfer-Encoding", "chunked")]),
            (413, [ct, ("Content-Length", "65537")]), (415, [size]),
            (415, [("Content-Type", "text/plain"), size]), (400, [ct, ct, size]),
        ):
            with self.subTest(extra=extra):
                actual, _, _ = request(self.server.url, target="/api/sync", method="POST",
                                       headers=auth + extra)
                self.assertEqual(actual, status)
        for body in (b"{", b"\xff", b"null", b"[]", b'{"check":NaN}', b'{"check":true,"check":true}'):
            with self.subTest(body=body):
                status, _, _ = request(self.server.url, target="/api/sync", method="POST",
                                       headers=self.write_headers, body=body)
                self.assertEqual(status, 400)
        for payload in ({}, {"check": "false"}, {"check": 1}, {"check": None}):
            self.api("/api/sync", payload, status=400)
        body = b'{"check":true}'.ljust(65536)
        status, _, _ = request(self.server.url, target="/api/sync", method="POST",
                               headers=self.write_headers, body=body)
        self.assertEqual(status, 200)

    def test_method_allow_and_no_memory_writes(self):
        for path, method, allow in (("/api/overview", "POST", "GET"), ("/api/sync", "GET", "POST"),
                                    ("/api/memories", "DELETE", "GET"), ("/", "PUT", "GET"),
                                    ("/api/platforms/demo", "PATCH", "DELETE"),
                                    ("/api/platforms", "PROPFIND", "GET, POST")):
            with self.subTest(path=path, method=method):
                status, headers, _ = request(self.server.url, target=path, method=method,
                                             headers=self.write_headers, body=b"")
                self.assertEqual((status, headers["Allow"]), (405, allow))
        for route in ("record", "supersede", "handoff", "delete", "memories/" + "0" * 32):
            self.api("/api/" + route, method="POST", status=404)
        self.assertEqual(self.hub.verify()["versions"], 0)

    def test_query_and_error_contracts(self):
        for query in ("limit=0", "limit=101", "limit=abc", "kind=unknown", "include_expired=true",
                      "query=%FF", "scope=a&scope=b", "query=" + "x" * 513):
            self.api("/api/memories?" + query, status=400)
        for code, status in (("INVALID_ARGUMENT", 400), ("NOT_FOUND", 404),
                             ("INVALID_MD", 422), ("MD_CONFLICT", 409), ("VERSION_CONFLICT", 409),
                             ("SLOT_CONFLICT", 409), ("IDEMPOTENCY_CONFLICT", 409), ("SYNC_PENDING", 409),
                             ("LOCK_TIMEOUT", 503), ("DB_BUSY", 503)):
            with self.subTest(code=code), patch.object(self.hub, "sync", side_effect=HubError(code, "测试")):
                error = self.api("/api/sync", {"check": True}, status=status)
                self.assertEqual(error["code"], code)
                if status == 503:
                    self.assertTrue(error["retryable"])
        with patch.object(self.hub, "sync", side_effect=RuntimeError("内部详情")):
            error = self.api("/api/sync", {"check": True}, status=500)
            self.assertNotIn("内部详情", str(error))
            self.assertNotIn("Traceback", str(error))


class WebDataTests(WebCase):
    def test_all_gets_readonly_search_history_and_paths(self):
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
        self.start()

        def snapshot():
            return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.root.rglob("*")}

        before = snapshot()
        query = urlencode(dict(scope=scope, kind="fact", query="新正文"))
        with patch("memhub.db.sqlite3.connect", wraps=sqlite3.connect) as connect, \
                patch("memhub.platforms.file_lock", side_effect=AssertionError):
            summary = self.api("/api/overview")
            result = self.api("/api/memories?" + query)
            history = self.api(f"/api/memories/{mid}/timeline")
            with patch.object(Path, "open", side_effect=AssertionError("禁止读取磁盘视图")):
                conflicts = self.api("/api/conflicts")
            self.assertEqual(connect.call_count, 4)
            for call in connect.call_args_list:
                self.assertTrue(call.kwargs["uri"])
                self.assertEqual(call.args[0], self.hub.db.path.as_uri() + "?mode=ro")
            self.assertEqual(len(self.api("/api/platforms")["items"]), 2)
            self.assertEqual(request(self.server.url, target="/api/lifecycle", headers=self.auth)[0], 204)
            self.assertEqual(connect.call_count, 4)
        self.assertEqual(snapshot(), before)
        self.assertFalse((self.root / "integrations").exists())
        self.assertEqual((summary["memories"], summary["versions"]), (4, 5))
        self.assertEqual((summary["conflicts"], summary["pending"]), (1, 1))
        self.assertEqual(summary["kinds"]["fact"], 3)
        project, = (s for s in summary["scopes"] if s["scope"] == scope)
        self.assertEqual((project["count"], project["active_count"], project["display_name"], project["aliases"]),
                         (3, 3, "", []))
        self.assertFalse(project["can_remove"])
        self.assertEqual([a["actor"] for a in project["actors"]], ["user"])
        self.assertEqual(Path(summary["views_dir"]), self.root / "views")
        self.assertEqual(conflicts["pending"][0]["mid"], mid)
        self.assertEqual(result["total_matched"], 1)
        item, = result["items"]
        self.assertEqual((item["mid"], item["title"], item["body"]), (mid, title, "新正文\n" + body))
        new, old = history["items"]
        for version in (item, new, old):
            self.assertEqual(Path(version["md_abs_path"]), path)
            self.assertEqual(self.root / "views" / version["md_rel_path"], path)
        self.assertIn(f"--- v{first['vid']}\n+++ v{latest['vid']}", new["diff"])
        self.assertIn("-旧正文\n+新正文", new["diff"])
        self.assertEqual(old["diff"], "")
        with self.hub.db.read() as conn:
            conn.execute("PRAGMA query_only=OFF")
            with self.assertRaises(sqlite3.OperationalError) as denied:
                conn.execute("DELETE FROM request_log WHERE 0")
            self.assertEqual(denied.exception.sqlite_errorcode, sqlite3.SQLITE_READONLY)
        self.assertEqual(self.hub.verify()["versions"], 5)

    def test_scope_sentinel_and_unpacked_body(self):
        body = "完整" * 13000
        self.hub.record("__all__", "fact", "关键词", body, sync=False, expires_at="2000-01-01T00:00:00Z")
        self.hub.record("其他", "fact", "关键词", "其他", sync=False)
        self.start()
        path = "/api/memories?scope=__all__&" + urlencode({"query": "关键词"})
        self.assertEqual(self.api(path)["items"], [])
        item, = self.api(path + "&include_expired=1")["items"]
        self.assertEqual(item["body"], body)
        self.assertEqual(self.api("/api/memories?limit=1&include_expired=1")["total_matched"], 2)

    def make_conflict(self):
        first = self.hub.record("工程", "fact", "标题", "original")
        mid = first["mid"]
        path, = (self.root / "views").glob(f"*/*/{mid}.md")
        file = path.read_bytes().replace(b"original", b"file")
        path.write_bytes(file)
        latest = self.hub.supersede(mid, first["vid"], body="db", sync=False)
        preview = self.api("/api/sync", {"check": True})
        self.assertEqual((preview["new_conflicts"], preview["conflicts"]), (1, 0))
        self.assertEqual(self.api("/api/conflicts")["items"], [])
        self.assertEqual(path.read_bytes(), file)
        report = self.api("/api/sync", {"check": False})
        self.assertEqual(report["conflicts"], 1)
        self.assertEqual(report["errors"], [])
        item, = self.api("/api/conflicts")["items"]
        self.assertEqual(item["memory"]["mid"], mid)
        self.assertEqual(item["base_vid"], first["vid"])
        self.assertEqual(item["conflict"]["db_vid"], latest["vid"])
        self.assertEqual(item["current"]["body"], "db")
        self.assertEqual(item["file_fields"]["body"], "file")
        self.assertEqual(item["file_text"], file.decode())
        self.assertFalse(item["db_advanced"])
        self.assertTrue(item["can_use_file"])
        self.assertIsNone(item["file_parse_error"])
        self.assertIn("-db\n+file", item["diff"])
        return item, path

    def test_sync_preview_version_conflict_and_resolve(self):
        self.start()
        for use in ("file", "db"):
            with self.subTest(use=use):
                item, path = self.make_conflict()
                mid = item["memory"]["mid"]
                url = f"/api/conflicts/{item['id']}/resolve"
                self.api(url, {"use": use}, status=400)
                for bad in (0, -1, "1", True):
                    self.api(url, {"use": use, "expected_vid": bad}, status=400)
                old = item["current"]["vid"]
                new = self.hub.supersede(mid, old, body="new", sync=False)
                error = self.api(url, {"use": use, "expected_vid": old}, status=409)
                self.assertEqual(error["code"], "VERSION_CONFLICT")
                updated, = self.api("/api/conflicts")["items"]
                self.assertTrue(updated["db_advanced"])
                self.assertEqual(updated["current"]["vid"], new["vid"])
                self.assertEqual(updated["conflict"]["db_vid"], old)
                self.api(url, {"use": use, "expected_vid": new["vid"]})
                self.assertEqual(self.api("/api/conflicts"), {"items": [], "pending": []})
                expected = "file" if use == "file" else "new"
                self.assertEqual(self.hub.timeline(mid=mid)["items"][0]["body"], expected)
                self.assertIn(f"\n{expected}\n", path.read_text("utf-8"))

    def test_invalid_snapshot_cannot_be_adopted(self):
        self.start()
        item, _ = self.make_conflict()
        vid, cid = item["base_vid"], item["id"]
        foreign = self.hub.record("工程", "fact", "其他记忆", "内容", sync=False)
        forged = [(base, item["file_text"].replace(f"base={vid}", f"base={base}"))
                  for base in (None, 0, foreign["vid"], 9999)]
        for base, text in (*forged, (vid, "损坏"), (vid, "base64:/w=="), (vid, None), (vid, "")):
            with self.subTest(base=base, text=text):
                with self.hub.db.write() as conn:
                    conn.execute("UPDATE md_conflict SET base_vid=?, file_text=? WHERE id=?",
                                 (base, text, cid))
                bad, = self.api("/api/conflicts")["items"]
                self.assertFalse(bad["can_use_file"])
                self.assertIsNone(bad["file_fields"])
                self.assertTrue(bad["file_parse_error"])
                self.assertEqual(bad["file_text"], text)
                error = self.api(f"/api/conflicts/{cid}/resolve",
                                 {"use": "file", "expected_vid": item["current"]["vid"]}, status=422)
                self.assertEqual(error["code"], "INVALID_MD")
        self.assertEqual(self.hub.verify()["versions"], 3)

    def test_platform_actions_never_open_database(self):
        self.start()
        path = "/api/platforms"
        with patch("memhub.db.sqlite3.connect", side_effect=AssertionError):
            self.api(path, {"id": "demo", "name": "示例"})
            self.assertEqual(self.api(path)["items"][-1]["id"], "demo")
            self.api(path, {"id": "codex", "format": "cli"})
            export = self.api(path + "/codex/export", {})
            self.assertEqual(Path(export["path"]), runtime(self.root).integration_output / "codex.ps1")
            self.assertTrue(self.api(path)["items"][1]["exported"]["exists"])
            result = self.api(path + "/demo/export", {"format": "mcp_toml"})
            self.assertEqual(Path(result["path"]).suffix, ".toml")
            self.api(path + "/codex/reset", {})
            self.assertEqual(self.api(path)["items"][1]["format"], "mcp_toml")
            self.api(path + "/codex", {}, method="DELETE", status=400)
            self.api(path + "/demo", {}, method="DELETE")
            self.assertEqual(len(self.api(path)["items"]), 2)
            self.api(path + "/demo/export", {}, status=404)


class HotfixWebTests(WebCase):
    def test_steward_error_codes_and_redacted_internal_diagnostics(self):
        self.start()
        path = "/api/steward"
        for code, status in (("UNAVAILABLE", 503), ("CLI_ERROR", 502), ("CANCELLED", 499),
                             ("CLI_REVERIFY_REQUIRED", 409)):
            with self.subTest(code=code), patch("memhub.steward.probe_model", side_effect=HubError(
                    code, "请重新核验 CLI token=synthetic-secret")) as probe:
                error = self.api(path, dict(action="probe_model", confirm=True, level="L2", refresh=True), status=status)
                self.assertEqual(error["code"], code)
                self.assertIn("重新核验 CLI", error["message"])
                self.assertNotIn("synthetic-secret", error["message"])
                probe.assert_called_once_with(self.hub, level="L2", refresh=True)
        with patch("memhub.steward.probe_model", side_effect=ValueError("private conversation and token")), \
                self.assertLogs("memhub.web", "WARNING") as caught:
            error = self.api(path, dict(action="probe_model", confirm=True, level="L2"), status=500)
        self.assertEqual(error["code"], "INTERNAL_ERROR")
        self.assertIn("web.py:", caught.output[0])
        self.assertNotIn("private conversation", caught.output[0])

    def test_cancel_timeline_during_dsh_enumeration_preserves_existing_session(self):
        from threading import Event
        from memhub.archive_collectors import _dsh_record
        sessions = self.root / "sessions"
        sessions.mkdir()
        archive = self.hub.archive
        archive.authorize("dsh", True)
        old = sessions / "old.json"
        old.write_text('{"identity":{},"rows":{"title":"旧会话"}}', "utf-8")
        archive.sync("dsh", path=sessions)
        old.unlink()
        archive.sync("dsh", path=sessions)
        for name in ("first", "second", "third"):
            (sessions / (name + ".json")).write_text('{"identity":{},"rows":{}}', "utf-8")
        stop = Event()

        def cancel_after_first(*args):
            stop.set()
            return _dsh_record(*args)

        with patch("memhub.archive_collectors._default_path", return_value=sessions), \
                patch("memhub.archive_collectors._dsh_record", side_effect=cancel_after_first) as parse:
            self.hub.refresh_timeline(cancel_event=stop)
            self.assertEqual(parse.call_count, 1)
        with archive._read() as db:
            rows = db.execute("SELECT external_id,status,miss_count FROM conversations").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("old", "active", 1)])

    def test_close_action_pref_defaults_persists_and_checks_conflicts(self):
        base = self.root / "data/ui_prefs.json"
        base.write_text('{"theme":"dark"}', "utf-8")
        self.start()
        prefs = self.api("/api/ui-prefs")
        self.assertEqual(prefs["close_action"], "tray")
        change = dict(revision=prefs["revision"], field="close_action", expected="tray", value="exit")
        self.api("/api/ui-prefs", change | dict(value="unknown"), status=400)
        saved = self.api("/api/ui-prefs", change)
        self.assertEqual((saved["close_action"], saved["theme"]), ("exit", "dark"))
        self.assertEqual(json.loads(base.read_bytes())["close_action"], "exit")
        self.api("/api/ui-prefs", change, status=409)

    def test_steward_runs_without_page_and_shutdown_cancels_active_tick(self):
        from threading import Event, current_thread
        started, cancelled = Event(), Event()

        def tick(cancel_event):
            self.assertTrue(current_thread().daemon)
            started.set()
            if cancel_event.wait(3):
                cancelled.set()

        with patch.object(self.hub, "_steward_tick", side_effect=tick):
            server, thread = start_server(self, steward_interval=0.01)
            self.assertTrue(started.wait(3))
            self.assertEqual(self.hub.steward_tick(), {"status": "waiting"})
            server.shutdown()
            server.server_close()
            thread.join(1)
            self.assertFalse(thread.is_alive() or server.steward_thread.is_alive())
            self.assertTrue(cancelled.is_set())

    def test_steward_default_off_in_isolation_and_even_explicitly_off_for_readonly(self):
        server, _ = start_server(self)
        self.assertIsNone(server.steward_thread)
        self.hub = Service(self.root, initialize=False)
        readonly, _ = start_server(self, steward_interval=0.01)
        self.assertIsNone(readonly.steward_thread)

    def test_ui_timer_only_refreshes_updates_and_close_control_saves_enum(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {calls:[]};
            state.uiPrefs.revision = 'missing';
            let tick;
            window.setTimeout = (fn) => { tick = fn; return 1; };
            window.addEventListener = () => {};
            state.overview.csrf_token = 'token';
            api = async (path, body) => {
              result.calls.push([path, body]);
              if (path === '/api/ui-prefs') return Object.assign({}, state.uiPrefs, {close_action:'exit'});
              return {mode:'desktop', enabled:false};
            };
            (async function () {
              schedulePatrol();
              renderCloseAction();
              result.initial = $('closeAction').value;
              $('closeAction').value = 'exit';
              await $('closeAction').onchange();
              await tick();
              result.saved = $('closeAction').value;
            })();
        """)
        self.assertEqual((result["initial"], result["saved"]), ("tray", "exit"))
        self.assertEqual(result["calls"], [
            ["/api/ui-prefs", dict(revision="missing", field="close_action", value="exit", expected="tray")],
            ["/api/updates", dict(action="auto")],
        ])


class LifecycleTests(WebCase):
    def test_start_server_propagates_failure_before_polling(self):
        with patch.object(web._Server, "serve_forever", side_effect=RuntimeError("启动失败")), \
                patch.object(web._Server, "shutdown") as shutdown:
            with self.assertRaisesRegex(RuntimeError, "启动失败"):
                start_server(self)
            shutdown.assert_not_called()

    def stream(self):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/lifecycle", headers=self.auth)
        response = self.enterContext(conn.getresponse())
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get_content_type(), "text/event-stream")
        self.assertTrue(response.readline().startswith(b":"))
        self.assertEqual(response.readline(), b"\n")
        return response

    def clients(self, count):
        with self.server.condition:
            self.assertTrue(self.server.condition.wait_for(lambda: self.server.active_clients == count,
                                                          timeout=2))

    def stopped(self):
        self.assertTrue(self.server.stop_event.wait(3))
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())
        self.assertTrue(self.server.stopping)
        self.assertEqual((self.server.active_clients, self.server.active_writes), (0, 0))

    def test_desktop_disconnect(self):
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as stream, os.fdopen(writer, "wb") as host, \
                patch.object(web.sys, "stdin", Mock(buffer=stream)):
            self.start(auto_exit=True, desktop_host=True, idle_grace=0.1, startup_timeout=5)
            self.stream().close()
            self.clients(0)
            self.assertFalse(self.server.stop_event.wait(0.4))
            self.assertTrue(self.api("/api/overview")["app_mode"])
            with self.server.activity():
                host.close()
                self.assertTrue(self.server.stop_event.wait(2))
                self.assertTrue(self.thread.is_alive())
            self.stopped()

    def test_refresh_during_grace_then_close(self):
        self.start(auto_exit=True, idle_grace=0.4, startup_timeout=5)
        status, _, page = request(self.server.url, target="/", headers=self.auth)
        self.assertEqual(status, 200)
        self.assertIn(b'data-app-mode="true"', page)
        self.stream().close()
        self.clients(0)
        refreshed = self.stream()
        self.clients(1)
        self.assertFalse(self.server.stop_event.wait(0.6))
        refreshed.close()
        self.stopped()

    def test_only_last_client_triggers_exit(self):
        self.start(auto_exit=True, idle_grace=0.1, startup_timeout=5)
        first, second = self.stream(), self.stream()
        self.clients(2)
        first.close()
        self.clients(1)
        self.assertFalse(self.server.stop_event.wait(0.3))
        second.close()
        self.stopped()

    def test_startup_timeout_without_client(self):
        self.start(auto_exit=True, startup_timeout=0.6)
        self.stopped()

    def test_active_write_delays_exit(self):
        self.start(auto_exit=True, idle_grace=0.1, startup_timeout=5)
        self.hold_write(self.stream())

    def test_startup_timeout_waits_for_write(self):
        self.start(auto_exit=True, startup_timeout=0.6)
        self.hold_write()

    def hold_write(self, client=None):
        entered, release = threading.Event(), threading.Event()
        sync = self.hub.sync

        def slow_sync(**options):
            entered.set()
            self.assertTrue(release.wait(5))
            return sync(**options)

        with patch.object(self.hub, "sync", side_effect=slow_sync), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.api, "/api/sync", {"check": False})
            try:
                self.assertTrue(entered.wait(2))
                if client is not None:
                    client.close()
                    self.clients(0)
                self.assertEqual(self.server.active_writes, 1)
                self.assertFalse(self.server.stop_event.wait(0.3 if client is not None else 0.8))
            finally:
                release.set()
            self.assertFalse(future.result(timeout=3)["check"])
        self.stopped()

    def test_stopping_rejects_writes(self):
        self.start()
        with self.server.condition:
            self.server.stopping = True
        with patch.object(self.hub, "sync") as sync:
            self.api("/api/sync", method="POST", status=503)
            sync.assert_not_called()
        self.api("/api/platforms/demo", method="DELETE", status=503)
        self.assertEqual(self.server.active_writes, 0)
        self.assertFalse((self.root / "integrations").exists())

    def test_serve_opener_modes(self):
        for browser, app in ((False, False), (True, False), (False, True)):
            opener = Mock(return_value={"opened": True})
            with self.subTest(browser=browser, app=app), patch("sys.stdout", None), \
                    patch("http.server.ThreadingHTTPServer.serve_forever"):
                web.serve(self.hub, open_browser=browser, app_mode=app, opener=opener)
                if browser or app:
                    opener.assert_called_once()
                    self.assertEqual(urlsplit(opener.call_args.args[0]).hostname, "127.0.0.1")
                    self.assertEqual(opener.call_args.kwargs, {"app_mode": app})
                else:
                    opener.assert_not_called()
