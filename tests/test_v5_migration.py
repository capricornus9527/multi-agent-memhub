"""M1 跨版本与检索契约，全部使用项目内模拟宿主。"""
from contextlib import closing
import json
import sqlite3
from unittest.mock import patch
import uuid
import zipfile

from memhub.cloud import Cloud
from memhub.budget import estimated_tokens
from memhub.config import ROOT
from memhub.db import SCHEMA_VERSION, _transaction, file_lock
from memhub.models import HubError, compact, now
from memhub.search import index_version
from memhub.service import Service
from tests.common import HubCase


def legacy_v4(root):
    db = Service(root, initialize=False).db
    db.directory.mkdir(parents=True)
    schema = (ROOT / "memhub/schema.sql").read_text("utf-8").split("-- v6 changes")[0]
    schema = schema.split("-- v5 indexes")[0] + schema.split("-- end v5 local")[1]
    schema = "\n".join(s for s in schema.splitlines() if not s.strip().startswith(
        ("constraint_level ", "state ", "review_after ", "evidence_json ")))
    with file_lock(db.lock), db._writer() as conn, _transaction(conn):
        conn.executescript(schema)
        conn.execute("PRAGMA user_version=4")
        for pinned in (0, 1):
            stamp, mid = now(), uuid.uuid4().hex
            conn.execute("INSERT INTO memory VALUES(?,'项目','fact',NULL,?,NULL,'private',?,?,'old')",
                         (mid, stamp, pinned, stamp))
            conn.execute("""INSERT INTO version VALUES(NULL,?,1,NULL,?,?,'[]',0.5,'我','',?,NULL,?,NULL,'old')""",
                         (mid, "旧版标题" + str(pinned), "迁移指纹复核内容", stamp, str(uuid.uuid4())))
            index_version(conn, conn.execute("SELECT * FROM current_version WHERE mid=?", (mid,)).fetchone())
    return db


