"""个人参会连接只使用本机合成身份和两个模拟会议。"""
import json
import os
from unittest.mock import patch

from memhub.roundtable.store import RoundtableStore
from tests.common import HubCase
from tests.test_mcp import PipePeer, frame, arguments as args


class WorkParticipantTests(HubCase):
    def test_only_invited_task_survives_two_meetings(self):
        from memhub.roundtable.participant import authorize
        self.enterContext(patch.dict(os.environ, MEMHUB_WORK_CONNECTION_ID="demo", MEMHUB_WORK_ACCOUNT_ID="one"))
        store = RoundtableStore(self.root)
        ids = [store.create_meeting(title="测试", topic=topic, seat_ids=["web_chatgpt"],
                                    request_id=topic)["meeting_id"] for topic in ("第一场", "第二场")]
        self.enterContext(patch("tests.test_mcp.arguments",
                                side_effect=lambda root: [*args(root), "--work"]))
        authorize(self.hub, "invite", ids[0], confirm=True)
        from tests.common import environment

        def connection(root):
            return dict(environment(root), MEMHUB_WORK_CONNECTION_ID="demo", MEMHUB_WORK_ACCOUNT_ID="one")

        with patch("tests.test_mcp.environment", connection):
            peer = PipePeer(self, "participant")
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo=dict(name="sample", version="1")))
        peer.receive(1)
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        self.assertEqual({t["name"] for t in peer.receive(2)["tools"]}, {"work_read", "work_post"})
        peer.rejected(3, "roundtable_act", dict(action="create"), "UNKNOWN_TOOL")
        peer.rejected(4, "memory_record", {}, "UNKNOWN_TOOL")
        peer.rejected(5, "work_read", dict(meeting_id=ids[1]), "FORBIDDEN")
        first = peer.call(6, "work_read", meeting_id=ids[0])
        self.assertIn("第一场", first["prompt"])
        self.assertNotIn("第二场", json.dumps(first, ensure_ascii=False))
        store.append_host_interject(ids[0], text=r"补充条件 D:\private-place\notes.md", request_id="edit")
        post = dict(meeting_id=ids[0], permit=first["permit"], raw_text="过期发言")
        peer.rejected(7, "work_post", post, "VERSION_CONFLICT")
        second = peer.call(8, "work_read", meeting_id=ids[0])
        self.assertIn("补充条件", second["prompt"])
        self.assertNotIn("private-place", second["prompt"])
        peer.call(9, "work_post", meeting_id=ids[0], permit=second["permit"], raw_text="有效发言")
        authorize(self.hub, "invite", ids[1], confirm=True)
        peer.call(10, "work_read", meeting_id=ids[1])
        authorize(self.hub, "revoke", ids[1] + " ", confirm=True)
        peer.rejected(11, "work_read", dict(meeting_id=ids[1]), "FORBIDDEN")
        self.assertEqual(self.hub.verify()["memories"], 0)
