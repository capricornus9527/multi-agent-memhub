"""在真实回环 HTTP 服务上验证云盘卡片、双机裁决与既有安全边界。"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import sqlite3
import threading
from unittest.mock import patch
import uuid

from memhub import web
from memhub.cloud import Cloud, MESSAGE, RESOLUTIONS
from memhub.config import ROOT
from memhub.models import HubError
from memhub.service import Service
from tests.test_interfaces import request
from tests.test_wave6_cockpit import cockpit_script
from tests.test_web_and_platforms import WebCase


class CloudWebTests(WebCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "cloud"
        self.start()
        self.peer = Cloud(Service(self.root / "peer"))

    def configure(self):
        state = self.api("/api/cloud/config", {"cloud_dir": str(self.directory)})
        self.assertEqual(Path(state["cloud_dir"]), self.directory)
        self.assertIsNone(state["days_since_last_push"])
        self.peer.config(self.directory)

    def local_choice(self, conflict):
        result = cockpit_script("const c = " + json.dumps(conflict) + """; const result = {};
          api = async (path, body) => { result.payload = body; };
          showToast = refreshAll = function () {};
          renderCloudConflicts([c]);
          const card = $('cloudConflicts').children[0];
          result.draft = [card.querySelector('input').value, card.querySelector('textarea').value];
          const pick = n => n.tag === 'button' && nodeText(n) === '保留本地版本' ? n : n.children.map(pick).find(Boolean);
          pick(card).onclick();
        """)
        self.assertEqual(result["draft"], [conflict["current"]["title"], conflict["current"]["body"]])
        self.assertEqual(result["payload"]["expected_vuid"], conflict["current_vuid"])
        return result["payload"]

    def test_gets_are_readonly_and_never_open_archive(self):
        self.configure()
        self.hub.record("新项目", "fact", "初始", "正文")
        self.api("/api/cloud/push", {})
        head = self.directory / "heads" / (self.hub.device_id + ".json")
        head.unlink()
        copy = self.directory / "snapshots" / "example (1).zip"
        copy.write_bytes(b"alert")

        def files():
            return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.root.rglob("*")}

        original = Path.open

        def observe(p, mode="r", *args, **kwargs):
            self.assertIn(mode, ("r", "rb"))
            self.assertNotEqual(p.suffix, ".zip")
            self.assertTrue(p in (self.hub.local_state.path, self.root / "integrations/platforms.json",
                                  self.hub.db.directory / "archive_sync.json",
                                  self.hub.db.directory / "encrypted_schedule.json")
                            or (overview and p == ROOT / "addons/pet/version.py" and mode == "rb")
                            or p.name.endswith(".manifest.json")
                            or p.parent.name == "heads", p)
            return original(p, mode, *args, **kwargs)

        overview = False
        before = files()
        with patch.object(Path, "open", observe), patch.object(self.hub.db, "write", side_effect=AssertionError), \
                patch("memhub.cloud.zipfile.ZipFile", side_effect=AssertionError), \
                patch("memhub.cloud.file_lock", side_effect=AssertionError), \
                patch("memhub.db.sqlite3.connect", wraps=sqlite3.connect) as connect:
            status = self.api("/api/cloud/status")
            self.assertEqual(self.api("/api/cloud/conflicts"), {"items": []})
            overview = True
            self.assertEqual(self.api("/api/overview")["open_sync_conflicts"], 0)
            self.assertEqual(connect.call_count, 3)
            for call in connect.call_args_list:
                self.assertEqual(call.args, (self.hub.db.path.as_uri() + "?mode=ro",))
                self.assertTrue(call.kwargs["uri"])
        self.assertEqual(files(), before)
        self.assertTrue(status["needs_head_repair"])
        self.assertEqual(status["message"], MESSAGE)
        self.assertEqual(status["days_since_last_push"], 0)
        self.assertIn(copy.name, status["warnings"][0])
        self.assertFalse(head.exists())
        self.assertEqual(self.api("/api/cloud/pull", {}, status=409)["code"], "CLOUD_CONFLICT_COPY")

    def test_auth_methods_and_active_writes(self):
        writes = {"/api/cloud/config": {"cloud_dir": str(self.directory)},
                  "/api/cloud/push": {}, "/api/cloud/pull": {},
                  "/api/cloud/conflicts/1/resolve": {"resolution": "keep_local"}}
        for path in ("/api/cloud/status", "/api/cloud/conflicts"):
            self.assertEqual(request(self.server.url, target=path)[0], 403)
            self.api(path, {}, status=405)
            self.api(path + "?unknown=1", status=400)
        for path, body in writes.items():
            with self.subTest(path=path):
                self.api(path, status=405)
                for field, wrong in (("Host", "localhost:1"), ("Cookie", "memhub_session_1=bad"),
                                     ("Origin", "http://127.0.0.1:1"), ("X-MemHub-CSRF", "wrong"),
                                     ("Cookie", None), ("Origin", None), ("X-MemHub-CSRF", None)):
                    headers = self.write_headers.copy()
                    if wrong:
                        headers[field] = wrong
                    else:
                        del headers[field]
                    # 鉴权应先于请求体解析。避免服务端提前拒绝时仍向已关闭的套接字发正文。
                    status, _, raw = request(self.server.url, target=path, headers=headers, method="POST")
                    self.assertEqual(status, 403)
                    self.assertEqual(json.loads(raw)["error"]["code"], "FORBIDDEN")
                with patch.object(web, "_cloud_request") as operation:
                    def active(*args):
                        self.assertEqual(self.server.active_writes, 1)
                        return {}
                    operation.side_effect = active
                    self.api(path, body)
                    operation.assert_called_once()
                with self.server.condition:
                    self.assertTrue(self.server.condition.wait_for(lambda: self.server.active_writes == 0, 2))
        self.assertFalse(self.directory.exists())

    def test_errors_and_filtering(self):
        for path, bad in (
                ("config", [{}, {"cloud_dir": None}, {"cloud_dir": "relative"}, {"cloud_dir": "  "}]),
                ("push", [{"force": True}]),
                ("pull", [{"snapshot_id": []}, {"device_id": None}, {"snapshot_id": "../x"}, {"force": True}]),
                ("conflicts/1/resolve", [{"resolution": "unknown"}, {"resolution": "merged"},
                                         {"resolution": "merged", "body": "x", "tags": [1]},
                                         {"resolution": "merged", "body": "x", "primary_mid": {}},
                                         {"resolution": "keep_remote", "body": "x"},
                                         {"resolution": "keep_local", "fingerprint": "short"}]),
                ("conflicts/0/resolve", [{"resolution": "keep_local"}])):
            for payload in bad:
                with self.subTest(path=path, payload=payload):
                    result = self.api("/api/cloud/" + path, payload, status=400)
                    self.assertEqual(result["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.api("/api/cloud/push", {}, status=409)["code"], "NOT_CONFIGURED")
        self.configure()
        self.api("/api/cloud/conflicts/999/resolve", {"resolution": "keep_local"}, status=404)
        self.api("/api/cloud/pull", {"device_id": str(uuid.uuid4())}, status=404)
        self.assertTrue(self.api("/api/cloud/pull", {"snapshot_id": uuid.uuid4().hex}, status=503)["retryable"])
        for code, status in (("DIRTY_VIEWS", 409), ("OPEN_CONFLICTS", 409), ("INVALID_SNAPSHOT", 422),
                             ("CLOUD_SYNCING", 503), ("SCHEMA_MISMATCH", 409), ("LOCK_TIMEOUT", 503)):
            with patch.object(Cloud, "pull", side_effect=HubError(code, "模拟错误")):
                error = self.api("/api/cloud/pull", {}, status=status)
                self.assertEqual((error["code"], error["retryable"]), (code, status == 503))
        with patch.object(Cloud, "push", side_effect=OSError("internal path")):
            error = self.api("/api/cloud/push", {}, status=503)
            self.assertEqual(error["code"], "CLOUD_IO_ERROR")
            self.assertNotIn("internal path", error["message"])

    def test_legacy_pull_selector_respects_upgraded_ancestors(self):
        self.configure()
        first = self.peer.push()["snapshot_id"]
        self.peer.hub.record("甲", "fact", "更新", "第二版")
        second = self.peer.push()["snapshot_id"]

        # 选择器只读取清单。包体升级另由 test_v5_migration 验证。
        def legacy_manifest(sid):
            path = self.directory / "snapshots" / (sid + ".manifest.json")
            manifest = json.loads(path.read_bytes())
            manifest["schema_version"] = 4
            path.write_text(json.dumps(manifest), encoding="utf-8")

        legacy_manifest(second)
        blocked = self.api("/api/cloud/status")
        error = self.api("/api/cloud/pull", {"snapshot_id": second}, status=409)
        self.assertEqual(error["code"], "SCHEMA_MISMATCH")
        legacy_manifest(first)
        allowed = self.api("/api/cloud/status")
        self.assertEqual(self.pull_selections(blocked, allowed), [["", True], [second, False]])

    def pull_selections(self, *states):
        return cockpit_script("const states = " + json.dumps(states) + """; const result = [];
          for (const report of states) {
            state.cloudState = report;
            renderCloudState(report);
            result.push([$('cloudRemoteSelect').value, $('cloudPullBtn').disabled]);
          }
        """)

    def test_backup_scope_and_incomplete_drill_are_visible(self):
        self.configure()
        url = "/api/archive-backup"
        self.api(url, dict(action="start_auto", confirm=True, cloud_dir=str(self.directory),
                           secret="isolated-schedule-example"))
        self.api(url, dict(action="pause_auto", confirm=True))
        backup, snapshot = self.api(url), self.api("/api/cloud/status")
        self.assertIn("已暂停", snapshot["archive_reason"])
        result = cockpit_script("const data = " + json.dumps([backup, snapshot]) + """; const result = {};
          v3Query = async () => data[0];
          v3Post = async () => ({ok:true, verified_recovery:false, omitted_caches:{dream_batch:2, dream_extract:1},
            cache_reason:'仅留本机', skipped:['memory'], missing:['memory_change']});
          async function run() {
            const form = $('backupForm');
            form.elements = {cloud_dir:node(), secret:node(), expected_clock:node()};
            await loadBackupStatus();
            renderCloudState(data[1]);
            result.scope = nodeText($('backupStatus'));
            result.snapshot = nodeText($('cloudStateTags'));
            form.onsubmit({preventDefault() {}, currentTarget:form, submitter:{value:'verify'}});
            await $('modalForm').onsubmit({preventDefault() {}});
            result.report = nodeText($('backupResult'));
          }
          run();
        """)
        for key in ("scope", "snapshot"):
            self.assertIn("加密换机自动备份已暂停", result[key])
            self.assertIn("兼容快照", result[key])
        for text in ("未通过", "批次 2 条", "摘录 1 条", "仅留本机", "记忆含敏感内容", "缺少记忆变更记录"):
            self.assertIn(text, result["report"])

    def test_private_checkpoint_cancel_recheck_and_confirm(self):
        self.configure()
        sid = self.peer.push()["snapshot_id"]
        local = self.hub.record("甲", "fact", "记录", "私人草稿", visibility="private")
        url = "/api/cloud/pull"
        select = dict(snapshot_id=sid)
        before = {p: p.stat().st_mtime_ns for p in self.directory.rglob("*")}
        preview = self.api(url, select)
        self.assertTrue(preview["confirmation_required"])
        self.assertIn("1 条私有记忆", preview["message"])
        self.assertNotIn("私人草稿", str(preview))
        self.api(url, dict(select, confirm_checkpoint=True), status=400)
        self.hub.supersede(local["mid"], expected_vuid=local["vuid"], body="修改后的草稿")
        self.assertEqual(self.api(url, dict(select, confirm_checkpoint=preview["checkpoint_token"]),
                                  status=409)["code"], "VERSION_CONFLICT")
        current = self.api(url, select)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.directory.rglob("*")})
        result = cockpit_script("const preview = " + json.dumps(current) + """; const result = {calls:[]};
          api = async (path, body) => {
            result.calls.push([path, body]);
            return body.confirm_checkpoint ? {merged:true} : preview;
          };
          showToast = refreshAll = function () {};
          $('cloudRemoteSelect').value = preview.snapshot_id;
          async function run() {
            await $('cloudPullBtn').onclick();
            result.warning = nodeText($('modalBody'));
            $('modalCancel').onclick();
            result.cancelled = [result.calls.length, $('modal').open];
            await $('cloudPullBtn').onclick();
            await $('modalForm').onsubmit({preventDefault() {}});
          }
          run();
        """)
        self.assertEqual(result["cancelled"], [1, False])
        self.assertIn("未加密检查点", result["warning"])
        self.assertIn("1 条私有记忆", result["warning"])
        payload = dict(select, confirm_checkpoint=current["checkpoint_token"])
        self.assertEqual(result["calls"], [[url, select], [url, select], [url, payload]])
        self.assertTrue(self.api(url, payload)["merged"])

    def test_pull_selector_follows_unmerged_branches(self):
        self.configure()
        other = Cloud(Service(self.root / "另一台"))
        other.config(self.directory)
        earlier, newer = self.peer.push()["snapshot_id"], other.push()["snapshot_id"]
        two = self.api("/api/cloud/status")
        self.api("/api/cloud/pull", {"snapshot_id": newer})
        one = self.api("/api/cloud/status")
        self.assertEqual(self.pull_selections(two, one), [["", True], [earlier, False]])

    def test_two_devices_all_resolutions_and_primary_chain(self):
        self.configure()
        base = {}
        for label in RESOLUTIONS:
            base[label] = self.hub.record("项目", "fact", label, "初始", sync=False)
        self.assertTrue(self.api("/api/cloud/status")["dirty"])
        snapshot = self.api("/api/cloud/push", {})
        self.peer.pull(snapshot["snapshot_id"])
        for machine, side in ((self.hub, "本地"), (self.peer.hub, "远端")):
            for label, item in base.items():
                machine.supersede(item["mid"], item["vid"], body=side + "版本", tags=[side], sync=False)
                machine.record("项目", "decision", label, side + "槽位", slot=label, tags=[side])
        pushed = self.peer.push()
        head, = self.api("/api/cloud/status")["remote_heads"]
        self.assertTrue(head["needs_pull"] and head["diverged"])
        self.api("/api/cloud/pull", {"device_id": self.hub.device_id, "snapshot_id": pushed["snapshot_id"]},
                 status=400)
        result = self.api("/api/cloud/pull", {"device_id": self.peer.hub.device_id})
        self.assertTrue(result["merged"] and result["has_open_conflicts"])
        self.assertEqual(self.api("/api/overview")["open_sync_conflicts"], 8)
        self.assertFalse(self.api("/api/cloud/status")["remote_heads"][0]["needs_pull"])
        conflicts = self.api("/api/cloud/conflicts")["items"]
        self.assertEqual(len(conflicts), 8)
        for item in conflicts:
            slot = item["entity_type"] == "slot_collision"
            local, remote = item["local"], item["remote"]
            label = local["title"]
            path = f"/api/cloud/conflicts/{item['id']}/resolve"
            self.assertNotIn("local_json", item)
            self.assertIn("-远端", item["diff"])
            self.assertIn("+本地", item["diff"])
            self.assertEqual(local["tags"], ["本地"])
            self.assertEqual(remote["tags"], ["远端"])
            params = dict(resolution=label, fingerprint=item["fingerprint"])
            if label == "keep_local":
                params = self.local_choice(item)
            if label == "merged":
                params.update(title="合并", body="合并正文", tags=["甲", "乙"], primary_mid=local["mid"])
                self.api(path, dict(params, primary_mid=uuid.uuid4().hex), status=400)
                self.api(path, dict(params, fingerprint="0" * 64), status=409)
            with self.subTest(slot=slot, label=label):
                result = self.api(path, params)
                self.assertEqual(result["resolution"], label)
                self.assertEqual(result["sync"]["errors"], [])
                self.assertEqual(result["sync"]["pending"], 0)
                self.api(path, params, status=404)
                a = self.hub.timeline(mid=remote["mid"])["items"][0]
                b = self.hub.timeline(mid=local["mid"])["items"][0]
                if label == "merged":
                    self.assertEqual((b["title"], b["body"], b["tags"]), ("合并", "合并正文", ["甲", "乙"]))
                    self.assertEqual(b["parent_vuid"], (local if slot else remote)["vuid"])
                if slot:
                    self.assertEqual(bool(a["archived_at"]), label != "keep_remote")
                    self.assertEqual(bool(b["archived_at"]), label in ("keep_remote", "archive_both"))
                else:
                    self.assertEqual(bool(a["archived_at"]), label == "archive_both")
                    if label != "merged":
                        self.assertEqual(a["body"], "本地版本" if label == "keep_local" else "远端版本")
        self.assertEqual(self.api("/api/cloud/conflicts")["items"], [])
        self.assertEqual(self.api("/api/overview")["open_sync_conflicts"], 0)
        self.assertTrue(self.hub.verify()["ok"])
        self.assertEqual(len(self.api("/api/cloud/push", {})["parent_snapshot_ids"]), 2)
        self.peer.pull()
        self.peer.hub.record("工程", "fact", "对端新增", "最新")
        new = self.peer.push()
        head, = self.api("/api/cloud/status")["remote_heads"]
        self.assertTrue(head["needs_pull"])
        self.assertFalse(head["diverged"])
        self.assertFalse(self.api("/api/cloud/pull", {"snapshot_id": new["snapshot_id"]})["merged"])

    def test_manual_save_between_pull_and_slot_resolution_is_preserved(self):
        self.configure()
        self.api("/api/cloud/push", {})
        self.peer.pull()
        local = self.hub.record("项目", "decision", "本机", "原文", slot="部署")
        self.peer.hub.record("项目", "decision", "对端", "远端", slot="部署")
        self.peer.push()
        self.api("/api/cloud/pull", {})
        item, = self.api("/api/cloud/conflicts")["items"]
        path, = (self.root / "views").glob(f"*/*/{local['mid']}.md")
        edited = ("\ufeff" + path.read_text("utf-8").replace("原文", "手工保存").replace("\n", "\r\n")).encode()
        path.write_bytes(edited)
        outcome = self.api(f"/api/cloud/conflicts/{item['id']}/resolve",
                           dict(resolution="merged", primary_mid=local["mid"], body="新版本"))
        self.assertEqual(path.read_bytes(), edited)
        self.assertEqual(outcome["sync"]["conflicts"], 1)
        md, = self.api("/api/conflicts")["items"]
        self.assertIn("手工保存", md["file_text"])
        self.assertTrue(md["can_use_file"], md["file_parse_error"])
        self.api(f"/api/conflicts/{md['id']}/resolve", {"use": "file", "expected_vid": md["current"]["vid"]})
        self.assertEqual(self.hub.timeline(mid=local["mid"])["items"][0]["body"], "手工保存")
        self.assertFalse(self.api("/api/conflicts")["items"])

    def make_conflict(self, slot=False):
        self.configure()
        if not slot:
            item = self.hub.record("项目", "fact", "起点", "初始")
        self.api("/api/cloud/push", {})
        self.peer.pull()
        for hub, label in ((self.hub, "本地"), (self.peer.hub, "远端")):
            if slot:
                hub.record("项目", "decision", label, "内容", slot="目标")
            else:
                hub.supersede(item["mid"], item["vid"], title=label)
        self.peer.push()
        self.api("/api/cloud/pull", {})
        conflict, = self.api("/api/cloud/conflicts")["items"]
        return conflict, f"/api/cloud/conflicts/{conflict['id']}/resolve"

    def test_changed_head_requires_explicit_current_version(self):
        conflict, path = self.make_conflict()
        mid = conflict["remote"]["mid"]
        old = self.hub.timeline(mid=mid)["items"][0]
        latest = self.hub.supersede(mid, old["vid"], title="新进展")
        for payload in ({}, {"expected_vuid": old["vuid"]}):
            error = self.api(path, dict(resolution="keep_local", **payload), status=409)
            self.assertEqual(error["code"], "VERSION_CONFLICT")
        updated, = self.api("/api/cloud/conflicts")["items"]
        self.assertTrue(updated["db_advanced"])
        self.assertEqual(updated["current_vuid"], latest["vuid"])
        self.assertEqual(updated["current"]["title"], "新进展")
        self.assertIn("-新进展", updated["diff"])
        self.api(path, self.local_choice(updated))
        self.assertEqual(self.hub.timeline(mid=mid)["items"][0]["parent_vuid"], latest["vuid"])

    def test_slot_taken_by_third_memory(self):
        conflict, path = self.make_conflict(slot=True)
        self.hub.set_archived(conflict["remote"]["mid"], True)
        winner = self.hub.record("项目", "decision", "第三条", "在用", slot="目标")
        for params in [dict(resolution="keep_local"), dict(resolution="keep_remote"),
                       dict(resolution="merged", body="合并"),
                       dict(resolution="merged", primary_mid=conflict["local"]["mid"], body="合并")]:
            self.assertEqual(self.api(path, params, status=409)["code"], "SLOT_CONFLICT")
        self.assertEqual(self.hub.browse()["items"][0]["mid"], winner["mid"])
        self.assertEqual(len(self.api("/api/cloud/conflicts")["items"]), 1)
        self.api("/api/cloud/conflicts/9999999999999999999999/resolve",
                 {"resolution": "keep_remote"}, status=400)
        self.hub.set_archived(winner["mid"], True)
        self.hub.set_visibility(conflict["remote"]["mid"], "private")
        self.hub.set_pinned(conflict["remote"]["mid"], True)
        self.assertEqual(self.api(path, {"resolution": "keep_remote"})["sync_status"], "synced")
        active, = self.hub.browse()["items"]
        self.assertEqual((active["mid"], active["visibility"], active["pinned"]),
                         (conflict["remote"]["mid"], "private", 1))

    def test_offline_navigation_assets(self):
        def asset(url):
            status, _, raw = request(self.server.url, target=url, headers=self.auth)
            self.assertEqual(status, 200)
            return raw.decode()
        html, script, css = map(asset, ("/", "/assets/app.js", "/assets/app.css"))
        self.assertEqual(re.findall(r'data-page="([^"]+)"', html),
                         ["projects", "profile", "steward", "external", "platforms", "tools"])
        self.assertIn("备份与设置", html)
        self.assertNotRegex(html, r'(?i)<script(?![^>]*\bsrc=)|\son\w+\s*=|(?:href|src)="https?://')
        self.assertNotRegex(css, r"@import|https?://")
        self.assertNotRegex(script, r"innerHTML|outerHTML|insertAdjacentHTML|document\.write")
        for feature in ("expected_vuid", "db_advanced", "保留你的合并草稿", "setCloudBusy"):
            self.assertTrue(feature in script, feature)
        for name in ("cloudPushBtn", "cloudPullBtn", "cloudConflicts", "cloudBackupAge", "cloudCopyWarn", "cloudConfigBtn"):
            self.assertIn(f'id="{name}"', html)
            self.assertIn(f"$('{name}')", script)
        for name in (*RESOLUTIONS, "距上次成功备份", "逐行差异", "/api/cloud/status", "/api/cloud/conflicts"):
            self.assertIn(name, script)


class CloudShutdownTests(WebCase):
    def test_write_holds_server_until_response(self):
        self.start(auto_exit=True, startup_timeout=0.7)
        entered, release = threading.Event(), threading.Event()

        def slow_push():
            entered.set()
            release.wait(4)
            return {"message": MESSAGE}

        with patch.object(Cloud, "push", side_effect=slow_push), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.api, "/api/cloud/push", {})
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.server.active_writes, 1)
                self.assertFalse(self.server.stop_event.wait(0.9))
            finally:
                release.set()
            self.assertEqual(future.result(timeout=4)["message"], MESSAGE)
        self.assertTrue(self.server.stop_event.wait(2))
        self.assertEqual(self.server.active_writes, 0)
