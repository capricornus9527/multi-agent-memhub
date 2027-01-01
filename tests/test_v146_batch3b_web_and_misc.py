"""V1.4.6 个人网页与本机误拦回归。模拟外部隧道进程，MCP 使用实际入口。"""
import json
from pathlib import Path
from unittest.mock import patch

from memhub import external_agent as external, inbox, updates
from memhub.config import Runtime
from memhub.models import HubError
from tests.common import HubCase, PYTHON
from tests.test_interfaces import request
from tests.test_mcp import PipePeer
from tests.test_v131_batch2 import _FakeJob, _ID, _SECRET
from tests.test_v145_batch6_web_ideas import READ, RW, WEB, WRITE, target
from tests.test_wave6_cockpit import cockpit_script
from tests.test_web_and_platforms import WebCase


class PersonalWeb(WebCase):
    def configure(self, **fields):
        return self.api("/api/platforms/external", dict(
            action="configure", confirm=True, agent_id=WEB, **fields))["preview"]

    def test_tunnel_to_stdio_and_live_scope_changes(self):
        self.hub.create_project("甲")
        jobs = []

        def spawn(args, **options):
            job = _FakeJob()
            jobs.append(job)
            return job, job

        self.start(tunnel_options={"spawn": spawn})
        client = self.root.parent / "tunnel-client.exe"
        client.write_bytes(b"fixture")
        url = "/api/platforms/tunnel"
        self.api(url, dict(action="path", confirm=True, path=str(client)))
        self.api(url, dict(action="save_credentials", confirm=True, tunnel_id=_ID, runtime_key=_SECRET))
        preview = self.configure(enabled=True, ideas=RW, project_policies={"甲": RW})
        self.assertEqual(preview["ideas"], {"甲": RW})
        self.assertEqual(self.api(url)["status"], "starting")
        profile = self.server.tunnel.profile.read_text("utf-8")
        command = json.loads(profile.split("command: ")[1].splitlines()[0])
        args = updates._command_args(command)
        self.assertEqual(Path(args[0]), PYTHON)
        self.assertEqual(args[-3:], ["--agent", WEB, "--propose-only"])
        with patch("tests.test_mcp.arguments", return_value=args[1:-3]):
            peer = PipePeer(self, "personal", agent=WEB, extra_args=["--propose-only"])
        self.assertEqual({t["name"] for t in peer.list_on_start()}, {"memory_idea_save", "memory_idea_search"})
        saved = peer.call(3, "memory_idea_save", scope="甲", request_id="one", body="按周分组")
        self.assertEqual((saved["status"], saved["state"]), ("saved", "considering"))
        item, = peer.call(4, "memory_idea_search", query="按周")["items"]
        self.assertEqual(item["mid"], saved["mid"])
        revised = peer.call(5, "memory_idea_save", request_id="two", body="每周三采样", **target(item))
        self.hub.create_project("乙")
        self.configure(project_policies={"甲": RW, "乙": READ})
        external.save_agent(self.hub, WEB, {"display_name": "个人网页"})
        current, = peer.call(6, "memory_idea_search", mid=item["mid"])["items"]
        self.assertEqual((current["body"], current["vuid"]), ("每周三采样", revised["vuid"]))
        final = peer.call(7, "memory_idea_save", request_id="three", body="每周五采样", **target(current))
        self.assertEqual(self.api("/api/ideas/" + saved["mid"])["vuid"], final["vuid"])
        self.configure(project_policies={"乙": READ})
        peer.rejected(8, "memory_idea_search", dict(mid=item["mid"]), "FORBIDDEN")
        self.configure(enabled=False)
        self.assertTrue(jobs[-1].closed)
        peer.rejected(9, "memory_idea_search", {}, "NOT_ENABLED")

    def test_project_and_category_limits(self):
        self.hub.create_project("甲")
        self.hub.create_project("乙")
        private = self.hub.idea_save("本机私有原文", scope="甲")
        self.start()
        allow = dict(read=True, write="allow")
        self.configure(enabled=True, ideas=allow, project_policies={"甲": allow})
        peer = PipePeer(self, "limits", agent=WEB, extra_args=["--propose-only"])
        peer.list_on_start()
        search, save = "memory_idea_search", "memory_idea_save"
        args = dict(scope="甲", body="分月记录", request_id="first")
        saved = peer.call(3, save, **args)
        self.assertEqual(saved["status"], "saved")
        peer.rejected(4, search, dict(mid=private["mid"]), "FORBIDDEN")
        peer.rejected(5, save, dict(args, scope="乙", request_id="other"), "FORBIDDEN")
        peer.rejected(6, search, dict(scope="乙"), "FORBIDDEN")
        self.configure(ideas=READ)
        self.assertEqual(peer.call(7, search)["total"], 1)
        peer.rejected(8, save, dict(args, request_id="read"), "FORBIDDEN")
        self.configure(ideas=WRITE)
        receipt = peer.call(9, save, **dict(args, request_id="blind"))
        self.assertEqual(receipt, dict(status="saved", message="已记为待验证灵感"))
        peer.rejected(10, search, dict(mid=saved["mid"]), "FORBIDDEN")
        self.configure(ideas=dict(read=False, write="propose"))
        self.assertEqual(peer.call(11, save, **dict(args, request_id="wait"))["status"], "queued")
        peer.rejected(12, search, {}, "FORBIDDEN")
        self.assertEqual([p["request_id"] for p in external.list_proposals(self.hub)], ["wait"])
        self.assertEqual(self.hub.idea_search()["total"], 3)
        self.configure(ideas=RW)
        self.assertEqual(peer.call(13, search)["total"], 1)
        self.configure(ideas=dict(read=False, write="off"))
        peer.rejected(14, search, {}, "FORBIDDEN")
        peer.rejected(15, save, dict(args, request_id="off"), "FORBIDDEN")

    def test_idea_only_setup_lists_the_available_tools(self):
        self.hub.create_project("甲")
        self.start()
        self.configure(enabled=True, ideas=RW, project_policies={"甲": RW})
        prompt = self.api("/api/platforms/external", dict(
            action="prompt", confirm=True, agent_id=WEB))["prompt"]
        self.assertIn("甲", prompt)
        self.assertIn("memory_idea_search", prompt)
        self.assertIn("memory_idea_save", prompt)
        self.assertNotIn("memory_recall", prompt)
        self.assertNotIn("memory_propose", prompt)

    def test_configured_connector_does_not_require_reconfirmation(self):
        result = cockpit_script("""
            const agent = {agent_id:'web_chatgpt_memory', display_name:'网页 ChatGPT', enabled:true,
                account_label:'个人', allowed_scopes:[], capabilities:{read:true, propose:true},
                project_policies:{}, ideas:{read:true, write:'write', personal_unscoped:true}};
            const card = renderExternalAgent(agent, ['global']).card;
            const result = {notice:nodeText(card), disabled:card.children[3].disabled};
        """)
        self.assertFalse(result["disabled"])
        self.assertIn("仅填到个人 Plus 的自定义 MCP 连接器，不要配置到实验室 Pro", result["notice"])
        self.assertNotIn("逐条授权", result["notice"])

    def test_loopback_requires_matching_origin_cookie_and_csrf(self):
        self.start()
        host = f"localhost:{self.server.server_port}"
        headers = dict(self.write_headers, Host=host, Origin="http://" + host)
        url = self.server.url
        self.assertEqual(request(url, headers={"Host": host})[0], 303)
        self.assertEqual(request(url, target="/api/overview", headers=headers)[0], 200)
        payload = json.dumps(dict(action="preview", confirm=True, agent_id=WEB)).encode()
        for key, value in (("Origin", self.origin), ("Origin", "https://outside.invalid"),
                           ("Host", "localhost:0"), ("Host", "other.invalid"), ("Origin", None),
                           ("Cookie", None), ("X-MemHub-CSRF", None), (None, None)):
            with self.subTest(key=key, value=value):
                sent = headers.copy()
                if key and value:
                    sent[key] = value
                elif key:
                    del sent[key]
                result = request(url, method="POST", target="/api/platforms/external", headers=sent,
                                 body=b"" if key else payload)
                self.assertEqual(result[0], 403 if key else 200)


