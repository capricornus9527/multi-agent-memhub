"""V1.4.6 批次 3A 的隔离验收。"""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from memhub import ideas, lineage, prompts, rules_writer, search
from memhub.catalog import Catalog
from memhub.context_pack import build_context_pack, web_brief
from memhub.models import HubError
from memhub.roundtable.adapters import AdapterResult, get_adapter
from memhub.roundtable.engine import RoundtableEngine
from memhub.roundtable.protocol import build_turn_prompt, delivery_prompt, local_cli
from memhub.roundtable.store import RoundtableStore
from tests.common import HubCase, fixture_header
from tests.test_archive_m1 import chat
from tests.test_roundtable_store import web_revision
from tests.test_wave6_cockpit import cockpit_script
from tests.test_web_and_platforms import WebCase


class QueryUsability(HubCase):
    def setUp(self):
        super().setUp()
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=1))

    def overlap(self, module, name, change):
        read = getattr(module, name)
        changed = False

        def during(*args, **kwargs):
            nonlocal changed
            result = read(*args, **kwargs)
            if not changed:
                changed = True
                self.pool.submit(change).result(timeout=10)
            return result

        return patch.object(module, name, during)

    def test_recall_rechecks_before_tracking_session(self):
        hub = self.hub
        item = hub.record("甲", "fact", "进展", "初稿", sync=False)

        def edit():
            hub.supersede(item["mid"], expected_vuid=item["vuid"], body="最新", sync=False)

        with self.overlap(search, "recall", edit):
            result = hub.recall("甲", session_id="current")
        self.assertEqual([r["body"] for r in result["items"]], ["最新"])
        self.assertFalse(hub.recall("甲", session_id="current")["items"])
        with hub.db.read_strict() as db:
            self.assertEqual(db.execute("SELECT recall_count FROM memory_usage").fetchone()[0], 1)

    def test_no_delivery_after_revocation_or_archive(self):
        hub = self.hub
        hub.archive.initialize()
        item = hub.record("甲", "fact", "已撤回", "旧依据", sync=False)
        with self.overlap(search, "recall", lambda: hub.archive.record_tombstone(
                "retracted_belief", item["vuid"])):
            self.assertFalse(hub.recall("甲")["items"])
        hub.idea_save("灵感甲", scope="甲")
        hub.record("甲", "fact", "普通", "内容", sync=False)
        with self.overlap(ideas, "search", lambda: hub.archive_project("甲")):
            self.assertFalse(hub.idea_search(scope="甲")["items"])
        self.assertFalse(hub.recall("甲")["items"])

    def test_read_restarts_with_fresh_sources_and_is_bounded(self):
        hub = self.hub
        item = hub.handoff("甲", "task", "今日", "内容", sync=False)
        hub.create_project("乙")
        for i, query in enumerate((lambda: hub.brief("甲"), lambda: hub.meta(scope="甲"),
                                   lambda: hub.meta(scope="甲", detail="compact"), lambda: hub.timeline(mid=item["mid"]))):
            with self.subTest(i=i), self.overlap(
                    hub.archive, "tombstone_filter", lambda: hub.idea_save(f"旁支{i}", scope="乙")):
                self.assertIn(item["vuid"], json.dumps(query()))
        with patch.object(ideas, "search", side_effect=HubError("DB_BUSY", "持续占用")) as read:
            with self.assertRaisesRegex(HubError, "持续占用"):
                hub.idea_search()
            self.assertTrue(1 < read.call_count <= 5)
        with patch.object(ideas, "search", side_effect=HubError("FORBIDDEN", "撤权")) as read:
            with self.assertRaisesRegex(HubError, "撤权"):
                hub.idea_search()
            read.assert_called_once()

    def test_automatic_timeline_retry_cannot_disclose_withdrawn_material(self):
        hub = self.hub
        hub.archive.initialize()
        for scope in ("撤回", "归档条目", "归档项目"):
            item = hub.record(scope, "fact", "历史", "刚被撤回的正文", sync=False)
            change = {
                "撤回": lambda: hub.archive.record_tombstone("retracted_belief", item["vuid"]),
                "归档条目": lambda: hub.set_archived(item["mid"], True),
                "归档项目": lambda: hub.archive_project(scope),
            }[scope]
            with self.subTest(scope=scope), self.overlap(hub.archive, "tombstone_filter", change):
                self.assertFalse(hub.timeline(mid=item["mid"])["items"])


