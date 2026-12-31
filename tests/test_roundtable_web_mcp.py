"""真实回环 HTTP 和逐帧 stdio 共用同一隔离根。"""
import json
import os
from pathlib import Path
import re
import threading
import unittest
from unittest.mock import patch

from memhub.installation import create_layout
from memhub.models import HubError, compact
from memhub.prompts import evaluate_prompts, set_host_root
from memhub.roundtable import web_api
from memhub.roundtable.adapters import AdapterResult
from memhub.roundtable.clipboard_relay import ClipboardRelay
from memhub.roundtable.store import RoundtableStore
from memhub.service import Service
from tests.common import isolated
from tests.test_interfaces import request
from tests.test_mcp import PipePeer, arguments, frame
from tests.test_roundtable_clipboard import FakeClipboard, wait_until
from tests.test_roundtable_store import use_mcp_seats
from tests.test_wave3_web import run_dialog_script
from tests.test_web_and_platforms import WebCase

BASE = "/api/roundtable"
MEETINGS = BASE + "/meetings"
APPEARANCE = BASE + "/appearance"
ACT = "roundtable_act"
READ = "roundtable_read"


class ClipboardWebCase(WebCase):
    def setUp(self):
        super().setUp()
        self.clipboard = FakeClipboard()

    def start(self, **options):
        super().start(clipboard_relay_factory=lambda engine: ClipboardRelay(engine, backend=self.clipboard),
                      **options)


