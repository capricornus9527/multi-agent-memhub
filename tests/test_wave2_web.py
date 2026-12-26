"""Wave 2 管理台。复用真实本机 HTTP 会话和项目内隔离根。"""
import os
from pathlib import Path
import re
import sqlite3
import stat
from types import SimpleNamespace
from unittest.mock import Mock, patch

from memhub import platforms, web
from memhub.models import now
from memhub.service import Service
from tests.test_interfaces import request
from tests.test_web_and_platforms import WebCase


class BrowseTests(WebCase):
    def test_browse_and_platform_assets(self):
        self.start()
        html, script = (request(self.server.url, target=path, headers=self.auth)[2].decode()
                        for path in ("/", "/assets/app.js"))
        nav, = re.findall(r"<nav\b[^>]*>(.*?)</nav>", html, re.S)
        self.assertEqual(nav.count("<button"), 6)
        self.assertEqual(re.findall(r'data-page="([^"]+)"', nav),
                         ["projects", "profile", "steward", "external", "platforms", "tools"])
        for title in ("项目进展", "个人记忆", "记忆管家", "外部助手", "平台与 MCP", "工具与设置"):
            self.assertIn(title, nav)
        self.assertNotRegex(script, r"innerHTML|outerHTML|insertAdjacentHTML|document\.write")
        for name in ("memActor", "memStatus", "mergeScopeBtn"):
            self.assertIn(f'id="{name}"', html)
            self.assertIn(f"$('{name}')", script)
        for term in ("打开本机 Markdown 文件", "设为必守规矩", "仅本机", "已归档", "vuid", "/api/scopes/merge",
                     "协作规则模板", "rules_template"):
            self.assertIn(term, script)

    def test_readonly_overview_and_gets_without_local_state(self):
        entry = self.hub.record("demo", "fact", "活跃", "内容", actor="z")
        self.hub.record("demo", "fact", "过期", "历史", actor="a", expires_at="2000-01-01T00:00:00Z")
        other = self.hub.record("demo", "pitfall", "已归档", "旧", actor="z")
        self.hub.set_archived(other["mid"], True)
        with self.hub.db.write() as conn:
            conn.execute("INSERT INTO scope_meta VALUES(?,?,?,?,?)",
                         ("demo", "示例", '["旧名"]', now(), self.hub.device_id))
        self.hub.local_state.path.unlink()
        self.hub.local_state.lock.unlink()
        self.hub = Service(self.root, initialize=False)

        def snapshot():
            return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.root.rglob("*")}

        before = snapshot()
        self.assertFalse(any(p.name.endswith(("-wal", "-shm")) for p in before))
        self.start()
        self.assertEqual(snapshot(), before)
        with patch.object(self.hub.local_state, "read", side_effect=AssertionError), \
                patch.object(self.hub.db, "write", side_effect=AssertionError), \
                patch("memhub.db.sqlite3.connect", wraps=sqlite3.connect) as connect:
            summary = self.api("/api/overview")
            self.api("/api/memories?actor=z&status=active")
            self.api(f"/api/memories/{entry['mid']}/timeline")
            self.api("/api/conflicts")
            self.api("/api/platforms")
            self.api("/api/cloud/conflicts")
            self.assertEqual(self.api("/api/cloud/status", status=409)["code"], "INVALID_STATE")
            for path in ("/", "/assets/app.js", "/assets/app.css", "/assets/icon.ico", "/api/lifecycle"):
                self.assertIn(request(self.server.url, target=path, headers=self.auth)[0], (200, 204))
            for call in connect.call_args_list:
                self.assertEqual(call.args, (self.hub.db.path.as_uri() + "?mode=ro",))
                self.assertTrue(call.kwargs["uri"])
        self.assertFalse(self.hub.local_state.path.exists())
        self.assertEqual(snapshot(), before)
        self.assertEqual(summary["actors"], ["a", "z"])
        project, = summary["scopes"]
        self.assertEqual({a["actor"]: a["kind"] for a in project.pop("actors")}, {"a": "agent", "z": "agent"})
        self.assertEqual(project, dict(scope="demo", count=3, active_count=1, display_name="示例",
                                       aliases=["旧名"], archived_at=None, pinned=False, origin_dir_name="",
                                       paths=[], active_handoff_count=0, can_remove=False))

    def test_gets_see_uncheckpointed_wal(self):
        self.start()
        with self.hub.db.read() as reader:
            reader.execute("SELECT count(*) FROM memory").fetchone()
            entry = self.hub.record("项目", "fact", "新提交", "仍在 WAL", sync=False)
            self.assertEqual(self.api("/api/overview")["memories"], 1)
            self.assertEqual(self.api("/api/memories")["items"][0]["vuid"], entry["vuid"])
            self.assertEqual(self.api(f"/api/memories/{entry['mid']}/timeline")["items"][0]["rev"], 1)
            self.assertEqual(self.api("/api/conflicts")["pending"][0]["mid"], entry["mid"])

    def test_status_actor_and_legacy_filters(self):
        with patch("memhub.service.now", return_value="2001-01-01T00:00:00.000000Z"):
            self.hub.record("old", "fact", "早期", "共同词", actor="a")
        self.hub.record("demo", "fact", "近期", "共同词", actor="b")
        self.hub.record("demo", "pitfall", "过期", "共同词", actor="a", expires_at="2000-01-01T00:00:00Z")
        archived = self.hub.record("old", "pitfall", "归档", "共同词", actor="b")
        self.hub.set_archived(archived["mid"], True)
        self.start()
        for query, expected in (
            ("status=active", {"早期", "近期"}), ("include_expired=0", {"早期", "近期"}),
            ("status=with_expired", {"早期", "近期", "过期"}), ("include_expired=1", {"早期", "近期", "过期"}),
            ("status=archived", {"归档"}), ("status=recent_7d", {"近期"}),
            ("actor=a", {"早期"}), ("actor=b&status=archived", {"归档"}),
            ("scope=demo&actor=a&include_expired=1", {"过期"}),
        ):
            with self.subTest(query=query):
                page = self.api("/api/memories?" + query)
                self.assertEqual({item["title"] for item in page["items"]}, expected)
                self.assertEqual(page["total_matched"], len(expected))
        for query in ("status=active&include_expired=0", "status=archived&include_expired=1",
                      "status=all", "actor=", "status=", "actor=a&actor=b", "extra=0"):
            self.assertEqual(self.api("/api/memories?" + query, status=400)["code"], "INVALID_ARGUMENT")

    def test_platform_rules_without_database(self):
        self.start()
        with patch("sqlite3.connect", side_effect=AssertionError):
            cards = self.api("/api/platforms")["items"]
            self.assertFalse((self.root / "integrations").exists())
            cards.append(self.api("/api/platforms", {"id": "other", "name": "示例"}))
            for card in cards:
                rules = card["rules_template"]
                self.assertEqual(rules, platforms.render_collaboration_rules(card, root=self.root))
                for term in ("memory_meta", "memory_recall", "workspace_path", "near_duplicate",
                             "memory_supersede", "force=true", "memory_handoff", "expected_vuid",
                             "expected_vid", "global", "domain:*", "private", "账号密码", "密钥"):
                    self.assertIn(term, rules)
            self.api("/api/platforms/other/export", {})
            self.api("/api/platforms/other", {}, method="DELETE")


