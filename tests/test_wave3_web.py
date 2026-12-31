"""Wave 3 通过真实本机会话验证只读快照、出站边界与逐项写入。"""
import ctypes
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from unittest.mock import patch

from memhub.service import Service
from tests.common import confirm_share, environment
from tests.test_interfaces import request
from tests.test_web_and_platforms import WebCase


PREVIEW = "/api/import/preview"
APPLY = "/api/import/apply"
DROP = "/api/brief/airdrop"
GETS = ("/api/wakeup", "/api/context-pack", "/api/user-card", "/api/portfolio", "/api/export/distill")


class ReadTests(WebCase):
    def test_web_briefs_confirm_only_the_reviewed_recipient_and_visible_changes(self):
        self.start()
        url = "/api/web-brief"
        self.hub.record("global", "preference", "说明", "我的基础 me@example.org", slot="user_card")
        self.hub.record("另一项", "decision", "同名", "无关项目", slot="design")
        item = self.hub.record("项目", "decision", "同名", "旧判断\n依据：小样本\n待决：规模", slot="design")
        self.hub.record("项目", "fact", "隐藏", "隐藏原文", visibility="private")
        personal = self.api(url, dict(purpose="personal", recipient="gemini"))
        self.assertIn("我的基础", personal["markdown"])
        self.assertNotIn("me@example.org", personal["markdown"])
        self.assertNotIn("旧判断", personal["markdown"])
        req = dict(purpose="project", recipient="gemini", scope="项目")
        first = self.api(url, req)
        self.assertIn("小样本", first["markdown"])
        self.assertIn("规模", first["markdown"])
        for text in ("隐藏原文", "无关项目", "我的基础"):
            self.assertNotIn(text, first["markdown"])
        shown = dict(req, expected=first["revision"])
        self.assertEqual(self.api(url, shown), first)
        self.assertEqual(self.api(url, req), first)
        self.api(url, dict(shown, confirm=True))
        self.assertFalse(self.api(url, req)["markdown"])
        self.assertIn("旧判断", self.api(url, dict(req, recipient="chatgpt"))["markdown"])
        self.assertIn("旧判断", self.api(url, dict(req, purpose="recent"))["markdown"])
        self.hub.supersede(item["mid"], item["vid"], body="新判断\n依据：追加实验\n待决：边界")
        delta = self.api(url, req)
        self.assertEqual(delta["changes"], dict(added=0, corrected=1, withdrawn=0))
        self.assertIn("更正", delta["markdown"])
        self.assertIn("追加实验", delta["markdown"])
        self.assertNotIn("旧判断", delta["markdown"])
        self.hub.set_visibility(item["mid"], "private")
        self.api(url, dict(req, expected=delta["revision"]), status=409)
        self.api(url, dict(req, expected=delta["revision"], confirm=True), status=409)
        removal = self.api(url, req)
        self.assertEqual(removal["changes"], dict(added=0, corrected=0, withdrawn=1))
        withdrawn = removal["markdown"]
        self.assertIn("撤回", withdrawn)
        self.assertNotIn("同名", withdrawn)
        self.assertNotIn("判断", withdrawn)

    def test_archived_projects_daily_views_and_direct_access(self):
        self.hub.handoff("live", "next", "进行中", "继续", sync=False)
        self.hub.handoff("old", "todo", "历史交接", "旧进度", pinned=True, sync=False)
        self.hub.record("old", "decision", "原方案", "内部", slot="db", visibility="private", sync=False)
        self.hub.update_project_prefs("old", archived=True)
        self.start()
        overview = self.api("/api/overview")
        self.assertEqual(overview["memories"], 3)
        self.assertEqual(overview["active_handoff_count"], 1)
        self.assertEqual({s["scope"]: s["active_count"] for s in overview["scopes"]},
                         {"live": 1, "old": 0})
        daily = self.api("/api/memories?status=active&limit=100")
        self.assertEqual([r["scope"] for r in daily["items"]], ["live"])
        for suffix in ("", "?scope=live"):
            wake = self.api("/api/wakeup" + suffix)
            self.assertEqual([r["scope"] for r in wake["active_handoffs"]], ["live"])
            self.assertFalse(wake["pinned_redlines"] or wake["recent_decisions"])
        pack = self.api("/api/context-pack")
        self.assertEqual([r["scope"] for r in pack["items"]], ["live"])
        self.assertNotIn("旧进度", pack["markdown"])
        self.assertEqual(pack["excluded_private_count"], 0)
        wake = self.api("/api/wakeup?scope=old")
        self.assertTrue(wake["scope_handoffs"][0]["scope_archived"])
        self.assertIn(wake["scope_handoffs"][0], wake["active_handoffs"])
        pack = self.api("/api/context-pack?scope=old")
        self.assertTrue(pack["items"][0]["scope_archived"])
        self.assertEqual(pack["excluded_private_count"], 1)
        self.assertIn("旧进度", pack["markdown"])

    def test_archive_filter_precedes_limit_count_and_fts_ranking(self):
        for scope in ("live", "old"):
            for task in ("one", "two"):
                self.hub.handoff(scope, task, "needle",
                                 "needle " + task if scope == "old" else task,
                                 pinned=scope == "old", sync=False)
            self.hub.handoff(scope, "expired", "expired", "x",
                             expires_at="2000-01-01T00:00:00Z", sync=False)
            closed = self.hub.record(scope, "fact", "closed", "x", sync=False)
            self.hub.set_archived(closed["mid"], True)
        self.hub.update_project_prefs("old", archived=True)
        self.start()
        for query, total, first in (
                ("", 2, "live"), ("query=%20", 2, "live"), ("query=needle", 4, "old"),
                ("query=needle&include_archived_scopes=false", 2, "live"),
                ("scope=old", 2, "old"), ("scope=old&include_archived_scopes=0", 0, None),
                ("include_archived_scopes=true&status=active", 4, "old"),
                ("status=archived", 1, "live"), ("status=archived&include_archived_scopes=1", 2, "old"),
                ("include_expired=1", 3, "live"), ("include_expired=1&include_archived_scopes=1", 6, "old")):
            with self.subTest(query=query):
                page = self.api("/api/memories?limit=1" + ("&" + query if query else ""))
                self.assertEqual(page["total_matched"], total)
                self.assertEqual([r["scope"] for r in page["items"]], [first] if first else [])
                if first:
                    self.assertIs(page["items"][0]["scope_archived"], first == "old")
        self.api("/api/memories?include_archived_scopes=yes", status=400)
        self.assertEqual(self.hub.browse(include_archived=True)["total_matched"], 3)
        state = self.hub.local_state
        with patch.object(state, "project_snapshot", wraps=state.project_snapshot) as snapshot:
            page = self.hub.browse(include_archived=True, include_archived_scopes=True, limit=1)
            self.assertEqual(page["total_matched"], 6)
            self.assertTrue(page["items"][0]["scope_archived"])
            snapshot.assert_called_once()

    def test_cold_reads_and_preview_leave_no_files_or_writes(self):
        entry = self.hub.handoff("demo", "review", "冷审", "下一步", pinned=1, sync=False)
        self.hub.local_state.path.unlink()
        self.hub.local_state.lock.unlink()
        self.hub = Service(self.root, initialize=False)

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.root.rglob("*")}

        before = snapshot()
        self.assertFalse(any(p.name.endswith(("-wal", "-shm", "local_state.json")) for p in before))
        self.start()
        payload = {"items": [dict(action="supersede", mid=entry["mid"], body="新进度")]}
        with (patch.object(self.hub.db, "write", side_effect=AssertionError),
              patch.object(self.hub.local_state, "read", side_effect=AssertionError),
              patch.object(self.server, "activity", side_effect=AssertionError),
              patch("sqlite3.connect", wraps=sqlite3.connect) as connect):
            for path in (*GETS, PREVIEW):
                with self.subTest(path=path):
                    connect.reset_mock()
                    data = self.api(path, payload if path == PREVIEW else None)
                    connect.assert_called_once()
                    self.assertEqual(connect.call_args.args, (self.hub.db.path.as_uri() + "?mode=ro",))
                    self.assertTrue(connect.call_args.kwargs["uri"])
                    if path == PREVIEW:
                        report, = data["items"]
                        self.assertTrue(report["ok"])
                        self.assertEqual(report["current_vuid"], entry["vuid"])
                    self.assertEqual(snapshot(), before)

    def test_reads_see_committed_wal_frames(self):
        self.start()
        with self.hub.db.read() as reader:
            reader.execute("SELECT count(*) FROM memory").fetchone()
            entry = self.hub.record("demo", "fact", "新成果", "已核实", slot="portfolio.metrics",
                                    pinned=1, sync=False)
            card = self.hub.record("global", "fact", "说明书", "简体中文", slot="user_card", sync=False)
            self.assertEqual(self.api("/api/user-card")["vuid"], card["vuid"])
            self.assertEqual(self.api("/api/wakeup")["pinned_redlines"][0]["vuid"], entry["vuid"])
            for path in ("/api/context-pack?include_portfolio=true", "/api/portfolio", "/api/export/distill"):
                self.assertIn(entry["vuid"], self.api(path)["markdown"])
            report, = self.api(PREVIEW, [dict(action="supersede", mid=entry["mid"], body="更正")])["items"]
            self.assertEqual(report["current_vuid"], entry["vuid"])

    def test_scopes_presets_playbooks_and_strict_queries(self):
        for scope in ("demo", "other", "global", "domain:playbook", "domain:b", "domain:c"):
            self.hub.record(scope, "fact", scope, "规则", pinned=1, sync=False)
        self.hub.handoff("demo", "x", "切换模型", "继续", sync=False)
        self.hub.handoff("other", "y", "其他任务", "待办", sync=False)
        self.start()
        wake = self.api("/api/wakeup?scope=demo")
        self.assertEqual([r["scope"] for r in wake["pinned_redlines"]], ["demo", "global"])
        self.assertEqual(len(wake["active_handoffs"]), 2)
        self.assertEqual([r["scope"] for r in wake["scope_handoffs"]], ["demo"])
        pack = self.api("/api/context-pack?scope=demo&preset=cold_review&include_global=0"
                        "&include_portfolio=true&include_user_card=false&independent=0"
                        "&playbook=domain:playbook&playbook=domain:b&playbook=domain:c")
        self.assertEqual(sorted(r["title"] for r in pack["items"]),
                         ["demo", "domain:b", "domain:c", "domain:playbook"])
        brief = self.api("/api/context-pack?scope=demo&preset=quick_handoff&include_global=1")
        self.assertIn("global", [r["scope"] for r in brief["items"]])
        self.assertIn("切换模型", brief["markdown"])
        latest, = self.api("/api/export/distill?scope=demo&limit=1")["items"]
        self.assertEqual(latest["title"], "切换模型")
        for query in ("scope=", "scope=a&scope=b", "preset=unknown", "preset=coding&preset=coding",
                      "include_global=yes", "include_user_card=2", "include_portfolio=",
                      "playbook=domain:", "playbook=domain:b&playbook=", "playbook=global", "playbooks=x",
                      "max_chars=1"):
            self.api("/api/context-pack?" + query, status=400)
        for query in ("wakeup?scope=", "wakeup?actor=b", "user-card?scope=a", "portfolio?extra=a",
                      "export/distill?limit=0", "export/distill?limit=101", "export/distill?limit=1.5"):
            self.api("/api/" + query, status=400)


