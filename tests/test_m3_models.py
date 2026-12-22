from contextlib import closing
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