class RoundtableHttpTests(ClipboardWebCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_independent_context_is_frozen_and_rechecked_before_delivery(self):
        self.hub.record("global", "fact", "说明书", "个人倾向", slot="user_card", sync=False)
        self.hub.record("demo", "decision", "旧决定", "主观路线", slot="choice", pinned=True, sync=False)
        self.hub.record("demo", "preference", "限制", "严格只读", slot="hard", constraint_level="redline", sync=False)
        item = self.hub.record("demo", "fact", "数据", "基础测量", sync=False)
        preview = self.api(BASE + "/context?scope=demo&independent=1")
        self.assertIn("严格只读", preview["markdown"])
        self.assertIn("基础测量", preview["markdown"])
        self.assertNotIn("个人倾向", preview["markdown"])
        self.assertNotIn("主观路线", preview["markdown"])
        args = dict(title="白纸", topic="问题", request_id="independent", scope="demo",
                    expected_context=preview["revision"], seat_ids=["web_gemini"])
        self.api(MEETINGS, args, status=409)
        mid = self.api(MEETINGS, dict(args, independent=True))["meeting_id"]
        path = BASE + "/poll?meeting_id=" + mid
        prompt = self.api(path)["active_tasks"][0]["prompt_text"]
        self.assertIn("基础测量", prompt)
        self.assertNotIn("主观路线", prompt)
        self.hub.set_visibility(item["mid"], "private")
        self.assertNotIn("基础测量", json.dumps(self.api(path), ensure_ascii=False))

    def test_revoked_context_cannot_be_refilled_replayed_or_claimed(self):
        secret = "合成背景撤回标记"
        card = self.hub.record("global", "preference", "说明书", secret, slot="user_card", sync=False)
        preview = self.api(BASE + "/context?scope=demo")
        self.assertIn(secret, preview["markdown"])
        mid = self.api(MEETINGS, dict(title="撤回", topic="示例", request_id="meeting", scope="demo",
                                     expected_context=preview["revision"],
                                     seat_ids=["web_gemini", "web_chatgpt"]))["meeting_id"]
        poll = BASE + "/poll?meeting_id=" + mid
        tasks = {t["seat_id"]: t for t in self.api(poll)["active_tasks"]}
        web_task = tasks["web_gemini"]
        self.assertIn(secret, web_task["prompt_text"])
        path = BASE + "/tasks/" + web_task["task_id"] + "/action"
        ack = dict(action="copied", request_id="copy", expected_epoch=0, expected_attempt=1, expected_rev=1)
        request_prompt = dict(action="prompt", expected_epoch=0, expected_attempt=1, expected_rev=1)
        self.hub.record("demo", "fact", "其他事项", "后来添加的内容不随旧会发出", sync=False)
        self.api(MEETINGS, dict(title="变化", topic="不发送", request_id="changed", scope="demo",
                                expected_context=preview["revision"], seat_ids=["web_gemini"]), status=409)
        self.assertEqual(web_task["prompt_text"], self.api(path, request_prompt)["prompt_text"])
        receipt = self.api(path, ack)
        # 原版回执附带提示及提问正文，迁移后也只能重放动作结果。
        legacy = dict(receipt, prompt_text=web_task["prompt_text"], gate_questions_json=compact([secret]),
                      dismissed_questions_json=compact([secret]))
        with self.server.roundtable.store._write() as db:
            db.execute("UPDATE rt_idempotency SET response_json=? WHERE request_id='copy'", (compact(legacy),))
        wait_until(lambda: self.clipboard.writes)
        previous = len(self.clipboard.writes)
        self.hub.set_archived(card["mid"], True)
        self.api(path, request_prompt, status=409)
        self.assertEqual(self.api(path, ack), receipt)
        self.api(path, dict(ack, request_id="late"), status=409)
        self.assertNotIn(secret, compact(self.api(poll)))
        self.assertNotIn(secret, compact(self.api(BASE + "/detail?meeting_id=" + mid)))
        self.api(BASE + "/clipboard", dict(meeting_id=mid, refill=True))
        self.assertEqual(len(self.clipboard.writes), previous)
        with self.assertRaisesRegex(HubError, "材料"):
            web_api.invoke_mcp(self.hub, READ, action="detail", meeting_id=mid,
                               for_task_id=tasks["web_chatgpt"]["task_id"], wait_s=1)

    def test_seat_mode_clipboard_leader_csrf_and_unchanged_poll(self):
        mode = BASE + "/seat-mode"
        relay = BASE + "/clipboard"
        for url in (mode, relay):
            self.api(url, status=405)
            status, _, _ = request(self.server.url, target=url, method="POST", body=b"{}",
                                   headers=dict(self.write_headers, **{"X-MemHub-CSRF": "bad"}))
            self.assertEqual(status, 403)
        self.api(mode, dict(seat_id="claude", adapter_type="web_relay"), status=400)
        seat = self.api(mode, dict(seat_id="web_chatgpt", adapter_type="web_relay"))
        self.assertEqual(seat["adapter_type"], "web_relay")
        mid = self.api(MEETINGS, dict(title="转发", topic="讨论", seat_ids=["web_chatgpt"],
                                     request_id="meeting", enable_round_gate=False))["meeting_id"]
        wait_until(lambda: self.server.roundtable.clipboard_relay)
        poll = BASE + "/poll?meeting_id=" + mid
        start = self.api(poll)
        wait_until(lambda: self.clipboard.writes)
        self.assertTrue(self.api(poll)["clipboard_relay"]["enabled"])
        self.api(relay, dict(enabled=1, meeting_id=mid), status=400)
        self.api(relay, dict(enabled=True, meeting_id=mid, raw_text="不允许"), status=400)
        state = self.api(relay, dict(enabled=True, meeting_id=mid))
        self.assertEqual(state["active_task_id"], start["active_tasks"][0]["task_id"])
        self.assertEqual(len(self.clipboard.writes), 1)
        current = self.api(poll)
        self.clipboard.user_copy("<<<RT_REPLY>>>\n缺失回执")
        wait_until(lambda: self.server.roundtable.clipboard_relay.status()["warning"])
        same = self.api(poll + "&state_version=" + str(current["state_version"]))
        self.assertNotIn("active_tasks", same)
        self.assertTrue(same["clipboard_relay"]["warning"])
        self.assertIn("mcp_health", same)
        self.assertFalse(self.api(relay, dict(refill=True, meeting_id=mid))["warning"])
        self.assertEqual(len(self.clipboard.writes), 2)
        self.assertFalse(self.api(relay, dict(enabled=False, meeting_id=None))["enabled"])
        self.assertFalse(self.clipboard.listening)
        for suffix in ("", "&state_version=" + str(current["state_version"])):
            self.assertFalse(self.api(poll + suffix)["clipboard_relay"]["enabled"])
        self.assertEqual(len(self.clipboard.writes), 2)

    def test_copied_and_creation_preconditions(self):
        body = dict(title="讨论", topic="题", seat_ids=["web_chatgpt"], request_id="meeting",
                    expected_seat_modes={"web_chatgpt": "web_relay"})
        self.assertEqual(self.api(MEETINGS, body, status=409)["code"], "VERSION_CONFLICT")
        self.api(BASE + "/seat-mode", dict(seat_id="web_chatgpt", adapter_type="web_relay"))
        mid = self.api(MEETINGS, body)["meeting_id"]
        poll = BASE + "/poll?meeting_id=" + mid
        wait_until(lambda: self.clipboard.writes)
        self.api(BASE + "/clipboard", dict(enabled=False, meeting_id=mid))
        task, = self.api(poll)["active_tasks"]
        paste = dict(raw_text="旧预览", request_id="paste")
        choice, = self.api(MEETINGS + "/" + mid + "/ingest", paste)["candidates"]
        self.api(MEETINGS + "/" + mid + "/interject", dict(text="新要求", request_id="note"))
        path = BASE + "/tasks/" + task["task_id"] + "/action"
        self.api(path, dict(action="copied", request_id="missing"), status=400)
        old = dict(action="copied", request_id="copy", expected_epoch=0, expected_attempt=1, expected_rev=1)
        self.assertEqual(self.api(path, old, status=409)["code"], "VERSION_CONFLICT")
        self.assertEqual(self.api(poll)["active_tasks"][0]["stale"], 1)
        self.api(path, dict(old, expected_rev=2))
        self.assertEqual(self.api(poll)["active_tasks"][0]["stale"], 0)
        self.api(MEETINGS + "/" + mid + "/ingest", dict(paste, forced_task_id=choice["task_id"],
                 forced_receipt=choice["receipt"]), status=409)

    def test_follower_rejects_clipboard_even_with_online_leader(self):
        mid = self.api(MEETINGS, dict(title="讨论", topic="主题", seat_ids=["web_chatgpt"],
                                     request_id="meeting"))["meeting_id"]
        wait_until(lambda: self.server.roundtable.is_leader)
        poll = BASE + "/poll?meeting_id=" + mid + "&state_version=1"
        self.assertEqual(self.api(poll)["mcp_health"]["status"], "offline")
        self.server.roundtable.store.touch_mcp_heartbeat(mid, for_seat_id="web_chatgpt")
        self.assertEqual(self.api(poll)["mcp_health"]["status"], "online")
        self.start()
        state = self.api(poll)
        self.assertTrue(state["leader_online"])
        self.assertFalse(state["clipboard_relay"]["is_leader"])
        error = self.api(BASE + "/clipboard", dict(enabled=True, meeting_id=mid), status=409)
        self.assertEqual(error["code"], "INVALID_STATE")
        self.assertIn("主管理台", error["message"])
        self.assertFalse(self.clipboard.events)

    def test_appearance_cold_get_validation_and_persistence(self):
        folder = self.root / "data"
        before = set(folder.iterdir())
        defaults = self.api(APPEARANCE)
        self.assertEqual(set(folder.iterdir()), before)
        self.assertEqual((defaults["avatar_style"], defaults["host_avatar"], defaults["host_name"]),
                         ("storybook", "host_raiden", "群主"))
        self.assertEqual(defaults["seat_skins"], {"claude": "claude"})
        self.assertEqual(len(defaults["seat_names"]), 14)
        self.assertEqual(defaults["seat_names"]["web_gemini"], "Gemini")
        self.assertEqual(request(self.server.url, target=APPEARANCE, headers={})[0], 403)
        self.assertEqual(request(self.server.url, target=APPEARANCE, method="POST", body=b"{}",
                                 headers=dict(self.write_headers, **{"X-MemHub-CSRF": "bad"}))[0], 403)
        self.api(APPEARANCE + "?x=1", status=400)
        bad = [dict(unknown=True), dict(avatar_style="other"), dict(avatar_style=[]),
               dict(avatar_style="minimal"), dict(host_avatar="host_minimal"),
               dict(host_avatar="../codex"), dict(host_avatar=None), dict(seat_skins=[]),
               dict(seat_skins={"codex": "claude"}), dict(seat_skins={"claude": "other"}),
               dict(seat_names=[]), dict(seat_names={"other": "新席位"})]
        for v in (" ", "字" * 25, "换\n行", "末尾\r", "空\0格", "换\u2028行", 2, None):
            bad.extend([dict(host_name=v), dict(seat_names={"codex": v})])
        for item in bad:
            with self.subTest(item=item):
                self.api(APPEARANCE, dict(defaults, **item), status=400)
        store = RoundtableStore(self.root)
        self.assertFalse(store.path.exists())
        saved = self.api(APPEARANCE, dict(avatar_style="sticker", host_avatar="host_cyrene", host_name=" 饲养员 ",
                          seat_names={"codex": " 防御龙 ", "kimi": "月" * 24}, seat_skins={"claude": "claude_saint"}))
        prefs = saved["appearance"]
        self.assertEqual(self.api(APPEARANCE), prefs)
        self.assertEqual(RoundtableStore(self.root).get_appearance(), prefs)
        self.assertEqual(saved["seats"], self.api(BASE + "/seats")["items"])
        self.assertEqual([s["display_name"] for s in saved["seats"]],
                         ["Antigravity", "防御龙", "Claude", "ChatGPT", "Gemini"])
        self.assertEqual(prefs["seat_names"]["kimi"], "月" * 24)
        self.assertEqual((prefs["host_name"], prefs["host_avatar"], prefs["avatar_style"]),
                         ("饲养员", "host_cyrene", "sticker"))
        self.api(APPEARANCE, dict(prefs, host_name=""), status=400)
        self.server.shutdown()
        self.server.server_close()
        self.start()
        self.assertEqual(self.api(APPEARANCE), prefs)
        self.assertEqual(self.api(BASE + "/seats")["items"], saved["seats"])

    def test_session_and_request_size(self):
        for key in ("Host", "Origin", "Cookie", "X-MemHub-CSRF"):
            headers = dict(self.write_headers, **{key: "bad"})
            status, _, _ = request(self.server.url, target=MEETINGS, method="POST", headers=headers, body=b"")
            self.assertEqual(status, 403, key)
        self.assertEqual(request(self.server.url, target=BASE + "/seats", headers={})[0], 403)
        self.assertEqual(len(self.api(BASE + "/seats")["items"]), 5)
        self.api(BASE + "/seats?x=1", status=400)
        self.api(MEETINGS + "?limit=0", status=400)
        self.api(MEETINGS, dict(topic="x"), status=400)
        self.assertFalse((self.root / "data/roundtable.sqlite3").exists())
        args = dict(title="会", topic="讨论", seat_ids=["web_gemini"], request_id="create", enable_round_gate=False)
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
        paste = dict(raw_text=long_text, request_id="reply")
        preview = self.api(url + "/ingest", paste)
        self.assertEqual(preview["preview"], long_text[:240])
        choice, = preview["candidates"]
        reply = self.api(url + "/ingest", dict(paste, forced_task_id=choice["task_id"],
                                             forced_receipt=choice["receipt"]))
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
        self.server.roundtable.store.set_seat_mode("web_chatgpt", "web_relay")
        m = self.api(MEETINGS, dict(title="会", topic="讨论", request_id="a", enable_round_gate=False,
                                    seat_ids=["web_chatgpt", "web_gemini"]))
        mid = m["meeting_id"]
        base = MEETINGS + "/" + mid
        reply = dict(request_id="b", raw_text="原话")
        self.assertEqual(self.api(base + "/ingest", reply)["status"], "needs_attribution")
        self.assertEqual(self.api(BASE + "/poll?meeting_id=" + mid)["state_version"], m["state_version"])
        candidate = next(t for t in self.api(base + "/ingest", reply)["candidates"] if t["seat_id"] == "web_gemini")
        self.api(base + "/ingest", dict(reply, forced_task_id=candidate["task_id"]), status=409)
        self.api(base + "/ingest", dict(reply, forced_task_id=candidate["task_id"],
                                       forced_receipt=candidate["receipt"]))
        self.api(base + "/interject", dict(request_id="host", text="更新题意"))
        task, = self.api(BASE + "/poll?meeting_id=" + mid)["active_tasks"]
        task_url = BASE + "/tasks/" + task["task_id"] + "/action"
        result = self.api(task_url, dict(action="prompt", expected_epoch=task["generation_epoch"],
                                         expected_attempt=task["attempt_no"], expected_rev=task["prompt_rev"]))
        self.assertIn("更新题意", result["prompt_text"])
        self.assertNotIn("prompt_text", self.api(task_url, dict(action="copied", request_id="copy",
            expected_epoch=task["generation_epoch"], expected_attempt=task["attempt_no"],
            expected_rev=task["prompt_rev"])))
        self.api(task_url, dict(action="skip", request_id="skip"))
        self.api(base + "/ingest", dict(reply, request_id="old", forced_task_id=candidate["task_id"]), status=409)
        self.api(base + "/action", dict(action="archive", request_id="early"), status=409)
        for action in ("pause", "resume", "cancel"):
            self.api(base + "/action", dict(action=action, request_id=action))
        self.api(base + "/action", dict(action="bogus", request_id="x"), status=400)
        self.api(base + "/action", dict(action="resume", request_id="x", count=1), status=400)
        self.api(base + "/action", dict(action="add_rounds", request_id="more", count=2))
        result = self.api(base + "/action", dict(action="archive", request_id="archive"))
        self.assertEqual((result["status"], result["pause_reason"]), ("archived", None))

    def test_destructive_actions_check_version_and_replay_first(self):
        m = self.api(MEETINGS, dict(title="会", topic="讨论", request_id="a", seat_ids=["web_chatgpt"]))
        mid = m["meeting_id"]
        url = MEETINGS + "/" + mid
        task, = self.api(BASE + "/poll?meeting_id=" + mid)["active_tasks"]
        task_url = BASE + "/tasks/" + task["task_id"] + "/action"
        self.api(url + "/interject", dict(request_id="host", text="更新"))
        for action in ("cancel", "add_rounds", "ready_finalize", "skip", "retry"):
            path = task_url if action in ("skip", "retry") else url + "/action"
            args = dict(action=action, request_id=action, expected_state_version=1)
            self.assertEqual(self.api(path, args, status=409)["code"], "VERSION_CONFLICT")
            self.api(path, dict(args, expected_state_version=True), status=400)
        cancel = dict(action="cancel", request_id="cancel", expected_state_version=2)
        result = self.api(url + "/action", cancel)
        self.assertEqual(result["state_version"], 3)
        self.assertEqual(self.api(url + "/action", cancel), result)
        self.api(task_url, dict(action="retry", request_id="retry", expected_state_version=3))


class RoundtableAssetTests(ClipboardWebCase):
    def setUp(self):
        super().setUp()
        self.start()

    def asset(self, name, mime):
        status, headers, body = request(self.server.url, target="/assets/" + name, headers=self.auth)
        self.assertEqual(status, 200, name)
        self.assertEqual(headers.get_content_type(), mime)
        self.assertIn("style-src 'self'", headers["Content-Security-Policy"])
        return body.decode("utf-8")

    def test_cockpit_mount_and_safe_dom(self):
        html = request(self.server.url, target="/", headers=self.auth)[2].decode()
        app = self.asset("app.js", "text/javascript")
        script = self.asset("roundtable.js", "text/javascript")
        css = self.asset("roundtable.css", "text/css")
        head = html.split("</head>")[0]
        self.assertIn('href="/assets/roundtable.css"', head)
        self.assertIn('src="/assets/roundtable.js" defer', head)
        self.assertEqual(re.findall(r'data-tool="([^"]+)"', html), ["catalog", "inbox", "portfolio", "roundtable", "pet"])
        self.assertIn('<article id="tool-roundtable" class="card rt-shell" hidden></article>', html)
        ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("window.MemHubRoundtable.setActive", app)
        self.assertIn("window.MemHubBridge", app)
        self.assertNotIn("/api/roundtable", app)
        self.assertNotRegex(html + script + css, r"(?i)innerHTML|outerHTML|insertAdjacentHTML|document\.write|\sstyle\s*=")
        self.assertNotRegex(script + css, r"""(?i)\.style\b|setAttribute\(\s*['"]style|\beval\s*\(|new\s+Function\b""")
        self.assertNotRegex(script + css, r"""(?i)@import|https?://|(?:url\(\s*|['"])//""")
        for marker in ("🎨 外观与昵称", "头像画风", "群主形象与称呼", "一键填入社区热梗名",
                       "恢复默认名", "预备模型昵称", "保存外观与昵称", "seat_skins", "/appearance"):
            self.assertIn(marker, script)
        self.assertRegex(css, r"object-fit:\s*cover")
        for marker in ("textContent", "/api/roundtable", "X-MemHub-CSRF", "request_id", "visibilitychange",
                       "after_id", "state_version", "needs_attribution", "forced_seat_id", "ready_finalize"):
            self.assertIn(marker, script)
        self.assertTrue(run_dialog_script("const result = !!new Function(" + json.dumps(script) + ");"))

    def test_local_avatar_manifest_and_images(self):
        avatars = json.loads(self.asset("rt_avatars.json", "application/json"))
        self.assertEqual([s["id"] for s in avatars["styles"]], ["storybook", "sticker"])
        host, seats = avatars["host"], avatars["seats"]
        live = self.api(BASE + "/seats")["items"]
        self.assertEqual([s["seat_id"] for s in seats if s["stage"] == 1], [s["seat_id"] for s in live])
        self.assertCountEqual([s["seat_id"] for s in seats if s["stage"] == 2],
                              ["deepseek", "qwen", "kimi", "grok", "glm", "doubao", "minimax", "hunyuan", "wenxin"])
        self.assertEqual({s["seat_id"]: s["default_name"] for s in seats}, self.api(APPEARANCE)["seat_names"])
        self.assertEqual([a["id"] for a in host["avatars"]],
                         ["host_raiden", "host_cyrene", "host_stelle", "host_march7th"])
        keys = {a["id"] for a in host["avatars"]}
        self.assertNotIn("minimal_file", host)
        for s in seats:
            self.assertTrue(s["color"] and s["default_name"])
            self.assertIn(s["fun_name"], s["alias_presets"])
            self.assertIn(s["default_name"], s["alias_presets"])
            self.assertNotIn("minimal_file", s)
            if s["avatar_key"]:
                keys.add(s["avatar_key"])
            keys.update(skin["id"] for skin in s["skins"])
        images = {f"rt_avatars/{theme}_{key}.webp" for theme in ("storybook", "sticker") for key in keys}
        self.assertEqual(len(images), 38)
        self.assertEqual(set(web_api.STATIC_TYPES),
                         images | {"rt_avatars.json", "roundtable.js", "roundtable.css"})
        assets = Path(web_api.__file__).parents[1] / "web_assets"
        for key in ("antigravity", "codex", "claude", "chatgpt", "gemini", "host"):
            filename = f"rt_avatar_{key}.svg"
            self.assertFalse((assets / filename).exists(), filename)
            self.assertEqual(request(self.server.url, target="/assets/" + filename, headers=self.auth)[0], 404, filename)
        for filename in images:
            with self.subTest(filename=filename):
                self.assertEqual(web_api.STATIC_TYPES[filename], "image/webp")
                status, headers, body = request(self.server.url, target="/assets/" + filename, headers=self.auth)
                self.assertEqual((status, headers.get_content_type()), (200, "image/webp"))
                self.assertEqual(body, (assets / filename).read_bytes())
                self.assertEqual(body[:4] + body[8:12], b"RIFFWEBP")
        for path in ("rt_avatar_unknown.svg", "rt_avatars/CREDITS.md", "rt_avatars/storybook_foo.webp",
                     "rt_avatars/../app.js", "rt_avatars/%2e%2e/app.js", "../web.py", "rt_avatars/..\\app.css"):
            self.assertEqual(request(self.server.url, target="/assets/" + path, headers=self.auth)[0], 404, path)
        self.assertFalse((self.root / "data/roundtable.sqlite3").exists())

    def run_roundtable(self, mid, polls, scenario, **fixtures):
        script = self.asset("roundtable.js", "text/javascript")
        replies = {"/assets/rt_avatars.json": json.loads(self.asset("rt_avatars.json", "application/json")),
                   APPEARANCE: self.api(APPEARANCE),
                   BASE + "/context": self.api(BASE + "/context"),
                   BASE + "/seats": self.api(BASE + "/seats"), MEETINGS: self.api(MEETINGS),
                   BASE + "/detail": self.api(BASE + "/detail?meeting_id=" + mid)}
        # 用隔离服务的真实返回值驱动整个脚本，只模拟浏览器节点、网络和时钟。
        result = run_dialog_script("const replies = " + compact(replies) + ", polls = " + compact(polls) +
                                   ", fixture = " + compact(fixtures) + r""";
            const result = {reads: [], writes: [], paths: [], copies: [], notices: [], delays: []};
            function node(tag) {
              return {tag, children: [], dataset: {}, scrollHeight: 900, clientHeight: 250,
                classList: {add() {}, toggle() {}}, attrs: {}, setAttribute(k,v) { this.attrs[k] = v; },
                getAttribute(k) { return this.attrs[k]; }, removeAttribute(k) { delete this.attrs[k]; }, focus() {},
                elements: {effort: {value: 'balanced'}}, showModal() {}, close() { this.hidden = true; },
                querySelectorAll(selector) {
                  if (selector === '[data-avatar-id]') {
                    const faces = [];
                    find(this, n => { if (n.dataset.avatarId) faces.push(n); });
                    return faces;
                  }
                  return this.children.map(c => c.children[0]).filter(c => c.checked);
                },
                append(...items) { this.children.push(...items); },
                prepend(...items) { this.children.unshift(...items); },
                replaceChildren(...items) { this.children = items; }};
            }
            let serial = 0, pending, synced, post;
            const crypto = {randomUUID: () => 'test-' + (++serial)};
            const root = node(), window = {confirm: () => true, MemHubBridge: {
              getScopes: () => fixture.scopes || [], getCsrf: () => 'test', showToast: msg => result.notices.push(msg),
              copyText: async text => { result.copies.push(text); return true; }
            }};
            const document = {visibilityState: 'hidden', createElement: node, getElementById: () => root,
              addEventListener(name, fn) { this[name] = fn; }};
            function AbortController() { this.signal = {}; this.abort = () => { this.signal.aborted = true; }; }
            function IntersectionObserver() { this.disconnect = this.observe = () => {}; }
            function find(n, test) {
              if (test(n)) return n;
              for (const child of n.children) {
                const match = find(child, test);
                if (match) return match;
              }
            }
            const label = text => find(root, n => n.textContent === text);
            function afterSync(start) {
              return new Promise(resolve => { synced = resolve; start(); });
            }
            const click = text => afterSync(() => label(text).onclick());
            async function fetch(url, opts) {
              if (opts.body) {
                const body = JSON.parse(opts.body);
                result.writes.push(body);
                result.paths.push(url);
                const data = await post(body);
                return {ok: !data.error, json: async () => data.error ? data : {ok: true, data}};
              }
              result.reads.push(url);
              const path = url.split('?')[0];
              const data = path === '/api/roundtable/poll' ? polls.shift() || fixture.unchanged : replies[path];
              return {ok: true, json: async () => path === '/assets/rt_avatars.json' ? data : {ok: true, data}};
            }
            function clearTimeout() { pending = null; }
            function setTimeout(fn, delay) {
              pending = fn;
              result.delays.push(delay);
              synced();
            }
        """ + script + """
          async function run() {
            window.MemHubRoundtable.setActive(true);
            result.hiddenReads = result.reads.length;
            document.visibilityState = 'visible';
            await afterSync(document.visibilitychange);
        """ + scenario + """
            window.MemHubRoundtable.setActive(false);
            result.stopped = !pending;
          }
          run().catch(e => { result.error = String(e); });
        """)
        self.assertNotIn("error", result)
        self.assertTrue(result.get("stopped"), result)
        return result

    def test_live_overlays_update_before_poll_early_return(self):
        mid, initial, same = self.start_discussion(["web_chatgpt"])
        task, = initial["active_tasks"]
        health = initial["mcp_health"]
        updated = dict(same, mcp_health=dict(health, status="thinking_timeout", message="ChatGPT Work 思考超时"),
                       clipboard_relay=dict(is_leader=True, enabled=True, meeting_id=mid,
                           active_task_id="T1", seat_id="web_gemini", message="<b>请人工确认</b>", warning=True))
        result = self.run_roundtable(mid, [initial, updated], """
            result.offline = !!label('ChatGPT Work 暂未连线') && !!label('继续等待') && !!label('本轮跳过');
            const flow = find(root, n => n.onscroll);
            flow.scrollTop = 37;
            await afterSync(pending);
            result.live = !!label('ChatGPT Work 思考超时') && !!label('<b>请人工确认</b>') &&
              !!label('重填剪贴板') && !label('ChatGPT Work 暂未连线') && flow.scrollTop === 37;
            post = () => ({});
            await click('重填剪贴板');
            await click('本轮改网页搬运');
            label('继续等待').onclick();
            result.waiting = !label('本轮改网页搬运');
        """, unchanged=updated)
        self.assertTrue(result["offline"] and result["live"] and result["waiting"])
        self.assertEqual(result["paths"], [BASE + "/clipboard", BASE + "/tasks/" + task["task_id"] + "/action"])
        refill, fallback = result["writes"]
        self.assertTrue(refill["refill"])
        self.assertEqual((fallback["action"], fallback["expected_state_version"]), ("fallback_web", 1))

    def test_answer_identity_tracks_text_question_round_and_version(self):
        mid, initial, same = self.start_discussion(["web_gemini"])
        gate = dict(initial, active_tasks=[], status="paused", pause_reason="need_host",
                    gate_questions_json='["选项甲"]')
        changed = dict(gate, state_version=2, gate_questions_json='["选项乙"]')
        later = dict(changed, state_version=3, current_round=2)
        result = self.run_roundtable(mid, [gate, same, same, changed, later], """
            const input = find(root, n => n.tag === 'textarea');
            const type = text => { input.value = text; input.oninput(); };
            const answer = () => click('提交拍板并进下一轮');
            post = () => { throw new Error('offline'); };
            type('确认');
            await answer();
            await answer();
            type('修改'); type('确认');
            await answer();
            await answer();
            await answer();
            await click('跳过提问，直接下一轮');
        """, unchanged=dict(same, state_version=3))
        a, b, edited, changed_question, new_round, skip = result["writes"]
        self.assertEqual(a, b)
        self.assertEqual(len({v["request_id"] for v in (a, edited, changed_question, new_round)}), 4)
        self.assertEqual([v["expected_state_version"] for v in (a, edited, changed_question, new_round)], [1, 1, 2, 3])
        self.assertEqual((a["action"], a["text"]), ("answer_gate", "确认"))
        self.assertEqual((skip["action"], skip["expected_state_version"]), ("skip_gate", 3))

    def test_work_wake_is_quiet_after_first_turn_and_preserves_isolation(self):
        mid, initial, _ = self.start_discussion(["web_chatgpt"])
        task, = initial["active_tasks"]
        store = self.server.roundtable.store
        store.submit_mcp_reply(task["task_id"], request_id="post", generation_epoch=0, raw_text="首轮",
                               attempt_no=task["attempt_no"], prompt_rev=task["prompt_rev"])
        second = self.api(BASE + "/poll?meeting_id=" + mid)
        result = self.run_roundtable(mid, [initial, second], """
            result.first = label('🔗 复制唤醒口令').className.includes('primary') && !label('自动跟进中');
            await afterSync(pending);
            const link = label('重新复制唤醒口令');
            result.quiet = !!label('自动跟进中') && !label('🔗 复制唤醒口令') && link.className.includes('link');
            link.onclick();
        """)
        self.assertTrue(result["first"] and result["quiet"])
        wake, = result["copies"]
        self.assertIn("meeting_id=" + mid, wake)
        for field in ("work_read", "work_post", "permit"):
            self.assertIn(field, wake)
        self.assertNotIn("roundtable_act", wake)
        self.assertNotIn("请确认桌面端当前为个人账号", wake)

    def test_gate_failure_empty_round_and_work_mode(self):
        mid, initial, same = self.start_discussion(["web_chatgpt"])
        gate = dict(initial["active_tasks"][0], kind="round_gate", status="interrupted", seat_id="antigravity")
        failed = dict(initial, state_version=2, status="paused", pause_reason="gate_failed", active_tasks=[gate])
        empty = dict(failed, state_version=3, pause_reason="empty_round", active_tasks=[])
        result = self.run_roundtable(mid, [initial, failed, empty], """
            const personal = '⚠️ 请确认桌面端当前为个人账号（避免团队/共享账号泄露讨论）';
            label('🔗 复制唤醒口令').onclick();
            result.work = !!label(personal) && !result.copies[0].includes(personal) &&
              result.copies[0].includes('work_read') && result.copies[0].includes('work_post');
            await afterSync(pending);
            result.gate = !!label('重试统筹') && !!label('跳过进下一轮') && !label('跳过');
            await afterSync(pending);
            result.empty = !!label('本轮无人发言') && !label('继续').disabled;
            label('＋ 发起新圆桌').onclick();
            const form = find(root, n => n.tag === 'form');
            const mode = find(form, n => n.name === 'seat_mode');
            const gate = find(form, n => n.name === 'enable_round_gate');
            result.defaults = gate.checked && mode.value === 'mcp_agent';
            mode.value = 'web_relay';
            post = body => body;
            await mode.onchange();
            gate.checked = false;
            const include = find(form, n => n.name === 'include_context');
            include.checked = false;
            include.onchange();
            find(form, n => n.name === 'coordinator').value = 'codex';
            find(form, n => n.tag === 'input').value = '新场';
            find(form, n => n.tag === 'textarea').value = '问题';
            post = () => { throw new Error('offline'); };
            await afterSync(() => form.onsubmit({preventDefault() {}}));
        """, unchanged=dict(same, state_version=3))
        self.assertTrue(all(result[k] for k in ("work", "gate", "empty", "defaults")))
        self.assertEqual(result["paths"], [BASE + "/seat-mode", MEETINGS])
        self.assertEqual(result["writes"][0], dict(seat_id="web_chatgpt", adapter_type="web_relay"))
        self.assertFalse(result["writes"][1]["enable_round_gate"])
        self.assertFalse(result["writes"][1]["include_context"])
        self.assertEqual(result["writes"][1]["coordinator"], "codex")

    def test_uncertain_mode_reloads_seats_and_binds_new_meeting(self):
        mid, initial, same = self.start_discussion(["web_gemini"])
        result = self.run_roundtable(mid, [initial], """
            label('＋ 发起新圆桌').onclick();
            const form = find(root, n => n.tag === 'form');
            const mode = find(form, n => n.name === 'seat_mode');
            find(form, n => n.value === 'web_chatgpt').checked = true;
            mode.value = 'web_relay';
            post = () => {
              replies['/api/roundtable/seats'].items = replies['/api/roundtable/seats'].items.map(s =>
                s.seat_id === 'web_chatgpt' ? Object.assign({}, s, {adapter_type: 'web_relay'}) : s);
              throw new Error('offline');
            };
            await mode.onchange();
            result.mode = mode.value;
            find(form, n => n.tag === 'input').value = '会';
            find(form, n => n.tag === 'textarea').value = '题';
            await afterSync(() => form.onsubmit({preventDefault() {}}));
        """, unchanged=same)
        self.assertEqual(result["reads"].count(BASE + "/seats"), 2)
        self.assertEqual(result["mode"], "web_relay")
        self.assertEqual(result["writes"][-1]["expected_seat_modes"], {"web_chatgpt": "web_relay"})

    def test_mode_and_start_reenable_when_save_and_reload_both_fail(self):
        mid, initial, same = self.start_discussion(["web_gemini"])
        result = self.run_roundtable(mid, [initial], """
            label('＋ 发起新圆桌').onclick();
            const form = find(root, n => n.tag === 'form');
            const mode = find(form, n => n.name === 'seat_mode');
            const start = find(form, n => n.tag === 'button' && n.type === 'submit');
            mode.value = 'web_relay';
            post = () => {
              delete replies['/api/roundtable/seats'];
              throw new Error('offline');
            };
            const request = mode.onchange();
            result.busy = mode.disabled && start.disabled;
            await request;
            result.ready = !mode.disabled && !start.disabled;
            result.visibleError = !!label('无法确认当前通道，请重新选择通道');
        """, unchanged=same)
        self.assertTrue(result["busy"])
        self.assertTrue(result["ready"])
        self.assertTrue(result["visibleError"])

    def test_task_and_action_replay_expires_with_semantic_progress(self):
        mid, initial, same = self.start_discussion(["web_gemini"])
        task, = initial["active_tasks"]
        changed = dict(initial, state_version=2, max_rounds=7)
        retry = dict(changed, state_version=3, active_tasks=[dict(task, attempt_no=2)])
        result = self.run_roundtable(mid, [initial, same, changed, changed, retry], """
            post = () => { throw new Error('offline'); };
            await click('加 2 轮');
            await click('加 2 轮');
            await click('加 1 轮');
            await click('跳过');
            await click('跳过');
        """, unchanged=dict(same, state_version=3))
        a, b, c, first, second = result["writes"]
        self.assertEqual(a, b)
        self.assertEqual((c["count"], c["expected_state_version"]), (1, 2))
        self.assertNotEqual(a["request_id"], c["request_id"])
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.assertEqual(second["expected_state_version"], 3)

    def test_actual_work_alert_target_and_dynamic_reserve_count(self):
        mid, initial, same = self.start_discussion(["web_chatgpt"])
        second = dict(initial["active_tasks"][0], task_id="Tsecond", seat_id="other")
        initial["active_tasks"].append(second)
        initial["mcp_health"] = dict(status="thinking_timeout", task_id="Tsecond", message="第二席 思考超时")
        result = self.run_roundtable(mid, [initial], """
            result.other = !!label('第二席 思考超时');
            post = () => ({});
            await click('本轮跳过');
            const seats = replies['/assets/rt_avatars.json'].seats;
            seats.splice(seats.findIndex(s => s.stage === 2), 1);
            label('🎨 外观与昵称').onclick();
            result.count = !!label('预备模型昵称（' + seats.filter(s => s.stage === 2).length + ' 位）');
        """, unchanged=same)
        self.assertTrue(result["count"] and result["other"])
        self.assertEqual(result["paths"], [BASE + "/tasks/Tsecond/action"])

    def test_copy_posts_token_and_surfaces_conflict(self):
        mid, initial, same = self.start_discussion(["web_gemini"])
        result = self.run_roundtable(mid, [initial], """
            post = () => ({error: {code: 'VERSION_CONFLICT'}});
            await click('📋 一键复制转发给 Gemini');
        """, unchanged=same)
        copied, = result["writes"]
        self.assertEqual([copied[k] for k in ("expected_epoch", "expected_attempt", "expected_rev")], [0, 1, 1])
        self.assertIn("重新复制", result["notices"][-1])
        self.assertEqual(result["copies"], [])
        result = self.run_roundtable(mid, [initial], """
            post = body => body.action === 'prompt' ? {prompt_text: '现场复核'} : {};
            await click('📋 一键复制转发给 Gemini');
        """, unchanged=same)
        self.assertEqual([row["action"] for row in result["writes"]], ["prompt", "copied"])
        self.assertEqual(result["copies"], ["现场复核"])
        result = self.run_roundtable(mid, [initial], """
            window.MemHubBridge.copyText = async () => false;
            post = body => body.action === 'prompt' ? {prompt_text:'手动复制的原修订'} :
              {error:{code:'VERSION_CONFLICT'}};
            const build = document.createElement;
            await new Promise(resolve => {
              document.createElement = tag => Object.assign(build(tag), {select:resolve});
              label('📋 一键复制转发给 Gemini').onclick();
            });
            result.before = result.writes.map(p => p.action);
            await click('已手动复制');
        """, unchanged=same)
        self.assertEqual(result["before"], ["prompt", "prompt"])
        self.assertEqual(result["writes"][-1]["action"], "copied")
        self.assertEqual(result["writes"][-1]["expected_rev"], initial["active_tasks"][0]["prompt_rev"])
        self.assertIn("重新复制", result["notices"][-1])

    def test_workspace_switch_requires_opt_in_and_allows_manual_override(self):
        folder = self.root / "示例 工程"
        folder.mkdir()
        self.hub.record("demo", "fact", "信息", "资料", sync=False)
        self.hub.local_state.record_scope_binding(str(folder), "demo")
        scopes = self.api("/api/overview")["scopes"]
        mid, initial, unchanged = self.start_discussion(["web_gemini"])
        result = self.run_roundtable(mid, [initial], """
            result.noBadge = !label('📂 只读工作区');
            label('＋ 发起新圆桌').onclick();
            const form = find(root, n => n.tag === 'form');
            find(form, n => n.tag === 'input').value = '新会议';
            find(form, n => n.tag === 'textarea').value = '交流';
            const project = label('关联项目').children[0];
            const allow = find(form, n => n.type === 'checkbox' && n.name === 'allow_workspace');
            const path = find(form, n => n.name === 'workspace_path');
            const panel = find(form, n => n.className === 'rt-workspace');
            const toggle = on => { allow.checked = on; allow.onchange(); };
            const submit = () => form.onsubmit({preventDefault() {}});
            post = () => { throw new Error('offline'); };
            project.value = 'demo';
            project.onchange();
            result.off = !allow.checked && panel.hidden && path.disabled && !path.required;
            await afterSync(submit);
            toggle(true);
            result.on = !panel.hidden && !path.disabled && path.required
              && !!label('允许本机席位只读查阅工作区') && !!label('仅本机自动席位可只读查阅源码；涉密目录勿与外部网页席位混跑');
            result.suggested = path.value;
            project.value = '';
            project.onchange();
            result.cleared = !path.value;
            path.value = '  ';
            await submit();
            result.blocked = result.writes.length === 1 && !!find(form, n => n.className === 'rt-error').textContent;
            path.value = fixture.manual;
            await afterSync(submit);
            toggle(false);
            await afterSync(submit);
        """, scopes=scopes, manual=str(self.root / "手工路径"), unchanged=unchanged)
        for key in ("noBadge", "off", "on", "cleared", "blocked"):
            self.assertTrue(result[key], key)
        self.assertEqual(result["suggested"], os.path.normcase(str(folder)))
        off, manual, disabled = result["writes"]
        self.assertEqual(off["scope"], "demo")
        self.assertNotIn("workspace_path", off)
        self.assertIsNone(manual["scope"])
        self.assertEqual(manual["workspace_path"], str(self.root / "手工路径"))
        self.assertNotIn("workspace_path", disabled)
        self.hub.local_state.record_scope_binding(str(self.root), "demo")
        self.assertNotIn("workspace_path", self.api("/api/overview")["scopes"][0])

    def test_workspace_header_uses_local_detail_and_web_prompt_stays_fenced(self):
        folder = self.root / "示例 & 工程"
        folder.mkdir()
        args = dict(title="读源码", topic="边界", seat_ids=["web_gemini"], request_id="create")
        self.api(MEETINGS, dict(args, workspace_path="relative"), status=400)
        mid = self.api(MEETINGS, dict(args, workspace_path=str(folder)))["meeting_id"]
        initial = self.api(BASE + "/poll?meeting_id=" + mid)
        self.assertIn("不要使用工具", initial["active_tasks"][0]["prompt_text"])
        self.assertNotIn(os.path.normcase(str(folder)), initial["active_tasks"][0]["prompt_text"])
        result = self.run_roundtable(mid, [initial], """
            const head = find(root, n => n.className === 'rt-head');
            const badge = find(head, n => n.textContent === '📂 只读工作区');
            result.path = badge && badge.title;
        """)
        self.assertEqual(result["path"], os.path.normcase(str(folder)))

    def test_preview_skin_presets_and_save_without_losing_draft(self):
        mid, _, unchanged = self.start_discussion(["web_gemini"])
        path = MEETINGS + "/" + mid + "/ingest"
        body = dict(raw_text="TARGET: 全员\nSUMMARY: 你好", request_id="hi")
        choice, = self.api(path, body)["candidates"]
        self.api(path, dict(body, forced_task_id=choice["task_id"], forced_receipt=choice["receipt"]))
        initial = self.api(BASE + "/poll?meeting_id=" + mid)
        result = self.run_roundtable(mid, [initial], """
            const composer = find(root, n => n.tag === 'textarea');
            composer.value = '保留我的草稿';
            composer.oninput();
            const log = find(root, n => n.className === 'rt-messages');
            const image = (box, ending) => !!find(box, n => n.src && n.src.endsWith(ending));
            result.initial = image(log, 'storybook_host_raiden.webp') && image(log, 'storybook_web_gemini.webp');
            result.mention = !!label('@全员') && !label('@@全员');
            label('🎨 外观与昵称').onclick();
            const form = find(root, n => n.tag === 'form');
            const details = find(form, n => n.tag === 'details');
            const choose = text => find(form, n => n.onclick && n.children.some(c => c.textContent === text)).onclick();
            const nick = who => find(form, n => n.attrs['aria-label'] === who + ' 的昵称');
            const submit = () => form.onsubmit({preventDefault() {}});
            result.themes = find(form, n => n.className === 'rt-themes').children.map(n => n.attrs['aria-label']);
            result.hosts = find(form, n => n.className === 'rt-hosts').children.map(n => n.attrs['aria-label']);
            choose('趴桌萌贴 Q 版');
            choose('三月七');
            label('饲养员').onclick();
            label('圣女').onclick();
            result.preview = image(details, 'sticker_kimi.webp') && image(form, 'sticker_claude_saint.webp')
              && image(details, 'sticker_hunyuan.webp')
              && image(details, 'sticker_wenxin.webp')
              && !image(log, 'sticker_web_gemini.webp');
            label('一键填入社区热梗名').onclick();
            result.fun = [nick('Codex').value, nick('Gemini').value, nick('Claude').value];
            label('恢复默认名').onclick();
            result.reset = nick('Codex').value;
            label('防御龙').onclick();
            result.pressed = label('防御龙').attrs['aria-pressed'];
            const kimi = nick('Kimi');
            kimi.value = ' ';
            kimi.oninput();
            await submit();
            result.invalid = details.open && !result.writes.length;
            kimi.value = ' 小月亮 ';
            kimi.oninput();
            post = body => ({appearance: body, seats: replies['/api/roundtable/seats'].items.map(
              s => Object.assign({}, s, {display_name: body.seat_names[s.seat_id]}))});
            await submit();
            result.saved = image(log, 'sticker_host_march7th.webp') && image(log, 'sticker_web_gemini.webp')
              && !!label('饲养员插话') && !!result.notices.length;
            result.draft = composer.value;
            label('＋ 发起新圆桌').onclick();
            const choices = find(root, n => n.className === 'rt-choices');
            result.newRoom = image(choices, 'sticker_claude_saint.webp') && !!find(choices, n => n.textContent === '防御龙');
        """, unchanged=unchanged)
        self.assertEqual(result["themes"], ["绘本柔光 Q 版", "趴桌萌贴 Q 版"])
        self.assertEqual(result["hosts"], ["雷电将军", "昔涟", "星", "三月七"])
        for key in ("initial", "mention", "preview", "invalid", "saved", "newRoom"):
            self.assertTrue(result[key], key)
        self.assertEqual(result["fun"], ["防御龙", "哈基咪", "克劳德大小姐"])
        self.assertEqual((result["reset"], result["pressed"], result["draft"]), ("Codex", "true", "保留我的草稿"))
        body, = result["writes"]
        self.assertEqual(body["seat_names"]["kimi"], "小月亮")
        self.assertEqual(body["seat_skins"], {"claude": "claude_saint"})
        self.assertEqual(self.api(APPEARANCE, body)["appearance"], body)

    def test_cancel_preview_keeps_live_avatars_and_names(self):
        self.server.roundtable.stop()
        mid, initial, _ = self.start_discussion(["claude"])
        initial["leader_online"] = True
        initial["running_seat_ids"] = ["claude"]
        initial["active_tasks"][0]["status"] = "running"
        result = self.run_roundtable(mid, [initial], """
            label('🎨 外观与昵称').onclick();
            label('圣女').onclick();
            label('一键填入社区热梗名').onclick();
            label('取消').onclick();
            const thinking = find(root, n => n.className === 'rt-task rt-thinking');
            result.kept = !!find(thinking, n => n.src && n.src.endsWith('storybook_claude.webp'))
              && !!find(thinking, n => n.dataset.state === 'thinking')
              && !!find(thinking, n => n.textContent === 'Claude 正在思考…');
        """)
        self.assertTrue(result["kept"])
        self.assertFalse(result["writes"])

    def test_incremental_poll_respects_visibility_and_scroll_position(self):
        meeting = self.api(MEETINGS, dict(title="聊聊阅读", topic="怎么安排", seat_ids=["web_gemini"], request_id="a"))
        mid = meeting["meeting_id"]
        url = MEETINGS + "/" + mid
        poll = BASE + "/poll?meeting_id=" + mid
        initial = self.api(poll)
        self.api(url + "/action", dict(action="pause", request_id="b"))
        paused = self.api(poll + "&state_version=1")
        self.api(url + "/interject", dict(text="<b>保留原文</b>", request_id="c"))
        message = self.api(poll + "&state_version=2")
        result = self.run_roundtable(mid, [initial, paused, message], """
            const flow = find(root, n => n.onscroll);
            const more = label('↓ 有新消息');
            flow.scrollTop = 18;
            flow.onscroll();
            await afterSync(pending);
            result.pills = [!more.hidden];
            document.visibilityState = 'hidden';
            document.visibilitychange();
            result.hidden = !pending;
            document.visibilityState = 'visible';
            await afterSync(document.visibilitychange);
            result.pills.push(!more.hidden);
            result.scroll = flow.scrollTop;
            result.safe = !!label('<b>保留原文</b>');
        """)
        self.assertEqual(result["hiddenReads"], 0)
        self.assertTrue(result["hidden"] and result["stopped"])
        self.assertEqual(result["pills"], [False, True])
        self.assertEqual(result["scroll"], 18)
        self.assertTrue(result["safe"])
        self.assertEqual(result["delays"], [3000, 3000, 3000])
        self.assertEqual([s for s in result["reads"] if s.startswith(poll)],
                         [poll + "&after_id=0&state_version=" + str(v) for v in (-1, 1, 2)])

    def start_discussion(self, seats):
        mid = self.api(MEETINGS, dict(title="讨论", topic="读书", seat_ids=seats, request_id="create",
                                      enable_round_gate=False))["meeting_id"]
        poll = BASE + "/poll?meeting_id=" + mid
        return mid, self.api(poll), self.api(poll + "&state_version=1")

    def test_late_ready_receipt_cannot_reopen_finalized_meeting(self):
        mid, initial, _ = self.start_discussion(["web_gemini"])
        ready = self.api(MEETINGS + "/" + mid + "/action", dict(action="ready_finalize", request_id="end"))
        store = RoundtableStore(self.root)
        store.save_finalize_plan(mid, finalize_plan_json="[]", request_id="plan")
        done = store.finalize_meeting(mid, final_summary="已定案", linked_memory_ids=[], request_id="done")
        poll = BASE + "/poll?meeting_id=" + mid
        result = self.run_roundtable(mid, [initial, self.api(poll)], """
            let release;
            post = () => new Promise(resolve => { release = resolve; });
            label('✅ 一键结束会议').onclick();
            await afterSync(pending);
            result.before = !!label('已定案 · 查看会议结论');
            await afterSync(() => release(fixture.ready));
            result.after = !!label('已定案 · 查看会议结论') && !label('复制收尾口令');
        """, ready=ready, unchanged=self.api(poll + "&state_version=" + str(done["state_version"])))
        self.assertTrue(result["before"] and result["after"])
        self.assertEqual(result["writes"][0]["expected_state_version"], initial["state_version"])
        self.assertIn("state_version=" + str(done["state_version"]), result["reads"][-1])

    def test_uncertain_writes_keep_identity_until_confirmed_or_edited(self):
        mid, initial, unchanged = self.start_discussion(["web_gemini"])
        result = self.run_roundtable(mid, [initial], """
            const input = find(root, n => n.tag === 'textarea');
            function type(text) { input.value = text; input.oninput(); }
            post = () => { throw new Error('offline'); };
            type('内容');
            await click('群主插话');
            await click('群主插话');
            type('改动');
            type('内容');
            await click('群主插话');
            post = () => ({error: {code: 'INVALID_ARGUMENT'}});
            await click('群主插话');
            post = () => ({status: 'active'});
            await click('群主插话');
            type('内容');
            await click('群主插话');
            label('＋ 发起新圆桌').onclick();
            const form = find(root, n => n.tag === 'form');
            find(form, n => n.tag === 'input').value = '新会议';
            find(form, n => n.tag === 'textarea').value = '讨论内容';
            post = () => { throw new Error('offline'); };
            const submit = () => afterSync(() => form.onsubmit({preventDefault() {}}));
            await submit();
            await submit();
        """, unchanged=unchanged)
        writes = result["writes"]
        self.assertEqual(writes[0], writes[1])
        self.assertEqual(writes[2], writes[3])
        self.assertEqual(writes[6], writes[7])
        self.assertEqual(len({w["request_id"] for w in writes}), 5)

    def test_attribution_preserves_task_and_guest_alias_on_retry(self):
        self.server.roundtable.store.set_seat_mode("web_chatgpt", "web_relay")
        self.api(APPEARANCE, dict(seat_names={"web_gemini": "小星"}))
        mid, initial, unchanged = self.start_discussion(["web_chatgpt", "web_gemini"])
        pick = self.api(MEETINGS + "/" + mid + "/ingest", dict(raw_text="观点", request_id="pick"))
        candidate = next(t for t in pick["candidates"] if t["seat_id"] == "web_gemini")
        candidate["display_name"] = "旧昵称"
        result = self.run_roundtable(mid, [initial], """
            const input = find(root, n => n.tag === 'textarea');
            input.value = '观点';
            input.oninput();
            post = () => fixture.pick;
            await click('提交网页回复');
            const choice = label('小星');
            result.alias = choice.textContent;
            post = () => { throw new Error('offline'); };
            await afterSync(choice.onclick);
            await afterSync(choice.onclick);
        """, pick=pick, unchanged=unchanged)
        _, first, retry = result["writes"]
        self.assertEqual(first["forced_seat_id"], candidate["seat_id"])
        self.assertEqual(first.get("forced_task_id"), candidate["task_id"])
        self.assertEqual(first["forced_receipt"], candidate["receipt"])
        self.assertEqual(first, retry)
        self.assertEqual(result["alias"], "小星")

    def test_wake_commands_are_bound_to_each_task_and_outgoing_prompt_is_blocked(self):
        use_mcp_seats(RoundtableStore(self.root), "antigravity", "claude")
        self.api(APPEARANCE, dict(seat_names={"claude": "小橙"}))
        mid, initial, _ = self.start_discussion(["antigravity"])
        review = self.api(MEETINGS + "/" + mid + "/action", dict(action="claude_review", request_id="review"))
        snapshot = self.api(BASE + "/poll?meeting_id=" + mid)
        result = self.run_roundtable(mid, [snapshot], """
            const input = find(root, n => n.tag === 'textarea');
            input.value = '<<<RT_PROMPT>>> 发给嘉宾的问题';
            input.oninput();
            label('群主插话').onclick();
            label('🔗 复制唤醒口令').onclick();
            const reviewCard = find(root, n => n.children.some(c => c.textContent === '小橙 冷审'));
            find(reviewCard, n => n.textContent === '🔗 复制唤醒口令').onclick();
            label('＋ 发起新圆桌').onclick();
            result.warning = !!find(root, n => (n.textContent || '').includes('高度机密'));
        """)
        self.assertFalse(result["writes"])
        self.assertIn("提交网页回复", result["notices"][0])
        self.assertTrue(result["warning"])
        self.assertEqual(len(result["copies"]), 2)
        for text, task in zip(result["copies"], [initial["active_tasks"][0], review]):
            self.assertIn("for_task_id=" + task["task_id"], text)
            self.assertIn("CONSENSUS: YES/NO", text)

    def test_auto_review_thinking_and_paused_archive_without_conclusion(self):
        self.server.roundtable.stop()
        mid, initial, _ = self.start_discussion(["antigravity"])
        store = RoundtableStore(self.root)
        store.request_claude_review(mid, request_id="review")
        poll = BASE + "/poll?meeting_id=" + mid
        queued = self.api(poll)
        store.claim_next_pending_auto_task()
        running = self.api(poll)
        for state in (initial, queued, running):
            state["leader_online"] = True
        result = self.run_roundtable(mid, [initial, queued, running], """
            const archive = () => find(root, n => n.textContent === '归档' && n.className !== 'rt-filter');
            result.early = archive().disabled && archive().title;
            result.states = [];
            for (let i = 0; i < 2; i++) {
              await afterSync(pending);
              const card = find(root, n => n.className === 'rt-task rt-thinking');
              result.states.push(!!card && !!find(card, n => (n.textContent || '').includes('冷审')) &&
                !!find(card, n => n.textContent === '跳过') && !label('🔗 复制唤醒口令') &&
                label('继续').disabled && !archive().disabled);
            }
            post = () => ({});
            await afterSync(archive().onclick);
            result.noConclusion = !!label('讨论记录已归档，未定案。') && !label('已归档 · 查看会议结论');
        """, unchanged=dict(running, state_version=running["state_version"] + 1, status="archived",
                          pause_reason=None, active_tasks=[], running_seat_ids=[]))
        self.assertEqual(result["early"], "暂停或定案后就能归档")
        self.assertEqual(result["states"], [True, True])
        self.assertTrue(result["noConclusion"])
        self.assertEqual([w["action"] for w in result["writes"]], ["archive"])

    def test_retry_uses_cancelled_meeting_version(self):
        mid, _, _ = self.start_discussion(["web_chatgpt"])
        self.api(MEETINGS + "/" + mid + "/action", dict(action="cancel", request_id="cancel"))
        poll = BASE + "/poll?meeting_id=" + mid
        cancelled = self.api(poll)
        result = self.run_roundtable(mid, [cancelled], """
            post = () => ({});
            await click('重试');
        """, unchanged=self.api(poll + "&state_version=2"))
        retry, = result["writes"]
        self.assertEqual(retry["action"], "retry")
        self.assertEqual(retry["expected_state_version"], cancelled["state_version"])

    def test_round_retry_freezes_version_and_conflict_refreshes_it(self):
        mid, initial, _ = self.start_discussion(["web_gemini"])
        self.api(MEETINGS + "/" + mid + "/interject", dict(text="补充", request_id="host"))
        poll = BASE + "/poll?meeting_id=" + mid
        result = self.run_roundtable(mid, [initial, self.api(poll)], """
            post = () => { throw new Error('offline'); };
            await click('加 2 轮');
            post = () => ({error: {code: 'VERSION_CONFLICT'}});
            await click('加 2 轮');
            post = () => ({});
            await click('加 2 轮');
            await click('取消本轮');
            await click('跳过');
        """, unchanged=self.api(poll + "&after_id=1&state_version=2"))
        first, retry, fresh, cancel, skip = result["writes"]
        self.assertEqual(first, retry)
        self.assertNotEqual(first["request_id"], fresh["request_id"])
        self.assertEqual([w.get("expected_state_version") for w in (first, fresh, cancel, skip)], [1, 2, 2, 2])
        self.assertIn("会议", result["notices"][-1])


class ReadOnlyStdioTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))

    def readonly_peer(self):
        with patch("tests.test_mcp.arguments", return_value=[*arguments(self.root), "--readonly"]):
            peer = PipePeer(self, "readonly", agent="codex")
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo=dict(name="readonly-test", version="1")))
        peer.receive(1)
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        self.assertCountEqual([t["name"] for t in peer.receive(2)["tools"]],
                              ["memory_recall", "memory_meta", "memory_timeline", READ])
        return peer

    def snapshot(self):
        return {p.relative_to(self.root): (p.stat().st_mtime_ns, p.read_bytes()) if p.is_file() else None
                for p in self.root.rglob("*") if p.name != "readonly.stderr"}

    def test_cold_readonly_denies_writes_without_creating_database(self):
        peer = self.readonly_peer()
        self.assertEqual(peer.call(3, READ, action="list"), {"items": []})
        for i, name in enumerate(("memory_record", "memory_supersede", "memory_handoff", "memory_sync_md", ACT), 4):
            peer.rejected(i, name, {}, code="UNKNOWN_TOOL")
        peer.rejected(9, "memory_meta", {}, code="IO_ERROR")
        peer.close()
        self.assertEqual(peer.proc.returncode, 0)
        self.assertEqual(self.snapshot(), {})

    def test_readonly_task_and_wait_do_not_claim_or_renew(self):
        rt = RoundtableStore(self.root)
        mid = rt.create_meeting(title="只读", topic="题", seat_ids=["web_chatgpt"], request_id="m")["meeting_id"]
        # V1 需要标明仅有独立模块，避免把无归属的旧库误当新安装。
        create_layout(self.root, has_main=False)
        task, = rt.read_detail(mid)["active_tasks"]
        peer = self.readonly_peer()
        view = peer.call(3, READ, action="detail", meeting_id=mid, for_task_id=task["task_id"], wait_s=1)
        self.assertIn(task["task_id"], view["turn_prompt"])
        self.assertFalse((self.root / "data/rt_mcp_hb").exists())
        self.assertFalse((self.root / "data/hub.sqlite3").exists())

    def test_existing_pending_view_and_drift_state_untouched(self):
        hub = Service(self.root)
        for host in ("codex", "antigravity"):
            folder = self.root / host
            folder.mkdir()
            (folder / "AGENTS.md").write_text(f"{host} 端的规则\n## 宿主专属\n本机", "utf-8")
            set_host_root(self.root, host, folder)
        self.assertTrue(evaluate_prompts(self.root)["drift_fp"])
        hub.record("demo", "fact", "已同步", "已落盘")
        rec = hub.record("demo", "fact", "待读", "待同步记录", sync=False)
        before = self.snapshot()
        peer = self.readonly_peer()
        self.assertNotIn("prompt_drift", peer.call(3, "memory_meta", scope="demo"))
        self.assertIn("待同步记录", compact(peer.call(4, "memory_recall", scope="demo")))
        self.assertIn("待同步记录", compact(peer.call(5, "memory_timeline", mid=rec["mid"])))
        peer.rejected(6, "memory_sync_md", dict(check=True), code="UNKNOWN_TOOL")
        peer.rejected(7, ACT, dict(action="create", request_id="no", title="不创建", topic="讨论",
                                   seat_ids=["web_gemini"]), code="UNKNOWN_TOOL")
        peer.close()
        self.assertEqual(peer.proc.returncode, 0)
        self.assertFalse((self.root / "data/drift_seen").exists())
        self.assertEqual(self.snapshot(), before)


