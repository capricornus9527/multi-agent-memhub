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

    def test_retitle_preserves_sources_and_drops_old_local_keywords(self):
        from memhub.dreaming import Dreaming

        cid = self.load("codex", "oldTopic", ["ＳＱＬ 语句", "实验选题", "讨论图卷积网络"])
        self.patrol.run(at=self.at)
        self.assertFalse(self.archive.conversation_search("oldTopic")["items"])
        self.assertEqual(self.archive.conversation_search("图学习")["items"][0]["match_source"], "title")
        Dreaming(self.hub, lambda _: dict(keywords=["量子桥", "光谱仪", "粒子束"])).backfill()

        def matches():
            return [self.archive.conversation_search(q)["items"][0]["match_source"]
                    for q in ("SQL", "量子桥")]

        self.assertEqual(matches(), ["raw", "generated"])
        self.patrol.undo(cid)
        self.assertEqual(matches(), ["raw", "generated"])
        self.assertFalse(self.archive.conversation_search("图学习")["items"])
        self.assertEqual(self.archive.verify_indexes()["different"], 0)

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

    def test_queued_undo_cancels_but_synced_undo_queues_restore(self):
        cid = self.load("antigravity", "原题", ["记录"])
        change, = self.patrol.run(at=self.at)["changes"]
        self.assertEqual(change["writeback"], "queued_host")
        job, = self.patrol.pending_writebacks()
        self.assertEqual(job, dict(cid=cid, hid=self.patrol.history(cid)[0]["id"], platform="antigravity", surface="desktop",
                                   conversation_id="thread-id", previous="原题", title="2025.1.2原题",
                                   action="normalize", changed_at=self.patrol.history(cid)[0]["changed_at"]))
        self.assertEqual(self.patrol.pending_writebacks("codex"), [])
        self.assertEqual(self.patrol.undo(cid)["writeback"], "local_only")
        self.assertEqual(self.archive.recent_chats()["items"][0]["title"], "原题")
        self.assertEqual(self.patrol.history(cid)[0]["writeback"], "cancelled")
        self.assertFalse(self.patrol.pending_writebacks())
        with self.assertRaises(HubError):
            self.patrol.ack_writeback(cid, job["hid"])

        self.load("antigravity", "原题", ["记录", "原题"])
        self.patrol.run(at=self.at)
        latest, = self.patrol.pending_writebacks()
        self.assertEqual(self.patrol.ack_writeback(cid, latest["hid"])["writeback"], "synced")
        self.assertEqual(self.patrol.ack_writeback(cid, latest["hid"], "skipped")["writeback"], "synced")
        self.assertFalse(self.patrol.pending_writebacks())
        self.assertEqual(self.patrol.undo(cid)["writeback"], "queued_host")
        restore, = self.patrol.pending_writebacks()
        self.assertEqual((restore["action"], restore["title"]), ("undo", "原题"))
        with self.assertRaises(TypeError):
            self.patrol.ack_writeback(cid)
        for hid in (None, 0, True, -1):
            with self.assertRaises(HubError):
                self.patrol.ack_writeback(cid, hid)
        self.assertEqual(self.patrol.ack_writeback(cid, restore["hid"], "skipped")["writeback"], "local_only:skipped")
        self.assertFalse(self.patrol.pending_writebacks())
        self.assertFalse(self.calls)

    def test_delayed_capture_preserves_undo_and_confirms_host_result(self):
        cid = self.load("antigravity", "原题", ["记录"])
        self.patrol.run(at=self.at)
        job, = self.patrol.pending_writebacks()
        self.patrol.ack_writeback(cid, job["hid"])
        self.patrol.undo(cid)
        self.load("antigravity", "2025.1.2原题", ["记录"])
        self.assertEqual(self.archive.recent_chats()["items"][0]["title"], "原题")
        restore, = self.patrol.pending_writebacks()
        self.assertEqual((restore["previous"], restore["title"], restore["action"]),
                         ("2025.1.2原题", "原题", "undo"))
        self.load("antigravity", "原题", ["记录"])
        self.assertEqual(self.patrol.history(cid)[-1]["writeback"], "synced")
        self.assertFalse(self.patrol.pending_writebacks())

    def test_unacknowledged_chain_undo_uses_host_baseline(self):
        cid = self.load("antigravity", "原题", ["记录"])
        self.patrol.run(at=self.at)
        self.load("antigravity", "原题", ["记录", "改聊实验"])
        self.patrol.run(at=self.at)
        latest, = self.patrol.pending_writebacks()
        self.assertEqual((latest["previous"], latest["title"]), ("原题", "2025.1.2图学习实验"))
        self.assertEqual(self.patrol.undo(cid)["title"], "原题")
        self.assertEqual(self.archive.recent_chats()["items"][0]["title"], "原题")
        self.assertFalse(self.patrol.pending_writebacks())

    def test_newest_only_and_redacted_failure(self):
        cid = self.load("antigravity", "原题", ["记录"])
        self.patrol.run(at=self.at)
        first, = self.patrol.pending_writebacks()
        self.load("antigravity", "原题", ["记录", "改聊实验"])
        self.patrol.run(at=self.at)
        second, = self.patrol.pending_writebacks()
        self.assertGreater(second["hid"], first["hid"])
        self.assertEqual(self.patrol.history(cid)[0]["writeback"], "superseded")
        with self.assertRaises(HubError):
            self.patrol.ack_writeback(cid, first["hid"])
        self.assertEqual(self.patrol.pending_writebacks(), [second])
        reason = "\0离\x1b线\x7f\x9f\u202e\u2066   Bearer\nsynthetic-private\r\n  重试"
        result = self.patrol.ack_writeback(cid, second["hid"], "failed", reason)
        self.assertEqual(result["writeback"], "local_only:failed:离线 [已脱敏:密钥] 重试")
        self.assertNotIn("synthetic-private", str(self.patrol.history(cid)))
        self.assertEqual(self.patrol.undo(cid)["writeback"], "local_only")
        self.assertFalse(self.patrol.pending_writebacks())

    def test_pending_requires_live_grant_and_unchanged_conversation(self):
        cid = self.load("antigravity", "原题", ["记录"])
        self.patrol.run(at=self.at)
        job, = self.patrol.pending_writebacks()
        def denied():
            self.assertFalse(self.patrol.pending_writebacks())
            with self.assertRaises(HubError):
                self.patrol.ack_writeback(cid, job["hid"])

        self.archive.authorize("antigravity", False)
        denied()
        self.archive.authorize("antigravity", True)
        denied()
        self.load("antigravity", "手动改名", ["记录"])
        self.assertEqual(self.archive.recent_chats()["items"][0]["title"], "手动改名")
        self.assertEqual(self.patrol.history(cid)[-1]["writeback"], "cancelled")
        denied()
        self.patrol.run(at=self.at)
        job, = self.patrol.pending_writebacks()
        self.archive.record_tombstone("hidden_session", cid)
        denied()

    def test_failed_reason_cannot_spoof_skip(self):
        cid = self.load("antigravity", "原题", ["记录"])
        self.patrol.run(at=self.at)
        job, = self.patrol.pending_writebacks()
        self.patrol.ack_writeback(cid, job["hid"], status="failed", reason="skipped")
        self.assertEqual(self.patrol.history(cid)[0]["writeback"], "local_only:failed:skipped")

    def test_rpc_failure(self):
        cid = self.load("codex", "继续", ["图学习怎么做"])
        def offline(*args):
            self.calls.append(args)
            raise HubError("CLI_ERROR", "标题服务离线 token=synthetic-private")

        self.patrol.rpc = offline
        self.patrol.run(at=self.at)
        self.assertEqual(len(self.models), 1)
        self.assertEqual(self.patrol.history(cid)[0]["writeback"], "local_only:failed:标题服务离线 [已脱敏:密钥]")
        self.assertEqual(self.archive.recent_chats()["items"][0]["title"], "2025.1.2图学习实验")

        self.assertEqual(self.patrol.undo(cid)["writeback"], "local_only")
        self.assertEqual(len(self.calls), 1)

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
