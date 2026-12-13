"""真实回环 HTTP 和逐帧 stdio 共用同一隔离根。"""
import json
import threading
from unittest.mock import patch

from memhub.models import compact
from memhub.roundtable.adapters import AdapterResult
from memhub.roundtable.store import RoundtableStore
from tests.test_interfaces import request
from tests.test_mcp import PipePeer, frame
from tests.test_web_and_platforms import WebCase

BASE = "/api/roundtable"
MEETINGS = BASE + "/meetings"
ACT = "roundtable_act"
READ = "roundtable_read"


class RoundtableHttpTests(WebCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_session_and_request_size(self):
        for key in ("Host", "Origin", "Cookie", "X-MemHub-CSRF"):
            headers = dict(self.write_headers, **{key: "bad"})
            status, _, _ = request(self.server.url, target=MEETINGS, method="POST", headers=headers, body=b"{}")
            self.assertEqual(status, 403, key)
        self.assertEqual(request(self.server.url, target=BASE + "/seats", headers={})[0], 403)
        self.assertEqual(len(self.api(BASE + "/seats")["items"]), 5)
        self.api(BASE + "/seats?x=1", status=400)
        self.api(MEETINGS + "?limit=0", status=400)
        self.api(MEETINGS, dict(topic="x"), status=400)
        self.assertFalse((self.root / "data/roundtable.sqlite3").exists())
        args = dict(title="会", topic="讨论", seat_ids=["web_gemini"], request_id="create")
        meeting = self.api(MEETINGS, args)
        self.assertEqual(self.api(MEETINGS, args), meeting)
        self.api(MEETINGS, dict(args, title="改"), status=409)
        mid = meeting["meeting_id"]
        url = MEETINGS + "/" + mid
        self.assertEqual(self.api(MEETINGS + "?limit=1")["items"][0]["meeting_id"], mid)
        over_64 = dict(self.write_headers, **{"Content-Type": "application/json", "Content-Length": "65537"})
        over_256 = dict(self.write_headers, **{"Content-Type": "application/json", "Content-Length": "262145"})
        self.assertEqual(request(self.server.url, target=url + "/interject", method="POST", headers=over_64, body=b"")[0], 413)
        self.assertEqual(request(self.server.url, target=url + "/ingest", method="POST", headers=over_256, body=b"")[0], 413)
        long_text = "a" * 70000
        reply = self.api(url + "/ingest", dict(raw_text=long_text, request_id="reply"))
        poll = BASE + f"/poll?meeting_id={mid}"
        state = self.api(poll + "&after_id=0&state_version=1")
        self.assertEqual(state["messages"][0]["full_text"], long_text)
        self.assertEqual(state["current_round"], 2)
        self.assertIn("leader_online", state)
        self.assertIn("prompt_text", state["active_tasks"][0])
        empty = self.api(poll + f"&after_id={reply['msg_id']}&state_version={state['state_version']}")
        self.assertEqual(empty["messages"], [])
        self.assertNotIn("active_tasks", empty)
        self.api(poll + "&after_id=-1", status=400)
        self.api(poll + "&bogus=1", status=400)
        self.api(BASE + "/detail?meeting_id=" + mid + "&include_full=true&limit=1&after_msg_id=0")

    def test_attribution_and_controls(self):
        m = self.api(MEETINGS, dict(title="会", topic="讨论", request_id="a", seat_ids=["web_chatgpt", "web_gemini"]))
        mid = m["meeting_id"]
        base = MEETINGS + "/" + mid
        reply = dict(request_id="b", raw_text="原话")
        self.assertEqual(self.api(base + "/ingest", reply)["status"], "needs_attribution")
        self.assertEqual(self.api(BASE + "/poll?meeting_id=" + mid)["state_version"], m["state_version"])
        self.api(base + "/ingest", dict(reply, forced_seat_id="web_gemini"))
        self.api(base + "/interject", dict(request_id="host", text="更新题意"))
        task, = self.api(BASE + "/poll?meeting_id=" + mid)["active_tasks"]
        task_url = BASE + "/tasks/" + task["task_id"] + "/action"
        result = self.api(task_url, dict(action="copied", request_id="copy"))
        self.assertIn("更新题意", result["prompt_text"])
        self.api(task_url, dict(action="skip", request_id="skip"))
        for action in ("pause", "resume", "cancel"):
            self.api(base + "/action", dict(action=action, request_id=action))
        self.api(base + "/action", dict(action="bogus", request_id="x"), status=400)
        self.api(base + "/action", dict(action="resume", request_id="x", count=1), status=400)
        self.api(base + "/action", dict(action="add_rounds", request_id="more", count=2))
        self.api(base + "/action", dict(action="archive", request_id="early"), status=409)


class RoundtableStdioTests(WebCase):
    def peer(self, name):
        peer = PipePeer(self, name, agent=name)
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo=dict(name="rt-peer", version="1")))
        peer.receive(1)
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        tools = {t["name"]: t["inputSchema"] for t in peer.receive(2)["tools"]}
        for name in (ACT, READ):
            self.assertNotIn("workspace_path", tools[name]["properties"])
            self.assertTrue(all(p["type"] in ("string", "integer", "boolean", "array")
                                for p in tools[name]["properties"].values()))
        return peer

    def test_stdio_create_post_wait_review_replay_and_finalize(self):
        self.start()
        peer = self.peer("antigravity")
        peer.rejected(3, ACT, dict(action="create"))
        peer.rejected(4, READ, dict(action="detail", wait_s=31))
        peer.rejected(5, ACT, dict(action="save_finalize_plan", request_id="bad", finalize_plan_json=[]))
        args = dict(action="create", title="讨论会", topic="主题", seat_ids=["antigravity", "web_chatgpt"],
                    request_id="create")
        m = peer.call(6, ACT, **args)
        self.assertEqual(peer.call(7, ACT, **args), m)
        mid = m["meeting_id"]
        detail = dict(action="detail", meeting_id=mid)
        self.assertEqual(peer.call(8, READ, action="list")["items"][0]["meeting_id"], mid)
        d = peer.call(9, READ, **detail, wait_s=5)
        self.assertNotIn("prompt_text", compact(d))
        web = next(t for t in d["active_tasks"] if t["kind"] == "web_relay")
        task = next(t for t in d["active_tasks"] if t["kind"] == "mcp_turn")
        post = dict(action="post", task_id=task["task_id"], generation_epoch=task["generation_epoch"],
                    raw_text="窗口回应", request_id="post")
        peer.rejected(10, ACT, dict(post, task_id=web["task_id"]), code="INVALID_STATE")
        peer.rejected(11, ACT, dict(post, generation_epoch=99), code="VERSION_CONFLICT")
        result = peer.call(12, ACT, **post)
        self.assertEqual(peer.call(13, ACT, **post), result)
        peer.rejected(14, ACT, dict(post, raw_text="改写"), code="IDEMPOTENCY_CONFLICT")
        url = MEETINGS + "/" + mid + "/action"
        peer.send(frame("tools/call", 15, name=READ,
                        arguments=dict(detail, wait_s=5, after_state_version=result["state_version"])))
        self.api(url, dict(action="pause", request_id="pause"))
        self.assertEqual(peer.payload(15)["meeting"]["pause_reason"], "manual")
        review = self.api(url, dict(action="claude_review", request_id="ask"))
        peer.call(16, ACT, **dict(post, task_id=review["task_id"], request_id="claude"))
        d = peer.call(17, READ, **detail, after_msg_id=result["msg_id"], limit=1, max_chars=3)
        self.assertEqual(d["messages"][0]["msg_type"], "review")
        self.assertEqual(d["meeting"]["current_round"], 1)
        self.api(url, dict(action="ready_finalize", request_id="ready"))
        memory = dict(request_id=mid + "-1", scope="demo", title="定案", actor="antigravity", body="内容", kind="fact")
        plan = compact([dict(tool="memory_record", args=memory)])
        draft = dict(action="save_finalize_plan", meeting_id=mid, request_id="plan", finalize_plan_json=plan)
        peer.rejected(18, ACT, dict(draft, finalize_plan_json="[{}]"))
        peer.call(19, ACT, **draft)
        first = peer.call(20, "memory_record", **memory)
        second = self.peer("claude")
        stored = second.call(21, READ, **detail)["meeting"]["finalize_plan_json"]
        self.assertEqual(stored, plan)
        self.assertEqual(second.call(22, "memory_record", **json.loads(stored)[0]["args"]), first)
        final = dict(action="finalize", meeting_id=mid, request_id="done", final_summary="确定",
                     linked_memory_ids=[first["mid"]])
        done = second.call(23, ACT, **final)
        self.assertEqual(done["status"], "finalized")
        self.assertEqual(peer.call(24, ACT, **final), done)
        self.assertEqual(self.hub.verify()["versions"], 1)
        self.api(url, dict(action="archive", request_id="archive"))
        self.assertEqual(peer.call(25, READ, **detail)["meeting"]["status"], "archived")

    def test_mcp_does_not_claim_auto_or_accept_its_post(self):
        peer = self.peer("agent")
        m = peer.call(3, ACT, action="create", title="独立", topic="不运行", seat_ids=["codex"], request_id="one")
        task, = RoundtableStore(self.root).read_detail(m["meeting_id"])["active_tasks"]
        self.assertEqual(task["status"], "pending")
        peer.rejected(4, ACT, dict(action="post", task_id=task["task_id"], generation_epoch=0, raw_text="伪造",
                                   request_id="spoof"), code="INVALID_STATE")
        self.assertFalse((self.root / "data/roundtable_engine.lock").exists())

    def test_web_discovers_first_database_created_by_stdio(self):
        entered = threading.Event()
        release = threading.Event()

        class LocalSeat:
            def run_turn(self, **kwargs):
                entered.set()
                if not release.wait(8):
                    raise RuntimeError("本地席位未放行")
                return AdapterResult("新观点")

        self.enterContext(patch("memhub.roundtable.engine.get_adapter", return_value=LocalSeat()))
        self.start()
        self.addCleanup(release.set)
        peer = self.peer("window")
        m = peer.call(3, ACT, action="create", title="冷启动", topic="隔离", seat_ids=["codex", "antigravity"],
                      request_id="first")
        self.assertTrue(entered.wait(5))
        mid = m["meeting_id"]
        poll = self.api(BASE + "/poll?meeting_id=" + mid)
        self.assertTrue(poll["leader_online"])
        self.assertEqual(poll["running_seat_ids"], ["codex"])
        release.set()
        detail = peer.call(4, READ, action="detail", meeting_id=mid, after_state_version=poll["state_version"],
                           wait_s=5)
        self.assertEqual(detail["messages"][0]["full_text"], "新观点")