class V5Tests(HubCase):
    def legacy(self, name="v4"):
        return legacy_v4(self.root / name)

    def installed_v4(self, name="v4"):
        from memhub.installation import create_layout
        db = self.legacy(name)
        create_layout(db.runtime.user_root)
        return db

    def test_installed_v4_readonly_and_exclusive_upgrade(self):
        from memhub.cli import dispatch
        from memhub.coordination import access
        from memhub.installation import preflight
        db = self.installed_v4()

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) if p.is_file() else None
                    for p in db.runtime.sandbox.rglob("*")}

        before = snapshot()
        report = dispatch("preflight", db.runtime)
        self.assertEqual((report["state"], report["database_version"]), ("upgrade_required", 4))
        for command, params in [("meta", {}), ("mcp", dict(readonly=True))]:
            with self.assertRaisesRegex(HubError, "升级"):
                dispatch(command, db.runtime, **params)
        self.assertEqual(snapshot(), before)
        with access(db.runtime), self.assertRaises(HubError) as blocked:
            dispatch("init", db.runtime)
        self.assertEqual(blocked.exception.code, "MIGRATION_BUSY")
        with patch("memhub.db.fault", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            dispatch("init", db.runtime)
        self.assertEqual(preflight(db.runtime)["state"], "upgrade_required")
        backup, = db.directory.glob("hub.sqlite3.v4.*.bak")
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro&immutable=1", uri=True)) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(old.execute("SELECT count(*) FROM version").fetchone()[0], 2)
        dispatch("init", db.runtime)
        self.assertEqual(preflight(db.runtime)["state"], "ready")
        self.assertTrue(backup.exists())

    def test_installed_v4_writable_hosts(self):
        from memhub.cli import dispatch
        from memhub.installation import preflight, read_layout
        from tests.test_mcp import PipePeer
        for command in ("doctor", "web", "service", "mcp"):
            with self.subTest(command=command):
                db = self.installed_v4(command)
                root = db.runtime.user_root
                layout = read_layout(root)
                if command == "mcp":
                    with patch.object(self, "root", root):
                        peer = PipePeer(self, "upgrade")
                        peer.initialize()
                elif command == "service":
                    Service(root)
                elif command == "web":
                    with patch("memhub.web._Server.serve_forever") as serve, patch("sys.stdout", None):
                        dispatch("web", root, port=0, no_pet=True)
                        serve.assert_called_once()
                else:
                    self.assertTrue(dispatch(command, root)["ok"])
                self.assertEqual(preflight(db.runtime)["state"], "ready")
                self.assertEqual(read_layout(root), layout)
                self.assertEqual(len(list(db.directory.glob("hub.sqlite3.v4.*.bak"))), 1)
                with db.read_strict() as conn:
                    self.assertEqual(conn.execute("SELECT count(*) FROM dedup_index").fetchone()[0], 2)

    def test_incomplete_installed_v4_cannot_upgrade(self):
        from memhub.cli import dispatch
        db = self.installed_v4()
        with file_lock(db.lock), db._writer() as conn, _transaction(conn):
            conn.execute("DROP TABLE md_intent")
        with self.assertRaises(HubError):
            dispatch("init", db.runtime)
        self.assertFalse(list(db.directory.glob("*.bak")))

    def test_v4_rollback_retry_and_reopen(self):
        db = self.legacy()
        with db.inspect_schema() as conn:
            original = list(map(tuple, conn.execute("SELECT mid,vuid,meta_updated_at FROM memory JOIN version USING(mid)")))
        with patch("memhub.db.fault", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            db.initialize(staged=True)
        with db.inspect_schema() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertFalse(conn.execute("PRAGMA table_info(dedup_index)").fetchall())
            self.assertNotIn("state", [r[1] for r in conn.execute("PRAGMA table_info(memory)")])
        db.initialize(staged=True)
        db.initialize()
        with db.read_strict() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertCountEqual(original, map(tuple, conn.execute(
                "SELECT mid,vuid,meta_updated_at FROM memory JOIN version USING(mid)")))
            self.assertEqual(list(map(tuple, conn.execute("""SELECT constraint_level,state,visibility,review_after,
                evidence_json FROM memory JOIN current_version USING(mid) ORDER BY pinned"""))),
                [(lvl, "active", "private", None, "[]") for lvl in ("none", "core")])
            self.assertEqual(conn.execute("SELECT count(*) FROM dedup_index").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT int_val FROM hub_meta WHERE key='change_seq'").fetchone()[0], 4)
        hub = Service(db.runtime)
        self.assertTrue(hub.verify()["ok"])
        self.assertEqual(hub.record("项目", "fact", "旧版标题1", "迁移指纹复核内容")["status"], "near_duplicate")

    def test_exact_fingerprint_survives_move_and_rechecks_text(self):
        a = self.hub.record("甲", "fact", "ＦＯＯ 模板42", "规范查重的完整样例")
        b = self.hub.record("乙", "fact", "另一记录08", "完全无关的正文")
        self.hub.merge_scope("甲", "乙")
        with self.hub.db.write() as conn:
            conn.execute("""UPDATE dedup_index SET (title_fp,body_fp)=
                (SELECT title_fp,body_fp FROM dedup_index WHERE mid=?) WHERE mid=?""", (a["mid"], b["mid"]))
        with patch("memhub.search._ranked", return_value={}):
            match = self.hub.record("乙", "fact", "foo-模板42", "规范查重的完整样例！")
            self.assertEqual([c["mid"] for c in match["candidates"]], [a["mid"]])
        self.assertEqual(self.hub.verify()["index_content_differences"]["dedup_index"], 1)
        self.hub.rebuild_index()
        self.assertTrue(self.hub.verify()["ok"])
        self.hub.supersede(a["mid"], a["vid"], body="另一份已更新记录")
        self.assertIn("mid", self.hub.record("乙", "fact", "foo-模板42", "规范查重的完整样例"))

    def test_staged_upgrade_v4_has_no_v3_intermediate(self):
        from memhub.config import runtime
        from memhub.migration_db import copy_databases, inspect_databases
        source = self.legacy().runtime.user_root
        before = inspect_databases(source)
        stage = runtime(self.root / "暂存")
        after = copy_databases(source, stage, before)
        self.assertEqual(after["hub.sqlite3"]["version"], SCHEMA_VERSION)
        self.assertEqual(before, inspect_databases(source))
        self.assertFalse(list(stage.user_root.rglob("*.bak")))

    def test_contract_and_request_replay(self):
        args = dict(scope="项目", kind="fact", title="约束", body="旧", pinned=True,
                    state="considering", importance=0.25, request_id="首次",
                    review_after="2026-12-01T08:00:00+08:00", evidence=[dict(kind="file", ref="a.py")])
        a = self.hub.record(**args)
        self.assertEqual(self.hub.record(**args), a)
        with self.assertRaisesRegex(HubError, "其他参数"):
            self.hub.record(**dict(args, state="active"))
        mid = a["mid"]
        b = self.hub.supersede(mid, a["vid"], state="implemented", constraint_level="redline", importance=1)
        c = self.hub.supersede(mid, b["vid"], pinned=False, body="新")
        self.hub.set_pinned(mid, False)
        current, _, first = self.hub.timeline(mid=mid)["items"]
        self.assertEqual((current["constraint_level"], current["state"], current["importance"]),
                         ("redline", "implemented", 1))
        self.assertEqual(current["review_after"], "2026-12-01T00:00:00.000000Z")
        self.assertIsNone(current["expires_at"])
        self.assertEqual(current["evidence"], args["evidence"])
        self.hub.supersede(mid, c["vid"], constraint_level="none", state="deferred", review_after="",
                           evidence=[], importance=0)
        last = self.hub.browse()["items"][0]
        self.assertEqual((last["constraint_level"], last["state"], last["pinned"], last["importance"],
                          last["review_after"], last["evidence"]), ("none", "deferred", 0, 0, None, []))
        self.assertEqual(self.hub.timeline(mid=mid)["items"][-1]["evidence"], first["evidence"])
        for fields in [dict(state="later"), dict(constraint_level="high"), dict(evidence=[{}]),
                       dict(review_after="not a date"), dict(evidence="[]")]:
            with self.assertRaises(HubError):
                self.hub.record("项目", "fact", "无效", "", **fields)

    def test_cloud_no_local_tables_and_merge(self):
        a, b = Cloud(self.hub), Cloud(Service(self.root / "B"))
        for cloud in (a, b):
            cloud.config(self.root / "cloud")
        proof = [dict(kind="session", ref="chat", revision="1")]
        first = a.hub.record("工程", "fact", "标题", "查重样例", state="considering",
                             evidence=proof, review_after="2026-12-11T00:00:00Z", constraint_level="core")
        a.hub.recall("工程")
        pushed = a.push()
        path = self.root / "cloud" / "snapshots" / (pushed["snapshot_id"] + ".zip")
        with zipfile.ZipFile(path) as package:
            obj = json.loads(package.read("memories_latest.jsonl"))
            self.assertEqual((obj["constraint_level"], obj["evidence"], obj["state"]), ("core", proof, "considering"))
            with closing(sqlite3.connect(":memory:")) as conn:
                conn.deserialize(package.read("snapshot.sqlite3"))
                self.assertFalse(conn.execute("""SELECT name FROM sqlite_schema
                    WHERE name IN ('memory_usage','dedup_index','dedup_title','dedup_move')""").fetchall())
        b.pull()
        with b.db.read_strict() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM dedup_index").fetchone()[0], 1)
            self.assertFalse(conn.execute("SELECT * FROM memory_usage").fetchall())
        b.hub.recall("工程")
        a.hub.set_visibility(first["mid"], "private")
        b.hub.supersede(first["mid"], first["vid"], state="implemented", constraint_level="redline", importance=1)
        a.push()
        b.push()
        self.assertTrue(b.pull()["merged"])
        last = b.hub.timeline(mid=first["mid"])["items"][0]
        self.assertEqual((last["constraint_level"], last["visibility"], last["state"], last["evidence"]),
                         ("redline", "private", "implemented", proof))
        with b.db.read_strict() as conn:
            self.assertEqual(conn.execute("SELECT recall_count FROM memory_usage").fetchone()[0], 1)
        self.assertTrue(b.hub.verify()["ok"])

    def test_v4_snapshot_is_upgraded_only_in_isolated_destination(self):
        from hashlib import sha256
        cloud = Cloud(self.hub)
        directory = self.root / "云盘"
        cloud.config(directory)
        source = self.legacy()
        sid = uuid.uuid4().hex
        package = directory / "snapshots" / (sid + ".zip")
        package.parent.mkdir(exist_ok=True, parents=True)
        m = dict(format_version=1, schema_version=4, snapshot_id=sid, parent_snapshot_ids=[],
                 device_id=uuid.uuid4().hex, base_snapshot_id=None, created_at=now(), change_seq=4,
                 platforms_sha256=None, has_open_conflicts=False, memory_count=2, version_count=2,
                 db_sha256=sha256(source.path.read_bytes()).hexdigest())
        with zipfile.ZipFile(package, "x") as z:
            z.write(source.path, "snapshot.sqlite3")
            z.writestr("memories_latest.jsonl", "")
            z.writestr("manifest.json", compact(m))
        m.update(zip_sha256=sha256(package.read_bytes()).hexdigest(), zip_size=package.stat().st_size)
        package.with_suffix(".manifest.json").write_text(compact(m), encoding="utf-8")
        cloud.pull(sid)
        self.assertEqual(sha256(package.read_bytes()).hexdigest(), m["zip_sha256"])
        self.assertCountEqual([i["constraint_level"] for i in self.hub.browse()["items"]], ["none", "core"])
        self.assertTrue(self.hub.verify()["ok"])
        self.assertEqual(cloud.push()["schema_version"], SCHEMA_VERSION)

    def test_cloud_slot_conflict_keeps_v5_fields_and_privacy(self):
        a, b = Cloud(self.hub), Cloud(Service(self.root / "B"))
        for cloud in (a, b):
            cloud.config(self.root / "cloud")
        proof = [dict(kind="file", ref="a.md")]
        a.hub.record("工程", "decision", "远端", "正文", slot="route", state="implemented",
                     constraint_level="redline", visibility="private", evidence=proof)
        local = b.hub.record("工程", "decision", "本地", "材料", slot="route", state="deferred",
                             constraint_level="core", evidence=proof)
        a.push()
        b.pull()
        conflict, = b.conflicts()["items"]
        current = conflict["current"]
        self.assertEqual((current["constraint_level"], current["state"], current["evidence"]),
                         ("redline", "implemented", proof))
        b.resolve(conflict["id"], "merged", primary_mid=local["mid"], body="合并材料")
        last = b.hub.timeline(mid=local["mid"])["items"][0]
        self.assertEqual((last["visibility"], last["constraint_level"], last["state"], last["evidence"]),
                         ("private", "core", "deferred", proof))

    def test_file_lines_session_evidence(self):
        from hashlib import sha256
        from memhub.evidence import verify_evidence, verify_evidence_json
        path = self.root / "样例.txt"
        path.write_bytes("第一行\r\n关键内容\r\n".encode())
        digest = sha256(path.read_bytes()).hexdigest()
        snippet = sha256("关键内容".encode()).hexdigest()
        file = dict(kind="file", ref=path.name, digest="sha256:" + digest)
        part = dict(kind="file", ref=path.name + "#L2-L2", snippet_hash=snippet)
        missing = dict(kind="file", ref="missing", digest=digest)
        invalid = dict(file, ref="../样例.txt")
        self.assertEqual(verify_evidence_json(compact([file, part, dict(file, digest=snippet), missing,
                         dict(kind="file", ref=path.name), invalid]), self.root),
                         ["MATCH", "MATCH", "MISMATCH", "NOT_FOUND", "UNVERIFIABLE", "INVALID_REFERENCE"])
        path.write_bytes("已改首行\n关键内容\n".encode())
        self.assertEqual(verify_evidence(part, self.root), "MATCH")
        self.assertEqual(verify_evidence(file, self.root), "MISMATCH")
        for ref in (str(path), "a:stream", "NUL", "abc#L0"):
            self.assertEqual(verify_evidence(dict(file, ref=ref), self.root), "INVALID_REFERENCE")
        session = dict(kind="session", ref="test", revision="1")
        for revisions, expected in [(None, "UNVERIFIABLE"), ({}, "NOT_FOUND"),
                                    ({"test": "2"}, "MISMATCH"), ({"test": "1"}, "UNVERIFIABLE")]:
            self.assertEqual(verify_evidence(session, session_revisions=revisions), expected)
        self.assertEqual(verify_evidence(dict(session, kind="session_revision"),
                                         session_revisions={"test": "1"}), "MATCH")

    def test_git_commit_and_freshness(self):
        import subprocess
        from memhub.evidence import verify_evidence, git_freshness
        repo = self.root / "git"
        repo.mkdir()
        def git(*args):
            subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
                           cwd=repo, check=True, capture_output=True)
        git("init")
        git("commit", "--allow-empty", "-m", "base")
        head = git_freshness(repo)["head"]
        self.assertTrue(head)
        git("commit", "--allow-empty", "-m", "next")
        self.assertTrue(git_freshness(repo, head)["changed"])
        for ref, status in [(head, "MATCH"), ("0" * 40, "NOT_FOUND"), ("--help", "INVALID_REFERENCE"),
                            ("HEAD", "MISMATCH")]:
            self.assertEqual(verify_evidence(dict(kind="git_commit", ref=ref, digest=head), repo), status)

    def test_recall_modes_summary_and_session_keys(self):
        def add(kind, title, **kw):
            return self.hub.record("项目", kind, title, "正文" * 150, slot=title, force=True, sync=False, **kw)
        add("preference", "红线", constraint_level="redline")
        add("decision", "旧判断", constraint_level="core")
        fact = add("fact", "事实", state="implemented")
        add("fact", "设想", state="considering")
        add("fact", "否决", state="rejected")
        add("handoff", "交接")
        opts = dict(session_id="会话", actor_instance="A", token_budget=20000)
        def titles(**kw):
            return [i["title"] for i in self.hub.recall("项目", **(opts | kw))["items"]]
        self.assertEqual(titles(mode="independent"), ["红线", "事实"])
        self.assertEqual(titles(mode="independent"), [])
        self.assertEqual(titles(mode="independent", actor_instance="B"), ["红线", "事实"])
        self.assertEqual(titles(mode="independent", session_id="下一回"), ["红线", "事实"])
        self.assertEqual(titles(query="unmatched"), ["红线", "旧判断"])
        self.assertEqual(titles(mode="resume", query="unmatched"), ["红线", "旧判断", "交接"])
        self.hub.supersede(fact["mid"], fact["vid"], body="新事实" * 100, sync=False)
        row, = self.hub.recall("项目", mode="independent", include_superseded=True, detail="summary", **opts)["items"]
        self.assertLessEqual(len(row["body"]), 160)
        self.assertEqual(row["title"], "事实")
        self.assertFalse(row["is_superseded"])
        self.assertTrue(row["recall_reason"])
        self.assertFalse(row["review_due"])
        self.assertEqual(len(self.hub.recall("项目", kinds=["fact"], query="新事实")["items"][0]["body"]), 300)

    def test_budget_quotas_borrowing_and_prefix(self):
        for i in range(10):
            self.hub.record("项目", "preference", f"约束{i}", "a" * 20000, slot=str(i), sync=False,
                            constraint_level="redline" if not i else "core")
        for k, fields in [("相关", {}), ("复查", dict(review_after="2020-01-01T00:00:00Z"))]:
            self.hub.record("项目", "fact", k, "a" * 30000, force=True, sync=False, **fields)
        self.hub.handoff("项目", "发布", "交接", "a" * 20000, sync=False)
        for mode in ("utf8_bytes", "estimated_tokens"):
            result = self.hub.recall("项目", token_budget=12000, budget_mode=mode, limit=4)
            rows = result["items"]
            self.assertEqual([i["title"] for i in rows], ["约束0", "相关", "复查", "交接"])
            self.assertTrue(rows[2]["review_due"])
            sizes = [len(compact(i).encode()) if mode == "utf8_bytes" else estimated_tokens(compact(i)) for i in rows]
            for size, expected in zip(sizes, (0.20, 0.55, 0.10, 0.15)):
                self.assertAlmostEqual(size / sum(sizes), expected, delta=0.025)
            self.assertEqual(result["utf8_bytes"], len(compact(result).encode()))
            self.assertLessEqual(result["used_budget"], 12000)
        rows = self.hub.recall("项目", "相关", token_budget=4096)["items"]
        self.assertEqual(rows[0]["title"], "约束0")
        self.assertIn("相关", [row["title"] for row in rows])
        only = self.hub.recall("项目", "相关", kinds=["fact"], token_budget=4096)
        self.assertGreater(only["used_budget"], 4050)

    def test_path_heat_and_redline_order(self):
        for title, tags in [("路径", ["path:src/db.py"]), ("普通", [])]:
            self.hub.record("项目", "fact", title, "src/db.py", tags=tags, force=True, sync=False)
        self.hub.record("项目", "pitfall", "红线", "边界", constraint_level="redline", sync=False)
        opts = dict(token_budget=10000, track_usage=False)
        early = self.hub.recall("项目", "src/db.py", **opts)["items"]
        late = self.hub.recall("项目", "src/db.py", reference_time="2099-01-01T00:00:00Z", **opts)["items"]
        self.assertEqual(early[0], late[0])
        self.assertEqual((early[1]["title"], early[1]["recall_reason"]), ("路径", "路径命中"))
        # 统计仍须落库，但不能用次数改写空查询或路径相关性。
        before = self.hub.recall("项目", kinds=["fact"], **opts)["items"]
        for _ in range(5):
            self.hub.recall("项目", "普通", kinds=["fact"])
        with self.hub.db.read_strict() as conn:
            hits = conn.execute("SELECT recall_count FROM memory_usage WHERE mid=?", (early[2]["mid"],))
            self.assertEqual(hits.fetchone()[0], 5)
        after = self.hub.recall("项目", kinds=["fact"], **opts)["items"]
        self.assertEqual([r["mid"] for r in after], [r["mid"] for r in before])
        self.assertEqual(self.hub.recall("项目", "src/db.py", **opts)["items"][1]["title"], "路径")

    def test_usage_readonly_and_compact_scope(self):
        name = self.hub.create_project("项目", str(self.root))["scope"]
        self.hub.record("无关", "fact", "无关条目", "秘密", sync=False)
        self.hub.record(name, "fact", "约束", "长正文", constraint_level="core", sync=False,
                        review_after="2020-01-01T00:00:00Z")
        self.hub.handoff(name, "任务", "当前交接", "详情", sync=False)
        seq = self.hub.verify()["change_seq"]
        self.hub.recall(name, limit=1)
        self.assertEqual(seq, self.hub.verify()["change_seq"])
        with self.hub.db.read_strict() as conn:
            self.assertEqual(conn.execute("SELECT sum(recall_count) FROM memory_usage").fetchone()[0], 1)
        def snapshot():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.hub.db.directory.iterdir() if p.is_file()}
        before = snapshot()
        reader = Service(self.root, initialize=False)
        with patch.object(reader.db, "write", side_effect=AssertionError), \
                patch("memhub.service._removal_blockers", side_effect=AssertionError):
            view = reader.meta(workspace_path=str(self.root), detail="compact")
            self.assertEqual(view["resolved_scope"], name)
            self.assertEqual(view["active_handoffs"][0]["title"], "当前交接")
            self.assertEqual(view["constraints"][0]["title"], "约束")
            self.assertTrue(view["pending_changes"][0]["review_due"])
            self.assertNotIn("无关", compact(view))
            self.assertNotIn("长正文", compact(view))
            self.assertNotIn("scopes", view)
            self.assertTrue(reader.recall(name, session_id="A", track_usage=True)["items"])
            self.assertFalse(reader.recall(name, session_id="A")["items"])
        self.hub.recall(name, track_usage=False)
        self.assertEqual(before, snapshot())

    def test_stdio_contract(self):
        from tests.test_mcp import PipePeer
        peer = PipePeer(self, "v5")
        schema = peer.initialize()
        for op in ("memory_record", "memory_supersede", "memory_handoff"):
            self.assertTrue({"state", "constraint_level", "review_after", "evidence"} <= schema[op]["properties"].keys())
        args = dict(scope="项目", kind="fact", title="内容", body="实证", state="implemented",
                    constraint_level="redline", evidence=[dict(kind="file", ref="test", start_line=1)])
        row = peer.call(3, "memory_record", **args)
        peer.rejected(4, "memory_record", dict(args, evidence=[dict(kind="file", ref="x", start_line=True)]))
        peer.call(5, "memory_supersede", mid=row["mid"], expected_vuid=row["vuid"], state="rejected",
                  constraint_level="none", importance=0)
        peer.call(6, "memory_handoff", scope="项目", task="任务", title="交接", body="待做",
                  constraint_level="core", review_after="2026-01-01T00:00:00Z", evidence=[])
        meta = peer.call(7, "memory_meta", scope="项目", detail="compact")
        self.assertEqual(meta["active_handoffs"][0]["title"], "交接")
        opts = dict(scope="项目", session_id="同会话", detail="summary")
        self.assertEqual(peer.call(8, "memory_recall", **opts, mode="independent")["items"], [])
        self.assertTrue(peer.call(9, "memory_recall", **opts, mode="resume")["items"])
        self.assertEqual(peer.call(10, "memory_recall", **opts, mode="resume")["items"], [])
        peer.rejected(11, "memory_recall", dict(opts, mode="bad"))