class RoundtableStdioTests(ClipboardWebCase):
    def test_saved_names_in_codex_and_stdio_post(self):
        store = RoundtableStore(self.root)
        use_mcp_seats(store, "claude")
        seat = next(s for s in store.list_seats() if s["seat_id"] == "codex")
        store.upsert_seat(dict(seat, config_json=compact(dict(explicit_bin=str(self.root / "LOCAL_ONLY.exe")))))
        entered, release = threading.Event(), threading.Event()
        prompts = []

        class LocalSeat:
            def run_turn(self, **kwargs):
                prompts.append(kwargs["prompt"])
                entered.set()
                if not release.wait(10):
                    raise RuntimeError("本地席位未放行")
                return AdapterResult("TARGET: @克劳德大小姐\nSUMMARY: 先看预算")

        self.start(adapter_factory=lambda *args: LocalSeat())
        self.addCleanup(release.set)
        self.api(APPEARANCE, dict(seat_names={"codex": "防御龙", "claude": "克劳德大小姐"}, host_name="饲养员"))
        peer = self.peer("claude")
        mid = peer.call(3, ACT, action="create", title="讨论", topic="行程", request_id="m",
                        seat_ids=["codex", "claude"])["meeting_id"]
        self.assertTrue(entered.wait(5))
        self.assertIn("防御龙（席位 ID: codex）", prompts[0])
        self.assertIn('"host_name":"饲养员"', prompts[0])
        self.api(MEETINGS + "/" + mid + "/interject", dict(text="补充", request_id="host"))
        detail = dict(action="detail", meeting_id=mid)
        state = peer.call(4, READ, **detail)
        task = next(t for t in state["active_tasks"] if t["seat_id"] == "claude")
        tid = task["task_id"]
        view = peer.call(5, READ, **detail, for_task_id=tid)
        self.assertNotIn("LOCAL_ONLY", compact(view))
        self.assertNotIn("LOCAL_ONLY", compact(peer.call(41, READ, **detail, for_seat_id="claude")))
        prompt = view["turn_prompt"]
        self.assertIn("克劳德大小姐（席位 ID: claude）", prompt)
        self.assertIn('"sender_name":"饲养员"', prompt)
        posted = peer.call(6, ACT, action="post", task_id=tid, generation_epoch=0, request_id="reply",
                           attempt_no=task["attempt_no"], prompt_rev=task["prompt_rev"],
                           raw_text="TARGET: @防御龙\nSUMMARY: 同意")
        self.api(MEETINGS + "/" + mid + "/action", dict(action="pause", request_id="pause"))
        release.set()
        data = peer.call(7, READ, **detail, wait_s=5, after_state_version=posted["state_version"] + 1)
        self.assertEqual([(m["sender_name"], m["target_seat_id"], m["target_label"]) for m in data["messages"]],
                         [("饲养员", None, None), ("克劳德大小姐", "codex", "@防御龙"),
                          ("防御龙", "claude", "@克劳德大小姐")])

    def peer(self, name):
        peer = PipePeer(self, name, agent=name)
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo=dict(name="rt-peer", version="1")))
        peer.receive(1)
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        definitions = {t["name"]: t for t in peer.receive(2)["tools"]}
        tools = {name: t["inputSchema"] for name, t in definitions.items()}
        self.assertIn("外部网页", definitions[ACT]["description"])
        self.assertIn("for_seat_id", tools[READ]["properties"])
        self.assertTrue(tools[ACT]["properties"]["enable_round_gate"]["default"])
        self.assertNotIn("workspace_path", tools[READ]["properties"])
        self.assertNotIn("workspace_path", tools[ACT]["required"])
        self.assertEqual(tools[ACT]["properties"]["workspace_path"], tools["memory_meta"]["properties"]["workspace_path"])
        for name in (ACT, READ):
            for key, spec in tools[name]["properties"].items():
                if key == "expected_seat_modes":
                    self.assertEqual(spec["type"], "object")
                    self.assertEqual(spec["additionalProperties"]["type"], "string")
                else:
                    self.assertIn(spec["type"], ("string", "integer", "boolean", "array"))
        return peer

    def test_stdio_create_post_wait_review_replay_and_finalize(self):
        use_mcp_seats(RoundtableStore(self.root), "antigravity", "claude")
        RoundtableStore(self.root).set_seat_mode("web_chatgpt", "web_relay")
        self.start()
        peer = self.peer("antigravity")
        peer.rejected(3, ACT, dict(action="create"))
        peer.rejected(4, READ, dict(action="detail", wait_s=31))
        peer.rejected(5, ACT, dict(action="save_finalize_plan", request_id="bad", finalize_plan_json=[]))
        args = dict(action="create", title="讨论会", topic="主题", scope="demo", seat_ids=["antigravity", "web_chatgpt"],
                    request_id="create", expected_seat_modes={"web_chatgpt": "web_relay"},
                    expected_context=self.api(BASE + "/context?scope=demo")["revision"])
        peer.rejected(101, ACT, dict(args, expected_context="0" * 64), "VERSION_CONFLICT")
        m = peer.call(6, ACT, **args)
        self.assertEqual(m["initiator"], "antigravity")
        self.assertEqual(peer.call(7, ACT, **args), m)
        mid = m["meeting_id"]
        detail = dict(action="detail", meeting_id=mid)
        self.assertEqual(peer.call(8, READ, action="list")["items"][0]["meeting_id"], mid)
        d = peer.call(9, READ, **detail, wait_s=5)
        self.assertNotIn("prompt_text", compact(d))
        web = next(t for t in d["active_tasks"] if t["kind"] == "web_relay")
        task = next(t for t in d["active_tasks"] if t["kind"] == "mcp_turn")
        post = dict(action="post", task_id=task["task_id"], generation_epoch=task["generation_epoch"],
                    attempt_no=task["attempt_no"], prompt_rev=task["prompt_rev"],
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
        d = peer.call(17, READ, **detail, after_msg_id=result["msg_id"], limit=1, max_chars=4)
        self.assertEqual(d["messages"][0]["msg_type"], "review")
        self.assertEqual(d["meeting"]["current_round"], 1)
        self.api(url, dict(action="ready_finalize", request_id="ready"))
        memory = dict(request_id=mid + "-1", scope="demo", title="定案", actor="antigravity", body="内容", kind="fact")
        plan = compact([dict(tool="memory_record", args=memory)])
        draft = dict(action="save_finalize_plan", meeting_id=mid, request_id="plan", finalize_plan_json=plan)
        peer.rejected(18, ACT, dict(draft, finalize_plan_json="[{}]"))
        grant = peer.call(19, ACT, **draft)
        first = peer.call(20, "memory_record", **memory, finalize_token=grant["finalize_token"])
        second = self.peer("claude")
        stored = second.call(21, READ, **detail)["meeting"]["finalize_plan_json"]
        self.assertEqual(stored, plan)
        self.assertEqual(second.call(22, "memory_record", **json.loads(stored)[0]["args"]), first)
        takeover = second.call(30, ACT, **dict(draft, request_id="takeover", takeover=True,
                                              expected_state_version=grant["state_version"]))
        self.assertEqual(takeover["completed"], {memory["request_id"]: first["mid"]})
        self.assertFalse(takeover["pending"])
        final = dict(action="finalize", meeting_id=mid, request_id="done", final_summary="确定",
                     linked_memory_ids=[first["mid"]], finalize_token=takeover["finalize_token"])
        done = second.call(23, ACT, **final)
        self.assertEqual(done["status"], "finalized")
        self.assertEqual(peer.call(24, ACT, **final), done)
        self.assertEqual(self.hub.verify()["versions"], 1)
        self.api(url, dict(action="archive", request_id="archive"))
        self.assertEqual(peer.call(25, READ, **detail)["meeting"]["status"], "archived")

    def test_pure_mcp_first_round_privacy_and_ready_finalize(self):
        use_mcp_seats(RoundtableStore(self.root), "antigravity", "claude")
        peer = self.peer("window")
        m = peer.call(3, ACT, action="create", title="独立破题", topic="议题", enable_round_gate=False,
                      seat_ids=["antigravity", "claude"], request_id="meeting")
        self.assertEqual(m["enable_round_gate"], 0)
        mid = m["meeting_id"]
        detail = dict(action="detail", meeting_id=mid)
        a, b = peer.call(4, READ, **detail)["active_tasks"]
        post = dict(action="post", request_id="a", generation_epoch=0, task_id=a["task_id"],
                    attempt_no=a["attempt_no"], prompt_rev=a["prompt_rev"])
        peer.rejected(5, ACT, dict(post, raw_text="x"*131073))
        peer.call(6, ACT, **post, raw_text="SUMMARY: 隐藏摘要\n<<<RT_BODY>>>\n隐藏正文")
        view = peer.call(7, READ, **detail, for_task_id=b["task_id"], include_full=True)
        self.assertNotIn("隐藏", compact(view))
        hb_path = self.root / "data/rt_mcp_hb" / (mid + ".json")
        claim = json.loads(hb_path.read_text("utf-8"))
        waiting = peer.call(14, READ, **detail, for_seat_id=b["seat_id"], wait_s=1,
                            after_state_version=view["meeting"]["state_version"])
        self.assertNotIn("隐藏", compact(waiting))
        heartbeat = json.loads(hb_path.read_text("utf-8"))
        self.assertGreater(heartbeat["last_seen_at"], claim["last_seen_at"])
        self.assertEqual(heartbeat["claimed_at"], claim["claimed_at"])
        self.assertIn("TASK: " + b["task_id"], view["turn_prompt"])
        self.assertIn("<<<RT_BODY>>>", view["turn_prompt"])
        peer.rejected(8, READ, dict(detail, for_task_id=a["task_id"]), code="INVALID_STATE")
        observer = peer.call(9, READ, **detail)
        self.assertIn("隐藏正文", compact(observer))
        ready = dict(action="ready_finalize", request_id="ready", meeting_id=mid)
        peer.rejected(10, ACT, dict(ready, expected_state_version=1), code="VERSION_CONFLICT")
        self.assertEqual(peer.call(11, ACT, **ready, expected_state_version=2)["pause_reason"], "ready_to_finalize")
        peer.call(12, ACT, action="save_finalize_plan", meeting_id=mid, request_id="plan", finalize_plan_json="[]")
        self.assertEqual(peer.call(13, ACT, action="finalize", meeting_id=mid, request_id="done",
                                   final_summary="不写记忆", linked_memory_ids=[],
                                   export_path=str(self.root / "LOCAL_ONLY.md"))["status"], "finalized")
        self.assertNotIn("LOCAL_ONLY", compact(peer.call(15, READ, **detail, for_seat_id=b["seat_id"])))

    def test_mcp_does_not_claim_auto_or_accept_its_post(self):
        peer = self.peer("agent")
        folder = self.root / "Workspace"
        folder.mkdir()
        peer.rejected(30, ACT, dict(action="create", title="独立", topic="不运行", seat_ids=["codex"],
                                    request_id="bad", workspace_path="."))
        m = peer.call(3, ACT, action="create", title="独立", topic="不运行", seat_ids=["codex"], request_id="one",
                      workspace_path=str(folder))
        detail = peer.call(31, READ, action="detail", meeting_id=m["meeting_id"])
        self.assertIsNone(detail["meeting"]["scope"])
        self.assertEqual(detail["meeting"]["workspace_path"], os.path.normcase(str(folder)))
        task, = RoundtableStore(self.root).read_detail(m["meeting_id"])["active_tasks"]
        self.assertEqual(task["status"], "pending")
        peer.rejected(4, ACT, dict(action="post", task_id=task["task_id"], generation_epoch=0, raw_text="伪造",
                                   request_id="spoof"), code="INVALID_STATE")
        self.assertFalse((self.root / "data/roundtable_engine.lock").exists())

    def test_web_discovers_first_database_created_by_stdio(self):
        entered = threading.Barrier(3)
        release = threading.Event()

        class LocalSeat:
            def run_turn(self, **kwargs):
                entered.wait(5)
                if not release.wait(8):
                    raise RuntimeError("本地席位未放行")
                return AdapterResult("新观点")

        self.start(adapter_factory=lambda *args: LocalSeat())
        self.addCleanup(release.set)
        peer = self.peer("window")
        m = peer.call(3, ACT, action="create", title="冷启动", topic="隔离", seat_ids=["codex", "antigravity"],
                      request_id="first")
        entered.wait(5)
        mid = m["meeting_id"]
        poll = self.api(BASE + "/poll?meeting_id=" + mid)
        self.assertTrue(poll["leader_online"])
        self.assertCountEqual(poll["running_seat_ids"], ["codex", "antigravity"])
        self.api(MEETINGS + "/" + mid + "/action", dict(action="pause", request_id="hold"))
        release.set()
        detail = peer.call(4, READ, action="detail", meeting_id=mid, after_state_version=poll["state_version"] + 1,
                           wait_s=5)
        self.assertEqual(detail["messages"][0]["full_text"], "新观点")
