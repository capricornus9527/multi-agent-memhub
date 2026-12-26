"""未注入模拟宿主时，通过真实回环 HTTP 验证默认隔离。"""
import http.client
import os
from unittest.mock import patch

from memhub import web
from memhub.models import HubError
from memhub.roundtable.engine import RoundtableEngine
from memhub.roundtable.store import RoundtableStore
from memhub.service import Service
from tests.common import isolated
from tests.test_roundtable_clipboard import wait_until
from tests.test_web_and_platforms import WebCase


class WebHostGuardTests(WebCase):
    def test_ui_prefs_reject_hardlinks_for_data_and_lock(self):
        self.start()
        other = self.root / "不应被修改.json"
        content = b'{"theme":"dark"}'
        other.write_bytes(content)
        prefs = self.root / "data/ui_prefs.json"
        lock = self.root / "data/ui_prefs.lock"
        os.link(other, lock)
        self.api("/api/ui-prefs", {"theme": "dark"}, status=400)
        self.assertFalse(prefs.exists())
        lock.unlink()
        os.link(other, prefs)
        self.api("/api/ui-prefs", status=400)
        self.api("/api/ui-prefs", {"theme": "light"}, status=400)
        self.assertTrue(prefs.samefile(other))
        self.assertEqual(other.read_bytes(), content)

    def test_sibling_fixture_cannot_be_scanned_or_mounted(self):
        other = self.enterContext(isolated())
        self.start()
        for route, body in (("/api/projects/scan-dirs", {"scan_roots": [other]}),
                            ("/api/roundtable/meetings", dict(title="隔离", topic="隔离", seat_ids=["web_chatgpt"],
                                                              workspace_path=other, request_id="deny"))):
            with self.subTest(route=route):
                self.api(route, body, status=400)
        self.assertEqual(self.api("/api/roundtable/meetings")["items"], [])

    def test_normal_reinstall_keeps_one_leader_archive_heartbeat_and_prefs(self):
        program, profile = self.root / "程序 A", self.root / "用户甲"
        program.mkdir()
        with patch.dict(os.environ, LOCALAPPDATA=str(profile)):
            os.environ.pop("MEMHUB_TEST_HOST")
            with patch("memhub.config.ROOT", program):
                self.hub = Service()
                self.assertFalse(self.hub.runtime.isolated)
                store = RoundtableStore(self.hub.root)
                mid = store.create_meeting(title="重装", topic="仅合成", seat_ids=["web_chatgpt"],
                                           request_id="meeting")["meeting_id"]
                store.touch_mcp_heartbeat(mid)
                self.assertTrue((profile / "MemHub/data/rt_mcp_hb" / f"{mid}.json").is_file())
                store.pause_meeting(mid, request_id="pause")
                store.archive_meeting(mid, request_id="archive")
                self.start(clipboard_relay_factory=lambda _: None, adapter_factory=self.fail)
                self.api("/api/ui-prefs", {"theme": "dark"})
                self.assertTrue(self.server.roundtable.is_leader)
                program.rmdir()
            second = self.root / "程序 B"
            second.mkdir()
            with patch("memhub.config.ROOT", second):
                self.hub = Service()
                follower = RoundtableEngine(self.hub, RoundtableStore(self.hub.root), adapter_factory=self.fail)
                self.addCleanup(follower.stop)
                self.assertFalse(follower.start())
                self.assertTrue(follower.lease.online())
                self.server.shutdown()
                self.server.server_close()
                self.start(clipboard_relay_factory=lambda _: None, adapter_factory=self.fail)
                self.assertTrue(self.server.roundtable.is_leader)
                self.assertEqual(self.api("/api/ui-prefs")["theme"], "dark")
                archived, = self.api("/api/roundtable/meetings")["items"]
                self.assertEqual((archived["meeting_id"], archived["status"]), (mid, "archived"))
                self.assertEqual(list(second.iterdir()), [])

    def test_missing_desktop_never_asks_windows(self):
        lookup = self.enterContext(patch("ctypes.windll.shell32.SHGetFolderPathW", return_value=1))
        self.start()
        with patch.dict(os.environ):
            os.environ.pop("MEMHUB_TEST_HOST")
            self.api("/api/inbox/scan", status=403)
        lookup.assert_not_called()

    def test_no_native_picker_or_file_open(self):
        picker = self.enterContext(patch("memhub.launcher.pick_directory", return_value=None))
        startfile = self.enterContext(patch("os.startfile"))
        entry = self.hub.record("demo", "fact", "测试", "本机文件")
        self.start()
        for path in ("/api/pick-directory", f"/api/memories/{entry['mid']}/open-md"):
            with self.subTest(path=path):
                self.api(path, {}, status=403)
        picker.assert_not_called()
        startfile.assert_not_called()

    def test_browser_requires_explicit_opener(self):
        with patch("memhub.launcher.open_window") as opener, patch("sys.stdout", None), \
                patch("http.server.ThreadingHTTPServer.serve_forever"):
            with self.assertRaises(HubError) as blocked:
                web.serve(self.hub, open_browser=True)
            self.assertEqual(blocked.exception.code, "FORBIDDEN")
            opener.assert_not_called()

    def test_falsey_opener_cannot_fall_back_to_browser(self):
        calls = []

        class Opener:
            def __bool__(self):
                return False

            def __call__(self, url, **kwargs):
                calls.append(url)

        with patch("memhub.launcher.open_window") as real, patch("sys.stdout", None), \
                patch("http.server.ThreadingHTTPServer.serve_forever"):
            web.serve(self.hub, open_browser=True, opener=Opener())
            real.assert_not_called()
            self.assertEqual(len(calls), 1)

    def test_no_zotero_connection_without_injected_opener(self):
        self.start()
        self.api("/api/catalog/sources", dict(source_type="zotero",
                 api_url="http://127.0.0.1:23119/api/users/0/items"))
        connect = http.client.HTTPConnection.connect
        attempts = []

        def only_test_server(connection):
            if connection.port != self.server.server_port:
                attempts.append(connection.port)
                raise OSError("禁止非测试服务连接")
            return connect(connection)

        with patch.object(http.client.HTTPConnection, "connect", only_test_server), patch.dict(os.environ):
            os.environ.pop("MEMHUB_TEST_HOST")
            result = self.api("/api/catalog/scan", {})
        self.assertEqual(attempts, [])
        self.assertEqual(result["indexed"], 0)
        self.assertIn("隔离", result["warnings"][0])

    def test_auto_seat_and_clipboard_cannot_reach_host(self):
        factory = self.enterContext(patch("memhub.roundtable.engine.get_adapter",
                                          side_effect=HubError("NOT_CONFIGURED", "哨兵")))
        relay = self.enterContext(patch("memhub.web.ClipboardRelay", return_value=None))
        store = RoundtableStore(self.root)
        mid = store.create_meeting(title="隔离", topic="模拟重启", seat_ids=["codex"],
                                   request_id="start")["meeting_id"]
        self.start()
        wait_until(lambda: store.read_detail(mid)["active_tasks"][0]["status"] == "failed")
        self.api("/api/roundtable/clipboard", dict(meeting_id=mid, enabled=True), status=409)
        factory.assert_not_called()
        relay.assert_not_called()
