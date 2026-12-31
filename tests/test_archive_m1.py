"""M1 仅使用隔离项目、模拟宿主和合成对话。"""
import json
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from memhub.db import SCHEMA_VERSION
from memhub.history import History
from memhub.models import HubError
from tests.common import HubCase


def chat(key, title="编译", **overrides):
    return dict(dict(external_id=key, title_raw=title, created_at=1700000000,
                     updated_at=1700000000, origin_kind="user",
                     turns=[dict(role="user", text="部署 archiveIndex", created_at=1700000000)]),
                **overrides)


class ArchiveTests(HubCase):
    def test_refresh_reports_unavailable_platform_and_collects_other_platform(self):
        from memhub.steward import groups
        self.archive.authorize("codex", True)
        self.archive.authorize("dsh", True)
        sessions = self.root / "sessions"
        sessions.mkdir()
        (sessions / "new.json").write_text('{"identity":{},"rows":{"title":"成功采集"}}', "utf-8")
        with patch("memhub.archive_collectors._default_path", return_value=sessions), \
                patch("memhub.history_sources.executable", side_effect=HubError(
                    "CLI_REVERIFY_REQUIRED", "Codex 已更新，请重新核验 CLI")):
            result = self.hub.refresh_timeline()
        self.assertEqual(result["status"], "partial_failure")
        self.assertEqual([row["platform"] for row in result["failures"]], ["codex"])
        self.assertEqual(result["failures"][0]["code"], "CLI_REVERIFY_REQUIRED")
        self.assertEqual(self.archive.recent_chats()["items"][0]["title"], "成功采集")
        runtime = groups(self.hub)["builtin"]["timeline"]
        self.assertEqual(runtime["failures"], result["failures"])
        self.assertEqual(runtime["runtime_state"], "partial_failure")
        self.assertIsNone(runtime["last_success"])

    def test_dsh_unreadable_file_and_surrogate_are_skipped(self):
        from unittest.mock import patch
        sessions = self.root / "sessions"
        sessions.mkdir()
        for name, text in (("denied", "无权限"), ("broken", "\ud800"), ("valid", "有效会话")):
            (sessions / (name + ".json")).write_text(
                json.dumps(dict(identity={}, rows=dict(turnOutline=text))), "utf-8")
        read = type(sessions).read_bytes

        def read_bytes(path):
            if path == sessions / "denied.json":
                raise PermissionError("fixture")
            return read(path)

        self.hub.archive.authorize("dsh", True)
        with patch.object(type(sessions), "read_bytes", read_bytes):
            self.assertEqual(self.hub.archive.sync("dsh", path=sessions)["inserted"], 1)

    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive

    def test_first_discovery_after_directory_reuse(self):
        from memhub.dreaming import Dreaming
        from memhub.models import now
        from memhub.service import Service
        from tests.test_dreaming_m2 import reviewed
        from tests.test_v11_quality_gates import SessionSource, project

        scope, path = project(self.hub, "原归属")
        self.hub.unbind_project(scope)
        hub = Service(self.root)
        hub.create_project("新归属", str(path))
        hub = Service(self.root)
        live = SessionSource(hub, path, [dict(role="user", text="旧项目机密")])
        live.history.refresh(scope="新归属", force=True)
        args = dict(workspace_path=str(path), agent="antigravity")
        with self.subTest(channel="live"):
            self.assertEqual(live.history.relay(**args)["status"], "unavailable")

        stamp = now()
        fresh_source = SessionSource(hub, path, [dict(role="user", text="新项目消息")])
        row, = fresh_source.recent(1)
        fresh_source.recent = lambda limit: [dict(row, id="fresh", updated=stamp, created_at=stamp)]
        fresh_source.history.refresh(scope="新归属", force=True)
        self.assertEqual(fresh_source.history.relay(**args)["status"], "matched")
        archive = hub.archive
        archive.authorize("codex", True)
        old = chat("first", title="旧项目机密", cwd=str(path), updated_at=stamp)
        unknown = chat("missing", cwd=str(path), created_at=None, updated_at=stamp,
                       turns=[dict(role="user", text="时间不明")])
        current = chat("fresh", cwd=str(path), created_at=stamp, updated_at=stamp,
                       turns=[dict(role="user", text="新项目消息", created_at=stamp)])
        report = archive.sync("codex", rows=[old, unknown, current], account_sig="a")
        with self.subTest(channel="sync"):
            self.assertEqual([r["external_id"] for r in archive.recent_chats("新归属")["items"]], ["fresh"])
            self.assertEqual(report["binding_conflict"], 2)
        with self.subTest(channel="cache"):
            self.assertEqual(History(hub).relay(conversation="first", **args)["status"], "unavailable")
        with self.subTest(channel="dreaming"):
            self.assertEqual(Dreaming(hub, reviewed).backfill()["covered"], 1)

    def test_archives_for_reused_name_only_show_current_binding(self):
        from memhub.models import now
        from memhub.web import _archive_view
        from tests.test_v11_quality_gates import project

        scope, path = project(self.hub, "同名")
        self.archive.authorize("codex", True)
        self.archive.sync("codex", rows=[chat("before", cwd=str(path))], account_sig="a")
        self.hub.unbind_project(scope)
        self.hub.rebind_project(scope, None, str(path))
        stamp = now()
        current = chat("after", cwd=str(path), created_at=stamp, updated_at=stamp,
                       turns=[dict(role="user", text="部署 archiveIndex", created_at=stamp)])
        self.archive.sync("codex", rows=[current], account_sig="a")
        epochs, = self.hub.local_state.read_readonly()["binding_history"].values()
        self.assertNotEqual(epochs[0]["revision"], epochs[1]["revision"])
        self.assertLess(epochs[0]["effective_at"], epochs[1]["effective_at"])
        calls = [lambda **opts: self.archive.recent_chats(**opts),
                 lambda **opts: self.archive.conversation_search("archiveIndex", **opts),
                 lambda **opts: _archive_view(self.hub, opts),
                 lambda **opts: _archive_view(self.hub, dict(opts, q="archiveIndex"))]
        for i, call in enumerate(calls):
            with self.subTest(query=i):
                self.assertEqual([r["external_id"] for r in call(scope=scope)["items"]], ["after"])
                self.assertEqual({r["external_id"]: r["binding_status"] for r in call()["items"]},
                                 {"before": "historical", "after": "current"})

    def test_separate_schema_and_chapters(self):
        def schema():
            with self.hub.db.read() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                return [tuple(r) for r in db.execute("SELECT name,sql FROM sqlite_schema ORDER BY name")]

        self.assertEqual(SCHEMA_VERSION, 6)
        before = schema()
        self.assertFalse(self.archive.path.exists())
        self.archive.initialize()
        self.archive.initialize()
        self.archive.authorize("codex", True)
        turns = [dict(role="user", text=f"原话{i}", created_at=1700000000) for i in range(13)]
        turns.append(dict(role="assistant", text="部署 archiveIndex", created_at=1700002700))
        self.archive.sync("codex", rows=[chat("one", turns=turns)], account_sig="a")
        row, = self.archive.recent_chats()["items"]
        directory = self.archive.conversation_chapter(row["cid"])
        self.assertEqual([(c["start_seq"], c["end_seq"]) for c in directory["chapters"]],
                         [(1, 12), (13, 13), (14, 14)])
        self.assertEqual(self.archive.conversation_chapter(row["cid"], around_turn=13)["turns"][0]["text"], "原话12")
        for q in ("部署", "archiveIndex", "chiveIn"):
            self.assertEqual(self.archive.conversation_search(q)["items"][0]["chapter_seq"], 3)
        self.assertEqual(self.archive.conversation_search("部署", date_to="2023-11-13")["items"], [])
        self.assertEqual(schema(), before)

    def test_missing_and_purge(self):
        a = self.archive
        a.authorize("codex", True)

        def sync(rows=(), sig="a"):
            return a.sync("codex", rows=rows, account_sig=sig)

        def status():
            return a.recent_chats()["items"][0]["status"]

        sync([chat("x")])
        cid = a.recent_chats()["items"][0]["cid"]
        sync()
        self.assertEqual(status(), "active")
        sync(sig="b")
        self.assertEqual(status(), "source_unavailable")
        sync([chat("x")])
        sync()
        def partial():
            yield chat("y")
            raise OSError("无法继续")
        sync(partial())
        self.assertEqual(status(), "source_unavailable")
        sync()
        self.assertFalse(a.is_suppressed(cid))
        sync()
        self.assertTrue(a.is_suppressed(cid, "hidden_session"))
        self.assertEqual(sync([chat("x")])["suppressed"], 1)
        self.assertFalse(a.recent_chats()["items"])
        self.assertFalse(a.conversation_search("部署")["items"])
        self.assertEqual(a.conversation_search("部署", include_deleted=True)["items"][0]["cid"], cid)
        with self.assertRaises(HubError):
            a.conversation_chapter(cid, chapter_seq=1)
        a.purge_conversations([cid])
        self.assertTrue(a.is_suppressed(cid, "purged_range"))
        self.assertEqual(sync([chat("x", "更名")])["suppressed"], 1)
        self.assertFalse(a.conversation_search("部署", include_deleted=True)["items"])
        with a._read() as db:
            for table in ("conversations", "turns", "chapters", "archive_fts_terms", "archive_fts_tri"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        a.record_tombstone("retracted_belief", "slot", "v1")
        self.assertTrue(a.is_suppressed("slot", fingerprint="v1"))
        self.assertFalse(a.is_suppressed("slot", fingerprint="v2"))

    def test_diversity_auth_and_filters(self):
        a = self.archive
        History(self.hub).configure(enabled=True)
        with self.assertRaises(HubError):
            a.sync("workbuddy", rows=[], account_sig="a")
        a.authorize("workbuddy", True)
        rows = [chat(str(i), "编译任务" + str(i), updated_at=1700000100+i) for i in range(120)]
        rows += [chat(origin, origin, origin_kind=origin, updated_at=1700000300)
                 for origin in ("subagent", "machine", "unknown", "relay")]
        rows.append(chat("idea", "闲聊旅行决定"))
        a.sync("workbuddy", rows=rows, account_sig="a")
        self.assertEqual([i["title"] for i in a.recent_chats(limit=2)["items"]], ["编译任务119", "闲聊旅行决定"])
        self.assertFalse(a.recent_chats(include_unscoped=False)["items"])
        self.assertFalse(a.conversation_search("machine")["items"])
        a.authorize("workbuddy", False)
        self.assertFalse(a.recent_chats()["items"])

    def test_chatgpt_incremental_and_untrusted_zip(self):
        a = self.archive
        raw = self.root / "conversations.json"
        data = [dict(id="first", title="灵感", create_time=1700000000, current_node="n", mapping={
            "x": dict(parent=None, message=dict(author=dict(role="user"), content=dict(parts=["旅行计划"]))),
            "n": dict(parent="x", message=dict(author=dict(role="assistant"), content=dict(parts=["秋天去"]))),
            "branch": dict(parent="x", message=dict(author=dict(role="assistant"), content=dict(parts=["改写分支"])))
        })]
        raw.write_text(json.dumps(data), "utf-8")
        self.assertEqual(a.import_chatgpt_export(raw)["inserted"], 1)
        self.assertFalse(a.conversation_search("改写")["items"])
        cid = a.conversation_search("秋天")["items"][0]["cid"]
        data.append(dict(data[0], id="second"))
        path = self.root / "测试.zip"
        with ZipFile(path, "w") as bundle:
            bundle.writestr("导出/conversations.json", json.dumps(data))
        self.assertEqual(a.import_chatgpt_export(path), {"inserted": 1, "unchanged": 1})
        a.purge_conversations(cid)
        self.assertEqual(a.import_chatgpt_export(raw), {"suppressed": 1})
        self.assertEqual(a.import_chatgpt_export(path), {"suppressed": 1, "unchanged": 1})
        for name in ("../outside", "C:/outside", "a\\..\\outside"):
            with ZipFile(path, "w") as bundle:
                bundle.writestr(name, "x")
                bundle.writestr("conversations.json", "[]")
            with self.assertRaises(HubError):
                a.import_chatgpt_export(path)

    def test_codex_cursor_and_origin(self):
        from memhub.archive_collectors import collect_codex

        def reply(method, params):
            if method == "thread/list":
                self.assertIs(params["currentAccountOnly"], False)
                self.assertNotIn("cwd", params)
                if params["archived"]:
                    return dict(data=[])
                if params.get("cursor") == "next":
                    return dict(data=[dict(id="child", parentThreadId="a"), dict(id="m", originator="codex_mcp"),
                                      dict(id="e", ephemeral=True)])
                return dict(data=[dict(id="a", name="普通", source="cli", model="模型")], nextCursor="next")
            self.assertEqual(method, "thread/items/list")
            if params.get("cursor") == "older":
                return dict(data=[dict(item=dict(type="userMessage", content=[dict(type="text", text="提问")]))])
            return dict(data=[dict(item=dict(type="agentMessage", text="回答"))], nextCursor="older")

        client = type("Client", (), {"_call": staticmethod(reply)})()
        records = list(collect_codex(client))
        self.assertEqual([r["origin_kind"] for r in records], ["user", "subagent", "machine", "machine"])
        self.archive.authorize("codex", True)
        self.archive.sync("codex", rows=records, account_sig="a")
        item, = self.archive.recent_chats()["items"]
        self.assertEqual([m["text"] for m in item["tail"]], ["提问", "回答"])

    def test_codex_offline_profile_identity(self):
        profile = self.root / ".codex"
        profile.mkdir()
        self.archive.authorize("codex", True)

        def reply(method, params):
            self.assertEqual(method, "thread/list")
            return {"data": []}

        client = SimpleNamespace(profile=profile, connection="old", identity=lambda: client.connection,
                                 _call=reply)
        with patch("memhub.history_sources.executable", return_value=profile / "codex.exe"), \
                patch("memhub.history_sources.open_source", return_value=nullcontext(client)):
            for client.connection in ("old", "updated"):
                (profile / "config.toml").write_text(client.connection, "utf-8")
                self.assertEqual(self.archive.sync("codex", path=profile)["status"], "ok")

            def replace_profile(method, params):
                if not params["archived"]:
                    profile.rename(self.root / "previous")
                    profile.mkdir()
                return {"data": []}

            client._call = replace_profile
            self.assertEqual(self.archive.sync("codex", path=profile)["status"], "source_unavailable")
            self.assertEqual(self.archive.sync("codex", path=profile)["code"], "FORBIDDEN")

    def test_archive_token_rotation(self):
        for platform, relative in (("workbuddy", "projects"), ("dsh", "storages/session_projcache/sessions"),
                                   ("antigravity", ".gemini/antigravity/conversation_summaries.db")):
            with self.subTest(platform=platform):
                root = self.root / platform
                path = root / relative
                if platform == "antigravity":
                    path.parent.mkdir(parents=True)
                    with closing(sqlite3.connect(path)) as db:
                        db.executescript("CREATE TABLE conversation_summaries(conversation_id);"
                                         "CREATE TABLE conversations_fts(chunk_index);")
                    markers = [path.parent / "auth.json", path.parent.parent / "google_accounts.json"]
                else:
                    path.mkdir(parents=True)
                    markers = [root / "auth.json"]
                self.archive.authorize(platform, True)
                for value in ("{}", '{"renewed": true}'):
                    for marker in markers:
                        marker.write_text(value, "utf-8")
                    self.assertEqual(self.archive.sync(platform, path=path)["status"], "ok")

    def test_antigravity_wal_snapshot(self):
        from memhub.archive_collectors import collect_antigravity
        self.archive.authorize("antigravity", True)
        for surface in ("desktop", "cli"):
            path = self.root / (surface + ".db")
            def sync():
                return self.archive.sync("antigravity", surface, path=path)

            with self.subTest(surface=surface), closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    PRAGMA wal_autocheckpoint=0;
                    CREATE TABLE conversation_summaries(conversation_id, archived);
                    CREATE TABLE conversations_fts(chunk_index);
                    INSERT INTO conversation_summaries VALUES ('live',0),('old',1),('missing',0);
                    PRAGMA wal_checkpoint(TRUNCATE);
                """)
                self.assertEqual(sync()["inserted"], 3)
                db.executescript("DELETE FROM conversation_summaries WHERE conversation_id='missing';"
                                 "PRAGMA wal_checkpoint(TRUNCATE);")
                self.assertEqual(sync()["status"], "ok")

                def write():
                    db.execute("INSERT INTO conversation_summaries VALUES ('pending',0)")

                def during_read(*args, **kwargs):
                    yield from collect_antigravity(*args, **kwargs)
                    if surface == "cli":
                        write()

                if surface == "desktop":
                    write()
                with patch("memhub.archive_collectors.collect_antigravity", during_read):
                    self.assertEqual(sync()["status"], "ok")
                with self.archive._read() as archive:
                    rows = archive.execute("SELECT external_id,status,miss_count FROM conversations WHERE surface=?",
                                           (surface,))
                    self.assertEqual({tuple(row) for row in rows},
                                     {("live", "active", 0), ("old", "archived", 0), ("missing", "active", 1)})
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                self.assertEqual(sync()["inserted"], 1)
                with self.archive._read() as archive:
                    self.assertEqual(archive.execute("SELECT status FROM conversations WHERE surface=? "
                                                     "AND external_id='missing'", (surface,)).fetchone()[0],
                                     "hidden_deleted")
                # 真正的读取失败仍须告警。随后即使 WAL 非空，原样读回也应恢复状态。
                db.execute("INSERT INTO conversation_summaries VALUES ('later',0)")
                with patch("memhub.archive_collectors.collect_antigravity", side_effect=sqlite3.DatabaseError()):
                    self.assertEqual(sync()["status"], "source_unavailable")
                self.assertEqual(sync()["status"], "ok")
                with self.archive._read() as archive:
                    rows = archive.execute("SELECT external_id,status FROM conversations WHERE surface=?", (surface,))
                    self.assertEqual(dict(rows), {"live": "active", "old": "archived", "pending": "active",
                                                  "missing": "hidden_deleted"})

    def test_antigravity_both_surfaces(self):
        a = self.archive
        a.authorize("antigravity", True)
        for surface in ("desktop", "cli"):
            path = self.root / surface / "conversation_summaries.db"
            path.parent.mkdir()
            db = sqlite3.connect(path)
            try:
                db.executescript("""
                    CREATE TABLE conversation_summaries(conversation_id,title,parent_conversation_id,nesting_depth);
                    INSERT INTO conversation_summaries VALUES('0','普通',NULL,0),('1','子线程','0',0),('2','子线程',NULL,1);
                    CREATE VIRTUAL TABLE conversations_fts USING fts5(conversation_id,chunk_index,user_body,agent_body,archived);
                    INSERT INTO conversations_fts VALUES('0',1,'第二','答',1),('0',0,'第一','答',1),('1',0,'子线程','答',0);
                """)
            finally:
                db.close()
            before = path.read_bytes()
            self.assertEqual(a.sync("antigravity", surface, path=path)["inserted"], 3)
            self.assertEqual(path.read_bytes(), before)
        items = a.recent_chats()["items"]
        self.assertEqual({r["surface"] for r in items}, {"desktop", "cli"})
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["status"], "archived")
        self.assertEqual([m["text"] for m in items[0]["tail"]], ["第一", "答", "第二", "答"])

    def test_workbuddy_dsh(self):
        a = self.archive
        projects = self.root / "projects"
        file = projects / "demo" / "case.jsonl"
        file.parent.mkdir(parents=True)
        rows = [dict(type="session-meta", sessionId="wb", cwd=str(self.root)),
                dict(type="ai-title", title="旅程"),
                dict(type="message", message=dict(role="user", content="去哪儿")),
                dict(type="message", parentId="last", message=dict(role="assistant", content=[dict(text="苏州")],
                                                                   providerData=dict(model="sample")))]
        file.write_text("\n".join(map(json.dumps, rows)), "utf-8")
        a.authorize("workbuddy", True)
        self.assertEqual(a.sync("workbuddy", path=projects)["inserted"], 1)
        item, = a.conversation_search("苏州")["items"]
        self.assertEqual((item["model_observed"], item["title"]), ("sample", "旅程"))
        file.write_text("{", "utf-8")
        self.assertEqual(a.sync("workbuddy", path=projects)["status"], "source_unavailable")
        sessions = self.root / "storages/session_projcache/sessions"
        sessions.mkdir(parents=True)
        (sessions / "s.json").write_text(json.dumps(dict(identity=dict(createdAt=1700000000, cwd=str(self.root)),
            rows=dict(title="时间线", turnOutline=["大纲内容"], goal="目标", modelSelection=dict(model="deepseek")))),
            "utf-8")
        a.authorize("dsh", True)
        self.assertEqual(a.sync("dsh", path=sessions)["inserted"], 1)
        outline, = a.conversation_search("大纲", platform="dsh")["items"]
        self.assertFalse(outline["full_text_available"])
        self.assertEqual(outline["model_observed"], "deepseek")

    def test_dsh_v7_ingests_both_formats_and_skips_bad_cache_files(self):
        sessions = self.root / "sessions"
        sessions.mkdir()
        fixtures = {
            "bad-json": "{",
            "wrong-root": "[]",
            "wrong-identity": '{"record":{"identity":[],"rows":{}}}',
            "wrong-rows": '{"record":{"identity":{},"rows":[{},42]}}',
            "legacy": '{"identity":{"sessionId":"old"},"rows":[{"turnOutline":"旧式大纲"}]}',
            "wrapped": '{"version":7,"record":{"identity":{},"rows":{"turnOutline":"新版大纲",'
                       '"modelSelection":{"model":"deepseek"}}}}',
        }
        for name, body in fixtures.items():
            (sessions / f"{name}.json").write_text(body, "utf-8")
        self.archive.authorize("dsh", True)
        self.assertEqual(self.archive.sync("dsh", path=sessions)["inserted"], 2)
        item = self.archive.conversation_search("新版大纲", platform="dsh")["items"][0]
        self.assertEqual(item["model_observed"], "deepseek")
        with self.archive._read() as db:
            self.assertEqual({row[0] for row in db.execute("SELECT external_id FROM conversations")},
                             {"old", "wrapped"})
        # 暂时损坏的缓存不能触发已入库会话的永久隐藏。
        (sessions / "wrapped.json").write_text("{", "utf-8")
        for _ in range(2):
            self.assertEqual(self.archive.sync("dsh", path=sessions)["status"], "partial_failure")
        with self.archive._read() as db:
            state = db.execute("SELECT status,miss_count FROM conversations WHERE external_id='wrapped'").fetchone()
            self.assertEqual(tuple(state), ("active", 0))

    def test_relay_archive_only_and_disambiguation(self):
        workspace = self.root / "工程"
        workspace.mkdir()
        self.hub.create_project("工程", str(workspace))
        a = self.archive
        history = History(self.hub)
        args = dict(agent="codex", workspace_path=str(workspace))
        a.authorize("workbuddy", True)
        rows = [chat("x", cwd=str(workspace)), chat("other", cwd=str(self.root))]
        a.sync("workbuddy", rows=rows, account_sig="a")
        matched = history.relay(**args)
        self.assertEqual(matched["status"], "matched")
        self.assertEqual(matched["messages"][0]["text"], "部署 archiveIndex")
        rows.append(chat("y", "方案", cwd=str(workspace)))
        a.sync("workbuddy", rows=rows, account_sig="a")
        self.assertEqual(history.relay(**args)["status"], "choose")
        self.assertEqual(history.relay(**args, hint="方案")["status"], "matched")
        a.mark_missing_sessions("workbuddy", "desktop", "a", [], success=False)
        self.assertEqual(history.relay(**args)["missing"], ["workbuddy"])
        history.configure(scope="工程", enabled=False)
        self.assertEqual(history.relay(**args)["status"], "unavailable")

    def test_mcp_end_to_end(self):
        from memhub.mcp_server import _tools
        from tests.test_mcp import PipePeer
        names = {"recent_chats", "conversation_search", "conversation_chapter"}
        self.assertFalse(names.intersection(_tools("codex", readonly=True)))
        a = self.archive
        a.authorize("codex", True)
        a.sync("codex", rows=[chat("one")], account_sig="a")
        peer = PipePeer(self, "archive")
        peer.initialize()
        cid = peer.call(3, "recent_chats")["items"][0]["cid"]
        hit, = peer.call(4, "conversation_search", query="部署")["items"]
        self.assertEqual(hit["cid"], cid)
        chapter = peer.call(5, "conversation_chapter", cid=cid, chapter_seq=hit["chapter_seq"])
        self.assertEqual(chapter["turns"][0]["text"], "部署 archiveIndex")
        peer.rejected(6, "conversation_search", dict(query="部署", date_from="bad"))
        a.authorize("codex", False)
        peer.rejected(7, "conversation_chapter", dict(cid=cid), code="NOT_FOUND")

    def test_snapshot_cannot_erase_text_or_commit_after_revocation(self):
        a = self.archive
        a.authorize("codex", True)
        a.sync("codex", rows=[chat("stable")], account_sig="a")
        a.sync("codex", rows=[chat("stable", turns=[], updated_at=1700000100)], account_sig="a")
        self.assertTrue(a.conversation_search("部署")["items"])

        def interrupted():
            yield chat("new")
            a.authorize("codex", False)

        with self.assertRaises(HubError):
            a.sync("codex", rows=interrupted(), account_sig="a")
        a.authorize("codex", True)
        self.assertEqual([r["external_id"] for r in a.recent_chats()["items"]], ["stable"])

    def test_external_links_rejected(self):
        from tests.test_wave5_prompts import junction
        from memhub.archive_collectors import collect_workbuddy
        folder = self.root / "source"
        folder.mkdir()
        (folder / "conversations.json").write_text("[]", "utf-8")
        link = self.root / "projects" / "redirect"
        junction(self, link, folder)
        with self.assertRaises(HubError):
            list(collect_workbuddy(link.parent))
        with self.assertRaises(HubError):
            self.archive.import_chatgpt_export(link / "conversations.json")

    def test_active_handoff_precedes_cache(self):
        workspace = self.root / "演练"
        workspace.mkdir()
        self.hub.create_project("演练", str(workspace))
        self.archive.authorize("codex", True)
        self.archive.sync("codex", rows=[chat("a", cwd=str(workspace))], account_sig="a")
        self.hub.handoff("演练", "任务", "已交接", "请查回执", sync=False)
        result = History(self.hub).relay(workspace_path=str(workspace), agent="antigravity")
        self.assertNotIn("messages", result)

    def test_manual_relay_revoke_also_blocks_cached_cid(self):
        workspace = self.root / "授权范围"
        workspace.mkdir()
        self.hub.create_project("授权范围", str(workspace))
        a = self.archive
        a.authorize("codex", True)
        a.sync("codex", rows=[chat("thread", cwd=str(workspace))], account_sig="a")
        cid = a.recent_chats()["items"][0]["cid"]
        history = History(self.hub)
        args = dict(workspace_path=str(workspace), source="codex", reader="antigravity")
        self.assertEqual(history.relay(**args, conversation=cid)["status"], "matched")
        history.revoke(**args)
        self.assertNotIn("messages", history.relay(**args, conversation=cid))
        self.assertNotIn("messages", history.relay(workspace_path=str(workspace), agent="antigravity"))

    def test_retry_after_rollback_and_wal_settings(self):
        a = self.archive
        with self.assertRaisesRegex(RuntimeError, "中断"):
            with a._write() as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(db.execute("PRAGMA wal_autocheckpoint").fetchone()[0], 0)
                raise RuntimeError("中断")
        a.initialize()
        with a._read() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM conversations")

    def test_relative_dates_and_reindex(self):
        a = self.archive
        a.authorize("codex", True)
        stamp = datetime.now().timestamp()
        for text in ("原文", "修订"):
            row = chat("time", turns=[dict(role="user", text=text, created_at=stamp)], updated_at=stamp)
            a.sync("codex", rows=[row], account_sig="a")
        self.assertFalse(a.conversation_search("原文")["items"])
        self.assertTrue(a.conversation_search("修订", date_from="今天", date_to="今天")["items"])
        self.assertFalse(a.conversation_search("修订", date_from="上周", date_to="上周")["items"])
        with self.assertRaises(HubError):
            a.conversation_search("修订", date_from="今天", date_to="去年这时")
