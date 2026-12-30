"""核心模式下仍可读取本机授权宿主的元数据。"""
from contextlib import closing
import json
import sqlite3
import sys
from unittest.mock import patch

from memhub import model_catalog, steward
from tests.common import HubCase


class CoreHostReaderTests(HubCase):
    def setUp(self):
        super().setUp()
        absent = {name: None for name in sys.modules if name.startswith("addons.pet.")}
        absent["addons.pet"] = None
        self.enterContext(patch.dict(sys.modules, absent))
        self.enterContext(patch("memhub.history_sources.default_profile", return_value=self.root))

    def test_antigravity_activity_without_pet(self):
        folder = self.root / ".gemini" / "antigravity"
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(folder / "conversation_summaries.db")) as db, db:
            db.execute("CREATE TABLE conversation_summaries(not_fully_idle, last_user_input_time, "
                       "nesting_depth, parent_conversation_id)")
            db.execute("INSERT INTO conversation_summaries VALUES(1, 100, 0, NULL)")
        self.assertEqual(steward._agy_idle(self.hub, {"app_data_dir": folder.name}), 0)

    def test_codex_quota_without_pet(self):
        with patch("memhub.history_sources.open_source") as source:
            source.return_value.__enter__.return_value.rate_limits.return_value = {
                "rateLimits": {"primary": {"usedPercent": 12}, "secondary": {"usedPercent": 55}}}
            result = model_catalog.codex_quota(self.hub, self.root / "codex.exe")
        self.assertEqual(result, {"remaining": 45})

    def test_workbuddy_request_without_pet(self):
        projects = self.root / "projects"
        folder = projects / "local"
        folder.mkdir(parents=True)
        row = dict(type="message", role="user", sessionId="s", timestamp=1000,
                   providerData=dict(conversationRequestId="r"))
        (folder / "work.jsonl").write_text(json.dumps(row), encoding="utf-8")
        with patch("memhub.steward._default_path", return_value=projects), \
                patch("memhub.steward.time.time", return_value=1001):
            self.assertEqual(steward._WorkBuddy(self.hub, {"model": "auto"}).idle_minutes(), 0)
        self.assertFalse((self.root / "data/pet").exists())
