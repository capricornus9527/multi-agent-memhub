from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
from types import SimpleNamespace
import uuid
from unittest.mock import patch

from memhub.budget import estimated_tokens
from memhub.db import file_lock
from memhub.local_state import LocalState
from memhub.models import HubError, compact, now
from memhub.scope import normalize_workspace_path, validate_project_path
from memhub.service import Service
from memhub.sync import Sync
from tests.common import ENTRY, FLAGS, PYTHON, HubCase, environment


class CoreTests(HubCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.root / "工作区"
        self.workspace.mkdir()
        self.path = str(self.workspace)
        self.state = self.hub.local_state

    def config(self, scope, directory=None):
        path = (directory or self.workspace) / ".memhub.json"
        path.write_text(compact({"scope": scope}), encoding="utf-8")
        return path

    def assert_error(self, code, method, *args, **kwargs):
        with self.assertRaises(HubError) as caught:
            method(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def counts(self):
        with self.hub.db.read() as conn:
            return {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("memory", "version", "request_log", "md_outbox")}

    def test_project_path_and_scope_allocation(self):
        sub = self.workspace / "sub"
        sub.mkdir()
        back = str(sub / "..")
        self.assertEqual(normalize_workspace_path(back), os.path.normcase(self.path))
        for raw in ("sub", back, self.workspace.anchor, str(sub / "missing")):
            self.assert_error("INVALID_ARGUMENT", validate_project_path, raw)
        self.hub.record("demo", "fact", "记忆", "正文", sync=False)
        self.assertEqual(self.hub.create_project("demo")["scope"], "demo-2")
        self.state.record_scope_binding(self.path, "demo-3")
        self.assert_error("CONFLICT", self.hub.create_project, "demo", str(sub))
        self.hub.merge_scope("demo-2", "demo-4")
        self.assertEqual(self.hub.create_project("demo")["scope"], "demo-5")
        self.assertEqual(self.hub.create_project("demo")["scope"], "demo-6")
        self.assertEqual([r["display_name"] for r in self.hub.meta()["scopes"]
                          if r["scope"] in ("demo-5", "demo-6")], ["demo", "demo"])
        for reserved in ("global", "domain:test"):
            self.assert_error("INVALID_ARGUMENT", self.hub.create_project, reserved)

    def test_project_config_and_precise_rebinding(self):
        target = self.root / "新位置"
        target.mkdir()
        config = self.config("他人", target)
        before = config.read_bytes()
        self.assert_error("CONFLICT", self.hub.create_project, "demo", str(target))
        self.assertEqual(self.hub.create_project("demo", self.path)["scope"], "demo")
        move = self.hub.rebind_project
        self.assert_error("CONFLICT", move, "demo", self.path, str(target))
        self.assertEqual(config.read_bytes(), before)
        self.hub.create_project("他人")
        self.hub.merge_scope("他人", "demo")
        self.assertEqual(move("demo", None, str(target))["status"], "ok")
        item, = self.hub.meta()["scopes"]
        self.assertIsNone(item["workspace_path"])
        self.assertCountEqual(item["paths"], map(os.path.normcase, (self.path, target)))
        self.workspace.rmdir()
        new = self.root / "搬家"
        new.mkdir()
        self.assertEqual(move("demo", self.path, str(new))["status"], "ok")
        self.assert_error("CONFLICT", move, "demo", self.path, str(new))
        self.assertCountEqual(self.hub.meta()["scopes"][0]["paths"], map(os.path.normcase, (new, target)))
        self.hub.create_project("占用")
        self.assert_error("CONFLICT", move, "占用", None, str(new))
        move("demo", str(target), None)
        self.assertEqual(self.hub.meta()["scopes"][0]["workspace_path"], os.path.normcase(new))
        self.hub.unbind_project("demo")
        self.assertEqual(self.state.project_snapshot()["path_to_scope"], {})
        self.assertEqual(self.state.project_snapshot()["dir_hints"], {})

    def test_archive_project_history_receipt_and_conditional_undo(self):
        self.hub.create_project("demo")
        scope = self.hub.create_project("demo", self.path)["scope"]
        task = self.hub.handoff(scope, "build", "构建", "开始", actor="codex", sync=False)
        for actor in ("human", "user"):
            task = self.hub.supersede(task["mid"], expected_vuid=task["vuid"], actor=actor,
                                      body=actor, sync=False)
        before = self.hub.timeline(mid=task["mid"])
        with patch("memhub.local_state.now", return_value=now()):
            receipt = self.hub.archive_project(scope)
            self.assertEqual(receipt["former_name"], "demo")
            self.assertEqual(receipt["old_paths"], [os.path.normcase(self.path)])
            self.assertEqual({r["actor"]: r["kind"] for r in receipt["actors"]},
                             {"codex": "agent", "user": "human", "human": "human"})
            self.assertEqual(self.hub.timeline(mid=task["mid"]), before)
            stamp = receipt["archived_at"]
            undo = self.hub.undo_project_archive
            self.assertEqual(undo(scope, expected_archived_at=stamp)["status"], "ok")
            self.assertEqual(self.hub.active_handoffs(scope)[0]["vuid"], task["vuid"])
            newer = self.hub.archive_project(scope)["archived_at"]
            self.assertGreater(newer, stamp)
            self.assertEqual(undo(scope, expected_archived_at=stamp)["status"], "skipped")
            self.assertEqual(self.state.project_snapshot()["project_prefs"][scope]["archived_at"], newer)
        self.assert_error("INVALID_ARGUMENT", self.hub.browse, include_archived_scopes=1)

    def test_active_handoffs_complete_for_archived_scope(self):
        tasks = [self.hub.handoff("demo", str(i), str(i), "进展", sync=False) for i in range(101)]
        self.hub.handoff("demo", "expired", "到期", "旧", expires_at="2000-01-01T00:00:00Z", sync=False)
        self.hub.handoff("other", "x", "其他项目", "进展", sync=False)
        self.hub.archive_project("demo")
        rows = self.hub.active_handoffs("demo")
        self.assertCountEqual([r["mid"] for r in rows], [r["mid"] for r in tasks])
        self.assertTrue(all(r["scope_archived"] and r["created_at"] for r in rows))
        self.assertEqual({r["slot"]: (r["title"], r["vuid"]) for r in rows},
                         {f"task:{i}": (str(i), t["vuid"]) for i, t in enumerate(tasks)})

    def test_restore_project_current_slot_and_refresh_after_commit(self):
        a, b, drift, closed = [self.hub.handoff("demo", task, task, "进展", sync=False)
                               for task in ("a", "b", "drift", "closed")]
        other = self.hub.handoff("other", "a", "其他", "进展", sync=False)
        fact = self.hub.record("demo", "fact", "事实", "内容", sync=False)
        stamp = self.hub.archive_project("demo")["archived_at"]
        selected = [dict(mid=t["mid"], expected_vuid=t["vuid"]) for t in (a, b, drift, other, fact, closed)]
        latest = self.hub.handoff("demo", "drift", "新进展", "更新", expected_vuid=drift["vuid"], sync=False)
        self.hub.set_archived(closed["mid"], True)
        replacement = self.hub.handoff("demo", "closed", "新任务", "开始", sync=False)
        before = {t["mid"]: self.hub.timeline(mid=t["mid"]) for t in (drift, other, fact, closed, replacement)}
        refresh = Sync.refresh_index

        def check_refresh(sync):
            with file_lock(self.hub.db.lock, timeout=0):
                self.assertEqual({r["mid"] for r in self.hub.browse(scope="demo", status="archived")["items"]},
                                 {a["mid"], b["mid"], closed["mid"]})
            refresh(sync)

        with patch.object(Sync, "refresh_index", autospec=True, side_effect=check_refresh) as observed:
            result = Service(self.root, initialize=False).restore_project(
                "demo", expected_archived_at=stamp, archive_handoffs=selected)
            observed.assert_called_once()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["skipped_handoffs"], [t["mid"] for t in (drift, other, fact, closed)])
        self.assertNotIn("demo", self.state.project_snapshot()["archived_scopes"])
        self.assertCountEqual([r["vuid"] for r in self.hub.active_handoffs("demo")],
                              [latest["vuid"], replacement["vuid"]])
        for mid, original in before.items():
            self.assertEqual(self.hub.timeline(mid=mid), original)
        for hit in (a, b):
            row, = self.hub.timeline(mid=hit["mid"])["items"]
            self.assertEqual((row["vuid"], row["meta_device"]), (hit["vuid"], self.hub.device_id))
            self.assertEqual(row["archived_at"], row["meta_updated_at"])

    def test_restore_project_pending_local_retry_and_new_archive(self):
        for scope in ("retry", "new"):
            task = self.hub.handoff(scope, "x", "原任务", "继续")
            stamp = self.hub.archive_project(scope)["archived_at"]
            selected = [dict(mid=task["mid"], expected_vuid=task["vuid"])]
            with patch.object(self.state, "update_project_prefs", side_effect=OSError):
                result = self.hub.restore_project(scope, expected_archived_at=stamp, archive_handoffs=selected)
            self.assertEqual((result["status"], result["archived_at"]), ("pending", stamp))
            self.assertTrue(self.hub.timeline(mid=task["mid"])["items"][0]["archived_at"])
            new = self.hub.handoff(scope, "x", "新任务", "开始")
            if scope == "new":
                self.hub.undo_project_archive(scope, expected_archived_at=stamp)
                self.hub.archive_project(scope)
                stale = [dict(mid=new["mid"], expected_vuid=new["vuid"])]
                self.assertEqual(self.hub.restore_project(scope, expected_archived_at=stamp,
                                                          archive_handoffs=stale)["status"], "skipped")
            with (patch.object(self.hub.db, "write", side_effect=AssertionError),
                  patch.object(Sync, "refresh_index", side_effect=AssertionError)):
                retry = self.hub.restore_project(scope, expected_archived_at=result["archived_at"])
            self.assertEqual(retry["status"], "ok" if scope == "retry" else "skipped")
            self.assertEqual(scope in self.state.project_snapshot()["archived_scopes"], scope == "new")
            self.assertEqual(self.hub.active_handoffs(scope)[0]["vuid"], new["vuid"])

    def test_restore_project_rollback_and_post_commit_archive_race(self):
        tasks = [self.hub.handoff("demo", name, name, "旧任务", sync=False) for name in ("one", "two")]
        stamp = self.hub.archive_project("demo")["archived_at"]
        selected = [dict(mid=t["mid"], expected_vuid=t["vuid"]) for t in tasks]
        with self.hub.db.write() as conn:
            conn.execute("""CREATE TRIGGER abort_second BEFORE UPDATE OF archived_at ON memory
                            WHEN OLD.slot='task:two' BEGIN SELECT RAISE(ABORT,'second'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "second"):
            self.hub.restore_project("demo", expected_archived_at=stamp, archive_handoffs=selected)
        self.assertEqual(len(self.hub.active_handoffs("demo")), 2)
        self.assertIn("demo", self.state.project_snapshot()["archived_scopes"])

        def rearchive():
            other = Service(self.root, initialize=False)
            other.undo_project_archive("demo", expected_archived_at=stamp)
            other.archive_project("demo")

        with patch.object(Sync, "refresh_index", side_effect=rearchive):
            result = self.hub.restore_project("demo", expected_archived_at=stamp, archive_handoffs=selected[:1])
        self.assertEqual((result["status"], result["archived_at"]), ("pending", stamp))
        self.assertEqual(self.hub.restore_project("demo", expected_archived_at=stamp)["status"], "skipped")
        self.assertGreater(self.state.project_snapshot()["project_prefs"]["demo"]["archived_at"], stamp)
        self.assertEqual([r["slot"] for r in self.hub.active_handoffs("demo")], ["task:two"])

    def test_project_archive_receipt_and_recreation(self):
        path = os.path.normcase(self.path)
        self.state.update(ignored_dirs=[path], scan_roots=[str(self.root)])
        with patch("memhub.local_state.now", return_value=now()):
            first = self.hub.create_project("demo", self.path)["receipt"]
            update = self.hub.update_project_prefs
            self.assert_error("INVALID_ARGUMENT", update, "demo", pinned=1)
            self.assert_error("INVALID_ARGUMENT", update, "demo", archived=0)
            self.assert_error("INVALID_ARGUMENT", update, "demo", archived=True, pinned=None)
            a = update("demo", archived=True, pinned=True)["archived_at"]
            self.assertEqual(update("demo", archived=False, expected_archived_at=a)["status"], "ok")
            b = Service(self.root).update_project_prefs("demo", archived=True)["archived_at"]
            self.assertGreater(b, a)
            self.assertEqual(update("demo", archived=False, expected_archived_at=a)["status"], "skipped")
            self.assertEqual(self.state.project_snapshot()["archived_scopes"], {"demo"})
            self.assertEqual(self.hub.remove_project("demo")["status"], "ok")
            self.assertEqual(self.state.project_snapshot()["project_prefs"], {})
            self.state.update(project_prefs={"demo": dict(archived_at=a, pinned=True, origin_dir_name="旧")})
            second = self.hub.create_project("demo", self.path)["receipt"]
            self.assertNotEqual(first["updated_at"], second["updated_at"])
            self.assertEqual(self.hub.remove_project("demo", receipt=first)["status"], "skipped")
            snap = self.state.project_snapshot()
            self.assertEqual(snap["ignored_dirs"], (path,))
            self.assertEqual(snap["project_prefs"]["demo"],
                             dict(archived_at=None, pinned=False, origin_dir_name="工作区"))
            self.assertEqual(snap["path_to_scope"][path], "demo")

    def test_partial_path_indexes_and_ignored_ai_binding(self):
        path = os.path.normcase(self.path)
        self.state.update(ignored_dirs=[path], path_to_scope={path: "映射"}, dir_hints={"提示": [path]})
        for item in self.hub.meta()["scopes"]:
            self.assertEqual(item["paths"], [path])
            self.assertIsNone(item["workspace_path"])
        self.hub.unbind_project("提示")
        self.assertEqual(self.state.project_snapshot()["path_to_scope"], {path: "映射"})
        self.hub.unbind_project("映射")
        self.config("自动")
        self.hub.record(None, "fact", "记录", "正文", workspace_path=self.path, sync=False)
        self.assertEqual(self.state.project_snapshot()["path_to_scope"], {path: "自动"})
        self.assertEqual(self.state.project_snapshot()["ignored_dirs"], (path,))

    def test_project_remove_guards_and_partial_undo(self):
        names = ("空项", "有记录", "重绑", "多目录", "有别名", "冲突", "改名", "无效别名")
        receipts = {s: self.hub.create_project(s)["receipt"] for s in names}
        item = self.hub.handoff("有记录", "任务", "标题", "正文")
        self.hub.set_archived(item["mid"], True)
        self.hub.rebind_project("重绑", None, self.path)
        for name in ("A", "B"):
            path = self.root / name
            path.mkdir()
            self.hub.rebind_project("多目录", None, str(path))
        self.hub.create_project("别名")
        self.hub.merge_scope("别名", "有别名")
        with self.hub.db.write() as conn:
            conn.execute("UPDATE scope_meta SET updated_device='other' WHERE scope='改名'")
            conn.execute("UPDATE scope_meta SET aliases_json=? WHERE scope='无效别名'",
                         (compact(["global", "domain:x", "无效别名"]),))
            conn.execute("""INSERT INTO sync_conflict(fingerprint,entity_type,entity_key,
                            local_json,remote_json,created_at) VALUES(?,?,?,?,?,?)""",
                         ("f", "version_fork", "mid", "{}", compact({"memory": {"scope": "冲突"}}), now()))
        available = {r["scope"] for r in self.hub.meta()["scopes"] if r["can_remove"]}
        self.assertEqual(available, {"空项", "重绑", "多目录", "改名", "无效别名"})
        for name in ("有记录", "有别名", "别名", "冲突", "global", "domain:ai"):
            self.assert_error("CONFLICT", self.hub.remove_project, name)
        statuses = {s: self.hub.remove_project(s, receipt=r)["status"] for s, r in receipts.items()}
        self.assertEqual(statuses, {s: "ok" if s in ("空项", "无效别名") else "skipped" for s in names})
        self.assertEqual({r["scope"] for r in self.hub.meta()["scopes"]}, set(names) - {"空项", "无效别名"})
        with self.hub.db.write() as conn:
            conn.execute("UPDATE sync_conflict SET resolved_at=?", (now(),))
        self.assertEqual(self.hub.remove_project("冲突")["status"], "ok")

    def test_project_local_cas_after_commit(self):
        other = self.root / "other"
        other.mkdir()
        original = self.state.change_project_binding

        def occupy(*args, **kwargs):
            LocalState(self.root).record_scope_binding(str(other), "后来者")
            return original(*args, **kwargs)

        receipt = self.hub.create_project("先到", self.path)["receipt"]
        with patch.object(self.state, "change_project_binding", occupy):
            self.assert_error("CONFLICT", self.hub.rebind_project, "先到", self.path, str(other))
        self.assertEqual(self.state.project_snapshot()["path_to_scope"],
                         {os.path.normcase(other): "后来者", os.path.normcase(self.path): "先到"})

        def race(*args, **kwargs):
            LocalState(self.root).record_scope_binding(self.path, "后来者")
            return original(*args, **kwargs)

        with patch.object(self.state, "change_project_binding", race):
            self.assertEqual(self.hub.remove_project("先到", receipt=receipt)["status"], "pending")
        self.assertEqual(self.state.project_snapshot()["path_to_scope"][os.path.normcase(self.path)], "后来者")
        with patch.object(self.state, "change_project_binding", side_effect=OSError):
            self.assertEqual(self.hub.create_project("待处理")["status"], "pending")
        self.assertIn("待处理", {r["scope"] for r in self.hub.meta()["scopes"]})

    def test_project_pending_identity_and_local_retry(self):
        with patch("memhub.local_state.now", return_value=now()):
            with patch.object(self.state, "change_project_binding", side_effect=OSError):
                first = self.hub.create_project("主题")
            self.assertEqual(first["status"], "pending")
            self.assertTrue(self.hub.can_remove("主题"))
            self.assertEqual(self.hub.remove_project("主题")["status"], "ok")
            self.assertFalse(self.hub.can_remove("主题"))
            self.hub.create_project("主题")
            self.assertEqual(self.hub.remove_project("主题", receipt=first["receipt"])["status"], "skipped")
        self.hub.create_project("目录", self.path)
        with patch.object(self.state, "change_project_binding", side_effect=OSError):
            self.assertEqual(self.hub.remove_project("目录")["status"], "pending")
        self.assertEqual(self.hub.remove_project("目录")["status"], "ok")
        self.assertNotIn("目录", self.state.project_snapshot()["project_prefs"])

    def test_project_merge_preferences_and_lock_order(self):
        held = set()

        @contextmanager
        def checked(lock, *args, **kwargs):
            name = lock.name
            if name == "local_state.lock":
                self.assertFalse(held & {"sync.lock", "write.lock"})
            else:
                self.assertNotIn("local_state.lock", held)
            with file_lock(lock, *args, **kwargs):
                held.add(name)
                try:
                    yield
                finally:
                    held.remove(name)

        for module in ("local_state", "db", "service"):
            self.enterContext(patch(f"memhub.{module}.file_lock", checked))
        hub = Service(self.root, initialize=False)
        hub.create_project("目标")
        hub.update_project_prefs("目标", pinned=True)
        target_pref = self.state.project_snapshot()["project_prefs"]["目标"]
        for i, target in enumerate(("目标", "新目标", "global", "domain:ai")):
            source = f"来源{i}"
            path = self.root / source
            path.mkdir()
            hub.create_project(source, str(path))
            hub.update_project_prefs(source, archived=True)
            self.assertEqual(hub.merge_scope(source, target)["local_state_status"], "synced")
            snap = self.state.project_snapshot()
            self.assertNotIn(source, snap["project_prefs"])
            self.assertEqual(snap["project_prefs"], {"目标": target_pref})
            self.assertEqual(snap["path_to_scope"].get(os.path.normcase(path)), target if i < 2 else None)
        hub.create_project("移出")
        self.assertEqual(hub.remove_project("移出")["status"], "ok")

    def test_concurrent_project_names_and_independent_edits(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            names = list(pool.map(lambda _: self.hub.create_project("demo")["scope"], range(4)))
            self.assertEqual(set(names), {"demo", "demo-2", "demo-3", "demo-4"})
            list(pool.map(lambda s: self.hub.update_project_prefs(s, pinned=True), names))
        prefs = self.state.project_snapshot()["project_prefs"]
        self.assertEqual({s for s in prefs if prefs[s]["pinned"]}, set(names))

    def test_near_duplicate_replay_and_force(self):
        self.config("建议")
        args = ("项目", "fact", "SQLite WAL 检查点", "数据库写锁必须覆盖连接关闭和手动检查点。")
        first = self.hub.record(*args, request_id="first", sync=False)
        self.assertEqual(self.hub.record(*args, request_id="first"), first)
        self.assertEqual(self.counts(), dict(memory=1, version=1, request_log=1, md_outbox=1))
        options = dict(request_id="retry", sync=False, workspace_path=self.path)
        retry = (*args[:2], "ＳＱＬｉｔｅ WAL 检查点", "数据库写锁必须覆盖连接关闭和手动检查点操作！")
        result = self.hub.record(*retry, **options)
        self.assertEqual(result["status"], "near_duplicate")
        self.assertEqual(result["scope_alignment"]["suggested_scope"], "建议")
        candidate, = result["candidates"]
        self.assertEqual(candidate["vuid"], first["vuid"])
        self.assertTrue({"mid", "vid", "rev", "kind", "title", "snippet", "tags",
                         "created_at", "score"} <= candidate.keys())
        self.assertEqual(self.counts(), dict(memory=1, version=1, request_log=1, md_outbox=1))
        saved = self.hub.record(*retry, force=True, **options)
        self.assertNotEqual(saved["mid"], first["mid"])
        self.assertEqual(self.hub.record(*retry, force=True, **options), saved)
        self.assertEqual(self.counts(), dict(memory=2, version=2, request_log=2, md_outbox=2))
        self.assertEqual(self.state.read_readonly()["path_to_scope"], {})

    def test_near_duplicate_boundaries(self):
        args = ("SQLite 配置", "SQLite 数据库连接必须启用外键约束并设置超时")
        put = self.hub.record
        put("乙", "pitfall", *args, sync=False)
        put("甲", "fact", *args, sync=False)
        put("甲", "pitfall", *args, expires_at="2000-01-01T00:00:00Z", sync=False)
        old = put("甲", "pitfall", *args, sync=False)
        self.hub.set_archived(old["mid"], True)
        current = put("甲", "pitfall", *args, sync=False)
        self.assertEqual(put("甲", "pitfall", *args)["candidates"][0]["mid"], current["mid"])
        self.assertIn("mid", put("甲", "pitfall", args[0], "SQLite 数据库迁移前要核对备份和文件权限"))
        self.assertIn("mid", put("甲", "pitfall", "无关标题", "天气预报与空气质量分析"))

    def test_short_facts_require_matching_body_and_informative_title(self):
        def put(title, body):
            return self.hub.record("项目", "fact", title, body, sync=False)

        title = "工作区统一编码规范"
        first = put(title, "UTF-8")
        self.assertEqual(put(title, "UTF-8")["candidates"][0]["mid"], first["mid"])
        for other, body in (("终端默认编码规范", "UTF-8"), (title, "UTF-16"), ("编码", "UTF-8")):
            self.assertIn("mid", put(other, body))
        self.assertIn("mid", put("编码", "UTF-8"))

    def test_short_numeric_segments(self):
        put = self.hub.record
        title = "工程默认版本编号"
        first = put("项目", "fact", title, "1.2", sync=False)
        self.assertIn("mid", put("项目", "fact", title, "12", sync=False))
        self.assertEqual(put("项目", "fact", title, "１．２")["candidates"][0]["mid"], first["mid"])

    def test_normalized_duplicate_behind_two_hundred_newer_templates(self):
        title = "部署检查统一模板"
        prefix = "部署前核对版本与系统环境。" * 44
        first = self.hub.record("项目", "pitfall", title, prefix + "1000", sync=False)
        for number in range(1001, 1202):
            self.hub.record("项目", "pitfall", title, prefix + str(number), force=True, sync=False)
        result = self.hub.record("项目", "pitfall", title, prefix + "１０００", sync=False)
        self.assertEqual(result.get("status"), "near_duplicate")
        self.assertEqual(result["candidates"][0]["vuid"], first["vuid"])

    def test_exact_duplicate_precedes_tied_bigram_sets(self):
        text = "release workflow release workflow"
        first = self.hub.record("项目", "fact", "部署流程", text, sync=False)
        for _ in range(6):
            self.hub.record("项目", "fact", "部署流程", text + " release workflow", force=True, sync=False)
        result = self.hub.record("项目", "fact", "部署流程", text, sync=False)
        self.assertEqual(result["candidates"][0]["mid"], first["mid"])

    def test_invalid_fields_cannot_return_duplicate_success(self):
        args = ("项目", "fact", "工程默认部署规范", "必须先执行数据库检查")
        self.hub.record(*args, sync=False)
        before = self.counts()
        for field, bad in dict(actor="  ", tags=["a,b"], importance=2, expires_at="明天",
                               visibility="公开", pinned="yes", reason=1, slot=" ").items():
            with self.subTest(field=field):
                self.assert_error("INVALID_ARGUMENT", self.hub.record, *args, request_id=field, **{field: bad})
        self.assertEqual(self.counts(), before)

    def test_expected_vuid(self):
        a = self.hub.record("甲", "fact", "版本", "初稿")
        b = self.hub.handoff("甲", "发布", "检查", "初稿")
        self.assert_error("INVALID_ARGUMENT", self.hub.supersede, a["mid"], body="二稿")
        for item, method, args in ((a, self.hub.supersede, (a["mid"],)),
                                   (b, self.hub.handoff, ("甲", "发布", "检查"))):
            for bad in ("bad", str(uuid.UUID(int=0)), 123):
                self.assert_error("INVALID_ARGUMENT", method, *args, body="错", expected_vuid=bad)
                self.assert_error("INVALID_ARGUMENT", method, *args, body="错",
                                  expected_vid=item["vid"], expected_vuid=bad)
            for vid, vuid in ((None, str(uuid.uuid4())), (item["vid"] + 1, item["vuid"]),
                              (item["vid"], str(uuid.uuid4()))):
                self.assert_error("VERSION_CONFLICT", method, *args, body="错",
                                  expected_vid=vid, expected_vuid=vuid)
            updated = method(*args, body="二稿", expected_vuid=item["vuid"])
            self.assertEqual(updated["parent_vuid"], item["vuid"])
            self.assertEqual(updated["rev"], 2)

    def test_readonly_missing_and_corrupt(self):
        absent = LocalState(self.root / "empty")
        self.assertEqual(absent.read_readonly()["dir_hints"], {})
        self.assertFalse(absent.path.parent.exists())
        self.state.path.unlink()
        self.state.lock.unlink()
        hub = Service(self.root, initialize=False)
        self.config("甲")
        self.assertEqual(hub.meta(workspace_path=self.path)["resolved_scope"], "甲")
        self.assertEqual(hub.timeline(workspace_path=self.path)["items"], [])
        self.assertEqual(hub.recall(workspace_path=self.path)["items"], [])
        self.assertFalse(self.state.path.exists())
        self.assertFalse(self.state.lock.exists())
        for raw in ("{", '{"device_id":"bad"}'):
            self.state.path.write_text(raw, encoding="utf-8")
            self.assert_error("INVALID_STATE", self.state.read_readonly)
            self.assertEqual(self.state.path.read_text("utf-8"), raw)

    def test_invalid_nested_state_is_preserved(self):
        original = self.state.read_readonly()
        for field, value in (("path_to_scope", []), ("path_to_scope", {"p": 2}),
                             ("dir_hints", []), ("dir_hints", {"甲": "p"}),
                             ("dir_hints", {"甲": [None]}), ("catalog_sources", {})):
            with self.subTest(field=field, value=value):
                raw = compact(original | {field: value})
                self.state.path.write_text(raw, encoding="utf-8")
                self.assert_error("INVALID_STATE", self.hub.meta)
                self.assert_error("INVALID_STATE", self.state.read)
                self.assertEqual(self.state.path.read_text("utf-8"), raw)

    def test_metadata_reads_identity_before_write_lock(self):
        item = self.hub.record("甲", "fact", "示例", "正文")
        for method, value in (("set_pinned", True), ("set_visibility", "private"), ("set_archived", True)):
            hub = Service(self.root, initialize=False)
            events = []
            read, write = hub.local_state.read, hub.db.write

            def read_identity():
                events.append("read")
                return read()

            def write_db():
                events.append("write")
                return write()

            with self.subTest(method=method), patch.object(hub.local_state, "read", read_identity), \
                    patch.object(hub.db, "write", write_db):
                result = getattr(hub, method)(item["mid"], value)
                self.assertEqual(events[:2], ["read", "write"])
                self.assertEqual(result["meta_device"], self.hub.device_id)

    def test_binding_failure_preserves_commit_and_replay(self):
        self.config("甲")
        for sync, error in ((True, HubError("LOCK_TIMEOUT", "锁超时")), (False, OSError("替换失败"))):
            args = dict(kind="fact", title=str(sync), body="正文", workspace_path=self.path,
                        request_id=str(sync), sync=sync)
            with self.subTest(sync=sync), patch.object(self.hub, "_bind", side_effect=error), \
                    self.assertLogs(level="ERROR"):
                result = self.hub.record(**args)
                self.assertEqual(result["binding_status"], "pending")
                self.assertEqual(result["sync_status"], "synced" if sync else "pending")
                self.assertEqual(self.hub.record(**args), result)
        self.assertEqual(self.counts(), dict(memory=2, version=2, request_log=2, md_outbox=1))
        self.assertFalse(self.hub.sync()["errors"])

    def test_remap_failure_preserves_merge(self):
        self.config("旧")
        item = self.hub.record(None, "fact", "初稿", "记录", workspace_path=self.path)
        with patch.object(self.state, "remap_scope", side_effect=OSError("替换失败")), \
                self.assertLogs(level="ERROR"):
            report = self.hub.merge_scope("旧", "新")
        self.assertEqual(report["local_state_status"], "pending")
        self.assertFalse(report["sync"]["errors"])
        self.assertEqual(self.hub.recall("新")["items"][0]["mid"], item["mid"])
        self.assertEqual(self.hub.meta(workspace_path=self.path)["resolved_scope"], "新")

    def test_cold_meta_and_preview_create_no_files(self):
        self.hub.record("甲", "fact", "示例", "正文", sync=False)
        self.state.path.unlink()
        self.state.lock.unlink()
        hub = Service(self.root, initialize=False)

        def snapshot():
            return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.root.rglob("*")}

        before = snapshot()
        self.assertFalse(any(p.name.endswith(("-wal", "-shm")) for p in before))
        self.assertEqual(hub.meta(scope="甲")["kind_counts"]["fact"], 1)
        self.assertEqual(snapshot(), before)
        self.assertTrue(hub.merge_scope("甲", "乙", dry_run=True)["can_merge"])
        self.assertEqual(snapshot(), before)
        with hub.db.read() as reader:
            reader.execute("SELECT count(*) FROM memory").fetchone()
            self.hub.record("甲", "fact", "并发提交", "在 WAL", sync=False)
            self.assertEqual(hub.meta(scope="甲")["kind_counts"]["fact"], 2)
            self.assertEqual(hub.merge_scope("甲", "乙", dry_run=True)["move_count"], 2)

    def test_merge_requires_source_in_database_or_local_state(self):
        report = self.hub.merge_scope("不存在", "新", dry_run=True)
        self.assertFalse(report["can_merge"])
        self.assertEqual(report["conflicts"], [dict(code="NOT_FOUND", message="源作用域不存在")])
        self.assert_error("NOT_FOUND", self.hub.merge_scope, "不存在", "新")
        self.assertEqual(self.hub.meta()["scopes"], [])
        self.state.update(path_to_scope={self.path: "绑定"}, dir_hints={"提示": [self.path]})
        with self.hub.db.write() as conn:
            conn.execute("INSERT INTO scope_meta VALUES(?,?,?,?,?)",
                         ("元数据", "名称", "[]", now(), self.hub.device_id))
        for source in ("绑定", "提示", "元数据"):
            self.assertTrue(self.hub.merge_scope(source, "新", dry_run=True)["can_merge"])
            self.assertEqual(self.hub.merge_scope(source, "新")["local_state_status"], "synced")

    def test_strict_reads_leave_idle_wal_absent_including_manual_edit_check(self):
        self.hub.record("甲", "fact", "标题", "原文")
        self.hub.db.initialize()
        path, = (self.root / "views").glob("*/*/*.md")
        path.write_bytes(path.read_bytes().replace("原文".encode(), b"manual"))
        directory = self.hub.db.directory
        (directory / "sync.lock").unlink()
        for action in (lambda: self.hub.recall("甲"), self.hub.conflicts, self.hub.verify, self.hub.browse,
                       lambda: self.hub.sync(check=True, workspace_path=self.path)):
            with self.subTest(action=action):
                action()
                self.assertFalse(list(directory.glob("hub.sqlite3-*")))
                self.assertFalse((directory / "sync.lock").exists())

    def test_strict_reader_retries_when_wal_disappears_after_stat(self):
        self.hub.record("甲", "fact", "标题", "原文", sync=False)
        db = self.hub.db.path
        wal, shm = (db.with_name(db.name + suffix) for suffix in ("-wal", "-shm"))
        wal.write_bytes(b"closing")
        shm.touch()
        stat_path = Path.stat

        def finish_cleanup(path, *args, **kwargs):
            info = stat_path(path, *args, **kwargs)
            if path == wal:
                wal.unlink()
                shm.unlink()
            return info

        with patch.object(Path, "stat", finish_cleanup):
            self.assertEqual(self.hub.meta(scope="甲")["kind_counts"]["fact"], 1)
        self.assertFalse(wal.exists() or shm.exists())

    def test_strict_reader_rejects_concurrent_database_change(self):
        with self.assertRaises(HubError) as caught:
            with self.hub.db.read_strict() as conn:
                self.assertEqual(conn.execute("SELECT count(*) AS n FROM memory").fetchone()["n"], 0)
                self.hub.record("甲", "fact", "并发更新", "写入", sync=False)
        self.assertEqual(caught.exception.code, "DB_BUSY")
        self.assertEqual(self.hub.meta(scope="甲")["kind_counts"]["fact"], 1)

    def test_alignment_and_budget(self):
        config = self.config("建议")
        before = self.state.path.read_bytes()
        for scope in ("global", "domain:python", "显式"):
            item = self.hub.record(scope, "fact", "实际范围", "长文🌙" * 1000,
                                   workspace_path=self.path, sync=False)
            if scope == "显式":
                self.assertEqual(item["scope_alignment"]["used_scope"], scope)
            else:
                self.assertNotIn("scope_alignment", item)
            self.assertEqual(self.hub.timeline(mid=item["mid"])["items"][0]["scope"], scope)
        self.assertEqual(before, self.state.path.read_bytes())
        timeline = self.hub.timeline(scope="显式", workspace_path=self.path)
        self.assertEqual(timeline["scope_alignment"]["status"], "conflict")
        for mode, bound in (("utf8_bytes", 1100), ("estimated_tokens", 450), ("utf8_bytes", 256)):
            result = self.hub.recall("显式", workspace_path=self.path,
                                     budget_mode=mode, token_budget=bound)
            payload = compact(result)
            self.assertEqual(result["utf8_bytes"], len(payload.encode()))
            self.assertEqual(result["estimated_tokens"], estimated_tokens(payload))
            self.assertEqual(result["used_budget"], result[mode])
            self.assertLessEqual(result[mode], bound)
            self.assertEqual(result["scope_alignment"]["status"], "conflict")
            if bound > 256:
                row, = result["items"]
                for field in ("vid", "vuid", "parent_vuid", "origin_device", "archived_at",
                              "visibility", "pinned"):
                    self.assertEqual(row.get(field), timeline["items"][0][field])
        self.hub.handoff(task="发布", title="接力", body="下一步", workspace_path=self.path)
        state = self.state.read_readonly()
        self.assertEqual(list(state["path_to_scope"].values()), ["建议"])
        self.assertEqual(state["dir_hints"]["建议"], list(state["path_to_scope"]))
        config.unlink()
        conflict = self.hub.supersede(item["mid"], expected_vuid=item["vuid"], body="二稿",
                                      workspace_path=self.path)
        self.assertEqual(conflict["scope_alignment"]["suggested_scope"], "建议")
        self.assertEqual(self.state.read_readonly(), state)
        self.config("显式")
        conflict = self.hub.record("显式", "fact", "另一条", "内容", workspace_path=self.path)
        self.assertEqual(conflict["scope_alignment"]["suggested_scope"], "建议")
        self.assertEqual(self.state.read_readonly(), state)
        config.unlink()
        meta = self.hub.meta(workspace_path=self.path)
        self.assertEqual(meta["schema_version"], 5)
        self.assertEqual(meta["resolved_scope"], "建议")
        self.assertEqual(meta["kind_counts"]["handoff"], 1)
        self.assertEqual(meta["active_handoffs"][0]["slot"], "task:发布")
        self.assertEqual(len(meta["slots"]), 1)
        with self.hub.db.read() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM scope_meta").fetchone()[0], 0)

    def test_jsonl_normalizes_before_slot_check(self):
        self.hub.record("旧", "decision", "已有", "原文", slot="路线")
        self.hub.merge_scope("旧", "新")
        path = self.root / "input.jsonl"
        path.write_text(compact(dict(scope=" 旧 ", kind="decision", slot="路线", title="导入", body="正文")),
                        encoding="utf-8")
        collision, = self.hub.import_jsonl(path)["slot_conflicts"]
        row, = self.hub.timeline(mid=collision["mid"])["items"]
        self.assertEqual(row["scope"], "新")
        self.assertTrue(row["archived_at"])

    def test_merge_checks_each_pending_scope_source_independently(self):
        with self.hub.db.write() as conn:
            conn.execute("""INSERT INTO sync_conflict(fingerprint,entity_type,entity_key,
                            local_json,remote_json,created_at) VALUES(?,?,?,?,?,?)""",
                         ("f", "slot_collision", compact(["键", "decision", "路线"]),
                          compact({"memory": {"scope": "本地"}}), compact({"memory": {"scope": "远端"}}), now()))
        for source in ("键", "本地", "远端"):
            with self.subTest(source=source):
                report = self.hub.merge_scope(source, "新", dry_run=True)
                self.assertEqual(report["conflicts"][0]["code"], "CONFLICT_PENDING")
                self.assert_error("CONFLICT_PENDING", self.hub.merge_scope, source, "新")

    def test_merge_conflicts_and_dirty_views(self):
        for name in ("旧", "新"):
            self.hub.record(name, "decision", "标题", "初版", slot="路线")
        original = self.hub.verify()
        report = self.hub.merge_scope("旧", "新", dry_run=True)
        self.assertFalse(report["can_merge"])
        self.assertEqual(report["move_count"], 1)
        self.assertEqual(report["conflicts"][0]["code"], "SLOT_CONFLICT")
        self.assertEqual(report["conflicts"][0]["slot"], "路线")
        self.assert_error("SLOT_CONFLICT", self.hub.merge_scope, "旧", "新")
        self.assertEqual(original, self.hub.verify())
        self.assertEqual(self.hub.browse(scope="旧")["total_matched"], 1)
        for source, target in (("", "新"), ("旧", ""), ("旧", "旧"),
                               ("global", "新"), ("domain:python", "新")):
            self.assert_error("INVALID_ARGUMENT", self.hub.merge_scope, source, target)
        item, = self.hub.browse(scope="旧")["items"]
        view, = (self.root / "views").glob(f"*/*/{item['mid']}.md")
        edited = view.read_bytes().replace("初版".encode(), b"manual")
        view.write_bytes(edited)
        self.assert_error("DIRTY_VIEWS", self.hub.merge_scope, "旧", "其他")
        self.assertEqual(original, self.hub.verify())
        self.assertEqual(view.read_bytes(), edited)
        self.hub.supersede(item["mid"], item["vid"], body="数据库")
        self.assertTrue(self.hub.conflicts()["items"])
        self.assert_error("SYNC_PENDING", self.hub.merge_scope, "旧", "其他")

    def test_merge_migrates_only_managed_paths(self):
        self.config("旧")
        first = self.hub.record(None, "fact", "资料", "内容", workspace_path=self.path)
        second = self.hub.record("旧", "decision", "未发布", "决定", slot="规范", sync=False)
        self.hub.record("无关", "fact", "独立", "待发布", sync=False)
        self.state.record_scope_binding(str(self.root), "新")
        with self.hub.db.write() as conn:
            for scope, alias in (("旧", "最初"), ("新", "目标别名")):
                conn.execute("INSERT INTO scope_meta VALUES(?,?,?,?,?)",
                             (scope, scope + "名称", compact([alias]), now(), self.hub.device_id))
        view, = (self.root / "views").glob(f"*/*/{first['mid']}.md")
        personal = view.with_name("自建.md")
        personal.write_bytes(b"keep")
        before = self.state.path.read_bytes()
        plan = self.hub.merge_scope("旧", "新", dry_run=True)
        self.assertTrue(plan["can_merge"])
        self.assertEqual(plan["move_count"], 2)
        self.assertEqual(self.state.path.read_bytes(), before)
        self.assertTrue(view.exists())
        report = self.hub.merge_scope("旧", "新")
        self.assertEqual(report["move_count"], 2)
        self.assertFalse(report["sync"]["errors"])
        self.assertFalse(view.exists())
        self.assertEqual(personal.read_bytes(), b"keep")
        for item in (first, second):
            new, = (self.root / "views").glob(f"*/*/{item['mid']}.md")
            self.assertIn("scope: 新", new.read_text("utf-8"))
        self.assertIn("## 新 /", (self.root / "views/INDEX.md").read_text("utf-8"))
        self.assertEqual(self.counts()["md_outbox"], 1)
        state = self.state.read_readonly()
        self.assertEqual(set(state["path_to_scope"].values()), {"新"})
        self.assertEqual(set(state["dir_hints"]), {"新"})
        self.assertEqual(len(state["dir_hints"]["新"]), 2)
        meta = self.hub.meta(scope="最初", workspace_path=self.path)
        self.assertEqual(meta["resolved_scope"], "新")
        self.assertEqual(meta["scope_resolution"]["canonical_from"], "最初")
        self.assertNotIn("scope_alignment", meta)
        info, = [s for s in meta["scopes"] if s["scope"] == "新"]
        self.assertEqual(info["display_name"], "新名称")
        self.assertEqual(set(info["aliases"]), {"最初", "旧", "目标别名"})
        self.assertEqual(len(info["dir_hints"]), 2)
        self.assertEqual(len(self.hub.recall("旧")["items"]), 2)
        with self.hub.db.read() as conn:
            self.assertEqual(list(conn.execute("SELECT scope FROM scope_meta WHERE scope='旧'")), [])
            self.assertEqual({r[0] for r in conn.execute(
                "SELECT scope FROM memory WHERE mid IN (?,?)", (first["mid"], second["mid"]))}, {"新"})
        self.assertTrue(self.hub.verify()["ok"])

    def test_browse_filters(self):
        clock = "2026-12-12T12:00:00.000000Z"
        for label, day, actor in (("早期", 4, "甲"), ("边界", 5, "乙"), ("近期", 6, "甲"),
                                  ("过期", 7, "甲"), ("归档", 8, "甲")):
            with patch("memhub.service.now", return_value=f"2026-12-{day:02}T12:00:00.000000Z"):
                item = self.hub.record("甲", "fact", label, "共同词", actor=actor,
                                       expires_at=clock if label in ("过期", "归档") else None, sync=False)
        self.hub.set_archived(item["mid"], True)

        def titles(**options):
            page = self.hub.browse(reference_time=clock, **options)
            return {row["title"] for row in page["items"]}

        self.assertEqual(titles(status="active"), {"早期", "边界", "近期"})
        self.assertEqual(titles(status="with_expired"), {"早期", "边界", "近期", "过期"})
        self.assertEqual(titles(status="archived"), {"归档"})
        self.assertEqual(titles(status="recent_7d"), {"边界", "近期"})
        self.assertEqual(titles(query="共同词", actor="甲", status="recent_7d"), {"近期"})
        self.assertEqual(len(titles(include_expired=True, include_archived=True)), 5)
        self.assert_error("INVALID_ARGUMENT", titles, status="unknown")
        self.assert_error("INVALID_ARGUMENT", titles, actor="bad\nline")

    def test_workspace_depth_git_and_binding(self):
        from memhub.scope import find_memhub_config, normalize_workspace_path

        config = self.config("配置")
        deep = self.workspace.joinpath("1", "2", "3", "4", "5", "6")
        deep.mkdir(parents=True)
        fifth = str(deep.parent)
        normalized = normalize_workspace_path(self.path)
        self.assertEqual(normalize_workspace_path("\\\\?\\" + self.path), normalized)
        self.assertEqual(find_memhub_config(fifth), ("配置", normalized))
        self.assertEqual(find_memhub_config(str(deep)), (None, None))
        self.state.record_scope_binding(self.path, "本机")
        self.assertEqual(self.hub.meta(workspace_path=fifth)["resolved_scope"], "配置")
        config.unlink()
        self.assertEqual(self.hub.meta(workspace_path=fifth)["resolved_scope"], "本机")
        self.assertIsNone(self.hub.meta(workspace_path=str(deep))["resolved_scope"])
        self.config("上级")
        boundary = self.workspace / "1"
        git = boundary / ".git"
        for directory in (False, True):
            git.mkdir() if directory else git.touch()
            self.assertIsNone(self.hub.meta(workspace_path=fifth)["resolved_scope"])
            local = self.config("本层", boundary)
            self.assertEqual(find_memhub_config(fifth)[0], "本层")
            local.unlink()
            git.rmdir() if directory else git.unlink()

    def test_committed_write_cannot_revert_new_binding_or_config(self):
        normalized = os.path.normcase(self.path)
        for change in ("config", "mapping"):
            self.config("原项目")

            def race(stage):
                if stage == "committed":
                    if change == "mapping":
                        LocalState(self.root).record_scope_binding(self.path, "新项目")
                    else:
                        self.config("新项目")

            with self.subTest(change=change), patch("memhub.models.fault_hook", race):
                saved = self.hub.record(None, "fact", change, "提交", workspace_path=self.path, sync=False)
                self.assertEqual(self.hub.timeline(mid=saved["mid"])["items"][0]["scope"], "原项目")
                state = self.state.read_readonly()
                expected = {normalized: "新项目"} if change == "mapping" else {}
                self.assertEqual(state["path_to_scope"], expected)
                self.assertNotIn("原项目", state["dir_hints"])

    def test_matching_ancestor_binding_allows_child_binding(self):
        child = self.workspace / "子目录"
        child.mkdir()
        self.state.record_scope_binding(self.path, "上级")
        self.config("上级", child)
        self.hub.record("上级", "fact", "一致", "正文", workspace_path=str(child))
        self.assertEqual(self.state.read_readonly()["path_to_scope"][os.path.normcase(child)], "上级")

    def test_conflicting_ancestor_binding_is_not_shadowed(self):
        child = self.workspace / "子目录"
        child.mkdir()
        self.state.record_scope_binding(self.path, "本机")
        self.config("配置", child)
        before = self.state.path.read_bytes()
        for scope, source in (("配置", "path_to_scope"), ("本机", ".memhub.json"), (None, None)):
            with self.subTest(scope=scope):
                result = self.hub.record(scope, "fact", str(scope), "正文", workspace_path=str(child))
                if source:
                    hint = result["scope_alignment"]
                    self.assertEqual(hint["source"], source)
                    self.assertEqual(hint["suggested_scope"], "本机" if scope == "配置" else "配置")
                row, = self.hub.timeline(mid=result["mid"])["items"]
                self.assertEqual(row["scope"], scope or "配置")
                self.assertEqual(self.state.path.read_bytes(), before)

    def test_no_binding_without_confirmation_or_real_directory(self):
        import _winapi
        from memhub.scope import find_memhub_config, normalize_workspace_path

        self.hub.record("单次", "fact", "标题", "正文", workspace_path=self.path)
        config = self.config("配置")
        child = self.workspace / "sub"
        child.mkdir()
        junction = self.root / "junction"
        try:
            _winapi.CreateJunction(self.path, str(junction))
        except PermissionError:
            junction.mkdir(exist_ok=True)
            (junction / "sub").mkdir(exist_ok=True)
            self.config("配置", junction)
            info = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            lstat = Path.lstat
            with patch.object(Path, "lstat", lambda p: info if p == junction else lstat(p)):
                self.assertIsNone(normalize_workspace_path(str(junction / "sub")))
            isjunction = os.path.isjunction
            self.enterContext(patch.object(os.path, "isjunction", lambda p: p == junction or isjunction(p)))
        else:
            self.addCleanup(junction.rmdir)
            self.assertTrue(junction.is_junction())
        for path in (None, "", ".", "sub", "\\sub", "E:sub", "\0", str(config),
                     str(self.root / "absent"), str(junction), str(junction / "sub"),
                     str(junction / ".." / "工作区")):
            with self.subTest(path=path):
                self.assertIsNone(normalize_workspace_path(path))
                self.hub.record("配置", "fact", "短标题", "正文", workspace_path=path, sync=False)
        self.assertEqual(find_memhub_config(str(junction)), (None, None))
        self.assert_error("INVALID_ARGUMENT", validate_project_path, str(junction / "sub"))
        original = Path.is_symlink
        with patch.object(Path, "is_symlink", lambda p: p == config or original(p)):
            self.assertEqual(find_memhub_config(self.path), (None, None))
        with patch.object(Path, "is_symlink", lambda p: p == self.workspace or original(p)):
            self.assertIsNone(normalize_workspace_path(str(child)))
        self.config("坏\n配置")
        self.assertIsNone(self.hub.meta(workspace_path=self.path)["resolved_scope"])
        self.assertEqual(self.state.read_readonly()["path_to_scope"], {})

    def test_duplicate_alias_uses_device_then_scope_as_tiebreakers(self):
        with self.hub.db.write() as conn:
            for name, device in (("A", "2"), ("B", "2"), ("Z", "1")):
                conn.execute("INSERT INTO scope_meta VALUES(?,?,?,?,?)",
                             (name, "", compact(["旧", "global", "domain:ai"]), "2026-12-12", device))
        self.config("旧")
        self.assertEqual(self.hub.meta(workspace_path=self.path)["resolved_scope"], "B")
        path = self.root / "reserved.jsonl"
        path.write_text("\n".join(compact(dict(scope=s, kind="fact", title=s, body="保留"))
                                  for s in ("global", "domain:ai")), encoding="utf-8")
        self.hub.import_jsonl(path)
        self.assertEqual({row["scope"] for row in self.hub.browse()["items"]}, {"global", "domain:ai"})

    def test_alias_chain_cycle_reserved_and_readonly(self):
        self.config("最终")
        with self.hub.db.write() as conn:
            for name, aliases in (("最终", ["中间"]), ("中间", ["旧", "global", "domain:ai"])):
                conn.execute("INSERT INTO scope_meta VALUES(?,?,?,?,?)",
                             (name, name, compact(aliases), now(), self.hub.device_id))
        for name in ("global", "domain:ai"):
            info = self.hub.meta(scope=name, workspace_path=self.path)
            self.assertEqual(info["resolved_scope"], name)
            self.assertIsNone(info["scope_resolution"]["alignment"])
            self.assertFalse(info["scope_resolution"]["should_persist"])
        meta = self.hub.meta(scope="旧", workspace_path=self.path)
        self.assertEqual(meta["resolved_scope"], "最终")
        self.assertTrue(meta["scope_resolution"]["should_persist"])
        self.assertEqual(meta["scope_resolution"]["canonical_from"], "旧")
        self.assertFalse(self.state.read_readonly()["path_to_scope"])
        with self.hub.db.write() as conn:
            conn.execute("INSERT INTO scope_meta VALUES(?,?,?,?,?)",
                         ("旧", "旧", compact(["最终"]), now(), self.hub.device_id))
        self.assert_error("INVALID_STATE", self.hub.meta, scope="旧")

    def test_cli_workspace_and_merge(self):
        def run(*args):
            proc = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, *args, "--json"],
                                  cwd=self.root, env=environment(self.root), timeout=15,
                                  capture_output=True, encoding="utf-8")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        self.config("原")
        ws = ("--workspace-path", self.path)
        args = ("record", *ws, "--kind", "fact", "--title", "检查点", "--body", "写锁覆盖数据库关闭")
        first = run(*args)
        self.assertEqual(run(*args)["status"], "near_duplicate")
        self.assertNotEqual(run(*args, "--force")["mid"], first["mid"])
        run("supersede", *ws, "--mid", first["mid"], "--expected-vuid", first["vuid"], "--body", "更新")
        task = ("handoff", *ws, "--task", "交付", "--title", "检查", "--body", "同步")
        self.assertEqual(run(*task, "--expected-vuid", run(*task)["vuid"])["rev"], 2)
        self.assertEqual(len(run("recall", *ws)["items"]), 3)
        self.assertEqual(len(run("timeline", *ws)["items"]), 5)
        self.assertTrue(run("sync", *ws, "--check")["check"])
        self.assertTrue(run("scope", "merge", "原", "新", "--dry-run")["can_merge"])
        self.assertEqual(run("scope", "merge", "原", "新")["move_count"], 3)
        self.assertEqual(run("meta", *ws)["resolved_scope"], "新")

    def test_merge_preserves_old_path_until_publication_recovers(self):
        item = self.hub.record("原", "fact", "发布恢复", "保留到新文件确认")
        old, = (self.root / "views").glob(f"*/*/{item['mid']}.md")
        before = old.read_bytes()

        def interrupt(stage):
            if stage == "before_replace":
                raise OSError("发布暂不可用")

        with patch("memhub.models.fault_hook", interrupt):
            result = self.hub.merge_scope("原", "新")
        self.assertEqual(result["sync"]["pending"], 1)
        self.assertTrue(result["sync"]["errors"])
        self.assertEqual(old.read_bytes(), before)
        report = Service(self.root).sync(mid=item["mid"])
        self.assertFalse(report["errors"])
        self.assertEqual(report["pending"], 0)
        self.assertFalse(old.exists())
        moved, = (self.root / "views").glob(f"*/*/{item['mid']}.md")
        self.assertIn("scope: 新", moved.read_text("utf-8"))

    def test_implicit_duplicate_and_rejected_write_never_bind(self):
        self.config("甲")
        args = ("fact", "主库检查", "每次备份前要检查主库完整性")
        self.hub.record("甲", *args, sync=False)
        before = self.state.path.read_bytes()
        result = self.hub.record(None, *args, workspace_path=self.path, request_id="retry")
        self.assertEqual(result["status"], "near_duplicate")
        self.assert_error("INVALID_ARGUMENT", self.hub.record, None, *args,
                          workspace_path=self.path, force=True, actor=" ")
        self.assertEqual(self.state.path.read_bytes(), before)
        saved = self.hub.record(None, *args, workspace_path=self.path, request_id="retry", force=True)
        self.assertEqual(self.hub.record(None, *args, workspace_path=self.path, request_id="retry"), saved)
        self.assertEqual(self.hub.meta(workspace_path=self.path)["kind_counts"]["fact"], 2)
        self.assertEqual(list(self.state.read_readonly()["path_to_scope"].values()), ["甲"])
        self.hub.merge_scope("甲", "global")
        self.assertEqual(self.state.read_readonly()["path_to_scope"], {})
        self.assertEqual(self.state.read_readonly()["dir_hints"], {})
