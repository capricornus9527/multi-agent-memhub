"""Unit 5：项目管理使用真实本机 HTTP 会话和项目内独立临时根。"""
import os
from pathlib import Path
from unittest.mock import patch

from memhub import scope as workspace
from memhub.models import now
from tests.test_interfaces import request
from tests.test_web_and_platforms import WebCase


PROJECTS = "/api/projects"
UPDATE = PROJECTS + "/update"
REMOVE = PROJECTS + "/remove"
STATUS = PROJECTS + "/status"
SCAN = PROJECTS + "/scan-dirs"
ORGANIZE = PROJECTS + "/organize"


class ProjectTests(WebCase):
    def setUp(self):
        super().setUp()
        self.picks = []
        self.pick_options = []

        def picker(*, initial_dir, title):
            self.pick_options.append((initial_dir, title))
            return self.picks.pop(0)

        self.start(directory_picker=picker)

    def folder(self, name):
        path = self.root / name
        path.mkdir(parents=True)
        return os.path.normcase(path)

    def projects(self):
        return {s["scope"]: s for s in self.api("/api/overview")["scopes"]}

    def test_relay_policy_and_explicit_first_binding(self):
        self.hub.create_project("尚无目录")
        root = self.folder("主目录")
        self.hub.rebind_project("尚无目录", None, root)
        url = "/api/relay/"
        policy = self.api(url + "status")
        self.assertTrue(policy["auto_grant"])
        self.assertEqual(policy["projects"][0]["primary_workspace"], root)
        self.api(url + "configure", dict(enabled=1), status=400)
        self.api(url + "configure", dict(enabled=False, scope=None), status=400)
        self.api(url + "configure", dict(scope="尚无目录", enabled=False))
        self.api(url + "configure", dict(enabled=True))
        project, = self.api(url + "refresh", dict(scope="尚无目录", force=True))["projects"]
        self.assertFalse(project["enabled"])
        self.assertEqual([d["status"] for d in project["directions"]], ["disabled", "disabled"])

    def test_post_guards_and_exact_payloads(self):
        for route, body in (("/api/pick-directory", {}), (PROJECTS, dict(display_name="新建")), (UPDATE, dict(scope="a", archive=True)),
                            (REMOVE, dict(scope="a")), (STATUS, {}), (SCAN, {}),
                            (ORGANIZE, dict(action="save_scan_roots", scan_roots=[]))):
            with self.subTest(route=route):
                self.api(route, status=405)
                for key in ("Origin", "X-MemHub-CSRF"):
                    headers = dict(self.write_headers)
                    del headers[key]
                    self.assertEqual(request(self.server.url, target=route, method="POST", headers=headers)[0], 403)
                self.api(route, dict(body, extra=True), status=400)
                headers = {**self.write_headers, "Content-Length": "65537"}
                self.assertEqual(request(self.server.url, target=route, method="POST", headers=headers)[0], 413)
        self.assertEqual(request(self.server.url, target=STATUS, method="POST", headers=self.write_headers,
                                 body=b"{}".ljust(65536))[0], 200)
        for field in ("archive", "undo_archive", "restore", "pinned", "unbind", "unbind_all"):
            for value in (1, 0, "true", None):
                body = {"scope": "a", field: value}
                if field in ("undo_archive", "restore"):
                    body["expected_archived_at"] = now()
                if field == "unbind":
                    body["old_path"] = str(self.root)
                self.api(UPDATE, body, status=400)
        self.assertEqual(self.projects(), {})

    def test_picker_cancel_display_and_invalid_selections(self):
        route = "/api/pick-directory"
        for bad in (dict(initial_dir=False), dict(title=None), dict(initial_dir="a\0b"), dict(title="a\nb")):
            self.api(route, bad, status=400)
        path = self.folder("Test-中文/LLMBook")
        self.picks.extend([None, path, self.root.anchor, "relative", str(self.root / "missing")])
        self.assertEqual(self.api(route, {}), dict(cancelled=True, path=None))
        display = str(self.root / "Test-中文/LLMBook")
        self.assertEqual(self.api(route, dict(initial_dir=str(self.root), title="选择项目")),
                         dict(cancelled=False, path=display, display_path=display, normalized_path=path))
        self.assertEqual(self.pick_options, [(None, "选择文件夹"), (str(self.root), "选择项目")])
        for _ in range(3):
            self.api(route, {}, status=400)

    def test_symlink_parent_rejected_without_windows_link_privilege(self):
        target = self.folder("Parent/Child")
        parent = Path(target).parent
        scope = "Child"
        self.hub.create_project(scope)
        self.picks.append(target)
        with patch.object(Path, "is_symlink", lambda path: path == parent):
            self.api("/api/pick-directory", {}, status=400)
            data = self.api(ORGANIZE, dict(action="link_existing", items=[dict(scope=scope, new_path=target)]))
        self.assertEqual(data["results"][0]["status"], "skipped")
        self.assertEqual(self.projects()[scope]["paths"], [])

    def test_overview_and_on_demand_status(self):
        path = self.folder("history")
        project = self.api(PROJECTS, dict(display_name="项目", workspace_path=path))
        self.assertEqual(project["project"]["workspace_path"], path)
        self.assertTrue(project["project"]["can_remove"])
        self.assertEqual(set(project["receipt"]), {"scope", "workspace_path", "updated_at", "updated_device"})
        self.assertEqual(self.api(PROJECTS, dict(display_name="项目"))["scope"], "项目-2")
        task = self.hub.handoff("项目", "build", "继续", "进度", actor="codex", sync=False)
        for actor in ("user", "human", "user"):
            task = self.hub.supersede(task["mid"], expected_vuid=task["vuid"], actor=actor, body=actor, sync=False)
        self.api(UPDATE, dict(scope="项目", pinned=True))
        # 常驻管理台要复核本机文件有无重定向。绑定项目目录仍只在按需查询时探测。
        local_files = {self.root / "data/hub.sqlite3", self.root / "data/local_state.json"}
        realpath = os.path.realpath

        def local_only(filename, *args, **kwargs):
            self.assertIn(Path(filename), local_files, "首页不能解析项目目录或其他文件")
            return realpath(filename, *args, **kwargs)

        with patch("os.path.isdir", side_effect=AssertionError("首页不能探盘")) as isdir, \
                patch("os.path.realpath", side_effect=local_only):
            item = self.projects()["项目"]
        isdir.assert_not_called()
        self.assertEqual(item["paths"], [path])
        self.assertTrue(item["pinned"])
        self.assertFalse(item["can_remove"])
        self.assertEqual(item["origin_dir_name"], "history")
        self.assertEqual(item["active_handoff_count"], 1)
        self.assertEqual({a["actor"]: a["kind"] for a in item["actors"]},
                         dict(user="human", human="human", codex="agent"))
        with self.hub.db.read_strict() as conn:
            stamp = conn.execute("SELECT created_at FROM current_version WHERE mid=?", (task["mid"],)).fetchone()[0]
        statuses = {s["scope"]: s for s in self.api(STATUS, {})["scopes"]}
        self.assertEqual(statuses["项目"]["status"], "ok")
        self.assertEqual(statuses["项目-2"]["status"], "unbound")
        self.assertEqual(statuses["项目"]["actors"], item["actors"])
        self.assertEqual(next(a["last_active_at"] for a in item["actors"] if a["actor"] == "user"), stamp)
        Path(path).rmdir()
        self.assertEqual(self.api(STATUS, dict(scope="项目"))["scopes"][0]["status"], "missing")

    def test_precise_move_rename_unbind_and_conflicts(self):
        a, b, c = (self.folder(p) for p in ("first", "second", "destination"))
        scope = "主题"
        self.api(PROJECTS, dict(display_name=scope, workspace_path=a))
        self.api(UPDATE, dict(scope=scope, new_path=b))
        self.api(UPDATE, dict(scope=scope, display_name="新名称"))
        self.assertNotIn("workspace_path", self.projects()[scope])
        Path(a).rmdir()
        row, = self.api(STATUS, dict(scope=scope))["scopes"]
        self.assertEqual({p["path"]: p["status"] for p in row["paths"]}, {a: "missing", b: "ok"})
        target = Path(c) / ".memhub.json"
        target.write_text('{"scope":"other"}', encoding="utf-8")
        move = dict(scope=scope, old_path=a, new_path=c)
        for route, body in ((PROJECTS, dict(display_name=scope, workspace_path=b)),
                            (PROJECTS, dict(display_name=scope, workspace_path=c)), (UPDATE, move)):
            self.assertEqual(self.api(route, body, status=409)["code"], "CONFLICT")
        self.assertEqual(target.read_text("utf-8"), '{"scope":"other"}')
        target.unlink()
        receipt = self.api(UPDATE, move)
        self.assertEqual(receipt["former_name"], "新名称")
        self.assertCountEqual(receipt["old_paths"], [a, b])
        self.assertCountEqual(receipt["new_paths"], [b, c])
        self.assertEqual(receipt["actors"], [])
        self.api(UPDATE, move, status=409)
        self.api(UPDATE, dict(scope=scope, old_path=b, unbind=True))
        self.assertEqual(self.projects()[scope]["workspace_path"], c)
        self.api(UPDATE, dict(scope=scope, unbind_all=True))
        self.assertEqual(self.projects()[scope]["paths"], [])
        for bad in ("relative", str(Path(b) / "sub" / ".."), Path(b).anchor, False):
            self.api(PROJECTS, dict(display_name=scope, workspace_path=bad), status=400)
        self.assertEqual(set(self.projects()), {scope})

    def test_archive_receipt_undo_restore_and_pending(self):
        path = self.folder("work")
        self.api(PROJECTS, dict(display_name="demo", workspace_path=path))
        tasks = [self.hub.handoff("demo", str(i), str(i), "进度", actor="ai", sync=False) for i in range(101)]
        archive = dict(scope="demo", archive=True)
        with patch("memhub.local_state.now", return_value=now()):
            first = self.api(UPDATE, archive)
            self.assertEqual((first["former_name"], first["old_paths"], first["new_paths"]), ("demo", [path], [path]))
            self.assertEqual(first["actors"][0]["actor"], "ai")
            undo = dict(scope="demo", undo_archive=True, expected_archived_at=first["archived_at"])
            self.api(UPDATE, dict(undo, archive_handoffs=[]), status=400)
            self.assertEqual(self.api(UPDATE, undo)["status"], "ok")
            second = self.api(UPDATE, archive)
            self.assertGreater(second["archived_at"], first["archived_at"])
            self.assertEqual(self.api(UPDATE, undo)["status"], "skipped")
        self.assertEqual(self.projects()["demo"]["active_handoff_count"], 101)
        self.assertEqual(self.api("/api/overview")["active_handoff_count"], 0)
        rows = self.api(STATUS, dict(scope="demo"))["active_handoffs"]
        self.assertCountEqual([r["mid"] for r in rows], [t["mid"] for t in tasks])
        stale, current = tasks[:2]
        self.hub.supersede(stale["mid"], expected_vuid=stale["vuid"], body="新版本", sync=False)
        selected = [dict(mid=t["mid"], expected_vuid=t["vuid"]) for t in (stale, current)]
        restore = dict(scope="demo", restore=True, expected_archived_at=second["archived_at"])
        self.api(UPDATE, dict(restore, archive_handoffs=[dict(selected[0], extra=1)]), status=400)
        with patch.object(self.hub.local_state, "update_project_prefs", side_effect=OSError):
            result = self.api(UPDATE, dict(restore, archive_handoffs=selected))
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["skipped_handoffs"], [stale["mid"]])
        self.assertEqual(result["archived_handoffs"], [current["mid"]])
        with patch.object(self.hub.db, "write", side_effect=AssertionError):
            self.assertEqual(self.api(UPDATE, restore)["status"], "ok")
        self.assertEqual(self.api("/api/overview")["active_handoff_count"], 100)

    def test_manual_remove_and_batch_races(self):
        names = ("record", "renamed", "alias", "conflict", "empty", "recreated", "pending")
        receipts = [self.api(PROJECTS, dict(display_name=s))["receipt"] for s in names]
        self.hub.record("record", "fact", "内容", "正文", sync=False)
        self.api(UPDATE, dict(scope="renamed", display_name="新名称"))
        self.assertEqual(self.api(REMOVE, dict(scope="recreated"))["status"], "ok")
        self.api(PROJECTS, dict(display_name="recreated"))
        with self.hub.db.write() as conn:
            conn.execute("""UPDATE scope_meta SET aliases_json='["old"]' WHERE scope='alias'""")
            conn.execute("""INSERT INTO sync_conflict(fingerprint, entity_type, entity_key,
                         local_json, remote_json, created_at) VALUES('f','slot_collision','conflict','{}','{}',?)""",
                         (now(),))
        for name in ("global", "domain:test", "record", "alias", "old", "conflict"):
            self.assertEqual(self.api(REMOVE, dict(scope=name), status=409)["code"], "CONFLICT")
        self.assertEqual({s for s, p in self.projects().items() if p["can_remove"]},
                         {"empty", "recreated", "renamed", "pending"})
        self.api(REMOVE, dict(receipts=[receipts[4], dict(receipts[5], extra=True)]), status=400)
        change = self.hub.local_state.change_project_binding

        def fail_one(scope, *args, **kwargs):
            if scope == "pending":
                raise OSError
            return change(scope, *args, **kwargs)

        with patch.object(self.hub.local_state, "change_project_binding", fail_one):
            results = self.api(REMOVE, dict(receipts=receipts))["results"]
        self.assertEqual([r["status"] for r in results], ["skipped"] * 4 + ["removed", "skipped", "pending"])
        self.assertEqual(set(self.projects()), set(names) - {"empty", "pending"})

    def test_scan_links_existing_without_clone(self):
        root = self.folder("MyWork")
        name = "智能体学习-LLMBook"
        path = self.folder("MyWork/" + name)
        self.hub.record(name, "fact", "内容", "正文", sync=False)
        self.hub.handoff(name, "next", "继续", "进度", sync=False)
        scan = self.api(SCAN, dict(scan_roots=[root]))
        self.assertEqual(scan["untracked_dirs"], [])
        row, = scan["link_candidates"]
        self.assertEqual((row["path"], row["folder_name"], row["ambiguous"]), (path, name, False))
        self.assertEqual(row["matches"], [dict(scope=name, display_name=name, memory_count=2,
                                                active_handoff_count=1, reason="unbound_match")])
        self.assertEqual(row["display_path"], str(self.root / "MyWork" / name))
        stale = self.api(ORGANIZE, dict(action="batch_add", items=[dict(workspace_path=path)]))
        self.assertEqual(stale["results"][0]["status"], "skipped")
        result = self.api(ORGANIZE, dict(action="link_existing", items=[dict(scope=name, new_path=path)]))
        self.assertEqual(result["results"][0]["status"], "ok")
        self.assertEqual(result["summary"]["ok"], 1)
        self.assertEqual(list(self.projects()), [name])
        self.assertEqual(self.projects()[name]["count"], 2)
        self.assertEqual(self.projects()[name]["paths"], [path])
        self.assertEqual(self.api(SCAN, dict(scan_roots=[root]))["link_candidates"], [])
        info = self.api(STATUS, dict(scope=name))["scopes"][0]["paths"][0]
        self.assertEqual(info, dict(status="ok", path=path, display_path=row["display_path"]))
        self.assertEqual(workspace.display_workspace_path(path), row["display_path"])
        Path(path).rmdir()
        self.assertEqual(workspace.display_workspace_path(path), path)

    def test_unbound_exact_matches_and_independent_link_failures(self):
        root = self.folder("root")
        a, b, c, d = (self.folder("root/" + name) for name in ("MiXeD", "blocked", "ok", "mixed-more"))
        self.hub.create_project("Mixed")
        self.hub.create_project("other")
        self.api(UPDATE, dict(scope="other", display_name="MIXED"))
        self.hub.create_project("origin", a)
        self.hub.unbind_project("origin")
        self.hub.create_project("archived")
        self.api(UPDATE, dict(scope="archived", display_name="mixed"))
        self.hub.archive_project("archived")
        self.hub.record("global", "fact", "范围", "全局", sync=False)
        global_path = self.folder("root/global")
        scan = self.api(SCAN, dict(scan_roots=[root]))
        row, = scan["link_candidates"]
        self.assertTrue(row["ambiguous"])
        self.assertCountEqual([m["scope"] for m in row["matches"]], ["Mixed", "other", "origin"])
        self.assertCountEqual([r["path"] for r in scan["untracked_dirs"]], [b, c, d, global_path])
        Path(b, ".memhub.json").write_text('{"scope":"other"}', encoding="utf-8")
        items = [dict(scope="Mixed", new_path=p) for p in (a, a.upper(), b, "relative", c)]
        self.api(ORGANIZE, dict(action="link_existing", items=items + [dict(items[-1], old_path="")]), status=400)
        self.assertFalse(self.projects()["Mixed"]["paths"])
        results = self.api(ORGANIZE, dict(action="link_existing", items=items))["results"]
        self.assertEqual([r["status"] for r in results], ["skipped"] * 4 + ["ok"])
        self.assertEqual(results[2]["code"], "CONFLICT")
        self.assertEqual(self.projects()["Mixed"]["paths"], [c])

    def test_scan_classification_readonly_and_ignore(self):
        old = self.folder("old/Twin")
        other = self.folder("other/twin")
        fallback = self.folder("old/original")
        renamed = self.folder("old/renamed")
        for name, path in (("仅显示名", old), ("同名", other), ("回退", fallback)):
            self.hub.create_project(name, path)
        self.hub.rebind_project("回退", fallback, renamed)
        for path in (old, other, renamed):
            Path(path).rmdir()
        root = self.folder("new")
        moved = self.folder("new/TWIN")
        original = self.folder("new/ORIGINAL")
        display = self.folder("new/仅显示名")
        hint = self.folder("new/twin-old")
        hidden = self.folder("new/.legit")
        self.folder("new/.legit/nested")
        self.hub.create_project("收录", self.folder("new/tracked"))
        Path(root, "file.txt").touch()
        inaccessible = self.folder("new/noaccess")
        second = self.folder("another")
        extra = self.folder("another/extra")
        os.utime(display, (100, 100))
        roots = [root, second, root.upper(), str(self.root / "missing")]
        saved = self.api(ORGANIZE, dict(action="save_scan_roots", scan_roots=roots))
        self.assertEqual(len(saved["scan_roots"]), 3)

        def snapshot():
            return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.root.rglob("*")}

        before = snapshot()
        junction = os.path.isjunction

        def deny(path):
            if os.path.normcase(path) == inaccessible:
                raise PermissionError
            return junction(path)

        with patch("os.path.isjunction", deny), patch("memhub.local_state.file_lock", side_effect=AssertionError), \
                patch.object(self.hub.db, "write", side_effect=AssertionError):
            data = self.api(SCAN, {})
        self.assertEqual(snapshot(), before)
        self.assertEqual([r["status"] for r in data["roots"]], ["ok", "ok", "missing"])
        found = {r["path"]: r for r in data["moved_candidates"]}
        self.assertEqual(set(found), {moved, original})
        self.assertTrue(found[moved]["ambiguous"])
        self.assertFalse(found[moved]["selected"])
        self.assertCountEqual([c["old_path"] for c in found[moved]["candidates"]], [old, other])
        self.assertEqual(found[original]["candidates"], [dict(scope="回退", old_path=renamed)])
        paths = [r["path"] for r in data["untracked_dirs"]]
        self.assertCountEqual(paths, [display, hidden, hint, extra])
        self.assertEqual(paths[-1], display)
        for path in (moved, hidden):
            self.api(ORGANIZE, dict(action="ignore_dir", path=path))
        data = self.api(SCAN, dict(scan_roots=[root]))
        self.assertCountEqual(data["ignored_dirs"], [moved, hidden])
        self.assertFalse({moved, hidden} & {r["path"] for r in data["moved_candidates"] + data["untracked_dirs"]})
        self.api(ORGANIZE, dict(action="unignore_dir", path=moved))
        self.assertIn(moved, {r["path"] for r in self.api(SCAN, {})["moved_candidates"]})
        self.api(PROJECTS, dict(display_name="手工", workspace_path=hidden))

    def test_scan_single_root_limit(self):
        root = self.folder("many")
        for i in range(501):
            Path(root, str(i)).mkdir()
        result = self.api(SCAN, dict(scan_roots=[root]))
        self.assertEqual(len(result["untracked_dirs"]), 500)
        self.assertTrue(result["roots"][0]["truncated"])

    def test_organize_payloads_checked_before_any_write(self):
        path = self.folder("input")
        for action, fields in (
                ("save_scan_roots", dict(scan_roots=[path])), ("ignore_dir", dict(path=path)),
                ("unignore_dir", dict(path=path)), ("batch_add", dict(items=[dict(workspace_path=path)])),
                ("rebind_only", dict(items=[])), ("rebind_and_archive", dict(items=[]))):
            self.api(ORGANIZE, dict(action=action, **fields, pinned=1), status=400)
        for item in (dict(workspace_path=path, extra=True), dict(workspace_path=False),
                     dict(workspace_path=path, display_name=1), None):
            self.api(ORGANIZE, dict(action="batch_add", items=[dict(workspace_path=path), item]), status=400)
        self.assertEqual(self.projects(), {})

    def test_batch_add_preflight_partial_failure_and_receipt_undo(self):
        a, b, c, d, e = (self.folder(p) for p in "abcde")
        Path(b).rmdir()
        items = [dict(workspace_path=p) for p in (a, b, c, a.upper(), d, e)]
        items[2]["display_name"] = "需要保留"
        change = self.hub.local_state.change_project_binding

        def fail_one(scope, *args, **kwargs):
            if scope == "d":
                raise PermissionError
            return change(scope, *args, **kwargs)

        with patch.object(self.hub.local_state, "change_project_binding", fail_one):
            results = self.api(ORGANIZE, dict(action="batch_add", items=items))["results"]
        self.assertEqual([r["status"] for r in results], ["skipped", "skipped", "ok", "skipped", "pending", "ok"])
        self.assertEqual(set(self.projects()), {"需要保留", "d", "e"})
        self.assertEqual(results[4]["receipt"]["workspace_path"], d)
        self.api(UPDATE, dict(scope="需要保留", old_path=c, new_path=a))
        undo = self.api(REMOVE, dict(receipts=[r["receipt"] for r in results if r["status"] == "ok"]))
        self.assertEqual([r["status"] for r in undo["results"]], ["skipped", "removed"])
        self.assertEqual(self.projects()["需要保留"]["paths"], [a])

    def test_rebind_actions_and_combined_receipt(self):
        items = []
        for name in ("A", "B", "C", "D"):
            old, new = self.folder("old/" + name), self.folder("new/" + name)
            self.hub.create_project(name, old)
            Path(old).rmdir()
            items.append(dict(scope=name, old_path=old, new_path=new))
        self.hub.record("A", "fact", "原项目", "正文", actor="ai", sync=False)
        conflict = dict(items[1], new_path=items[0]["new_path"])
        data = self.api(ORGANIZE, dict(action="rebind_only", items=[items[0], conflict, items[2]]))
        self.assertEqual([r["status"] for r in data["results"]], ["skipped", "skipped", "ok"])
        self.assertEqual(self.projects()["A"]["paths"], [items[0]["old_path"]])
        self.assertIsNone(self.projects()["C"]["archived_at"])
        Path(items[3]["new_path"]).rmdir()
        data = self.api(ORGANIZE, dict(action="rebind_and_archive", items=[items[0], items[3], items[1]]))
        self.assertEqual([r["status"] for r in data["results"]], ["ok", "skipped", "ok"])
        a, b = data["receipt"]["projects"]
        self.assertEqual((a["former_name"], b["former_name"]), ("A", "B"))
        self.assertEqual(a["actors"][0]["actor"], "ai")
        self.assertEqual((a["old_paths"], a["new_paths"]), ([items[0]["old_path"]], [items[0]["new_path"]]))
        self.assertEqual({s for s, r in self.projects().items() if r["archived_at"]}, {"A", "B"})

    def check_link(self, create):
        parent = self.folder("scan")
        link = Path(self.folder("scan/link"))
        real = self.folder("target")
        safe = self.folder("scan/safe")
        self.assertEqual(len(self.api(SCAN, dict(scan_roots=[parent]))["untracked_dirs"]), 2)
        link.rmdir()
        try:
            create(real, link)
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 1314):
                raise
            self.skipTest(str(exc))
        self.addCleanup(link.rmdir)
        data = self.api(SCAN, dict(scan_roots=[parent]))
        self.assertEqual([r["path"] for r in data["untracked_dirs"]], [safe])
        items = [dict(workspace_path=str(link)), dict(workspace_path=safe)]
        results = self.api(ORGANIZE, dict(action="batch_add", items=items))["results"]
        self.assertEqual([r["status"] for r in results], ["skipped", "ok"])
        self.assertEqual(set(self.projects()), {"safe"})
        self.picks.append(str(link))
        self.api("/api/pick-directory", {}, status=400)
        failed = self.api(ORGANIZE, dict(action="link_existing", items=[dict(scope="safe", new_path=str(link))]))
        self.assertEqual(failed["results"][0]["status"], "skipped")

    def test_real_junction_after_scan(self):
        import _winapi
        self.check_link(lambda real, link: _winapi.CreateJunction(real, str(link)))

    def test_real_symlink_after_scan(self):
        self.check_link(lambda real, link: link.symlink_to(real, target_is_directory=True))