class WriteTests(WebCase):
    def setUp(self):
        super().setUp()
        self.entry = self.hub.record("demo", "decision", "选型", "旧正文", slot="db")
        self.mid = self.entry["mid"]
        self.promote = f"/api/memories/{self.mid}/promote"
        self.options = dict(target_scope="domain:playbook", expected_vuid=self.entry["vuid"])
        self.suggestion = dict(action="promote", source_mid=self.mid, visibility="shareable",
                               target_scope="global")
        self.start()

    def test_auth_methods_and_write_activity(self):
        for path in (*GETS, PREVIEW, APPLY, self.promote, DROP):
            method = "GET" if path in GETS else "POST"
            headers = self.auth if method == "GET" else self.write_headers
            keys = ["Host", "Cookie", "Origin"]
            if method == "POST":
                keys.append("X-MemHub-CSRF")
            for key in keys:
                with self.subTest(path=path, key=key):
                    status, _, raw = request(self.server.url, target=path, method=method,
                                             headers={**headers, key: "invalid"})
                    self.assertEqual(status, 403)
                    self.assertEqual(json.loads(raw)["error"]["code"], "FORBIDDEN")
            wrong = "POST" if method == "GET" else "GET"
            self.api(path, method=wrong, status=405)
        with self.server.condition:
            self.server.stopping = True
        for path in (APPLY, self.promote, DROP):
            self.assertEqual(self.api(path, {}, status=503)["code"], "STOPPING")
        self.assertTrue(self.api(PREVIEW, [self.suggestion])["items"][0]["ok"])

    def test_body_caps_in_bytes(self):
        payload = dict(items=[dict(action="record", scope="demo", kind="fact", title="新增", body="素材")])
        for path, size, body in (("/api/sync", 65536, {"check": True}), (self.promote, 65536, self.options),
                                 (DROP, 65536, {"target_dir": str(self.root)}),
                                 (PREVIEW, 262144, payload), (APPLY, 262144, payload)):
            with self.subTest(path=path):
                headers = dict(self.write_headers, **{"Content-Length": str(size + 1)})
                self.assertEqual(request(self.server.url, target=path, method="POST", headers=headers)[0], 413)
                raw = json.dumps(body, ensure_ascii=False).encode().ljust(size)
                status, _, response = request(self.server.url, target=path, method="POST",
                                              headers=self.write_headers, body=raw)
                self.assertEqual(status, 200, response[:200])

    def test_stale_import_and_live_visibility(self):
        items = [dict(action="supersede", mid=self.mid, body="覆盖"), self.suggestion]
        text = "建议\n```json\n" + json.dumps({"items": items}) + "\n```"
        reports = self.api(PREVIEW, {"text": text})["items"]
        for report in reports:
            self.assertTrue(report["ok"])
            self.assertEqual(report["current_vuid"], self.entry["vuid"])
            self.assertEqual(report["effective_visibility"], "shareable")
        self.assertEqual(self.hub.verify()["versions"], 1)
        other = Service(self.root, initialize=False)
        new = other.supersede(self.mid, expected_vuid=self.entry["vuid"], body="并发更新")
        for report in reports:
            forged = dict(report["item"], expected_vuid=report["current_vuid"], ok=True,
                          current_vuid=new["vuid"], effective_visibility="shareable")
            error = self.api(APPLY, {"items": [forged]}, status=409)
            self.assertEqual(error["code"], "VERSION_CONFLICT")
        self.assertEqual(self.hub.verify()["versions"], 2)
        self.assertEqual(self.api(APPLY, [self.suggestion], status=400)["code"], "INVALID_ARGUMENT")
        preview, = self.api(PREVIEW, [self.suggestion])["items"]
        other.set_visibility(self.mid, "private")
        proposal = dict(self.suggestion, expected_vuid=preview["current_vuid"], effective_visibility="shareable")
        report, = self.api(PREVIEW, [proposal])["items"]
        self.assertTrue(report["warnings"])
        self.assertEqual(report["effective_visibility"], "private")
        applied, = self.api(APPLY, {"items": [proposal]})["results"]
        self.assertEqual(applied["visibility"], "private")
        self.assertEqual(self.hub.timeline(mid=applied["mid"])["items"][0]["visibility"], "private")
        self.assertNotIn(applied["mid"], self.api("/api/context-pack")["markdown"])

    def test_import_rechecks_slot_and_returns_each_result(self):
        add = dict(action="record", scope="demo", kind="decision", title="计划", slot="next", body="待定")
        handoff = dict(action="handoff", scope="demo", task="next", title="进展", body="交接")
        self.assertTrue(self.api(PREVIEW, [add])["items"][0]["ok"])
        self.hub.record("demo", "decision", "占用", "他人决定", slot="next")
        status, _, raw = request(self.server.url, target=APPLY, method="POST", headers=self.write_headers,
                                 body=json.dumps({"items": [add, handoff]}).encode())
        response = json.loads(raw)
        self.assertEqual((status, response["error"]["code"]), (409, "SLOT_CONFLICT"))
        self.assertEqual(response["data"]["applied"], 1)
        failed, ok = response["data"]["results"]
        self.assertEqual(failed["error"]["code"], "SLOT_CONFLICT")
        self.assertTrue(ok["ok"])
        self.assertEqual(self.api(APPLY, [handoff], status=400)["code"], "INVALID_ARGUMENT")
        report, = self.api(PREVIEW, [handoff])["items"]
        self.assertEqual(report["current_vuid"], ok["vuid"])
        update = dict(handoff, body="新进度", expected_vuid=report["current_vuid"])
        self.assertEqual(self.api(APPLY, [update])["results"][0]["mid"], ok["mid"])

    def test_sqlite_abort_preserves_each_http_result(self):
        with self.hub.db.write() as conn:
            conn.execute("""CREATE TRIGGER fail_import BEFORE INSERT ON version WHEN NEW.title='故障'
                            BEGIN SELECT RAISE(ABORT,'private database detail'); END""")
        items = [dict(action="handoff", scope="demo", task=title, title=title, body="进度")
                 for title in ("成功", "故障", "跳过")]
        status, _, raw = request(self.server.url, target=APPLY, method="POST", headers=self.write_headers,
                                 body=json.dumps(items).encode())
        response = json.loads(raw)
        self.assertEqual((status, response["ok"], response["error"]["code"]), (500, False, "INTERNAL_ERROR"))
        self.assertNotIn(b"private database detail", raw)
        self.assertEqual(response["data"]["applied"], 1)
        ok, failed, skipped = response["data"]["results"]
        only, = self.hub.browse(kinds=["handoff"])["items"]
        self.assertEqual(ok["vuid"], only["vuid"])
        self.assertEqual(failed["error"]["code"], "INTERNAL_ERROR")
        self.assertTrue(skipped["skipped"])
        self.assertEqual(skipped["error"]["code"], "ABORTED")

    def test_invalid_payloads_and_near_duplicate_are_not_written(self):
        for bad in ({"text": 42}, "不是 JSON", [], {"items": [{"action": "unknown"}]},
                    {"items": [self.suggestion] * 51}):
            for path in (PREVIEW, APPLY):
                self.assertEqual(self.api(path, bad, status=400)["code"], "INVALID_ARGUMENT")
        add = dict(scope="demo", kind="fact", title="已验证的发布步骤", body="先构建再核对原始记录")
        original = self.hub.record(**add)
        proposal = dict(add, action="record", ok=True, candidates=[])
        preview, = self.api(PREVIEW, [proposal])["items"]
        self.assertFalse(preview["ok"])
        self.assertEqual(preview["candidates"][0]["mid"], original["mid"])
        self.assertEqual(self.api(APPLY, [proposal], status=409)["code"], "NEAR_DUPLICATE")
        self.assertEqual(self.hub.verify()["versions"], 2)

    def test_direct_promotion_validation_version_and_privacy(self):
        for body in ({}, {"target_scope": "global"}, {"expected_vuid": self.entry["vuid"]},
                     dict(self.options, expected_vuid="bad"), dict(self.options, target_scope="domain:"),
                     dict(self.options, visibility="shareable"), dict(self.options, archive_source="true")):
            self.api(self.promote, body, status=400)
        missing = "/api/memories/" + "0" * 32 + "/promote"
        self.assertEqual(self.api(missing, self.options, status=404)["code"], "NOT_FOUND")
        updated = self.hub.supersede(self.mid, self.entry["vid"], body="新版本")
        self.assertEqual(self.api(self.promote, self.options, status=409)["code"], "VERSION_CONFLICT")
        self.hub.set_visibility(self.mid, "private")
        body = dict(self.options, expected_vuid=updated["vuid"], kind="fact", slot="rule", title="工作流",
                    body="核验", tags=["经验"], importance=0.8, pinned=True, archive_source=True)
        result = self.api(self.promote, body)
        promoted, = self.hub.browse()["items"]
        self.assertEqual(promoted["mid"], result["mid"])
        self.assertEqual(promoted["visibility"], "private")
        self.assertEqual(promoted["scope"], "domain:playbook")
        for field in ("kind", "slot", "title", "body", "tags", "importance"):
            self.assertEqual(promoted[field], body[field])
        # 归档原件相当于移动。保留原件的约束等级，不能借升格顺带置顶。
        self.assertEqual((promoted["constraint_level"], promoted["pinned"]), ("none", 0))
        self.assertTrue(self.hub.timeline(mid=self.mid)["items"][0]["archived_at"])

    def test_promotion_without_archiving_allows_explicit_pin(self):
        result = self.api(self.promote, dict(self.options, pinned=True))
        promoted = self.hub.timeline(mid=result["mid"])["items"][0]
        self.assertEqual((promoted["constraint_level"], promoted["pinned"]), ("core", 1))
        source = self.hub.timeline(mid=self.mid)["items"][0]
        self.assertEqual((source["archived_at"], source["pinned"]), (None, 0))


