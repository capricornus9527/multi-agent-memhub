"""真实回环 HTTP 和逐帧 stdio 共用同一隔离根。"""
import json
import re
import threading
from unittest.mock import patch
from xml.etree import ElementTree

from memhub.models import compact
from memhub.roundtable.adapters import AdapterResult
from memhub.roundtable.store import RoundtableStore
from tests.test_interfaces import request
from tests.test_mcp import PipePeer, frame
from tests.test_wave3_web import run_dialog_script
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
            status, _, _ = request(self.server.url, target=MEETINGS, method="POST", headers=headers, body=b"")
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
        candidate = next(t for t in self.api(base + "/ingest", reply)["candidates"] if t["seat_id"] == "web_gemini")
        self.api(base + "/ingest", dict(reply, forced_task_id=candidate["task_id"]))
        self.api(base + "/interject", dict(request_id="host", text="更新题意"))
        task, = self.api(BASE + "/poll?meeting_id=" + mid)["active_tasks"]
        task_url = BASE + "/tasks/" + task["task_id"] + "/action"
        result = self.api(task_url, dict(action="copied", request_id="copy"))
        self.assertIn("更新题意", result["prompt_text"])
        self.api(task_url, dict(action="skip", request_id="skip"))
        self.api(base + "/ingest", dict(reply, request_id="old", forced_task_id=candidate["task_id"]), status=409)
        for action in ("pause", "resume", "cancel"):
            self.api(base + "/action", dict(action=action, request_id=action))
        self.api(base + "/action", dict(action="bogus", request_id="x"), status=400)
        self.api(base + "/action", dict(action="resume", request_id="x", count=1), status=400)
        self.api(base + "/action", dict(action="add_rounds", request_id="more", count=2))
        self.api(base + "/action", dict(action="archive", request_id="early"), status=409)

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