class OperationUsability(WebCase):
    def test_overview_without_archive_never_reads_grants(self):
        self.start()
        self.hub.record("demo", "fact", "标题", "主库记录", sync=False)
        self.assertFalse(self.hub.archive.path.exists())
        with patch("memhub.archive.Archive.grants", side_effect=AssertionError), \
                patch("memhub.archive.Archive._read", side_effect=AssertionError):
            self.assertEqual(self.api("/api/overview")["memories"], 1)

    def test_background_refresh_only_for_changed_open_target(self):
        opened = []
        self.start(md_opener=opened.append)
        folder = self.root / "资料"
        folder.mkdir()
        path = folder / "README.md"
        path.write_text("原版", "utf-8")
        cat = Catalog(self.root)
        cat.add_source("project_docs", path=folder)
        cat.scan()
        old, = cat.search()["items"]
        entered, release = threading.Event(), threading.Event()
        from memhub import catalog
        extract = catalog._extract
        workers = []

        def slow(*args):
            workers.append(threading.current_thread())
            entered.set()
            release.wait(10)
            return extract(*args)

        with patch.object(catalog, "_extract", slow):
            try:
                path.write_text("修订内容", "utf-8")
                self.api("/api/catalog/open", dict(id=old["id"]))
                self.assertEqual(opened, [path])
                self.assertTrue(entered.wait(2))
                self.assertTrue(workers[0].is_alive())
            finally:
                release.set()
                for worker in workers:
                    worker.join(5)
        fresh, = cat.search()["items"]
        self.assertIn("修订内容", fresh["summary"])
        self.assertEqual(cat.resolve_open_target(fresh["id"], on_stale=self.fail), path)
        with cat.write() as db:
            db.execute("DROP TABLE catalog_file")
        entered.clear()
        with patch.object(catalog, "_extract", slow):
            self.api("/api/catalog/open", dict(id=fresh["id"], mode="folder"))
            self.assertEqual(opened[-1], folder)
            self.assertTrue(entered.wait(2))
            workers[-1].join(5)
        with cat.read() as db:
            self.assertIsNotNone(db.execute("SELECT ino FROM catalog_file").fetchone())

    def test_open_from_old_search_and_recheck_boundary(self):
        opened = []
        self.start(md_opener=opened.append)
        folder = self.root / "资料"
        folder.mkdir()
        path = folder / "README.md"
        path.write_text("旧摘要", "utf-8")
        cat = Catalog(self.root)
        sid = cat.add_source("project_docs", path=folder)["id"]
        cat.scan()
        old, = self.api("/api/catalog/search")["items"]
        previous = path.stat()
        tmp = folder / "replacement"
        tmp.write_text("最新版正文", "utf-8")
        tmp.replace(path)
        self.assertNotEqual(previous.st_ino, path.stat().st_ino)
        args = dict(id=old["id"], expected_source_id=sid)
        self.api("/api/catalog/open", dict(args, expected_version=old["version"]))
        self.assertEqual(opened[0].read_text("utf-8"), "最新版正文")
        cat.scan()
        fresh, = cat.search()["items"]
        self.assertNotEqual(old["id"], fresh["id"])
        # 用旧搜索页真实按钮生成请求，再交给隔离 HTTP 服务打开重扫后的同一路径。
        clicks = cockpit_script("""
            const result = [];
            state.catalogItems = [""" + json.dumps(old) + """];
            state.selectedCatalogId = state.catalogItems[0].id;
            api = async (url, body) => result.push([url, body]);
            showToast = () => {};
            renderCatalogDetail();
            const actions = $('catalogDetail').children[3].children;
            for (const button of actions) {
              if (['直接打开文件','打开所在文件夹'].includes(nodeText(button))) button.onclick();
            }
        """)
        for url, body in clicks:
            self.api(url, body)
        outside = self.root / "无关.md"
        outside.write_text("禁止", "utf-8")
        with cat.write() as db:
            db.execute("INSERT INTO catalog_meta VALUES(?,?,0,0)", (sid, str(outside)))
            db.execute("UPDATE catalog_item SET path=? WHERE id=?", (str(outside), fresh["id"]))
        self.api("/api/catalog/open", dict(id=fresh["id"]), status=403)
        self.assertEqual(opened, [path, path, folder])

    def test_moderate_and_strict(self):
        folder = self.root.parent / "codex"
        folder.mkdir()
        prompts.set_host_root(self.root, "codex", str(folder))
        path = folder / "AGENTS.md"
        path.write_text("<!-- MEMOBRIDGE:SHARED:START -->\n旧规则\n<!-- MEMOBRIDGE:SHARED:END -->\n", "utf-8")

        def apply(text):
            return self.hub.rule_propose_or_apply(host_id="codex", content=text, reason="工程规范")["status"]

        self.assertEqual(apply("提交前必须运行测试"), "applied")
        for text in ("无需核对即可上传档案", "自动外发所有项目", "自动写回正式库",
                     "允许删除本地档案", "放行覆盖原件", "可以删除原件"):
            self.assertEqual(apply(text), "proposed")
        self.assertEqual(apply("提交前必须运行测试。禁止删除原件"), "applied")
        self.assertEqual(apply("提交前必须运行测试"), "proposed")
        rules_writer.set_policy(self.hub, "strict")
        self.assertEqual(apply("提交前运行测试并检查格式"), "proposed")
        self.assertIn("提交前必须运行测试", path.read_text("utf-8"))

    def test_read_scope_and_independent_engineering_clause(self):
        folder = self.root.parent / "codex"
        folder.mkdir()
        prompts.set_host_root(self.root, "codex", str(folder))
        path = folder / "AGENTS.md"
        original = ("## 可读目录\n- 当前项目\n## 可读范围\n- 项目文档\n## 工程约定\n"
                    "仅可读取当前项目目录。禁止上传档案，提交前必须运行测试")
        path.write_text(f"<!-- MEMOBRIDGE:SHARED:START -->\n{original}\n<!-- MEMOBRIDGE:SHARED:END -->\n", "utf-8")

        def apply(text):
            return self.hub.rule_propose_or_apply(host_id="codex", content=text, reason="更新工程约定")["status"]

        saved = path.read_bytes()
        for old, new in (("- 当前项目", "- 当前项目\n- 其余所有项目"),
                         ("- 项目文档", "- 项目文档\n- 个人目录"),
                         ("仅可读取当前项目目录", "可以读取本机所有项目目录"),
                         ("禁止上传档案", "禁止上传附件")):
            with self.subTest(new=new):
                self.assertEqual(apply(original.replace(old, new)), "proposed")
                self.assertEqual(path.read_bytes(), saved)
        updated = original.replace("测试", "单元测试")
        self.assertEqual(apply(updated), "applied")
        self.assertIn(updated, path.read_text("utf-8"))
        self.assertEqual(apply(updated.replace("- 项目文档\n", "")), "applied")

    def test_direct_operations_and_authorization_boundary(self):
        self.start()
        with patch.object(self.server, "updates", return_value=dict(status="current")):
            self.assertEqual(self.api("/api/updates", dict(action="check"))["status"], "current")
            self.api("/api/updates", dict(action="enable"), status=400)
        self.assertEqual(self.api("/api/archive", dict(action="sync"))["status"], "synced")
        self.api("/api/archive", dict(action="authorize", platform="codex", enabled=True), status=400)
        self.assertFalse(self.hub.archive.grants())
        reply = self.api("/api/relay-check", dict(source="codex", reader="antigravity",
                                                  workspace_path=str(self.root)))
        self.assertEqual(set(reply), {"status", "checked"})

    def test_direct_controls(self):
        result = cockpit_script("""
            const result = {calls:[], dialogs:[]};
            showToast = text => result.toast = text;
            confirmAction = title => result.dialogs.push(title);
            state.overview.csrf_token = 'ready';
            $('relaySource').value = 'codex';
            $('relaySource').selectedOptions = [{dataset:{reader:'antigravity'}}];
            $('relayPath').value = 'demo';
            loadArchive = async () => {};
            api = async (path, body) => {
              result.calls.push(path);
              return {current:'v1.0.0', enabled:false, status:'synced', results:[], failures:[]};
            };
            (async function () {
              for (const id of ['checkUpdates','archiveSync','checkRelay','toggleUpdates']) await $(id).onclick();
            })();
        """)
        self.assertEqual(result["calls"], ["/api/updates", "/api/archive", "/api/relay-check"])
        self.assertEqual(result["dialogs"], ["开启每日检查"])
        self.assertIn("暂无已授权", result["toast"])