class OutboundTests(WebCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "示例仓库"
        self.repo.mkdir()
        self.git("init")
        self.options = dict(target_dir=str(self.repo), scope="demo", include_portfolio=True,
                            include_global=True, include_user_card=True, preset="coding",
                            playbooks=["domain:playbook"])
        self.start()

    def git(self, *args):
        env = {k: v for k, v in environment(self.root).items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="NUL", GIT_CEILING_DIRECTORIES=str(self.root))
        return subprocess.run(["git", *args], cwd=self.repo, env=env, capture_output=True,
                              encoding="utf-8", check=True, timeout=15).stdout

    def test_git_ignores_inherited_repository_and_worktree(self):
        with patch.dict(os.environ, GIT_DIR=str(self.root / "wrong.git"), GIT_WORK_TREE=str(self.root)):
            self.assertEqual(Path(self.git("rev-parse", "--show-toplevel").strip()), self.repo)

    def test_prepared_copy_rechecks_memory_attachment_and_scope(self):
        url = "/api/context-pack/prepare"
        memory = self.hub.record("demo", "fact", "可见标题", "先前可见", sync=False)
        self.hub.record("demo", "fact", "私有标题", "隐私", visibility="private", sync=False)
        (self.repo / "README.md").write_text("# 参考材料\n内容 token=FILTER_ME", "utf-8")
        source = self.api("/api/catalog/sources", dict(source_type="project_docs", path=str(self.repo)))
        self.api("/api/catalog/scan", {})
        item, = self.api("/api/catalog/search")["items"]
        ref = {k: item[k] for k in ("id", "source_id", "revision")}
        request = dict(purpose="context", recipient="web", scope="demo", attachments=[ref],
                       task=r"核对 D:\demo\private.txt")
        preview = self.api(url, request)
        verified = self.api(url, dict(request, expected=preview["revision"]))
        self.assertEqual(verified["markdown"], preview["markdown"])
        self.assertIn("先前可见", verified["markdown"])
        self.assertIn("参考材料", verified["markdown"])
        for raw in ("FILTER_ME", "私有标题", "private.txt", str(self.repo)):
            self.assertNotIn(raw, verified["markdown"])
        self.api(url, dict(request, scope="other", expected=preview["revision"]), status=409)
        self.api(url, dict(request, attachments=[dict(ref, summary="forged")]), status=400)
        drop = dict(target_dir=str(self.repo), preview=dict(request, expected=preview["revision"]))
        path = Path(self.api(DROP, drop)["path"])
        self.assertEqual(path.read_text("utf-8").rstrip(), verified["markdown"])
        self.hub.set_visibility(memory["mid"], "private")
        self.api(url, dict(request, expected=preview["revision"]), status=409)
        self.api(DROP, drop, status=409)
        fresh = self.api(url, request)
        self.assertNotIn("先前可见", fresh["markdown"])
        self.api("/api/catalog/sources/" + source["id"], {}, method="DELETE")
        self.api(url, dict(request, expected=fresh["revision"]), status=409)

    def test_prompt_recopy_uses_current_authorized_template_and_titles(self):
        url = "/api/context-pack/prepare"
        item = self.hub.record("global", "fact", "口令", "整理 {项目} {记忆摘要}", slot="prompt.review", sync=False)
        source = self.hub.record("demo", "fact", "旧标题", "无须复制正文", sync=False)
        self.hub.record("demo", "fact", "私有标题", "私有", visibility="private", sync=False)
        req = dict(purpose="prompt", recipient="web", scope="demo", mid=item["mid"], vuid=item["vuid"])
        first = self.api(url, req)
        self.assertIn("旧标题", first["markdown"])
        self.assertNotIn("无须复制正文", first["markdown"])
        self.assertNotIn("私有标题", first["markdown"])
        self.hub.set_visibility(source["mid"], "private")
        self.api(url, dict(req, expected=first["revision"]), status=409)
        self.hub.set_visibility(item["mid"], "private")
        self.api(url, req, status=409)

    def test_preview_and_drop_keep_literal_commas_in_playbook_name(self):
        for scope in ("domain:a", "domain:b", "domain:a,domain:b", "domain:more"):
            self.hub.record(scope, "fact", scope, "工作流", sync=False)
        url = "/api/context-pack?scope=demo&playbook=domain:a%2Cdomain:b&playbook=domain:more"
        pack = self.api(url)
        names = ["domain:a,domain:b", "domain:more"]
        self.assertCountEqual([r["scope"] for r in pack["items"]], names)
        drop = self.api(DROP, dict(self.options, playbooks=names, include_portfolio=False))
        self.assertEqual(Path(drop["path"]).read_text("utf-8"), pack["markdown"] + "\n")

    def test_private_filter_and_redaction_for_all_exports_and_git_drop(self):
        evidence = r"已核实 token=SENSITIVE 13800138000 me@example.org E:\local\file.txt"
        for scope, slot in (("demo", "portfolio.overview"), ("global", "user_card")):
            self.hub.record(scope, "fact", "材料", evidence, slot=slot, pinned=1, sync=False)
        self.hub.record("domain:playbook", "fact", "流程", "工作流已选择", sync=False)
        self.hub.record("demo", "fact", "保密成果", "不可出站", visibility="private",
                        slot="portfolio.metrics", pinned=1, sync=False)
        self.hub.record("other", "fact", "项目外", "其他作用域", slot="portfolio.highlights", sync=False)
        user = self.api("/api/user-card")
        self.assertFalse(user["excluded_private"])
        self.assertNotIn("SENSITIVE", json.dumps(user))
        self.assertIn("[已脱敏:邮箱]", user["body"])
        self.hub.set_visibility(user["mid"], "private")
        hidden = self.api("/api/user-card")
        self.assertTrue(hidden["excluded_private"])
        self.assertFalse(hidden["markdown"])
        self.assertNotIn(user["mid"], str(hidden))
        self.assertNotIn("body", hidden)
        context = "/api/context-pack?scope=demo&include_portfolio=1&playbook=domain:playbook"
        pack = self.api(context)
        self.assertIn("工作流已选择", pack["markdown"])
        self.assertIn("⚠️ 已排除方案与硬红线", pack["markdown"])
        for url in (context, "/api/portfolio?scope=demo", "/api/export/distill?scope=demo", DROP):
            with self.subTest(url=url):
                if url == DROP:
                    result = self.api(DROP, self.options)
                    path = self.repo / ".memhub/ACTIVE_BRIEF.md"
                    self.assertEqual(Path(result["path"]), path)
                    self.assertTrue(result["git_exclude_updated"])
                    markdown = path.read_text("utf-8")
                    self.assertEqual(markdown, pack["markdown"] + "\n")
                else:
                    result = pack if url == context else self.api(url)
                    markdown = result["markdown"]
                self.assertGreaterEqual(result["excluded_private_count"], 1)
                for word in ("不可出站", "保密成果", "SENSITIVE", "13800138000", "me@example.org",
                             "file.txt", "其他作用域", user["mid"]):
                    self.assertNotIn(word, str(result) + markdown)
                for label in ("密钥", "手机号", "邮箱", "本机路径"):
                    self.assertIn(f"[已脱敏:{label}]", markdown)
                    self.assertGreater(result["redactions"][label], 0)
        self.assertFalse(self.api(DROP, self.options)["git_exclude_updated"])
        lines = (self.repo / ".git/info/exclude").read_text("utf-8").splitlines()
        self.assertEqual(lines.count(".memhub/ACTIVE_BRIEF.md"), 1)
        self.assertFalse((self.repo / ".gitignore").exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_drop_rejects_invalid_paths_flags_and_scopes_before_writing(self):
        for change in (dict(target_dir="relative"), dict(target_dir=None), dict(scope=" "),
                       dict(scope=None), dict(include_global=1), dict(include_user_card=None),
                       dict(include_portfolio="true"), dict(playbooks="domain:a"), dict(playbooks=["global"]),
                       dict(playbooks=None), dict(preset="unknown"), dict(workspace_path=".")):
            with self.subTest(change=change):
                self.assertEqual(self.api(DROP, self.options | change, status=400)["code"], "INVALID_ARGUMENT")
        self.api(DROP, {}, status=400)
        self.assertFalse((self.repo / ".memhub").exists())


def run_dialog_script(script):
    """通过 Windows 自带的 JSRT 执行弹窗函数，由测试按指定顺序兑现请求。"""
    js = ctypes.WinDLL("Chakra.dll", winmode=0x800)  # 仅从 System32 加载
    runtime, context, value = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    pending = []

    @ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)
    def enqueue(task, _):
        task = ctypes.c_void_p(task)
        js.JsAddRef(task, None)
        pending.append(task)

    def check(code):
        if code:
            raise AssertionError(f"JSRT 错误 {code:#x}")

    check(js.JsCreateRuntime(0, None, ctypes.byref(runtime)))
    try:
        check(js.JsCreateContext(runtime, ctypes.byref(context)))
        check(js.JsSetCurrentContext(context))
        check(js.JsSetPromiseContinuationCallback(enqueue, None))
        check(js.JsRunScript(script, ctypes.c_size_t(0), "app.js", ctypes.byref(value)))
        while pending:
            task = pending.pop(0)
            check(js.JsGetUndefinedValue(ctypes.byref(value)))
            check(js.JsCallFunction(task, ctypes.byref(value), 1, None))
            check(js.JsRelease(task, None))
        check(js.JsRunScript("JSON.stringify(result)", ctypes.c_size_t(1), "result", ctypes.byref(value)))
        buf, size = ctypes.c_wchar_p(), ctypes.c_size_t()
        check(js.JsStringToPointer(value, ctypes.byref(buf), ctypes.byref(size)))
        return json.loads(buf.value)
    finally:
        js.JsSetCurrentContext(None)
        js.JsDisposeRuntime(runtime)


class ConsoleTests(WebCase):
    def test_web_brief_copy_failure_and_scope_change_cannot_confirm(self):
        self.start()
        js = request(self.server.url, target="/assets/app.js", headers=self.auth)[2].decode()
        brief = js[js.index("let briefRequest"):js.index("$('webBrief').ontoggle")]
        result = run_dialog_script("""
            const nodes = {}, result = {confirmed: []};
            function $(id) { return nodes[id] || (nodes[id] = {}); }
            let success = false;
            const copyText = async () => success;
            const api = async (url, req) => {
              if (req.confirm) {
                result.confirmed.push([req.scope, req.expected]);
                return {confirmed:true};
              }
              return {revision:req.scope + '-1', markdown:'资料', incremental:true,
                changes:{added:1, corrected:2, withdrawn:0}};
            };
        """ + brief + """
            async function run() {
              $('webBrief').open = true;
              $('briefPurpose').value = 'project';
              $('briefRecipient').value = 'gemini';
              $('briefScope').value = '甲';
              await showWebBrief();
              result.preview = $('briefStatus').textContent;
              await showWebBrief('copy');
              result.failed = $('briefConfirm').disabled;
              await showWebBrief('confirm');
              success = true;
              await showWebBrief('copy');
              $('briefScope').value = '乙';
              await showWebBrief();
              await showWebBrief('confirm');
              await showWebBrief('copy');
              await showWebBrief('confirm');
            }
            run().catch(error => { result.error = String(error); });
        """)
        self.assertNotIn("error", result)
        self.assertTrue(result["failed"])
        self.assertIn("更正 2", result["preview"])
        self.assertEqual(result["confirmed"], [["乙", "乙-1"]])

    def test_dialog_requests_ignore_reordered_closed_and_changed_scope_responses(self):
        self.start()
        js = request(self.server.url, target="/assets/app.js", headers=self.auth)[2].decode()
        distill_fn = js[js.index("async function copyDistillPack"):js.index("function buildImportProposal")]
        portfolio_fn = js[js.index("let latestPortfolioMd"):js.index("/* ==================== 第四页")]
        result = run_dialog_script("""
            const nodes = {}, waiting = [], result = {copies: [], states: []};
            function el(tag, cls, text) {
              return {children: [], value: '', textContent: text || '', hidden: false, disabled: false,
                replaceChildren() { this.children = Array.from(arguments); },
                appendChild(n) { this.children.push(n); }};
            }
            function $(id) {
              if (!nodes[id]) { nodes[id] = el(); nodes[id].id = id; }
              return nodes[id];
            }
            const state = {distillReqId: 0, portfolioReqId: 0};
            const friendlyScope = s => s === 'global' ? '通用习惯' : s;
            const api = () => new Promise((resolve, reject) => waiting.push({resolve, reject}));
            const copyText = text => { result.copies.push(text); return Promise.resolve(true); };
        """ + distill_fn + "\n" + portfolio_fn + """
            const payload = name => ({markdown: name, source_revision:name,
              items: [{scope: '甲', kind: 'fact', title: name, body: name}]});
            async function run() {
              const oldD = copyDistillPack(), freshD = copyDistillPack();
              waiting.pop().resolve(payload('最新提纯'));
              await freshD;
              waiting.pop().reject(new Error('迟到错误'));
              await oldD;
              result.distillText = $('distillPreview').textContent;
              result.states.push($('distillStats').textContent);

              const preview = loadPortfolio(false);
              waiting.pop().resolve(payload('原成果'));
              await preview;
              const oldP = loadPortfolio(true), freshP = loadPortfolio(true);
              waiting.pop().resolve(payload('最新成果'));
              await freshP;
              waiting.pop().resolve(payload('过时成果'));
              await oldP;
              result.beforeConfirm = result.copies.slice();
              const confirmed = loadPortfolio(true);
              waiting.pop().resolve(payload('最新成果'));
              await confirmed;
              result.groups = $('portfolioLedger').children.length;
              result.states.push($('portfolioStats').textContent);
            }
            run().catch(error => { result.error = String(error); });
        """)
        self.assertNotIn("error", result)
        self.assertEqual(result["copies"], ["最新提纯", "最新成果"])
        self.assertEqual(result["beforeConfirm"], ["最新提纯"])
        self.assertEqual(result["distillText"], "最新提纯")
        self.assertNotIn("迟到错误", " ".join(result["states"]))
        self.assertEqual(result["groups"], 1)

    def test_confirmed_proposals_keep_private_content_including_promotion(self):
        self.start()
        record = self.hub.record("demo", "fact", "初始", "正文", visibility="private")
        task = self.hub.handoff("demo", "next", "进展", "正文")
        items = [dict(action="supersede", mid=record["mid"], body="私有修订", visibility="shareable"),
                 dict(action="handoff", scope="demo", task="next", body="私有交接", pinned=True,
                      visibility="private"),
                 dict(action="promote", source_mid=record["mid"], target_scope="domain:demo")]
        js = request(self.server.url, target="/assets/app.js", headers=self.auth)[2].decode()
        fn = js[js.index("function buildImportProposal"):js.index("function renderImportRows")]

        def preview(entries):
            reports = self.api(PREVIEW, entries)["items"]
            return run_dialog_script(fn + "const result = " + json.dumps(reports) + ".map(buildImportProposal);")

        proposals = preview(items)
        for item in proposals:
            self.assertEqual((item["expected_visibility"], item["visibility"]), ("private", "private"))
        other = Service(self.root, initialize=False)
        confirm_share(other, record["mid"])
        # 只改共享属性也会使旧确认失效。分别验证两条受影响的建议，避免误提交独立的交接。
        for proposal in (proposals[2], proposals[0]):
            self.assertEqual(self.api(APPLY, [proposal], status=409)["code"], "VERSION_CONFLICT")
        self.assertEqual(other.verify()["versions"], 2)
        fresh = preview([dict(item, visibility="private") for item in items])
        for i in (0, 2):
            self.assertEqual(fresh[i]["expected_vuid"], proposals[i]["expected_vuid"])
            self.assertNotEqual(fresh[i]["expected_meta"], proposals[i]["expected_meta"])
        promoted, updated, continued = self.api(APPLY, [fresh[2], *fresh[:2]])["results"]
        self.assertEqual([r["visibility"] for r in (promoted, updated, continued)],
                         ["private", "private", "private"])
        self.assertEqual(other.timeline(mid=task["mid"])["items"][0]["pinned"], 1)
        self.assertNotIn("私有", self.api("/api/export/distill")["markdown"])

    def test_collaboration_template_is_rendered_without_database(self):
        self.start()
        with patch("sqlite3.connect", side_effect=AssertionError):
            cards = self.api("/api/platforms")["items"]
            self.assertTrue(cards)
            self.assertFalse((self.root / "integrations").exists())
            for card in cards:
                for text in ("成果证据账本", "portfolio.overview", "portfolio.metrics", "portfolio.highlights",
                             "严禁 AI 编造", "量化数字", "指标", 'slot="user_card"', "300 字", "shareable",
                             "pinned=1", "硬红线", ".memhub/ACTIVE_BRIEF.md", "hub.py brief", "5 秒"):
                    self.assertIn(text, card["rules_template"])

    def test_three_pages_single_wakeup_card_and_safe_dialogs(self):
        self.start()
        html, js = (request(self.server.url, target=url, headers=self.auth)[2].decode()
                    for url in ("/", "/assets/app.js"))
        nav, = re.findall(r"<nav\b[^>]*>(.*?)</nav>", html, re.S)
        self.assertEqual(nav.count("<button"), 6)
        self.assertEqual(re.findall(r'data-page="([^"]+)"', nav),
                         ["projects", "profile", "steward", "external", "platforms", "tools"])
        for title in ("项目进展", "个人记忆", "记忆管家", "外部助手", "平台与 MCP", "工具与设置"):
            self.assertIn(title, nav)
        self.assertNotRegex(html + js, r"innerHTML|outerHTML|insertAdjacentHTML|document\.write")
        for title in ("一键打包背景发给 AI", "300 字个人说明书", "独立审稿查错", "新窗口接手进度",
                      "高级：JSON 批量导入", "识别并预览条目", "确认存进记忆库",
                      "成果证据账本", "升格为全局经验"):
            self.assertIn(title, (html + js).replace("&amp;", "&"))
        for path in (*GETS, PREVIEW, APPLY, DROP, "/promote"):
            self.assertIn(path, js)
