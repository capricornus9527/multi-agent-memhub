from hashlib import sha256
import json
from dataclasses import replace
from zipfile import ZipFile

from memhub import skills, steward, skill_validation as validation
from memhub.db import SCHEMA_VERSION
from memhub.cloud import Cloud
from memhub.models import HubError
from tests.common import HubCase
from tests.test_skill_validation import FAMILY, ENV, cases, execute
from tests.test_web_and_platforms import WebCase, request
from tests.test_wave6_cockpit import cockpit_script


def seed(hub, **kw):
    source = hub.record("项目", "fact", "原始经验", "上次检查结果", **kw)
    return dict(scope="项目", task_family=FAMILY, title="并发核验", body="仅在独立目录核验并发写入",
                environment=ENV, generator="model-1", risk="low",
                sources=[dict(mid=source["mid"], vuid=source["vuid"])])


def validate(hub, item, samples=None, **kw):
    return skills.validate_local(hub, item["skill_id"], item["revision"], samples or cases(),
                                 environment=ENV, runner=execute, **kw)


class SkillsTests(HubCase):
    def setUp(self):
        super().setUp()
        self.params = seed(self.hub)
        self.item = steward.skill_candidate(self.hub, **self.params)
        self.key = self.item["skill_id"]

    def match(self, family=FAMILY, scope="项目", environment=ENV):
        return skills.preview(self.hub, scope, family, environment)

    def test_isolation_and_exact_match(self):
        self.hub.archive.initialize()
        self.assertEqual(self.match(), [])
        verified = validate(self.hub, self.item)
        self.assertEqual(verified["status"], "verified_local")
        self.assertEqual([x["skill_id"] for x in self.match()], [self.key])
        for family in ("python.sqlite", FAMILY + ".child", "windows.mcp.stdio"):
            self.assertEqual(self.match(family), [])
        self.assertEqual(self.match(scope="其他"), [])
        self.assertEqual(self.match(environment={"python": "3.11"}), [])
        for mode in ("normal", "independent"):
            self.assertNotIn(self.item["body"], str(self.hub.brief("项目", mode=mode)))
            self.assertNotIn(self.item["body"], str(self.hub.recall("项目", mode=mode)))
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT count(*) FROM memory").fetchone()[0], 1)
            self.assertFalse(db.execute("SELECT 1 FROM hub_meta WHERE text_val LIKE ?", ("%" + self.key + "%",)).fetchone())
        with self.hub.archive._read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertTrue((self.root / "data/skill_trials.json").is_file())

    def test_revision_invalidation_and_stale_runner(self):
        old = validate(self.hub, self.item)
        changed = skills.edit(self.hub, self.key, old["revision"], body="新正文")
        self.assertEqual(changed["content_hash"], sha256("新正文".encode()).hexdigest())
        self.assertEqual((changed["status"], changed["summary"]["passes"]), ("candidate", 0))
        self.assertEqual(self.match(), [])
        restored = skills.edit(self.hub, self.key, changed["revision"], body=old["body"])
        self.assertNotEqual(restored["revision"], old["revision"])
        self.assertEqual(self.match(), [])
        with self.assertRaises(HubError):
            validate(self.hub, old)
        self.assertEqual(len(skills.details(self.hub, self.key)["history"][0]["receipts"]), 3)

    def test_cloud_snapshot_has_no_trial_content(self):
        confirmed = validate(self.hub, self.item)
        cloud = Cloud(self.hub)
        folder = self.root / "cloud"
        cloud.config(folder)
        sid = cloud.push()["snapshot_id"]
        with ZipFile(folder / "snapshots" / (sid + ".zip")) as archive:
            self.assertCountEqual(archive.namelist(), ["snapshot.sqlite3", "memories_latest.jsonl", "manifest.json"])
            for name in archive.namelist():
                raw = archive.read(name)
                for value in (self.key, confirmed["body"], confirmed["receipts"][0]["receipt_id"]):
                    self.assertNotIn(value.encode(), raw)

    def test_edit_during_execution_discards_stale_result(self):
        def concurrent_edit(body, sample):
            if sample.task_id == "task-a":
                skills.edit(self.hub, self.key, self.item["revision"], body="并发修改")
            return execute(body, sample)

        with self.assertRaisesRegex(HubError, "正文已修改"):
            skills.validate_local(self.hub, self.key, self.item["revision"], cases(), environment=ENV,
                                  runner=concurrent_edit)
        self.assertFalse(skills.details(self.hub, self.key)["receipts"])

    def test_mismatched_receipt_not_eligible_even_if_state_says_verified(self):
        validate(self.hub, self.item)
        path = self.root / "data/skill_trials.json"
        original = path.read_text("utf-8")
        for field, value in (("issuer", "model-1"), ("skill_revision", "0" * 32), ("content_hash", "0" * 64),
                             ("task_family", "other"), ("environment_digest", "0" * 64),
                             ("revision_digest", "0" * 64), ("scope", "other"), ("skill_id", "0" * 32)):
            state = json.loads(original)
            receipt = state["items"][self.key][-1]["receipts"][0]
            receipt[field] = value
            receipt["receipt_id"] = validation.digest({k: v for k, v in receipt.items()
                                                        if k not in ("issued_at", "receipt_id")})
            path.write_text(json.dumps(state), encoding="utf-8")
            self.assertFalse(self.match(), field)

    def test_broken_state_identifies_file_and_preserves_it(self):
        item = validate(self.hub, self.item)
        path = self.root / "data/skill_trials.json"
        original = path.read_bytes()
        for broken in ([], [{}], [dict(item, receipts=[{}])], [dict(item, status="active")],
                       [dict(item, sources=[{}])], [dict(item, skill_id="wrong")], None):
            raw = json.dumps(dict(format=1, items={self.key: broken})).encode() if broken is not None else b"{"
            path.write_bytes(raw)
            with self.assertRaisesRegex(HubError, "skill_trials.json") as error:
                skills.list_candidates(self.hub)
            self.assertEqual(error.exception.code, "INVALID_STATE")
            with self.assertRaisesRegex(HubError, "skill_trials.json"):
                skills.edit(self.hub, self.key, item["revision"], body="修订")
            self.assertEqual(path.read_bytes(), raw)
        path.write_bytes(original)
        self.assertTrue(self.match())

    def test_revision_binds_approval_and_current_sources(self):
        verified = validate(self.hub, self.item)
        path = self.root / "data/skill_trials.json"
        other = self.hub.record("项目", "fact", "第二个来源", "另一段独立记录")
        second = steward.skill_candidate(self.hub, **dict(self.params, sources=[
            dict(mid=other["mid"], vuid=other["vuid"])]))
        original = path.read_bytes()
        for change in (dict(generator="other"), dict(review_after="2099-01-01T00:00:00Z"),
                       dict(risk="high"), dict(sources=second["sources"])):
            state = json.loads(original)
            item = state["items"][self.key][-1]
            item.update(change)
            path.write_text(json.dumps(state), encoding="utf-8")
            self.assertFalse(self.match(), change)
            item["revision_digest"] = validation.revision_digest(item)
            path.write_text(json.dumps(state), encoding="utf-8")
            self.assertFalse(self.match(), change)
            self.assertFalse(skills.details(self.hub, self.key)["summary"]["eligible"])
        self.assertEqual(verified["approval"]["revision_digest"], verified["revision_digest"])
        self.assertEqual(verified["receipts"][0]["revision_digest"], verified["revision_digest"])

    def test_risk_and_failure_retirement(self):
        high = steward.skill_candidate(self.hub, **dict(self.params, risk="high"))
        trial = validate(self.hub, high)
        self.assertEqual(trial["status"], "candidate")
        approved = skills.approve(self.hub, high["skill_id"], high["revision"], confirm=True)
        self.assertEqual(approved["status"], "verified_local")
        a, b, _ = cases()
        bad = replace(a, expected_digest="0" * 64)
        stopped = validate(self.hub, high, [bad])
        self.assertEqual(stopped["status"], "paused_on_failure")
        self.assertTrue(stopped["summary"]["failures"])
        self.assertEqual(self.match(), [])
        with self.assertRaises(HubError):
            validate(self.hub, stopped)
        validate(self.hub, self.item, [bad])
        second = validate(self.hub, self.item, [replace(b, expected_digest="0" * 64)])
        self.assertEqual(second["status"], "paused_on_failure")
        newer = skills.edit(self.hub, self.key, second["revision"], body="修订正文")
        self.assertEqual(validate(self.hub, newer, [replace(bad, severity="high")])["status"], "paused_on_failure")

    def test_incremental_replay_and_runner_error(self):
        a, b, c = cases()
        validate(self.hub, self.item, [a])
        replayed = validate(self.hub, self.item, [a, replace(b, root_task_id=a.root_task_id), c])
        self.assertEqual((replayed["status"], replayed["summary"]["passes"]), ("candidate", 1))
        other = replace(b, task_id="new-b", source_refs=("other",))
        self.assertEqual(validate(self.hub, self.item, [other])["status"], "verified_local")

        def broken(body, sample):
            raise OSError("不应进入回执的内容")

        stopped = skills.validate_local(self.hub, self.key, self.item["revision"], [a],
                                        runner=broken, environment=ENV)
        self.assertEqual(stopped["status"], "paused_on_failure")
        self.assertEqual(stopped["summary"]["failures"], ["执行异常 OSError"])
        self.assertFalse(self.match())

    def test_denied_paths_and_stale_source(self):
        for change in (dict(scope="global"), dict(scope="domain:test"), dict(task_family="*"),
                       dict(generator="local.runner"), dict(generator="local\u200b.runner"),
                       dict(generator="local. runner"), dict(generator="lo\x01cal.gate"),
                       dict(environment={"python": "3.11", " python ": "3.12"}), dict(sources=[])):
            with self.assertRaises(HubError):
                steward.skill_candidate(self.hub, **dict(self.params, **change))
        with self.assertRaises(HubError):
            validate(self.hub, self.item, issuer="model-1")
        validate(self.hub, self.item)
        self.hub.set_archived(self.params["sources"][0]["mid"], True)
        self.assertEqual(self.match(), [])
        self.assertFalse(skills.details(self.hub, self.key)["sources_valid"])

    def test_severe_failure_survives_later_invalid_result(self):
        a, b, _ = cases()
        for malformed in ({"verdict": "pass"}, validation.Rejection("  ")):
            trial = validate(self.hub, steward.skill_candidate(self.hub, **self.params))
            stream = [replace(a, severity="high"), b]

            def run(body, sample):
                return b"wrong" if sample.task_id == a.task_id else malformed

            skills.validate_local(self.hub, trial["skill_id"], trial["revision"], stream, environment=ENV, runner=run)
            saved = skills.details(self.hub, trial["skill_id"])
            self.assertEqual(saved["status"], "paused_on_failure")
            self.assertEqual([r["verdict"] for r in saved["receipts"][-2:]], ["fail", "fail"])
            self.assertIn("非法", saved["receipts"][-1]["reason"])
            self.assertFalse(self.match())

    def test_file_source_rechecked(self):
        folder = self.root.parent / "project"
        folder.mkdir()
        self.hub.create_project("文件项目", str(folder))
        (folder / "dir").mkdir()
        path = folder / "dir/proof.txt"
        path.write_bytes(b"ok")
        source = self.hub.record("文件项目", "fact", "检查", "已执行",
                                 evidence=[dict(kind="file", ref="dir/proof.txt", digest=sha256(b"ok").hexdigest())])
        trial = steward.skill_candidate(self.hub, **dict(self.params, scope="文件项目",
            sources=[dict(mid=source["mid"], vuid=source["vuid"])]))
        a, b, c = cases()
        excluded = validate(self.hub, trial, [replace(a, source_refs=(r".\DIR\proof.txt",)), b, c])
        self.assertEqual(excluded["summary"]["passes"], 1)
        self.assertFalse(self.match(scope="文件项目"))
        independent = replace(a, root_task_id="new-root", task_id="new-a", source_refs=("independent",))
        validate(self.hub, trial, [independent])
        self.assertTrue(self.match(scope="文件项目"))
        path.write_bytes(b"changed")
        self.assertFalse(self.match(scope="文件项目"))


