"""场景 6。模拟宿主，禁止启动日常客户端。"""
from datetime import datetime

from memhub.models import HubError
from memhub.title_patrol import TitlePatrol
from tests.common import HubCase
from tests.test_archive_m1 import chat


class TitleTests(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.at = datetime.fromisoformat("2026-12-21T01:00:00Z")
        self.calls = []
        self.models = []

        def summarize(payload):
            self.models.append(payload)
            return "2026.12.21图学习实验"

        self.patrol = TitlePatrol(self.hub, executor=summarize,
                                  rpc=lambda *args: self.calls.append(args))

    def load(self, platform, title, messages, updated="2026-12-21T00:00:00Z"):
        self.archive.authorize(platform, True)
        self.archive.sync(platform, rows=[chat(
            "thread-id", title, created_at="2025-01-01T17:00:00Z", updated_at=updated,
            turns=[dict(role="user", text=t, created_at=updated) for t in messages])], account_sig="test")
        return self.archive.recent_chats()["items"][0]["cid"]

    def test_drift_lock_and_undo(self):
        cid = self.load("codex", "我的安装笔记", ["安装软件", "实验选题", "讨论图卷积网络"])
        self.patrol.set_locked(cid)
        self.assertEqual(self.patrol.run(at=self.at)["changes"], [])
        self.assertFalse(self.models)
        self.patrol.set_locked(cid, False)
        expected = "2025.1.2图学习实验"
        self.assertEqual(self.patrol.run(at=self.at)["changes"][0]["title"], expected)
        self.assertEqual(self.calls, [("thread/name/set", dict(threadId="thread-id", name=expected))])
        self.assertEqual(self.archive.conversation_search("图学习")["items"][0]["cid"], cid)
        self.assertEqual(self.patrol.undo(cid)["title"], "我的安装笔记")
        self.assertEqual(self.calls[-1][1]["name"], "我的安装笔记")
        self.assertFalse(self.patrol.run(at=self.at)["changes"])
        self.assertEqual([x["action"] for x in self.patrol.history(cid)], ["normalize", "undo"])

    def test_old_local_only(self):
        cid = self.load("workbuddy", "  2024.01.01  问题\ufffd\x01  ", ["测试"], "2025-01-02T00:00:00Z")
        self.patrol.run(at=self.at)
        self.assertEqual(self.patrol.history(cid)[0]["writeback"], "local_only")
        self.assertEqual(self.archive.recent_chats()["items"][0]["title"], "2025.1.2问题")
        self.assertFalse(self.calls or self.models)

    def test_codex_writeback_uses_activity_window(self):
        self.archive.authorize("codex", True)
        dates = {"old": "2026-12-20T23:59:59Z", "recent": "2026-12-21T00:00:00Z",
                 "future": "2026-12-21T01:00:01Z"}
        self.archive.sync("codex", rows=[
            chat(key, "训练记录", created_at="2026-12-20T12:00:00Z", updated_at=stamp,
                 turns=[dict(role="user", text="训练记录", created_at=stamp)])
            for key, stamp in dates.items()], account_sig="test")
        rows = {r["external_id"]: r["cid"] for r in self.archive.recent_chats()["items"]}
        changes = {r["cid"]: r["writeback"] for r in self.patrol.run(hours=1, at=self.at)["changes"]}
        self.assertEqual(changes, {rows["old"]: "local_only", rows["recent"]: "synced",
                                   rows["future"]: "local_only"})
        self.assertEqual(self.patrol.undo(rows["old"])["writeback"], "local_only")
        self.assertEqual(self.calls, [("thread/name/set", dict(threadId="recent", name="2026.12.20训练记录"))])

    def test_rpc_failure(self):
        cid = self.load("codex", "继续", ["图学习怎么做"])
        def offline(*args):
            raise HubError("CLI_ERROR", "标题服务离线 token=synthetic-private")

        self.patrol.rpc = offline
        self.patrol.run(at=self.at)
        self.assertEqual(len(self.models), 1)
        self.assertEqual(self.patrol.history(cid)[0]["writeback"], "local_only:标题服务离线 [已脱敏:密钥]")
        self.assertEqual(self.archive.recent_chats()["items"][0]["title"], "2025.1.2图学习实验")

    def test_missing_creation_is_not_update_time(self):
        self.archive.authorize("codex", True)
        row = chat("missing", "继续", created_at=None, updated_at=self.at.timestamp(),
                   turns=[dict(role="user", text="图学习")])
        self.archive.sync("codex", rows=[row], account_sig="test")
        self.assertFalse(self.patrol.run(at=self.at)["changes"])
        self.assertFalse(self.calls or self.models)

    def test_local_title_survives_incremental_sync(self):
        self.load("workbuddy", "继续", ["讨论图学习"])
        self.patrol.run(at=self.at)
        self.load("workbuddy", "继续", ["讨论图学习", "补充实验"])
        self.assertEqual(self.archive.recent_chats()["items"][0]["title"], "2025.1.2图学习实验")