class GovernanceTests(WebCase):
    def setUp(self):
        super().setUp()
        self.entry = self.hub.record("old", "decision", "决定", "原文", slot="storage")
        self.base = "/api/memories/" + self.entry["mid"] + "/"
        self.merge = "/api/scopes/merge"
        self.pair = dict(source_scope="old", target_scope="new")
        self.start(md_opener=Mock())

    def revision(self, query=""):
        item, = self.api("/api/memories" + query)["items"]
        return dict(expected_vuid=item["vuid"], expected_meta=item["meta_revision"])

    def test_metadata_restore_and_slot_conflict(self):
        for pinned, visibility in ((True, "private"), (False, "shareable")):
            self.api(self.base + "pin", dict(pinned=pinned))
            self.api(self.base + "visibility", dict(visibility=visibility, **self.revision()))
            for path in ("/api/memories", self.base + "timeline"):
                item, = self.api(path)["items"]
                self.assertEqual((item["pinned"], item["visibility"], item["vuid"]),
                                 (int(pinned), visibility, self.entry["vuid"]))
        archive = self.base + "archive"
        close = dict(archived=True, request_id="close", **self.revision())
        stamp = self.api(archive, close)["archived_at"]
        self.assertTrue(stamp)
        self.assertEqual(self.api("/api/memories")["items"], [])
        restore = dict(archived=False, request_id="restore", **self.revision("?status=archived"))
        self.assertIsNone(self.api(archive, restore)["archived_at"])
        # 归档响应丢失后重试，不能重写时间或撤销另一窗口的恢复。
        self.assertEqual(self.api(archive, close)["archived_at"], stamp)
        self.assertEqual(self.api(archive, dict(close, request_id="stale"), status=409)["code"], "VERSION_CONFLICT")
        old = dict(archived=True, request_id="old", **self.revision())
        self.hub.supersede(self.entry["mid"], self.entry["vid"], body="新版")
        self.assertEqual(self.api(archive, old, status=409)["code"], "VERSION_CONFLICT")
        self.api(archive, dict(archived=True, request_id="again", **self.revision()))
        restore = dict(archived=False, request_id="blocked", **self.revision("?status=archived"))
        self.hub.record("old", "decision", "新决定", "内容", slot="storage")
        self.assertEqual(self.api(archive, restore, status=409)["code"], "SLOT_CONFLICT")
        archived, = self.api("/api/memories?status=archived")["items"]
        self.assertEqual(archived["mid"], self.entry["mid"])

    def test_write_guards_methods_and_payloads(self):
        for path, bad in ((self.base + "archive", dict(archived=1, request_id="bad", **self.revision())),
                          (self.base + "pin", {"pinned": "true"}),
                          (self.base + "visibility", {"visibility": "public"}),
                          (self.base + "open-md", {"path": "file.md"}),
                          (self.merge, dict(self.pair, preview=1))):
            with self.subTest(path=path):
                # 鉴权、方法和停服检查先于读取正文，Windows 下避免向已关闭的连接发送正文。
                for key in ("Host", "Origin", "Cookie", "X-MemHub-CSRF"):
                    headers = {**self.write_headers, key: "invalid"}
                    status, _, _ = request(self.server.url, target=path, method="POST", headers=headers)
                    self.assertEqual(status, 403, key)
                for method in ("GET", "DELETE", "PATCH"):
                    status, headers, _ = request(self.server.url, target=path, method=method, headers=self.write_headers)
                    self.assertEqual((status, headers["Allow"]), (405, "POST"))
                for data in (bad, dict(bad, extra=True)):
                    self.assertEqual(self.api(path, data, status=400)["code"], "INVALID_ARGUMENT")
        self.api("/api/memories", method="POST", status=405)
        self.api(self.merge, {"source_scope": "old"}, status=400)
        self.api(self.merge, dict(self.pair, target_scope=123), status=400)
        self.api(self.base + "pin", {"pinned": True, "body": "禁止"}, status=400)
        self.api(self.base + "archive", {"archived": True}, status=400)
        with self.server.condition:
            self.server.stopping = True
        self.assertEqual(self.api(self.base + "pin", method="POST", status=503)["code"], "STOPPING")
        self.assertFalse(self.hub.browse()["items"][0]["pinned"])

    def test_merge_preview_conflict_and_commit(self):
        state = self.hub.local_state
        state.record_scope_binding(str(self.root), "old")
        target = self.hub.record("new", "decision", "另一个决定", "新", slot="storage")
        view = Path(self.api("/api/memories?scope=old")["items"][0]["md_abs_path"])
        before = state.path.read_bytes(), view.read_bytes(), self.hub.verify()
        with patch.object(self.hub.db, "write", side_effect=AssertionError):
            report = self.api(self.merge, dict(self.pair, preview=True))
        self.assertFalse(report["can_merge"])
        self.assertEqual(report["conflicts"], [dict(code="SLOT_CONFLICT", slot="storage", kind="decision",
                                                    source_mid=self.entry["mid"], target_mid=target["mid"])])
        self.assertEqual(self.api(self.merge, dict(self.pair, preview=False), status=409)["code"], "SLOT_CONFLICT")
        self.assertEqual((state.path.read_bytes(), view.read_bytes(), self.hub.verify()), before)
        self.api(f"/api/memories/{target['mid']}/archive",
                 dict(archived=True, request_id="merge", **self.revision("?scope=new")))
        report = self.api(self.merge, dict(self.pair, preview=True))
        self.assertTrue(report["can_merge"])
        self.assertEqual(report["move_count"], 1)
        self.assertTrue(view.is_file())
        self.assertFalse(self.api(self.merge, self.pair)["dry_run"])
        self.assertFalse(view.exists())
        moved, = self.api("/api/memories?scope=new")["items"]
        self.assertEqual(moved["mid"], self.entry["mid"])
        self.assertTrue(Path(moved["md_abs_path"]).is_file())
        scope, = self.api("/api/overview")["scopes"]
        self.assertEqual((scope["scope"], scope["aliases"]), ("new", ["old"]))
        local = state.read_readonly()
        self.assertEqual(list(local["path_to_scope"].values()), ["new"])
        self.assertEqual(local["dir_hints"], {"new": list(local["path_to_scope"])})

    def test_slot_taken_after_preview_preserves_source(self):
        preview = self.api(self.merge, dict(self.pair, preview=True))
        self.assertTrue(preview["can_merge"])
        self.hub.record("new", "decision", "并发占槽", "内容", slot="storage")
        before = self.api("/api/memories")
        self.assertEqual(self.api(self.merge, self.pair, status=409)["code"], "SLOT_CONFLICT")
        self.assertEqual(self.api("/api/memories"), before)
        self.assertFalse(self.api(self.merge, dict(self.pair, preview=True))["can_merge"])


