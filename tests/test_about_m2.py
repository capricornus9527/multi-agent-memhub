from memhub.about_me import build_about_me
from memhub.briefing import build_brief
from memhub.dreaming import Dreaming
from tests.common import HubCase
from tests.test_archive_m1 import chat


class AboutMeTests(HubCase):
    def test_on_demand_cache_correction_and_no_feedback(self):
        entry = self.hub.record("global", "preference", "阅读习惯", "习惯早上阅读",
                                slot="profile.reading", sync=False)
        path = self.root / "data/steward/about_me_cache.json"
        self.assertFalse(path.exists())
        calls = []

        def polish(section):
            calls.append(section)
            return "润色专用词" + section["paragraph"]

        first = build_about_me(self.hub, executor=polish)
        self.assertEqual(first["sections"][0]["sources"], [{"mid": entry["mid"]}])
        self.assertTrue(path.exists())
        self.assertEqual(first, build_about_me(self.hub, executor=polish))
        self.assertEqual(len(calls), 1)
        self.assertNotIn("润色专用词", str(self.hub.recall("global")))
        self.assertNotIn("润色专用词", str(build_brief(self.hub, "global")))
        self.assertFalse(self.hub.archive.path.exists())
        self.hub.supersede(entry["mid"], expected_vuid=entry["vuid"], body="改为傍晚阅读", sync=False)
        second = build_about_me(self.hub)
        self.assertNotEqual(first["source_rev"], second["source_rev"])
        self.assertIn("傍晚阅读", str(second))
        self.assertNotIn("早上阅读", str(second))
        with self.hub.db.read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM version").fetchone()[0], 2)

    def test_origin_grant_and_tombstones(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("ok"), chat("bot", origin_kind="machine")], account_sig="a")
        with archive._read() as db:
            cid = dict(db.execute("SELECT external_id,cid FROM conversations"))
        for key, body in (("ok", "喜欢烹饪"), ("bot", "机器巡查")):
            self.hub.record("global", "fact", key, body, sync=False,
                            evidence=[dict(kind="conversation", ref=cid[key])])
        summary = build_about_me(self.hub)
        self.assertNotIn("机器巡查", str(summary))
        self.assertEqual(summary["sections"][0]["sources"][0]["cid"], cid["ok"])
        archive.authorize("codex", False)
        self.assertFalse(build_about_me(self.hub)["sections"])
        archive.authorize("codex", True)
        archive.record_tombstone("hidden_session", cid["ok"])
        self.assertFalse(build_about_me(self.hub)["sections"])

    def test_personal_dream_is_read_only(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("ok")], account_sig="a")
        dream = Dreaming(self.hub, lambda payload: dict(keywords=["部署", "发布", "上线"],
                         decision=[dict(slot="deploy", text="部署 archiveIndex")]))
        dream.backfill()
        before = dream.current(None)
        summary = build_about_me(self.hub)
        self.assertEqual(summary["sections"][0]["sources"], [dict(cid=before[0]["cid"])])
        self.assertEqual(before, dream.current(None))
        archive.record_tombstone("retracted_belief", "deploy")
        self.assertFalse(build_about_me(self.hub)["sections"])

    def test_retracted_version_private_and_model_failure(self):
        old = self.hub.record("global", "fact", "兴趣", "喜欢画画", visibility="private", sync=False)
        self.hub.record("global", "fact", "语言", "学习中文", sync=False)
        calls = []

        def failed(section):
            calls.append(section)
            raise TimeoutError

        result = build_about_me(self.hub, executor=failed)
        self.assertIn("喜欢画画", str(result))
        self.assertNotIn("喜欢画画", str(calls))
        self.assertIn("学习中文", str(result))
        self.hub.archive.record_tombstone("retracted_belief", old["mid"], old["vuid"])
        self.assertNotIn("喜欢画画", str(build_about_me(self.hub)))
