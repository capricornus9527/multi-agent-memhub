"""本机采集、接力与管家升级恢复。仅使用项目内合成来源。"""
from contextlib import closing, nullcontext
from io import BytesIO
import json
import os
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import patch

from memhub import archive_collectors, history_sources, platforms, steward
from memhub.coordination import read_state, save_state
from memhub.dreaming import Dreaming
from memhub.history import History
from memhub.models import HubError
from tests.common import HubCase
from tests.test_archive_m1 import chat


class Recovery(HubCase):
    def setUp(self):
        super().setUp()
        self.scope = self.hub.create_project("合成项目", str(self.root))["scope"]
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)

    def test_default_mixed_owners_relay_backfill_and_local_conflict(self):
        directory = [dict(id="a", ownerId="mine"), dict(id="b"), dict(id="c", accountId="  ")]
        reads = []

        def reply(method, args):
            if method == "thread/list":
                self.assertTrue(args["currentAccountOnly"])
                return dict(data=[] if args["archived"] else [
                    dict(cliVersion="1", createdAt=1700000000, cwd=str(self.root), ephemeral=False,
                         modelProvider="test", preview="标题", projectId=None, sessionId=r["id"],
                         source="cli", status={"type": "idle"}, turns=[], updatedAt=1700000000, **r)
                    for r in directory])
            reads.append(args["threadId"])
            item = dict(type="userMessage", content="测试原话")
            if args["threadId"] == "c":
                item["ownerId"] = "mine"
            return dict(data=[item])

        client = SimpleNamespace(profile=self.root, _call=reply)
        self.enterContext(patch("memhub.archive_collectors._default_path", return_value=self.root))
        self.enterContext(patch.object(history_sources, "executable", return_value=self.root / "codex.exe"))
        self.enterContext(patch.object(history_sources, "open_source", return_value=nullcontext(client)))
        sync = lambda: self.archive.sync("codex")
        self.assertEqual(sync()["inserted"], 3)
        args = dict(workspace_path=str(self.root), agent="antigravity", conversation="b")
        self.assertEqual(History(self.hub).relay(**args)["messages"][0]["text"], "测试原话")
        calls = []

        def send(*, prompt, **kwargs):
            calls.append(prompt)
            return SimpleNamespace(raw_text=json.dumps(dict(format_version=2, keywords=["测试", "原话", "标题"])))

        runner = SimpleNamespace(headless=True, check_execution=lambda **kw: None,
                                 health=lambda: dict(remaining=90, idle_minutes=60),
                                 adapter=SimpleNamespace(run_turn=send))
        self.enterContext(patch("memhub.steward._executor", return_value=runner))
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True)})
        dream = Dreaming(self.hub, steward.dream_executor(self.hub))
        self.assertEqual(dream.backfill()["covered"], 3)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all("测试原话" in prompt for prompt in calls))
        reads.clear()
        directory[0]["ownerId"] = "other"
        directory.append(dict(id="d"))
        result = sync()
        self.assertEqual((result["code"], result["inserted"]), ("OWNER_UNVERIFIED", 1))
        self.assertNotIn("a", reads)
        statuses = {i["external_id"]: i["status"] for i in self.archive.recent_chats()["items"]}
        self.assertEqual(statuses, dict(a="source_unavailable", b="active", c="active", d="active"))
        directory[0].pop("ownerId")
        directory[1]["accountId"] = "mine"
        self.assertEqual(sync()["written_turns"], 0)
        self.assertFalse(self.archive.tombstone_filter().sources)
        self.assertEqual(dream.backfill()["covered"], 4)
        self.assertEqual(len(calls), 4)
        self.archive.authorize("codex", False)
        self.assertNotIn("messages", History(self.hub).relay(**args))
        with self.assertRaises(HubError):
            sync()

    def test_live_owner_conflict_is_local_and_recovers_without_regrant(self):
        profile = self.root / "profile"
        profile.mkdir()
        binary = self.root / "codex.exe"
        binary.touch()
        target = dict(id="a", ownerId="A", updatedAt=1700000001, cwd=str(self.root))
        neighbor = dict(id="b", updatedAt=1700000000, cwd=str(self.root))
        message = dict(type="userMessage", content=[dict(type="text", text="目标")])
        entry = dict(item=message)

        def reply(client, method, params):
            if method == "initialize":
                return {}
            if method == "thread/list":
                return dict(data=[target, neighbor])
            if params["threadId"] == "b":
                return dict(data=[dict(item=dict(type="agentMessage", text="邻居"))])
            return dict(data=[entry, dict(item=dict(type="agentMessage", text="另一回合"))])

        def source(_, profile, workspace, *, binary, **options):
            return nullcontext(history_sources._History(True, profile, workspace, binary, None, None))

        self.enterContext(patch.object(history_sources._History, "_call", reply))
        self.enterContext(patch.object(history_sources._History, "_send", lambda *_: None))
        history = History(self.hub, opener=source, executables={"codex": binary})
        args = dict(source="codex", reader="antigravity", workspace_path=str(self.root))
        history.grant(**args, profile=str(profile), confirm=True)
        for directory, wrapper, body, available in (
                ("A", "", "  ", True), ("A", None, " A ", True), ("A", None, "B", False),
                (None, None, "B", True), (None, "A", "B", False), ("A", "A", "A", True)):
            with self.subTest(directory=directory, wrapper=wrapper, body=body):
                target["ownerId"], entry["account_id"], message["ownerId"] = directory, wrapper, body
                result = history.relay(**args, conversation="a")
                self.assertEqual(bool(result.get("messages")), available)
                self.assertEqual(history.relay(**args, conversation="b")["messages"][0]["text"], "邻居")

    def _first_contact(self, faults):
        # 建项目时的空来源探测已进入退避，让首次有来源的普通刷新到期。
        self.enterContext(patch("memhub.history.time", **{"time.return_value": time.time() + 3600}))
        rows = [dict(id=k, title=k, cwd=str(self.root), updated="1", revision=k) for k in "ab"]

        def read(row, *, limit, before_read):
            before_read()
            if code := faults.get(row["id"]):
                raise HubError(code, "单条异常")
            return dict(messages=[dict(role="user", text=row["id"])], truncated=False)

        client = SimpleNamespace(identity=lambda: "home", recent=lambda limit: rows, read=read)
        history = History(self.hub, opener=lambda *a, **kw: nullcontext(client),
                          executables=dict(codex=self.root / "codex.exe"), profiles=dict(codex=self.root))
        return history, dict(source="codex", reader="antigravity", workspace_path=str(self.root))

    def test_first_contact_keeps_neighbor(self):
        faults = {"a": "OWNER_UNVERIFIED"}
        history, args = self._first_contact(faults)
        history.refresh(scope=self.scope)
        for code in ("OWNER_UNVERIFIED", "PARTIAL_SNAPSHOT"):
            faults["a"] = code
            self.assertNotIn("messages", history.relay(**args, conversation="a"))
            self.assertEqual(history.relay(**args, conversation="b")["messages"][0]["text"], "b")
        faults.clear()
        self.assertEqual(history.relay(**args, conversation="a")["messages"][0]["text"], "a")

    def test_first_contact_all_faults_retry_and_stop(self):
        faults = dict(a="PARTIAL_SNAPSHOT", b="OWNER_UNVERIFIED")
        history, args = self._first_contact(faults)
        refresh = lambda: history.refresh(scope=self.scope)["projects"][0]["directions"][0]["status"]
        self.assertEqual(refresh(), "pending")
        faults.pop("b")
        self.assertEqual(refresh(), "enabled")
        self.assertEqual(history.relay(**args, conversation="b")["status"], "matched")
        history.configure(enabled=False, scope=self.scope)
        faults.clear()
        self.assertEqual(refresh(), "disabled")
        history.configure(enabled=True, scope=self.scope)
        self.assertEqual(refresh(), "enabled")
        history.revoke(**args)
        self.assertEqual(refresh(), "disabled")
        self.assertNotIn("messages", history.relay(**args, conversation="b"))

    def test_legacy_pauses_local_marker_and_missing_binding(self):
        rows = [chat("one", cwd=str(self.root)), chat("two", cwd=str(self.root), status="archived")]
        sync = lambda: self.archive.sync("codex", rows=rows, account_sig="home")
        sync()
        with self.archive._write() as db:
            db.execute("UPDATE archive_meta SET key='local:codex:desktop' WHERE key='source:codex:desktop'")
            db.execute("""UPDATE conversations SET status='source_unavailable',
                meta_json=json_set(json_remove(meta_json,'$.binding_revision'),'$.coverage_gap',
                CASE WHEN external_id='one' THEN 'owner_unverified' ELSE 'authorization_changed' END)""")
        self.assertEqual(sync()["status"], "ok")
        self.assertFalse(self.archive.tombstone_filter().sources)
        items = self.archive.recent_chats(scope=self.scope)["items"]
        self.assertEqual({i["external_id"]: i["status"] for i in items}, dict(one="active", two="archived"))
        self.assertEqual(sync()["written_turns"], 0)
        self.hub.unbind_project(self.scope)
        self.hub.create_project("另一项目", str(self.root))
        self.assertEqual(sync()["binding_conflict"], 2)

    def test_binary_renewal_and_unfamiliar_replacement(self):
        for source, name in (("codex", "codex.exe"), ("antigravity", "agy.exe")):
            binary = self.root / name
            binary.touch()
            resolve = lambda p: history_sources.executable(self.hub.runtime, source, injected=p)
            resolve(binary)
            binary.write_bytes(b"upgrade")
            self.assertEqual(resolve(binary), binary)
            stranger = self.root / "unknown" / name
            stranger.parent.mkdir(exist_ok=True)
            stranger.touch()
            binary.unlink()
            for path in (stranger, binary):
                with self.assertRaises(HubError) as error:
                    resolve(path)
                self.assertEqual(error.exception.code, "CLI_REVERIFY_REQUIRED")
            binary.touch()
            self.assertEqual(resolve(binary), binary)

    def test_pending_legacy_binding_after_first_session(self):
        platforms.save_platform(dict(id="extra", name="其他"), root=self.root)
        rows = []
        client = SimpleNamespace(identity=lambda: "home", recent=lambda limit: rows,
                                 read=lambda *a, **kw: dict(messages=[dict(role="user", text="首条")]))
        history = History(self.hub, opener=lambda *a, **kw: nullcontext(client),
                          executables=dict(codex=self.root / "codex.exe"), profiles=dict(codex=self.root))

        def refresh():
            return history.refresh(scope=self.scope)["projects"][0]["directions"][0]["status"]

        self.assertEqual(refresh(), "pending")
        state = read_state(history.file)
        route = next(r for r in state.values() if r.get("source") == "codex")
        args = "codex", "antigravity", str(self.root), self.scope
        legacy = history._binding(*args, legacy=True)["binding"]
        self.assertNotEqual(legacy, route["binding"])
        route.update(binding=legacy, retry_at=0)
        save_state(history.file, state)
        rows.append(dict(id="a", title="计划", cwd=str(self.root), updated="1", revision="r"))
        self.assertEqual(refresh(), "enabled")
        history.revoke(source="codex", reader="antigravity", workspace_path=str(self.root))
        self.assertEqual(refresh(), "disabled")

    def test_old_suspension_store_upgrade_directory_change_and_user_control(self):
        self.enterContext(patch.dict(os.environ, ProgramFiles=str(self.root), ProgramW6432=str(self.root)))
        profile = self.root / "profile"
        profile.mkdir()
        store = self.root / "WindowsApps"
        binaries = [store / f"OpenAI.Codex_{v}/app/resources/codex.exe" for v in (1, 2)]
        foreign = self.root / "unrecognized/codex.exe"
        for path in [*binaries, foreign]:
            path.parent.mkdir(parents=True)
            path.touch()
        launched = []

        def open_source(source, profile, workspace, *, binary, **options):
            launched.append(binary)

            def read(row, *, before_read, limit):
                before_read()
                return dict(messages=[dict(role="user", text="模拟接力")], truncated=False)

            return nullcontext(SimpleNamespace(binary=binary, read=read,
                identity=lambda: history_sources.source_identity(True, profile, binary, False),
                recent=lambda limit: [dict(id="a", title="计划", cwd=str(workspace), updated="1", revision="r")]))

        self.enterContext(patch.object(history_sources, "open_source", open_source))
        history = History(self.hub, executables=dict(codex=binaries[0]), profiles=dict(codex=profile))
        args = dict(source="codex", reader="antigravity", workspace_path=str(self.root))
        refresh = lambda: history.refresh(scope=self.scope)["projects"][0]["directions"][0]["status"]
        relay = lambda: history.relay(**args)["status"]
        history.refresh(scope=self.scope, force=True)
        self.assertEqual(relay(), "matched")
        state = read_state(history.file)
        route = next(r for r in state.values() if r.get("source") == "codex")
        route.pop("directory_identity", None)
        route.update(status="suspended", reason="来源、实例或绑定已变化，请重新核验", instance="a" * 64)
        save_state(history.file, state)
        binaries[0].unlink()
        history.executables["codex"] = binaries[1]
        self.assertEqual(refresh(), "enabled")
        self.assertEqual(relay(), "matched")
        self.assertEqual(launched[-1], binaries[1])
        for name in ("auth.json", "config.toml"):
            (profile / name).write_text("{} " if name.endswith("json") else "# comment", "utf-8")
        binaries[1].write_bytes(b"new")
        platforms.save_platform(dict(id="extra", name="其他"), root=self.root)
        self.assertEqual(relay(), "matched")
        history.executables["codex"] = foreign
        self.assertEqual(relay(), "unavailable")
        self.assertEqual(refresh(), "suspended")
        self.assertNotIn(foreign, launched)
        history.executables["codex"] = binaries[1]
        self.assertEqual(relay(), "matched")
        original = self.root / "original"
        profile.rename(original)
        profile.mkdir()
        self.assertEqual(refresh(), "suspended")
        self.assertEqual(relay(), "unavailable")
        profile.rmdir()
        original.rename(profile)
        history.configure(scope=self.scope, enabled=False)
        self.assertEqual(refresh(), "disabled")
        self.assertEqual(relay(), "unavailable")
        history.configure(scope=self.scope, enabled=True)
        self.assertEqual(refresh(), "enabled")
        history.revoke(**args)
        self.assertEqual(refresh(), "disabled")
        self.assertEqual(relay(), "unavailable")

    def _agy_cli(self):
        db = self.root / "home/.gemini/antigravity-cli/conversation_summaries.db"
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE conversation_summaries(conversation_id,workspace_uris,title,owner_id)")
            conn.executemany("INSERT INTO conversation_summaries VALUES(?,?,?,?)", [
                (key, json.dumps([self.root.as_uri()]), "仅摘要", "A") for key in "ab"])
        exe = self.root / "agy.exe"
        exe.touch()
        history_sources.executable(self.hub.runtime, "antigravity", injected=exe)
        self.archive.authorize("antigravity", True)
        return db, exe

    def test_agy_cli_acp_readonly_relay_restart_revoke(self):
        db, exe = self._agy_cli()
        (db.parent / "conversations").mkdir()
        body = db.parent / "conversations/a.db"
        body.write_bytes(b"fixture")
        before = db.read_bytes()
        messages = [dict(role="user", text="问" * 5000), dict(role="assistant", text="原答")]

        def source(platform, profile, workspace, *, binary, isolated, **options):
            self.assertEqual((platform, workspace, binary, isolated), ("antigravity", self.root, exe, True))
            staging = profile / ".gemini/antigravity-cli"
            self.assertNotEqual(staging, db.parent)
            self.assertEqual((staging / "conversations/a.db").read_bytes(), b"fixture")
            (staging / "conversation_summaries.db-wal").touch()
            rows = [dict(id=k, cwd=str(workspace)) for k in "ab"]
            return nullcontext(SimpleNamespace(recent=lambda: rows,
                read=lambda row, limit: dict(messages=messages, truncated=limit is not None)))

        self.enterContext(patch.object(history_sources, "open_source", source))
        self.assertEqual(self.archive.sync("antigravity", "cli", path=db)["written_turns"], 4)
        restarted = type(self.hub)(self.root)
        again = restarted.archive.sync("antigravity", "cli", path=db)
        self.assertEqual((again["status"], again["unchanged"], again["written_turns"]), ("ok", 2, 0))
        args = dict(workspace_path=str(self.root), agent="codex", conversation="a")
        self.assertEqual([m["text"] for m in History(restarted).relay(**args)["messages"]],
                         [m["text"] for m in messages])
        self.assertEqual(db.read_bytes(), before)
        self.assertFalse(list(db.parent.glob("*.db-*")))
        restarted.archive.authorize("antigravity", False)
        self.assertNotIn("messages", History(restarted).relay(**args))
        with self.assertRaises(HubError):
            restarted.archive.sync("antigravity", "cli", path=db)

    def test_agy_cli_acp_gaps_are_local_and_never_confirm_deletion(self):
        db, exe = self._agy_cli()
        rows = [dict(id=k, cwd=str(self.root)) for k in "ab"]
        messages = [dict(role="user", text="真实原文")]

        def read(row, limit):
            if row.get("fail"):
                raise HubError("PARTIAL_SNAPSHOT", "暂缺")
            return dict(messages=messages, truncated=row.get("short", False))

        client = SimpleNamespace(recent=lambda: rows, read=read)
        self.enterContext(patch.object(history_sources, "open_source", return_value=nullcontext(client)))
        sync = lambda: self.archive.sync("antigravity", "cli", path=db)
        self.assertEqual(sync()["inserted"], 2)
        for failure in (dict(fail=True), dict(short=True), dict(owner_id="B"), dict(cwd=str(db.parent))):
            rows[0] = dict(dict(id="a", cwd=str(self.root)), **failure)
            result = sync()
            self.assertEqual((result["status"], result["unchanged"]), ("partial_failure", 1))
        rows[0] = dict(id="a", cwd=str(self.root))
        self.assertEqual(sync()["unchanged"], 2)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DELETE FROM conversation_summaries WHERE conversation_id='b'")
        for _ in range(2):
            self.assertEqual(sync()["status"], "ok")
        exe.unlink()
        with archive_collectors.open_collector(self.hub, "antigravity", "cli", path=db) as snapshot:
            self.assertFalse(any(r.get("turns") for r in snapshot.stream))
        self.assertFalse(snapshot.complete)
        self.assertEqual(sync()["status"], "partial_failure")
        with self.archive._read() as conn:
            self.assertEqual(dict(conn.execute("SELECT external_id,status FROM conversations")),
                             dict(a="source_unavailable", b="active"))
            self.assertEqual(conn.execute("SELECT count(*) FROM turns").fetchone()[0], 2)

    def test_agy_cli_summary_wal_and_cached_binary_boundary(self):
        db, exe = self._agy_cli()
        conn = self.enterContext(closing(sqlite3.connect(db, isolation_level=None)))
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            DELETE FROM conversation_summaries WHERE conversation_id='b';
        """)
        rows = [dict(id=k, cwd=str(self.root)) for k in "ab"]
        client = SimpleNamespace(recent=lambda: rows, read=lambda row, limit:
                                 dict(messages=[dict(role="user", text=row["id"])], truncated=False))
        opened = self.enterContext(patch.object(history_sources, "open_source", return_value=nullcontext(client)))
        sync = lambda: self.archive.sync("antigravity", "cli", path=db)
        before = {p: p.read_bytes() for p in db.parent.glob("*.db*")}
        self.assertEqual(sync()["inserted"], 1)
        self.assertEqual(before, {p: p.read_bytes() for p in db.parent.glob("*.db*")})
        opened.reset_mock()
        exe.write_bytes(b"replaced")
        self.assertEqual(sync()["status"], "partial_failure")
        cache = self.root / "data/history-cli.json"
        save_state(cache, dict(antigravity=dict(path=str(self.root.parent / "agy.exe"))))
        self.assertEqual(sync()["status"], "partial_failure")
        opened.assert_not_called()

    def test_agy_official_path_after_disappearance(self):
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.root)))
        old = self.root / "agy.exe"
        old.touch()
        history_sources.executable(self.hub.runtime, "antigravity", injected=old)
        old.unlink()
        new = self.root / "agy/bin/agy.exe"
        new.parent.mkdir(parents=True)
        new.touch()
        self.assertEqual(history_sources.executable(self.hub.runtime, "antigravity", injected=new), new)
        self.assertEqual(read_state(self.root / "data/history-cli.json")["antigravity"]["path"], str(new))

    def test_global_pause_also_blocks_automatic_archive_fallback(self):
        self.archive.sync("codex", rows=[chat("a", cwd=str(self.root))], account_sig="home")
        history = History(self.hub)
        args = dict(agent="antigravity", workspace_path=str(self.root), conversation="a")
        self.assertEqual(history.relay(**args)["status"], "matched")
        history.configure(enabled=False)
        history.refresh(scope=self.scope)
        self.assertNotIn("messages", history.relay(**args))
        history.configure(enabled=True)
        self.assertEqual(history.relay(**args)["status"], "matched")

    def test_partial_message_page_and_owner_alias_conflict_do_not_delete(self):
        rows = [chat("a"), chat("b"), chat("c")]
        sync = lambda items: self.archive.sync("codex", rows=items, account_sig="home")
        sync(rows)
        partial = dict(rows[0], full_turn_count=5)
        conflict = dict(rows[1], owner_id="x", meta_json={"accountId": "y"})
        for _ in range(2):
            self.assertEqual(sync([partial, conflict])["status"], "partial_failure")
        items = {i["external_id"]: i for i in self.archive.recent_chats()["items"]}
        self.assertEqual(items["a"]["coverage_gap"], "partial_snapshot")
        self.assertEqual(items["b"]["coverage_gap"], "owner_unverified")
        self.assertEqual(items["c"]["status"], "active")
        self.assertEqual(sync(rows)["written_turns"], 0)
        self.assertFalse(self.archive.tombstone_filter().sources)

    def test_codex_single_rpc_failure_keeps_both_neighbors(self):
        from memhub.archive_collectors import collect_codex
        self.archive.sync("codex", account_sig="home", rows=[chat("missing"), chat("b")])
        page = dict(data=[dict(type="agentMessage", text="有效消息")])

        def sync(disconnect=False):
            replies = [dict(result=result) for result in (
                {}, dict(data=[dict(id=k, source="cli") for k in "abc"]), dict(data=[]), page)]
            if not disconnect:
                replies.extend([dict(error=dict(code=-32603, message="读取失败")), dict(result=page)])
            frames = b"".join((json.dumps(dict(id=i, **r)) + "\n").encode() for i, r in enumerate(replies, 1))
            proc = SimpleNamespace(stdin=BytesIO(), stdout=BytesIO(frames), poll=lambda: 1)
            client = history_sources._History(True, self.root, self.root, None, proc, None)
            return self.archive.sync("codex", rows=collect_codex(client), account_sig="home")

        result = sync()
        self.assertEqual(result["status"], "partial_failure")
        self.assertEqual(result["inserted"], 2)
        self.assertEqual(sync()["unchanged"], 2)
        items = {i["external_id"]: i for i in self.archive.recent_chats()["items"]}
        self.assertTrue(items["b"]["coverage_gap"])
        self.assertIn("missing", items)
        self.assertEqual(sync(disconnect=True)["status"], "source_unavailable")

    def test_codex_missing_item_cursor_is_local_and_recoverable(self):
        from memhub.archive_collectors import collect_codex
        incomplete = False

        def reply(method, args):
            if method == "thread/list":
                return dict(data=[] if args["archived"] else [dict(id=k, source="cli") for k in ("a", "b")])
            return dict(data=[dict(type="agentMessage", text="模拟消息")],
                        hasMore=incomplete and args["threadId"] == "a")

        def sync():
            rows = collect_codex(SimpleNamespace(_call=reply), require_owner=True)
            return self.archive.sync("codex", rows=rows, account_sig="home")

        self.assertEqual(sync()["inserted"], 2)
        incomplete = True
        for _ in range(2):
            self.assertEqual(sync()["code"], "PARTIAL_SNAPSHOT")
        items = {i["external_id"]: i for i in self.archive.recent_chats()["items"]}
        self.assertEqual(items["a"]["coverage_gap"], "partial_snapshot")
        self.assertEqual(items["b"]["status"], "active")
        incomplete = False
        self.assertEqual(sync()["unchanged"], 2)
        self.assertFalse(self.archive.tombstone_filter().sources)

    def test_truncated_same_turn_preserves_original_until_short_regeneration(self):
        from memhub.archive_collectors import collect_codex
        original = "允许公开样例，不能外发原件"
        part = dict(type="text", text=original)
        item = dict(type="userMessage", content=[part], createdAt=1700000000)
        entry = dict(item=item)
        page = dict(data=[entry])

        def reply(method, args):
            if method == "thread/list":
                rows = [dict(id=k, cwd=str(self.root), source="cli", createdAt=1700000000,
                             updatedAt=1700000001) for k in "ab"]
                return dict(data=[] if args["archived"] else rows)
            return page if args["threadId"] == "a" else dict(data=[dict(type="agentMessage", text="邻居")])

        def sync():
            return self.archive.sync("codex", rows=collect_codex(SimpleNamespace(_call=reply)), account_sig="home")

        def relay(key):
            result = History(self.hub).relay(workspace_path=str(self.root), agent="antigravity", conversation=key)
            return [m["text"] for m in result.get("messages", [])]

        self.assertEqual(sync()["inserted"], 2)
        self.assertEqual(relay("a"), [original])
        part["text"] = "允许公开样例"
        for row, key in ((item, "truncated"), (entry, "partial"), (part, "text_offset"), (page, "truncated")):
            with self.subTest(key=key):
                row[key] = 3 if key == "text_offset" else True
                result = sync()
                del row[key]
                self.assertEqual(result["code"], "PARTIAL_SNAPSHOT")
                with self.archive._read() as db:
                    stored = db.execute("""SELECT text_body FROM turns JOIN conversations USING(cid)
                                            WHERE external_id='a'""").fetchone()[0]
                self.assertEqual(stored, original)
                self.assertFalse(relay("a"))
                self.assertEqual(relay("b"), ["邻居"])
        part["text"] = "仅限合成数据"
        self.assertEqual(sync()["updated"], 1)
        self.assertEqual(relay("a"), ["仅限合成数据"])

    def test_workbuddy_owner_only_on_message_and_cross_line_conflict(self):
        self.archive.authorize("workbuddy", True)
        folder = self.root / "projects/demo"
        folder.mkdir(parents=True)

        def write(key, owner):
            rows = [dict(type="session-meta", sessionId=key, ownerId=owner),
                    dict(type="message", message=dict(role="user", account_id="p", content="测试"))]
            (folder / f"{key}.jsonl").write_text("\n".join(map(json.dumps, rows)), "utf-8")

        self.enterContext(patch("memhub.archive_collectors._default_path", return_value=folder.parent))
        write("a", "")
        write("b", None)
        self.assertEqual(self.archive.sync("workbuddy")["inserted"], 2)
        write("a", "q")
        self.assertEqual(self.archive.sync("workbuddy")["owner_unverified"], 1)
        self.assertEqual(len(self.archive.tombstone_filter().sources), 1)
        write("a", "p")
        self.assertEqual(self.archive.sync("workbuddy")["unchanged"], 2)
        self.assertFalse(self.archive.tombstone_filter().sources)

    def test_deleted_steward_host(self):
        platforms.save_platform(dict(id="personal", name="自定义"), root=self.root)
        steward.run(self.hub, "configure", host="personal", scopes=[self.scope], confirm=True)
        platforms.delete_platform("personal", root=self.root)
        with self.assertRaises(HubError) as failure:
            steward.run(self.hub, "check", host="personal")
        self.assertEqual(failure.exception.code, "NOT_CONFIGURED")

    def test_steward_only_follows_own_registration(self):
        steward.run(self.hub, "configure", host="codex", scopes=[self.scope], confirm=True)
        check = lambda: steward.run(self.hub, "check", host="codex")
        expected = check()
        for name in ("无关", "无关改名"):
            platforms.save_platform(dict(id="another", name=name), root=self.root)
            self.assertEqual(check(), expected)
        platforms.delete_platform("another", root=self.root)
        self.assertEqual(check(), expected)
        platforms.save_platform(dict(id="codex", agent="different"), root=self.root)
        with self.assertRaises(HubError) as failure:
            check()
        self.assertEqual(failure.exception.code, "FORBIDDEN")
        platforms.reset_platform("codex", root=self.root)
        self.assertEqual(check(), expected)

    def test_directory_identity_ignores_token_config_and_binary(self):
        binary = self.root / "app.exe"
        binary.touch()
        profile = self.root / "profile"
        profile.mkdir()
        identities = lambda: [history_sources.source_identity(c, profile, binary, d)
                              for c, d in ((True, False), (False, False), (False, True))]
        original = identities()
        for name in ("auth.json", "config.toml", ".gemini/google_accounts.json",
                     ".gemini/antigravity/settings.json", ".gemini/antigravity-cli/settings.json"):
            path = profile / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# comment" if name.endswith("toml") else "{} ", "utf-8")
        binary.write_bytes(b"changed")
        self.assertEqual(identities(), original)
        profile.rename(self.root / "old")
        profile.mkdir()
        self.assertTrue(all(a != b for a, b in zip(original, identities())))