class RoundtableAssetTests(WebCase):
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
        self.assertEqual(re.findall(r'data-tool="([^"]+)"', html), ["catalog", "inbox", "portfolio", "roundtable"])
        self.assertIn('<article id="tool-roundtable" class="card rt-shell" hidden></article>', html)
        ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("window.MemHubRoundtable.setActive", app)
        self.assertIn("window.MemHubBridge", app)
        self.assertNotIn("/api/roundtable", app)
        self.assertNotRegex(html + script + css, r"(?i)innerHTML|outerHTML|insertAdjacentHTML|document\.write|\sstyle\s*=")
        self.assertNotRegex(script, r"""\.style\b|setAttribute\(\s*['"]style|https?://""")
        self.assertNotRegex(css, r"(?i)@import|https?://")
        for marker in ("textContent", "/api/roundtable", "X-MemHub-CSRF", "request_id", "visibilitychange",
                       "after_id", "state_version", "needs_attribution", "forced_seat_id", "ready_finalize"):
            self.assertIn(marker, script)
        self.assertTrue(run_dialog_script("const result = !!new Function(" + json.dumps(script) + ");"))

    def test_local_avatar_manifest_and_images(self):
        avatars = json.loads(self.asset("rt_avatars.json", "application/json"))
        keys = {seat["avatar_key"] for seat in self.api(BASE + "/seats")["items"]} | {"host"}
        self.assertEqual(set(avatars), keys)
        for key, entry in avatars.items():
            with self.subTest(key=key):
                self.assertTrue(entry["name"])
                self.assertTrue(entry["color"])
                self.assertEqual(entry["file"], "rt_avatar_" + key + ".svg")
                svg = self.asset(entry["file"], "image/svg+xml")
                self.assertNotRegex(svg, r"(?i)<(?:script|foreignObject|style)|\bon\w+\s*=|href\s*=|@import|<!DOCTYPE")
                root = ElementTree.fromstring(svg)
                self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
                self.assertIn("viewBox", root.attrib)
        self.assertEqual(request(self.server.url, target="/assets/rt_avatar_unknown.svg", headers=self.auth)[0], 404)
        self.assertFalse((self.root / "data/roundtable.sqlite3").exists())

    def run_roundtable(self, mid, polls, scenario, **fixtures):
        script = self.asset("roundtable.js", "text/javascript")
        replies = {"/assets/rt_avatars.json": json.loads(self.asset("rt_avatars.json", "application/json")),
                   BASE + "/seats": self.api(BASE + "/seats"), MEETINGS: self.api(MEETINGS),
                   BASE + "/detail": self.api(BASE + "/detail?meeting_id=" + mid)}
        for key, nickname in fixtures.pop("nicknames", {}).items():
            replies["/assets/rt_avatars.json"][key]["name"] = nickname
        # 用隔离服务的真实返回值驱动整个脚本，只模拟浏览器节点、网络和时钟。
        result = run_dialog_script("const replies = " + json.dumps(replies) + ", polls = " + json.dumps(polls) +
                                   ", fixture = " + json.dumps(fixtures) + r""";
            const result = {reads: [], writes: [], copies: [], notices: [], delays: []};
            function node(tag) {
              return {tag, children: [], dataset: {}, scrollHeight: 900, clientHeight: 250,
                classList: {add() {}, toggle() {}}, setAttribute() {}, removeAttribute() {}, focus() {},
                elements: {effort: {value: 'balanced'}}, showModal() {}, close() { this.hidden = true; },
                querySelectorAll() { return this.children.map(c => c.children[0]).filter(c => c.checked); },
                append(...items) { this.children.push(...items); },
                prepend(...items) { this.children.unshift(...items); },
                replaceChildren(...items) { this.children = items; }};
            }
            let serial = 0, pending, synced, post;
            const crypto = {randomUUID: () => 'test-' + (++serial)};
            const root = node(), window = {confirm: () => true, MemHubBridge: {
              getScopes: () => [], getCsrf: () => 'test', showToast: msg => result.notices.push(msg),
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
        mid = self.api(MEETINGS, dict(title="讨论", topic="读书", seat_ids=seats, request_id="create"))["meeting_id"]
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
        """, pick=pick, unchanged=unchanged, nicknames={"gemini": "小星"})
        _, first, retry = result["writes"]
        self.assertEqual(first["forced_seat_id"], candidate["seat_id"])
        self.assertEqual(first.get("forced_task_id"), candidate["task_id"])
        self.assertEqual(first, retry)
        self.assertEqual(result["alias"], "小星")

    def test_wake_commands_are_bound_to_each_task_and_outgoing_prompt_is_blocked(self):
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
        """, nicknames={"claude": "小橙"})
        self.assertFalse(result["writes"])
        self.assertIn("提交网页回复", result["notices"][0])
        self.assertTrue(result["warning"])
        self.assertEqual(len(result["copies"]), 2)
        for text, task in zip(result["copies"], [initial["active_tasks"][0], review]):
            self.assertIn("for_task_id=" + task["task_id"], text)
            self.assertIn("CONSENSUS: YES/NO", text)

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
        d = peer.call(17, READ, **detail, after_msg_id=result["msg_id"], limit=1, max_chars=4)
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

    def test_pure_mcp_first_round_privacy_and_ready_finalize(self):
        peer = self.peer("window")
        m = peer.call(3, ACT, action="create", title="独立破题", topic="议题",
                      seat_ids=["antigravity", "claude"], request_id="meeting")
        mid = m["meeting_id"]
        detail = dict(action="detail", meeting_id=mid)
        a, b = peer.call(4, READ, **detail)["active_tasks"]
        post = dict(action="post", request_id="a", generation_epoch=0, task_id=a["task_id"])
        peer.rejected(5, ACT, dict(post, raw_text="x"*131073))
        peer.call(6, ACT, **post, raw_text="SUMMARY: 隐藏摘要\n<<<RT_BODY>>>\n隐藏正文")
        view = peer.call(7, READ, **detail, for_task_id=b["task_id"], include_full=True)
        self.assertNotIn("隐藏", compact(view))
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
                                   final_summary="不写记忆", linked_memory_ids=[])["status"], "finalized")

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
