"""标题写回的隔离 HTTP、DOM 与真实 stdio 权限边界。"""
from datetime import datetime
import json
from unittest.mock import patch

from memhub import external_agent, platforms
from memhub.models import HubError
from memhub.title_patrol import TitlePatrol
from tests.test_archive_m1 import chat
from tests.test_mcp import PipePeer, arguments, frame
from tests.test_wave6_cockpit import cockpit_script
from tests.test_web_and_platforms import WebCase


ACK = "title_writeback_ack"
QUEUE = "pending_title_writebacks"


class WritebackTests(WebCase):
    def queue(self, count=1):
        self.hub.archive.authorize("antigravity", True)
        self.hub.archive.sync("antigravity", account_sig="test", rows=[
            chat(f"host-id-{i}", f"合成标题{i}", updated_at="2026-12-26T00:00:00Z") for i in range(count)])
        patrol = TitlePatrol(self.hub)
        patrol.run(at=datetime.fromisoformat("2026-12-26T01:00:00Z"))
        return patrol

    def test_history_lock_and_undo(self):
        self.start()
        patrol = self.queue(2)
        first, second = patrol.pending_writebacks()

        def history(job):
            return self.api("/api/steward?action=title_history&cid=" + job["cid"])

        def change(job, action, **args):
            return self.api("/api/steward", dict(action=action, cid=job["cid"], confirm=True, **args))

        self.assertEqual(history(first)["items"][0]["writeback"], "queued_host")
        change(first, "title_lock", locked=True)
        self.assertTrue(history(first)["locked"])
        self.assertEqual(history(first)["items"][0]["writeback"], "cancelled")
        change(first, "title_lock", locked=False)
        self.assertEqual(patrol.pending_writebacks(), [second])
        self.assertFalse(patrol.ack_writeback(first["cid"], first["hid"])["updated"])
        change(first, "title_undo", expected_hid=first["hid"])
        self.assertEqual(history(first)["items"][0]["writeback"], "local_only")
        patrol.ack_writeback(second["cid"], second["hid"])
        self.assertEqual(history(second)["items"][0]["writeback"], "synced")
        change(second, "title_undo", expected_hid=second["hid"])
        data = history(second)
        self.assertFalse(data["can_undo"])
        self.assertEqual(data["title"], second["previous"])
        job, = patrol.pending_writebacks()
        self.assertEqual(job["action"], "undo")
        self.assertEqual(data["items"][0]["id"], job["hid"])

    def test_stale_title_history_rejects_undo(self):
        self.start()
        patrol = self.queue()
        job, = patrol.pending_writebacks()
        latest = self.api("/api/steward?action=title_history&cid=" + job["cid"])["items"][0]
        body = dict(action="title_undo", cid=job["cid"], confirm=True, expected_hid=latest["id"])
        self.api("/api/steward", dict(body, expected_hid=None), status=400)
        self.api("/api/steward", body)
        error = self.api("/api/steward", body, status=409)
        self.assertEqual(error["code"], "VERSION_CONFLICT")
        self.assertEqual([r["action"] for r in patrol.history(job["cid"])], ["normalize", "undo"])

    def test_title_status_text(self):
        result = cockpit_script("""
            const result = {};
            v3Query = async () => ({items:['queued_host','synced','local_only','local_only:skipped',
                'cancelled','superseded','local_only:旧原因','local_only:failed:skipped']
                .map((writeback, i) => ({id:51-i, previous:'旧', title:'新', writeback}))});
            confirmAction = (_label, _title, callback) => callback();
            v3Post = async (_url, action, params) => { result.post = [action, params]; };
            (async () => {
                const history = el('div');
                await showTitleHistory({cid:'one'}, history, () => {});
                result.labels = nodeText(history);
                await history.children.find(child => nodeText(child) === '撤回改名').onclick();
            })();
        """)
        self.assertEqual(result["post"], ["title_undo", dict(cid="one", expected_hid=51)])
        for label in ("待宿主顺手写回", "已同步至宿主", "仅本地生效", "已跳过", "已取消", "已被后续改名取代",
                      "仅本地生效，旧原因", "写回失败：skipped"):
            self.assertIn(label, result["labels"])

    def test_trusted_meta_and_receipts(self):
        host = PipePeer(self, "trusted-title", agent="antigravity")
        self.assertIn(ACK, host.initialize())
        self.assertNotIn(QUEUE, host.call(3, "memory_meta", detail="compact", scope="global"))
        self.assertFalse(self.hub.archive.path.exists())
        self.hub.archive.authorize("antigravity", True)
        self.hub.archive.sync("antigravity", rows=[chat("no-history")], account_sig="test")
        cid = self.hub.archive.recent_chats()["items"][0]["cid"]
        self.assertNotIn(QUEUE, host.call(12, "memory_meta"))
        host.rejected(13, ACK, dict(cid=cid, hid=1, status="synced"), "VERSION_CONFLICT")
        with self.hub.archive._read() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='title_history'").fetchone())
        patrol = self.queue(6)
        jobs = patrol.pending_writebacks()
        self.assertEqual(len(jobs), 6)
        for i, detail in enumerate(("compact", "full"), 4):
            data = host.call(i, "memory_meta", detail=detail, scope="global")
            self.assertEqual(data[QUEUE], jobs[:5])
            self.assertIn(ACK, data["title_writeback_hint"])
        self.assertNotIn(QUEUE, host.call(6, "memory_meta", detail="compact", scope="global", mode="independent"))
        job = jobs[0]
        args = dict(cid=job["cid"], hid=job["hid"])
        host.rejected(7, ACK, dict(cid=job["cid"], status="synced"))
        host.rejected(8, ACK, dict(args, hid=jobs[1]["hid"], status="synced"), "VERSION_CONFLICT")
        self.assertEqual(host.call(9, ACK, **args, status="synced")["writeback"], "synced")
        self.assertFalse(host.call(10, ACK, **args, status="skipped")["updated"])
        self.assertEqual(host.call(11, "memory_meta")[QUEUE], jobs[1:])

    def peer(self, agent, *flags):
        args = [*arguments(self.root), "--agent", agent, *flags]
        with patch("tests.test_mcp.arguments", return_value=args):
            peer = PipePeer(self, agent + "-title-" + str(len(flags)))
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo=dict(name="isolated", version="1")))
        peer.receive(1)
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        return peer, {tool["name"] for tool in peer.receive(2)["tools"]}

    def test_platform_identity_and_legacy_collision(self):
        patrol = self.queue()
        job, = patrol.pending_writebacks()
        card = platforms.save_platform(dict(id="other", name="其他宿主", agent="Antigravity"), root=self.root)
        config, = json.loads(card["previews"]["mcp_json"])["mcpServers"].values()
        self.assertNotIn("--host-platform", config["args"])
        self.assertNotIn("--host-surface", config["args"])
        for flags in ([], ["--host-platform", "codex"]):
            peer, names = self.peer("antigravity", *flags)
            self.assertNotIn(ACK, names)
            self.assertNotIn(QUEUE, peer.call(3, "memory_meta"))
            peer.rejected(4, ACK, dict(cid=job["cid"], hid=job["hid"], status="synced"), "UNKNOWN_TOOL")
            peer.close()
        self.assertEqual(patrol.history(job["cid"])[0]["writeback"], "queued_host")

    def test_two_surfaces_require_explicit_binding(self):
        patrol = self.queue()
        desktop, = patrol.pending_writebacks()
        self.hub.archive.sync("antigravity", "cli", account_sig="different-account", rows=[
            chat("host-id-0", "命令行标题", updated_at="2026-12-26T00:00:00Z")])
        patrol.run(at=datetime.fromisoformat("2026-12-26T01:00:00Z"))
        self.assertEqual(patrol.pending_writebacks(), [])
        with self.assertRaisesRegex(HubError, "--host-surface") as blocked:
            patrol.ack_writeback(desktop["cid"], desktop["hid"])
        self.assertEqual(blocked.exception.code, "FORBIDDEN")
        cli, = patrol.pending_writebacks(surface="cli")
        self.assertNotEqual(cli["cid"], desktop["cid"])
        legacy, _ = self.peer("antigravity")
        self.assertNotIn(QUEUE, legacy.call(3, "memory_meta"))
        legacy.rejected(4, ACK, dict(cid=cli["cid"], hid=cli["hid"], status="synced"), "FORBIDDEN")
        legacy.close()
        for surface, title, other in (("desktop", "合成标题0", cli), ("cli", "命令行标题", desktop)):
            peer, names = self.peer("custom-actor", "--host-platform", "antigravity", "--host-surface", surface)
            self.assertIn(ACK, names)
            job, = peer.call(3, "memory_meta", detail="compact", scope="global")[QUEUE]
            self.assertEqual((job["surface"], job["previous"], job["conversation_id"]), (surface, title, "host-id-0"))
            peer.rejected(4, ACK, dict(cid=other["cid"], hid=other["hid"], status="synced"), "FORBIDDEN")
            self.assertTrue(peer.call(5, ACK, cid=job["cid"], hid=job["hid"], status="synced")["updated"])
            peer.close()
        self.assertEqual([patrol.history(j["cid"])[0]["writeback"] for j in (cli, desktop)], ["synced", "synced"])

    def test_propose_only_and_other_host_cannot_read_or_ack(self):
        patrol = self.queue()
        job, = patrol.pending_writebacks()
        external_agent.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["global"]))
        for agent, flags in (("dot", ["--propose-only"]), ("antigravity", ["--readonly"]), ("codex", [])):
            peer, names = self.peer(agent, *flags)
            self.assertNotIn(ACK, names)
            data = peer.call(3, "memory_meta", scope="global")
            self.assertNotIn(QUEUE, data)
            self.assertNotIn(job["conversation_id"], str(data))
            peer.rejected(4, ACK, dict(cid=job["cid"], hid=job["hid"]), "UNKNOWN_TOOL")
        self.assertEqual(patrol.pending_writebacks(), [job])
