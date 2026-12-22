from contextlib import closing
import json
import os
import sqlite3
from unittest.mock import patch

from memhub import model_catalog, steward
from memhub.models import HubError
from tests.common import HubCase


class Runner:
    headless = True

    def __init__(self, **info):
        self.info = info

    def health(self):
        return self.info | dict(idle_minutes=60)


class ModelGroups(HubCase):
    def test_workbuddy_draft_survives_missing_cli_but_cannot_be_enabled(self):
        with patch("memhub.steward._external", return_value=True), patch(
                "memhub.roundtable.adapters.WorkBuddyCliAdapter.discover_binary", return_value=None):
            steward.configure_groups(self.hub, models={"L2": dict(
                platform="workbuddy", enabled=False, app_data_dir="antigravity")})
            with self.assertRaisesRegex(HubError, "WorkBuddy.*CLI"):
                steward.configure_groups(self.hub, models={"L2": dict(enabled=True)})
            route = steward.groups(self.hub)["models"]["L2"]
            self.assertFalse(route["enabled"])
            self.assertIsNone(route.get("app_data_dir"))

    def test_workbuddy_checks_help_before_enable_and_can_reprobe_draft(self):
        from memhub.roundtable.adapters import WorkBuddyCliAdapter
        binary = self.root / "fake.exe"
        binary.touch()
        adapter = "memhub.roundtable.adapters"
        with patch("memhub.steward._external", return_value=True), \
                patch.dict(os.environ, WORKBUDDY_HOME=str(self.root), WORKBUDDY_CLI_BIN=str(binary)), \
                patch(adapter + "._execute", return_value=(0, "--print --output-format", "")) as run:
            steward.configure_groups(self.hub, models={"L3": dict(platform="workbuddy", enabled=False)})
            report = steward.probe_model(self.hub, "L3")
            self.assertEqual(report["execution_state"], "disabled")
            self.assertIn("--no-session-persistence", report["execution_reason"])
            with self.assertRaisesRegex(HubError, "--strict-mcp-config"):
                steward.configure_groups(self.hub, models={"L3": dict(enabled=True)})
            self.assertEqual(run.call_args.args[0], [str(binary), "--help"])
            run.return_value = (0, " ".join(WorkBuddyCliAdapter.required), "")
            self.assertEqual(steward.probe_model(self.hub, "L3", refresh=True)["execution_state"], "ok")
            self.assertTrue(steward.configure_groups(self.hub, models={"L3": dict(enabled=True)})["models"]["L3"]["enabled"])

    def test_verified_models_follow_current_account(self):
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True, model="old-model",
                                                             source_identity="old-account")})
        steward._call(self.hub, "L2", "test", lambda _: "done", executor=Runner(remaining=90))
        self.assertEqual(model_catalog.discover(self.hub, "codex")["verified"], ["old-model"])
        steward.configure_groups(self.hub, models={"L2": dict(source_identity="new-account")})
        self.assertEqual(model_catalog.discover(self.hub, "codex")["verified"], [])

    def test_model_discovery_and_quota_keep_redacted_business_reason(self):
        error = HubError("CLI_REVERIFY_REQUIRED", "CLI 已更新，请重新核验 token=synthetic-private")
        with patch("memhub.model_catalog._live", side_effect=error) as live, \
                patch("memhub.model_catalog.test_host", return_value=None), \
                patch.object(type(self.hub.runtime), "isolated", False):
            result = model_catalog.discover(self.hub, "codex", refresh=True)
        live.assert_called_once_with(self.hub, refresh=True)
        self.assertEqual(result["error_details"][0]["code"], "CLI_REVERIFY_REQUIRED")
        self.assertIn("请重新核验", result["errors"][0])
        self.assertNotIn("synthetic-private", result["errors"][0])
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True)})
        with patch.object(Runner, "health", side_effect=error), self.assertRaises(HubError):
            steward._call(self.hub, "L2", "test", lambda _: "sent", executor=Runner())
        reason = steward.groups(self.hub)["models"]["L2"]["reason"]
        self.assertIn("额度查询失败：CLI 已更新", reason)
        self.assertNotIn("synthetic-private", reason)

    def test_dsh_execution_only_verifies_default_model(self):
        route = {"L2": dict(enabled=True, platform="dsh", model="not-sent")}
        with self.assertRaisesRegex(HubError, "默认"):
            steward.configure_groups(self.hub, models=route)
        route["L2"]["model"] = "default"
        steward.configure_groups(self.hub, models=route)
        result = steward._call(self.hub, "L2", "test", lambda _: "done", model="legacy-only",
                               executor=Runner(quota_state="quota_unexposed"))
        self.assertEqual(result, "done")
        self.assertEqual(model_catalog.discover(self.hub, "dsh")["verified"], ["default"])

    def test_bad_activity_sources_defer_both_headless_runners(self):
        projects = self.root / "projects"
        project = projects / "demo"
        project.mkdir(parents=True)
        (project / "bad.jsonl").write_text("{", "utf-8")
        (self.root / "bad.json").write_text("{", "utf-8")
        with patch("memhub.steward._external", return_value=True):
            for platform, path in (("workbuddy", projects), ("dsh", self.root)):
                with self.subTest(platform=platform), patch("memhub.steward._default_path", return_value=path):
                    route = dict(platform=platform, model="", app_data_dir="")
                    runner = steward._executor(self.hub, route)
                    self.assertIsNone(runner.idle_minutes())
                    with patch.object(runner.adapter, "check_execution"):
                        state = steward._health(self.hub, route, runner, steward._DEFAULTS, False)
                    self.assertEqual(state[:2], ("quota_unexposed", "cooldown"))
                    bad_file = project / "bad.jsonl" if platform == "workbuddy" else self.root / "bad.json"
                    bad_file.unlink()
                    self.assertEqual(runner.idle_minutes(), 1440)

    def test_route_switch_and_isolated_probe(self):
        steward.configure_groups(self.hub, models=dict(L2=dict(enabled=True, model="codex-only",
                                                            source_identity="codex-account")))
        routes = steward.configure_groups(self.hub, models=dict(L2=dict(platform="antigravity")))
        self.assertEqual(routes["models"]["L2"]["model"], "")
        self.assertEqual(routes["models"]["L2"]["source_identity"], "antigravity-cli")
        with patch("memhub.model_catalog.cockpit") as cockpit, patch("memhub.steward._Agy") as adapter:
            self.assertEqual(steward.probe_model(self.hub, "L2")["quota_state"], "quota_error")
            cockpit.assert_not_called()
            adapter.assert_not_called()

    def test_dream_resume_only_reviews_flagged_items(self):
        steward.configure_groups(self.hub, models=dict(L2=dict(enabled=True), L3=dict(enabled=True)))
        payload = dict(turns=[dict(event_time="2026-01-01T00:00:00Z", role="user", text="内容")])
        extract = '{"keywords":["一","二","三"],"fact":[{"text":"普通"},{"text":"风险","review":true}]}'
        with patch("memhub.steward.complete", side_effect=[extract, HubError("UNAVAILABLE", "冷却"),
                                                         '[{"text":"已复核"}]']) as calls:
            with self.assertRaises(HubError):
                steward.dream_executor(self.hub)(payload)
            result = steward.dream_executor(self.hub)(payload)
            self.assertEqual(result["fact"][1]["text"], "已复核")
            self.assertEqual(calls.call_count, 3)
            self.assertIn('["kw1", "kw2", "kw3"]', calls.call_args_list[0].args[1])
            self.assertNotIn("普通", calls.call_args.args[1])
            self.assertFalse((self.root / "data/steward/review_pending.json").exists())

    def test_shared_cooldown_and_split_platform(self):
        route = dict(enabled=True, platform="codex", source_identity="account", model="small")
        steward.configure_groups(self.hub, models=dict(L2=route, L3=route | dict(model="large")))
        def execute(level):
            return steward._call(self.hub, level, "test", lambda _: "done", executor=Runner(remaining=90))
        self.assertEqual(execute("L2"), "done")
        with self.assertRaisesRegex(HubError, "同账号"):
            execute("L3")
        self.assertEqual(steward.groups(self.hub)["models"]["L3"]["runtime_state"], "cooldown")
        steward.configure_groups(self.hub, models=dict(L3=dict(platform="antigravity", source_identity="account")))
        self.assertEqual(execute("L3"), "done")
        catalog = model_catalog.discover(self.hub, "codex", custom_id="custom")
        self.assertEqual(catalog["verified"], ["small"])
        self.assertEqual(catalog["custom"], ["custom"])
        self.assertEqual(catalog["default"], "")

    def test_quota_probe_failure_and_unexposed_hard_cap(self):
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True, daily_calls=1)})
        def invoke(**health):
            return steward._call(self.hub, "L2", "test", lambda _: "sent", executor=Runner(**health), manual=True)
        with self.assertRaisesRegex(HubError, "额度查询失败"):
            invoke(quota_state="quota_unexposed")
        self.assertEqual(steward.groups(self.hub)["models"]["L2"]["quota_state"], "quota_error")
        steward.configure_groups(self.hub, models={"L2": dict(platform="antigravity")})
        self.assertEqual(invoke(quota_state="quota_unexposed"), "sent")
        with self.assertRaisesRegex(HubError, "上限"):
            invoke(quota_state="quota_unexposed")
        route = steward.groups(self.hub)["models"]["L2"]
        self.assertTrue(route["enabled"])
        self.assertEqual(route["runtime_state"], "paused_quota")

    def test_human_idle_ignores_subagents_and_machines(self):
        with closing(sqlite3.connect(self.root / "thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_turns(status,started_at,completed_at,source,originator)")
            db.executemany("INSERT INTO thread_turns VALUES(?,?,?,?,?)", [
                ("completed", 100, 400, "desktop", ""),
                ("inProgress", 990, None, "subagent", ""),
                ("completed", 950, 999, "cli", "memobridge-steward")])
        runner = steward._Codex(self.hub, steward._DEFAULTS)
        with patch("memhub.history_sources.default_profile", return_value=self.root), \
                patch("memhub.steward.now", return_value="1970-01-01T00:16:40Z"):
            self.assertEqual(runner.idle_minutes(), 10)

    def test_dsh_dream_tick_batches_until_local_budget_with_cooldown(self):
        from tests.test_archive_m1 import chat
        self.hub.archive.authorize("codex", True)
        self.hub.archive.sync("codex", rows=[chat(str(i)) for i in range(4)], account_sig="a")
        steward.configure_groups(self.hub, builtin={"dreaming": dict(enabled=True)},
                                 models={"L2": dict(enabled=True, platform="dsh", daily_calls=2)})
        reply = '{"keywords":["数据结构","模型回顾","预训练"]}'
        with patch("memhub.steward._external", return_value=True), \
                patch("memhub.steward._default_path", return_value=self.root), \
                patch("memhub.roundtable.adapters.DshCliAdapter.check_execution"), \
                patch("memhub.roundtable.adapters.DshCliAdapter.run_turn") as send:
            send.return_value.raw_text = reply
            self.assertTrue(steward.is_idle(self.hub))
            status = self.hub.steward_tick()["dreaming"]
            self.assertEqual((status["covered"], status["pending"], send.call_count), (2, 2, 2))
            self.assertEqual(steward.groups(self.hub)["models"]["L2"]["runtime_state"], "paused_quota")

    def test_workbuddy_live_route_checks_activity_quota_and_local_fallback(self):
        self.hub.archive.authorize("workbuddy", True)
        projects = self.root / "projects"
        data = projects / "project" / "session.jsonl"
        data.parent.mkdir(parents=True)
        clock = 1800000000
        row = dict(type="message", role="assistant", status="completed", sessionId="session",
                   timestamp=clock-3600,
                   providerData=dict(conversationRequestId="request",
                                     rawUsage=dict(quota=dict(model="model-a", percent=95, reset_at=clock+3600))))
        data.write_text(json.dumps(row), "utf-8")
        with patch("memhub.steward._external", return_value=True), \
                patch("memhub.steward._default_path", return_value=projects), \
                patch("memhub.model_catalog._default_path", return_value=projects), \
                patch("memhub.model_catalog.test_host", return_value=None), \
                patch.object(type(self.hub.runtime), "isolated", False), \
                patch("memhub.roundtable.adapters.WorkBuddyCliAdapter.check_execution"), \
                patch("memhub.steward.time.time", return_value=clock):
            steward.configure_groups(self.hub, models={"L2": dict(enabled=True, platform="workbuddy", model="model-a")})
            self.assertTrue(steward.is_idle(self.hub))
            self.assertEqual(steward.probe_model(self.hub, "L2")["runtime_state"], "paused_quota")
            row.update(role="user", timestamp=clock-1, status="in_progress")
            row["providerData"].pop("rawUsage")
            data.write_text(json.dumps(row), "utf-8")
            self.assertFalse(steward.is_idle(self.hub))
            route = steward.probe_model(self.hub, "L2")
            self.assertEqual((route["runtime_state"], route["quota_state"]), ("ok", "quota_unexposed"))

    def test_dsh_recent_cache_defers_model_calls(self):
        cache = self.root / "session.json"
        cache.write_text('{"identity":{},"rows":{}}', "utf-8")
        clock = 1800000000
        with patch("memhub.steward._external", return_value=True), \
                patch("memhub.steward._default_path", return_value=self.root), \
                patch("memhub.roundtable.adapters.DshCliAdapter.check_execution"), \
                patch("memhub.steward.time.time", return_value=clock):
            steward.configure_groups(self.hub, models={"L2": dict(enabled=True, platform="dsh")})
            os.utime(cache, (clock - 60, clock - 60))
            self.assertFalse(steward.is_idle(self.hub))
            os.utime(cache, (clock - 3600, clock - 3600))
            self.assertTrue(steward.is_idle(self.hub))
        with patch("memhub.steward._external", return_value=True), \
                patch("memhub.steward._default_path", side_effect=PermissionError), \
                patch("memhub.roundtable.adapters.DshCliAdapter.check_execution"):
            self.assertFalse(steward.is_idle(self.hub))
            self.assertEqual(steward.probe_model(self.hub, "L2")["quota_state"], "quota_unexposed")

    def test_observed_and_live_evidence_separate(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        with archive._write() as db:
            db.execute("""INSERT INTO conversations(cid,platform,surface,external_id,account_sig,
                origin_kind,title_raw,title_display,created_at,updated_at,status,content_hash,model_observed,meta_json)
                VALUES('cid','codex','cli','id','account','user','t','t','1','2','active','hash','seen','{}')""")
        with patch("memhub.model_catalog._live", return_value=["realtime"]), \
                patch("memhub.model_catalog.test_host", return_value=None), \
                patch.object(type(self.hub.runtime), "isolated", False, create=True):
            result = model_catalog.discover(self.hub, "codex")
        self.assertEqual(result["observed"], ["seen"])
        self.assertEqual(result["discovered"], ["realtime"])
        self.assertFalse(result["verified"])
