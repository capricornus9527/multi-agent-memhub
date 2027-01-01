from contextlib import closing
import json
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

from memhub import model_catalog, steward
from memhub.dreaming import Dreaming
from memhub.models import HubError
from tests.common import HubCase
from tests.test_archive_m1 import chat


class Runner:
    headless = True

    def __init__(self, **info):
        self.info = info

    def health(self):
        return self.info | dict(idle_minutes=60)


class ModelGroups(HubCase):
    def test_dream_retries_then_falls_back_and_keeps_processing(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("older", updated_at=1720000000),
                                    chat("newer", updated_at=1730000000)], account_sig="a")
        steward.configure_groups(self.hub, models={
            "L2": dict(enabled=True), "L3": dict(enabled=True, platform="antigravity")})
        light, strong = Runner(remaining=90), Runner(quota_state="quota_unexposed")
        reply = SimpleNamespace(raw_text='说明\n```json\n{"format_version":2,"keywords":["一","二","三"],'
                                '"decision":[{"seq":1,"text":"部署 archiveIndex","slot":null,"event_time":"格式偏差"}]}\n```\n完成')
        light.adapter = Mock()
        strong.adapter = Mock()
        light.adapter.run_turn.side_effect = [HubError("CLI_ERROR", "宿主拒绝请求"),
                                              SimpleNamespace(raw_text="无 JSON"), reply]
        strong.adapter.run_turn.return_value = reply
        with patch("memhub.steward._executor", side_effect=lambda _, route:
                   light if route["platform"] == "codex" else strong):
            state = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        self.assertEqual((state["covered"], state["pending"], state["failed"]), (2, 0, 0))
        self.assertEqual((light.adapter.run_turn.call_count, strong.adapter.run_turn.call_count), (3, 1))
        self.assertEqual(Dreaming(self.hub).current(None)[0]["text"], "部署 archiveIndex")

    def test_dream_retry_and_fallback_respect_account_hard_caps(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("blocked")], account_sig="a")
        steward.configure_groups(self.hub, models={
            "L2": dict(enabled=True, daily_calls=1),
            "L3": dict(enabled=True, platform="antigravity", daily_calls=1)})
        light, strong = Runner(remaining=90), Runner(quota_state="quota_unexposed")
        light.adapter = Mock()
        light.adapter.run_turn.side_effect = HubError("CLI_ERROR", "提取失败")
        strong.adapter = Mock()
        steward._call(self.hub, "L3", "已耗尽调用", lambda _: True, executor=strong)
        with (patch("memhub.steward._executor", side_effect=lambda _, route:
                    light if route["platform"] == "codex" else strong),
              patch("memhub.steward.time.time", return_value=steward.time.time() + 3600)):
            state = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        self.assertEqual((state["failed"], state["pending"]), (1, 0))
        light.adapter.run_turn.assert_called_once()
        strong.adapter.run_turn.assert_not_called()
        models = steward.groups(self.hub)["models"]
        self.assertEqual([models[level]["runtime_state"] for level in ("L2", "L3")], ["paused_quota"] * 2)

    def test_dream_does_not_fall_back_to_the_same_platform(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("same-platform")], account_sig="a")
        steward.configure_groups(self.hub, models={
            "L2": dict(enabled=True), "L3": dict(enabled=True, model="different-model")})
        runner = Runner(remaining=90)
        runner.adapter = Mock()
        runner.adapter.run_turn.side_effect = [
            SimpleNamespace(raw_text='[{"keywords":["一","二","三"]}]'),
            SimpleNamespace(raw_text='说明 {"outer":{"keywords":["一","二","三"]},} 完成')]
        with patch("memhub.steward._executor", return_value=runner):
            state = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        self.assertEqual((state["covered"], state["failed"]), (0, 1))
        self.assertEqual([call.kwargs["effort"] for call in runner.adapter.run_turn.call_args_list], ["fast", "fast"])

    def test_dream_retry_rechecks_history_authorization(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("revoke")], account_sig="a")
        steward.configure_groups(self.hub, models={
            "L2": dict(enabled=True), "L3": dict(enabled=True, platform="antigravity")})
        runner = Runner(remaining=90)
        runner.adapter = Mock()

        def revoke(**_):
            archive.authorize("codex", False)
            raise HubError("CLI_ERROR", "合成错误")

        runner.adapter.run_turn.side_effect = revoke
        with patch("memhub.steward._executor", return_value=runner):
            state = Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()
        runner.adapter.run_turn.assert_called_once()
        self.assertEqual((state["covered"], state["pending"], state["failed"]), (0, 0, 0))

    def test_model_error_state_respects_switch(self):
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True)})

        def fail(_):
            raise HubError("CLI_ERROR", "运行失败")

        with self.assertRaisesRegex(HubError, "运行失败"):
            steward._call(self.hub, "L2", "test", fail,
                          executor=Runner(remaining=90))
        self.assertEqual(steward.groups(self.hub)["models"]["L2"]["runtime_state"], "error")
        steward.configure_groups(self.hub, models={"L2": dict(enabled=False)})
        self.assertEqual(steward.groups(self.hub)["models"]["L2"]["runtime_state"], "disabled")

    def test_quota_timeout_and_invalid_balance_are_distinct(self):
        steward.configure_groups(self.hub, models={"L2": dict(enabled=True)})
        runner = Runner()
        with patch("memhub.steward._executor", return_value=runner), patch.object(
                runner, "health", side_effect=[HubError("TIMEOUT", "等待宿主响应"),
                                              {"remaining": "invalid"}, {"remaining": 2}]):
            reports = [steward.probe_model(self.hub, "L2") for _ in range(3)]
        timeout, invalid, limited = reports
        self.assertIn("查询超时（RPC 超时）", timeout["reason"])
        self.assertNotIn("余额字段", timeout["reason"])
        self.assertIn("余额字段无效", invalid["reason"])
        self.assertNotIn("超时", invalid["reason"])
        self.assertEqual(limited["runtime_state"], "paused_quota")
        self.assertIn("当前剩余 2%", limited["reason"])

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
            self.assertEqual((report["execution_state"], report["runtime_state"]), ("error", "disabled"))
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

    def test_bad_activity_sources_use_local_limits_for_both_headless_runners(self):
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
                    self.assertEqual(state[:2], ("quota_unexposed", "ok"))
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
        self.hub.archive.authorize("codex", True)
        turns = [dict(role="user", text=text, created_at=1700000000+i)
                 for i, text in enumerate(("普通", "风险"))]
        self.hub.archive.sync("codex", rows=[chat("resume", turns=turns)], account_sig="a")
        extract = dict(format_version=2, keywords=["一", "二", "三"], fact=[
            dict(seq=1, text="普通"), dict(seq=2, text="风险", review=True, slot="risk-label")])
        review = dict(format_version=2, supported_claims=[dict(seq=2, text="风险")],
                      contradictions=[], unknowns=[], source_ranges=[2])
        runner = Runner(remaining=90)
        runner.adapter = Mock()
        calls = runner.adapter.run_turn
        calls.side_effect = [SimpleNamespace(raw_text=json.dumps(r)) for r in (extract, review)]
        dream = Dreaming(self.hub, steward.dream_executor(self.hub))
        with patch("memhub.steward._executor", return_value=runner):
            self.assertEqual(dream.backfill()["pending"], 1)
            # 复核与提取同平台，请求仍须等待账号冷却。
            self.assertEqual(calls.call_count, 1)
            with patch("memhub.steward.time.time", return_value=steward.time.time() + 3600):
                self.assertEqual(Dreaming(self.hub, steward.dream_executor(self.hub)).backfill()["covered"], 1)
            self.assertCountEqual([x["text"] for x in dream.current(None)], ["普通", "风险"])
            self.assertEqual(calls.call_count, 2)
            self.assertIn('["kw1", "kw2", "kw3"]', calls.call_args_list[0].kwargs["prompt"])
            self.assertIn('"role":"user"', calls.call_args.kwargs["prompt"])
            self.assertNotIn("risk-label", calls.call_args.kwargs["prompt"])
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
        steward.configure_groups(self.hub, builtin={"dreaming": dict(enabled=True), "timeline": dict(enabled=False)},
                                 models={"L2": dict(enabled=True, platform="dsh", daily_calls=2)})
        reply = '{"format_version":2,"keywords":["数据结构","模型回顾","预训练"]}'
        with patch("memhub.steward._external", return_value=True), \
                patch("memhub.steward._default_path", return_value=self.root), \
                patch("memhub.roundtable.adapters.DshCliAdapter.discover_binary", return_value="mock"), \
                patch("memhub.roundtable.adapters.DshCliAdapter._probe", return_value=dict(ok=True)), \
                patch("memhub.roundtable.adapters._execute", return_value=(0, reply, "")) as send:
            self.assertTrue(steward.is_idle(self.hub))
            status = self.hub.steward_tick()["dreaming"]
            self.assertEqual((status["covered"], status["pending"], send.call_count), (2, 2, 2))
            self.assertEqual(status["sent_turns"], 2)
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
            self.assertTrue(steward.is_idle(self.hub))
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