class DesktopInbox(HubCase):
    def test_g_drive_is_not_a_cloud_directory(self):
        # 仅做路径运算，不打开真实盘符。目录和 Git 探测由隔离样例代替。
        root = Path(r"G:\样例")
        paths = Runtime(root / "程序", root / "资料", sandbox=root)
        cloud = root / "云盘"
        desktop = root / "桌面"
        target_dir = root / "本机"
        with patch.object(inbox, "plain_directory", side_effect=lambda p: p), \
                patch.object(Path, "lstat", side_effect=FileNotFoundError):
            self.assertEqual(inbox._destination(paths, target_dir, cloud), target_dir)
            inbox._check_restore(paths, desktop, desktop / "原件.txt", cloud)
            for protected in (cloud, paths.install_root, paths.user_root / "data", paths.user_root / "views"):
                with self.subTest(protected=protected):
                    with self.assertRaises(HubError):
                        inbox._destination(paths, protected / "目标", cloud)
                    with self.assertRaises(HubError):
                        inbox._check_restore(paths, protected, protected / "原件.txt", cloud)

    def test_reused_rule_destination_requires_new_preview(self):
        desktop, folder = self.root / "桌面", self.root / "分类"
        desktop.mkdir()
        folder.mkdir()
        source = desktop / "记录.txt"
        source.write_bytes(b"original")
        item, = inbox.scan_desktop_inbox(self.root, desktop_dir=desktop, rules={".txt": folder})["items"]
        move = dict(confirmed=True, src_path=item["src_path"], dst_dir=item["suggested_dst_dir"],
                    expected_size=item["file_size"], expected_mtime_ns=item["mtime_ns"],
                    expected_sha256=item["sha256"], dst_mode="suggested", on_conflict="rename",
                    suggested_source_id=item["suggested_source_id"],
                    suggested_dst_identity=item["suggested_dst_identity"])
        self.assertEqual(Path(move["dst_dir"]), folder)
        folder.rename(self.root / "原分类")
        folder.mkdir()
        result = inbox.apply_inbox_moves(self.root, [move], desktop_dir=desktop)
        self.assertEqual((result["moved"], result["failed"]), (0, 1))
        self.assertIn("重新扫描", result["items"][0]["error"])
        self.assertEqual(source.read_bytes(), b"original")
        self.assertFalse((folder / source.name).exists())