class OpenMarkdownTests(WebCase):
    def setUp(self):
        super().setUp()
        entry = self.hub.record("项目", "fact", "打开", "内容")
        self.url = "/api/memories/" + entry["mid"] + "/open-md"
        self.views = self.root / "views"
        self.path, = self.views.glob(f"*/*/{entry['mid']}.md")
        self.opener = Mock()
        self.start(md_opener=self.opener)

    def denied(self, status=403):
        error = self.api(self.url, {}, status=status)
        self.assertEqual(error["code"], "FORBIDDEN" if status == 403 else "NOT_FOUND")
        self.opener.assert_not_called()

    def test_open_by_id_only_and_missing(self):
        self.opener.side_effect = lambda path: self.assertEqual(self.server.active_writes, 1)
        for body in (None, {}):
            self.api(self.url, body, method="POST")
            self.opener.assert_called_once_with(self.path.resolve(strict=True))
            self.opener.reset_mock()
        self.api(self.url + "?path=x", {}, status=400)
        self.api(self.url, {"path": str(self.path)}, status=400)
        self.api("/api/memories/" + "0" * 32 + "/open-md", {}, status=404)
        self.path.unlink()
        self.denied(404)
        self.path.mkdir()
        self.denied()
        self.views.rename(self.root / "missing-views")
        self.denied(404)

    def test_extension_traversal_and_realpath_escape(self):
        other = self.path.with_suffix(".txt")
        other.touch()
        external = self.root / "outside.md"
        external.touch()
        for rel in (other.relative_to(self.views), Path("..") / external.name, external):
            with self.subTest(rel=rel), patch.object(web, "relative_path", return_value=rel):
                self.denied()
        realpath = os.path.realpath

        def redirected(path, *, strict=False):
            if Path(path) == self.path:
                self.assertTrue(strict)
                return str(external)
            return realpath(path, strict=strict)

        with patch.object(os.path, "realpath", redirected):
            self.denied()

    def test_each_component_rejects_links_junctions_and_reparse_attributes(self):
        original = Path.lstat
        for target in (self.views, self.path.parent.parent, self.path.parent, self.path):
            def reparse(path):
                info = original(path)
                if path == target:
                    return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return info

            with self.subTest(target=target, kind="symlink"), patch.object(Path, "is_symlink", lambda p: p == target):
                self.denied()
            with self.subTest(target=target, kind="junction"), patch.object(os.path, "isjunction", lambda p: p == target):
                self.denied()
            with self.subTest(target=target, kind="reparse"), patch.object(Path, "lstat", reparse):
                self.denied()

    def test_file_and_directory_links(self):
        for target in (self.path, self.path.parent):
            original = target.rename(self.root / target.name)
            try:
                target.symlink_to(original, target_is_directory=original.is_dir())
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 1314):
                    raise
                # 无创建权限时，模拟 lstat 对链接本身的返回值，仍走完整 HTTP 请求。
                lstat = Path.lstat
                link = SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                with patch.object(Path, "lstat", lambda p: link if p == target else lstat(p)):
                    self.denied()
            else:
                self.denied()
                target.unlink()
            original.rename(target)

    def test_real_junction(self):
        import _winapi
        parent = self.path.parent
        original = parent.rename(self.root / "external")
        try:
            _winapi.CreateJunction(str(original), str(parent))
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 1314):
                raise
            with patch.object(os.path, "isjunction", lambda p: p == self.views):
                self.denied()
            return
        self.addCleanup(parent.rmdir)
        self.assertTrue(parent.is_junction())
        self.denied()