class SkillsWebTests(WebCase):
    def setUp(self):
        super().setUp()
        self.params = seed(self.hub)
        self.start()

    def test_foldout_controls_use_text_and_confirm_edits(self):
        item = steward.skill_candidate(self.hub, **dict(self.params, title="<img onerror=bad>"))
        result = cockpit_script("""
            const result = {calls:[]}, item = """ + json.dumps(item) + """;
            api = async (path, payload) => {
              result.calls.push([path, payload]);
              if (path === '/api/skills') return {items:[item]};
              return item;
            };
            (async () => {
              const pane = $('skillTrials');
              await pane.ontoggle();
              result.closed = result.calls.length;
              pane.open = true;
              await pane.ontoggle();
              const card = $('skillList').children[0], actions = card.querySelector('button');
              await actions.onclick();
              result.text = nodeText(card);
              card.querySelector('textarea').value = '仅编辑候选';
              card.children.find(n => n.className === 'row wrap gap-xs').children[1].onclick();
              result.before = result.calls.length;
              await $('modalForm').onsubmit({preventDefault() {}});
            })();
        """)
        self.assertEqual((result["closed"], result["before"]), (0, 2))
        for phrase in ("<img onerror=bad>", FAMILY, "原始经验", "拒绝", "撤回", "尚无回执"):
            self.assertIn(phrase, result["text"])
        url = "/api/skills/" + item["skill_id"]
        self.assertEqual(result["calls"], [["/api/skills", None], [url + "/preview", None],
                                           [url + "/edit", dict(revision=item["revision"], confirm=True,
                                                                body="仅编辑候选")]])

    def test_dirty_editor_disables_approval(self):
        trial = steward.skill_candidate(self.hub, **dict(self.params, risk="high"))
        item = validate(self.hub, trial)
        result = cockpit_script("""
            const result = [], item = """ + json.dumps(item) + """, box = node();
            skillCard(box, item);
            const editor = box.querySelector('textarea');
            const approve = box.children.find(n => n.className === 'row wrap gap-xs').children
              .find(n => nodeText(n) === '批准本机预览');
            for (const body of [item.body, '编辑中的步骤', item.body]) {
              editor.value = body;
              if (editor.oninput) editor.oninput();
              result.push(Boolean(approve.disabled));
            }
        """)
        self.assertEqual(result, [False, True, False])

    def test_invalid_matching_parameters(self):
        match = dict(scope="项目", task_family=FAMILY, environment=ENV)
        for change in (dict(scope=42), dict(task_family=[]), dict(environment={"python": "3", " python ": "4"})):
            self.api("/api/skills/match", match | change, status=400)

    def test_corrupt_file_reports_business_error_without_overwrite(self):
        path = self.root / "data/skill_trials.json"
        raw = b'{"format":1,"items":{"bad":[]}}'
        path.write_bytes(raw)
        error = self.api("/api/skills", status=409)
        self.assertEqual(error["code"], "INVALID_STATE")
        self.assertIn("skill_trials.json", error["message"])
        self.assertEqual(path.read_bytes(), raw)

    def test_http_lifecycle_and_receipt_preview(self):
        for action, status in (("reject", "rejected"), ("withdraw", "withdrawn")):
            item = self.api("/api/skills", dict(self.params, confirm=True))
            url = "/api/skills/" + item["skill_id"]
            self.assertEqual(self.api(url)["sources"][0]["title"], "原始经验")
            self.assertEqual(self.api("/api/skills")["items"][0]["skill_id"], item["skill_id"])
            validate(self.hub, item)
            match = dict(scope="项目", task_family=FAMILY, environment=ENV)
            self.assertEqual(len(self.api("/api/skills/match", match)["items"]), 1)
            for key, value in (("scope", "global"), ("task_family", FAMILY + ".other"), ("environment", {})):
                self.assertFalse(self.api("/api/skills/match", match | {key: value})["items"])
            preview = self.api(url + "/preview")
            self.assertEqual(preview["summary"]["passes"], 2)
            self.assertEqual(preview["receipts"][-1]["verdict"], "counterexample")
            params = dict(revision=item["revision"], confirm=True)
            newer = self.api(url + "/edit", dict(params, body="<img onerror=bad>"))
            self.assertEqual(newer["status"], "candidate")
            self.api(url + "/" + action, params, status=409)
            self.assertEqual(validate(self.hub, newer, cases("<img onerror=bad>"))["status"], "verified_local")
            params["revision"] = newer["revision"]
            self.assertEqual(self.api(url + "/" + action, params)["status"], status)
            self.assertFalse(skills.preview(self.hub, "项目", FAMILY, ENV))
            self.api(url + "/edit", dict(params, body="再次编辑"), status=400)

    def test_import_rejects_candidates_before_any_commit(self):
        item = self.api("/api/skills", dict(self.params, confirm=True))
        clean = dict(action="record", scope="项目", kind="fact", title="前置条目", body="正常内容")
        for kind in ("fact", "pitfall"):
            raw = dict(clean, kind=kind, body=item["body"])
            for payload in ([dict(item, action="record", kind=kind)], dict(items=[clean, raw]),
                            dict(text=json.dumps([raw])), dict(items=[dict(clean, skill_id=item["skill_id"])]),
                            [dict(clean, body="引用 " + item["skill_id"])]):
                error = self.api("/api/import/apply", payload, status=400)
                self.assertIn("试验", error["message"])
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory").fetchone()[0], 1)
        cloud = Cloud(self.hub)
        folder = self.root / "cloud"
        cloud.config(folder)
        sid = cloud.push()["snapshot_id"]
        with ZipFile(folder / "snapshots" / (sid + ".zip")) as archive:
            for name in archive.namelist():
                data = archive.read(name)
                self.assertNotIn(item["body"].encode(), data)
                self.assertNotIn(item["skill_id"].encode(), data)
        self.api("/api/import/apply", dict(items=[clean], request_id="allowed-batch"))

    def test_http_no_receipt_or_formal_write(self):
        for extra in (dict(kind="fact"), dict(status="verified_local"), dict(issuer="local.runner"),
                      dict(verdict="pass"), dict(receipts=[]), dict(scope="global")):
            self.api("/api/skills", dict(self.params, **extra, confirm=True), status=400)
        item = self.api("/api/skills", dict(self.params, confirm=True))
        url = "/api/skills/" + item["skill_id"]
        self.api(url + "/approve", dict(confirm=True, revision=item["revision"]), status=400)
        self.api(url + "/preview", dict(issuer="local.runner", verdict="pass"), status=405)
        self.api(url + "/edit", dict(body="越权编辑", revision=item["revision"]), status=400)
        for kind in ("fact", "pitfall"):
            self.api("/api/private-draft", dict(scope="项目", kind=kind, slot="", title="转存",
                     body=item["body"], source="人工", request_id="test", confirm=True), status=400)
        self.assertEqual(request(self.server.url, target=url)[0], 403)
        headers = dict(self.write_headers, **{"X-MemHub-CSRF": "bad"})
        self.assertEqual(request(self.server.url, target=url + "/reject", method="POST", headers=headers,
                                 body=b"{}")[0], 403)
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory").fetchone()[0], 1)