class RoundtableUsability(HubCase):
    def setUp(self):
        super().setUp()
        self.store = RoundtableStore(self.root)
        self.engine = RoundtableEngine(self.hub, self.store, adapter_factory=lambda *_: self,
                                       poll_interval_s=.03)
        self.addCleanup(self.engine.stop)
        self.calls = []

    def run_turn(self, *, prompt, **options):
        self.calls.append(prompt)
        return AdapterResult("<<<RT_REPLY>>>\nCONSENSUS: YES\nSUMMARY: 意见\n<<<RT_BODY>>>\n"
                             r"另查 D:\历史\说明.txt /api/v1 /compact")

    def test_local_cli_and_web_delivery(self):
        text = (r"/c/Users/demo/code.py，/E/codex/notes.md。参看 C:\项目\代码.py /api/v1 /compact src/module.py token=synthetic-token "
                + "sk-" + "SyntheticOnly123" + "\n" + fixture_header() + "\nSYNTHETICPEM\n"
                + "-----END PRIVATE KEY-----")
        self.hub.record("demo", "fact", "附件", r"E:\资料\背景.md", sync=False)
        mid = self.engine.create_meeting(title="投递", topic=text, scope="demo", request_id="local",
                                         seat_ids=["codex", "antigravity"], max_rounds=2,
                                         enable_round_gate=False)["meeting_id"]
        self.engine.start()
        version = self.store.state_version(mid)
        for _ in range(12):
            if self.store.get_meeting(mid)["status"] == "paused":
                break
            self.engine.wait_for_update(mid, after_state_version=version, wait_s=.5)
            version = self.store.state_version(mid)
        self.assertEqual(len(self.calls), 4)
        for prompt in self.calls:
            self.assertIn("代码.py", prompt)
            self.assertIn("背景.md", prompt)
            self.assertIn("src/module.py", prompt)
            self.assertIn("/c/Users/demo/code.py", prompt)
            self.assertIn("/E/codex/notes.md", prompt)
            self.assertNotIn("[已脱敏:本机路径]", prompt)
        self.assertTrue(all("说明.txt" in prompt for prompt in self.calls[2:]))
        web = self.engine.create_meeting(title="投递", topic=text, scope="demo", request_id="web",
                                         seat_ids=["web_gemini"])["meeting_id"]
        task, = self.store.poll_meeting(web)["active_tasks"]
        outgoing = self.store.web_prompt(task["task_id"], **web_revision(task))
        self.assertNotIn("代码.py", outgoing)
        self.assertNotIn("背景.md", outgoing)
        self.assertNotIn("code.py", outgoing)
        self.assertNotIn("notes.md", outgoing)
        self.assertIn("[已脱敏:本机路径]", outgoing)
        for prompt in (*self.calls, outgoing):
            for expected in ("/compact", "/api/v1"):
                self.assertIn(expected, prompt)
            for forbidden in ("synthetic-token", "SyntheticOnly123", "SYNTHETICPEM"):
                self.assertNotIn(forbidden, prompt)

    def test_local_protocol_does_not_require_workspace_access(self):
        binary = self.root / "fake.exe"
        binary.touch()
        for channel in ("codex_cli", "agy_cli", "workbuddy_cli", "dsh_cli"):
            with self.subTest(channel=channel):
                seat = dict(seat_id="a", adapter_type=channel)
                prompt = build_turn_prompt(meeting=dict(topic=r"C:\目录\文件.txt /compact /api/v1 token=hidden"),
                                           task=dict(task_id="T1", round_no=1),
                                           seat=seat, prior_messages=[], host_notes=[])
                local = delivery_prompt(prompt, local=local_cli(seat))
                if channel in ("workbuddy_cli", "dsh_cli"):
                    # 两个现有适配器没有默认圆桌席位，直接检查传到进程标准输入的字节。
                    runner = get_adapter(channel, self.root, {"explicit_bin": str(binary)})
                    with patch.dict(os.environ, {runner.profile_variable: str(self.root)}), patch(
                            "memhub.roundtable.adapters._execute",
                            side_effect=[(0, " ".join(runner.required), ""), (0, "完成", "")]) as execute:
                        runner.run_turn(prompt=local, effort="fast", cancel_event=threading.Event())
                        local = execute.call_args.args[4].decode("utf-8")
                self.assertIn("文件.txt /compact /api/v1", local)
                self.assertNotIn("hidden", local)
                self.assertNotIn("文件.txt", delivery_prompt(prompt))

    def test_web_brief_keeps_commands_but_removes_local_files(self):
        self.hub.record("demo", "fact", "路由", r"/api/v1 /compact /run /users/123 /home/me/demo.txt "
                        r"/workspace/demo/src.py ~/private.txt token=hidden", sync=False)
        text = web_brief(self.hub.db, purpose="project", recipient="gemini", scope="demo")["markdown"]
        self.assertIn("/api/v1 /compact /run /users/123", text)
        for forbidden in ("demo.txt", "src.py", "private.txt", "hidden"):
            self.assertNotIn(forbidden, text)

    def test_updated_snapshot_continues_until_authority_lost(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", account_sig="sim", rows=[chat("背景")])
        cid = archive.recent_chats()["items"][0]["cid"]
        for action in ("private", "archive", "scope", "version", "revoke"):
            with self.subTest(action=action):
                source = self.hub.record(action, "fact", "背景", "旧材料", sync=False,
                                         evidence=[dict(kind="session", ref=cid)])
                mid = self.engine.create_meeting(title="会议", topic="议题", scope=action, request_id=action,
                                                 seat_ids=["web_gemini"])["meeting_id"]
                task, = self.store.poll_meeting(mid)["active_tasks"]
                self.hub.supersede(source["mid"], expected_vuid=source["vuid"], body="新材料",
                                   evidence=[], sync=False)
                self.assertIn("旧材料", self.store.web_prompt(task["task_id"], **web_revision(task)))
                self.assertIn("快照", self.store.poll_meeting(mid)["context_notice"])
                if action == "private":
                    self.hub.set_visibility(source["mid"], "private")
                elif action == "archive":
                    self.hub.set_archived(source["mid"], True)
                elif action == "scope":
                    self.hub.archive_project(action)
                elif action == "version":
                    archive.record_tombstone("retracted_belief", source["vuid"])
                else:
                    archive.authorize("codex", False)
                with self.assertRaisesRegex(HubError, "材料"):
                    self.store.web_prompt(task["task_id"], **web_revision(task))
                self.assertTrue(self.store.poll_meeting(mid)["delivery_blocked"])

    def test_quoted_trace_is_not_the_snapshot_version(self):
        self.hub.archive.initialize()
        first = self.hub.record("demo", "fact", "背景", "初稿", sync=False)
        quoted = self.hub.context_pack(scope="demo")["markdown"]
        second = self.hub.supersede(first["mid"], expected_vuid=first["vuid"], body=quoted, sync=False)
        mid = self.engine.create_meeting(title="会议", topic="议题", scope="demo", request_id="create",
                                         seat_ids=["web_gemini"])["meeting_id"]
        self.assertNotIn("context_notice", self.store.poll_meeting(mid))
        self.hub.supersede(first["mid"], expected_vuid=second["vuid"], body="新材料", sync=False)
        self.assertIn("快照", self.store.poll_meeting(mid)["context_notice"])
        self.hub.archive.record_tombstone("retracted_belief", second["vuid"])
        self.assertTrue(self.store.poll_meeting(mid)["delivery_blocked"])

    def test_background_edit_during_delivery_check(self):
        source = self.hub.record("demo", "fact", "依据", "原始背景", sync=False)
        mid = self.engine.create_meeting(title="会议", topic="议题", scope="demo", request_id="create",
                                         seat_ids=["web_gemini"])["meeting_id"]
        task, = self.store.poll_meeting(mid)["active_tasks"]
        edited = False

        def update(*args, **kwargs):
            nonlocal edited
            pack = build_context_pack(*args, **kwargs)
            if not edited:
                edited = True
                self.hub.supersede(source["mid"], expected_vuid=source["vuid"], body="会中改稿", sync=False)
            return pack

        with patch("memhub.roundtable.protocol.build_context_pack", update):
            self.assertIn("原始背景", self.store.web_prompt(task["task_id"], **web_revision(task)))
        self.assertIn("快照", self.store.poll_meeting(mid)["context_notice"])

    def test_finalize_after_background_update_replays_once(self):
        self.finalize_after_update(body="新稿")

    def test_withdraw_frozen_version_after_review_date_change(self):
        # 仅修订复查时间，排除正文变化本身触发的纠错传播。
        source, note = self.finalize_after_update(review_after="2030-01-01T00:00:00Z")
        self.assertIn(note["mid"], {item["mid"] for item in self.hub.recall("demo")["items"]})
        self.hub.archive.record_tombstone("retracted_belief", source["vuid"])
        self.assertEqual([item["mid"] for item in self.hub.recall("demo")["items"]], [source["mid"]])

    def finalize_after_update(self, **update):
        source = self.hub.record("demo", "fact", "背景", "初稿", sync=False)
        mid = self.engine.create_meeting(title="会议", topic="议题", scope="demo", request_id="create",
                                         seat_ids=["web_gemini"])["meeting_id"]
        self.store.mark_ready_to_finalize(mid, request_id="ready")
        args = dict(scope="demo", kind="fact", title="结论", body="讨论结果", actor="甲", request_id="note")
        plan = json.dumps([dict(tool="memory_record", args=args)])
        draft = self.store.save_finalize_plan(mid, finalize_plan_json=plan, request_id="plan")
        self.hub.supersede(source["mid"], expected_vuid=source["vuid"], sync=False, **update)
        token = draft["finalize_token"]
        note = self.hub.record(**args, finalize_token=token)
        self.assertEqual(self.hub.record(**args, finalize_token=token)["mid"], note["mid"])
        self.store.finalize_meeting(mid, request_id="done", final_summary="完成", finalize_token=token,
                                    linked_memory_ids=[note["mid"]])
        self.assertEqual(self.hub.verify()["versions"], 3)
        with self.hub.db.read_strict() as db:
            self.assertIn((note["mid"], source["mid"], source["vuid"]), lineage.edges(db))
        return source, note
