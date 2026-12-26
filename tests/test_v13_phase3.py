"""V1.3 外部助手管理台的隔离 HTTP 与 DOM 验收。"""
import json
import re
from unittest import TestCase
from unittest.mock import patch

from memhub import external_agent, steward
from memhub.service import Service
from tests.test_mcp import PipePeer
from tests.test_wave6_cockpit import APP, cockpit_script
from tests.test_web_and_platforms import WebCase


OVERVIEW = "/api/platforms/overview"
PLATFORM = "/api/platforms/external"
STEWARD = "/api/steward"
DOT = "dot"
WEB = "web_chatgpt_memory"


class ExternalWebTests(WebCase):
    def platform(self, action, agent_id=DOT, *, status=200, **params):
        body = dict(action=action, confirm=True, **params)
        if agent_id is not None:
            body["agent_id"] = agent_id
        return self.api(PLATFORM, body, status=status)

    def review(self, action, *, status=200, **params):
        with patch.object(steward, "run", side_effect=AssertionError("外部操作不应进入本地管家")):
            return self.api(STEWARD, dict(action="external_" + action, confirm=True) | params, status=status)

    def current(self, mid):
        return self.hub.timeline(mid=mid, limit=1)["items"][0]

    def test_overview_scopes_and_manual_watermark(self):
        folder = self.root.parent / "private-project-location"
        folder.mkdir()
        self.hub.create_project("合成项目", str(folder))
        self.hub.create_project("未绑定项目")
        self.hub.create_project("归档项目")
        self.hub.archive_project("归档项目")
        self.hub.create_project(str(folder))  # 模拟旧库中误用路径作为名称。
        row = self.hub.record("合成项目", "fact", "可读版本", "合成正文", sync=False)
        self.start()

        overview = self.api(OVERVIEW)
        self.assertTrue({"platforms", "matrix", "relay_directions"} <= overview.keys())
        self.assertEqual(["global", "合成项目", "未绑定项目"], overview["external_available_scopes"])
        self.assertNotIn(folder.name, json.dumps({key: val for key, val in overview.items() if key.startswith("external_")}))
        self.assertEqual({DOT, WEB}, set(overview["external_agents"]))
        self.assertTrue(all(not agent["enabled"] for agent in overview["external_agents"].values()))
        saved = self.platform("configure", enabled=True, allowed_scopes=["合成项目"],
                              account_label="合成个人 Plus", capabilities={"propose": False})
        self.assertEqual(saved["agent"], saved["external_agents"][DOT])
        self.assertEqual(saved["agent"]["capabilities"], {"read": True, "propose": False})
        self.assertEqual(saved["external_status"][DOT]["last_status"], "stale")
        for _ in range(2):
            status = self.api(OVERVIEW)["external_status"][DOT]["scopes"]["合成项目"]
            self.assertEqual(("stale", 0, row["vid"]),
                             (status["last_status"], status["last_seen_max_vid"], status["max_vid"]))
        only_dot = self.platform("check")
        self.assertEqual({DOT}, set(only_dot))
        self.assertEqual(row["vid"], only_dot[DOT]["scopes"]["合成项目"]["last_seen_max_vid"])
        self.assertEqual("healthy", self.api(OVERVIEW)["external_status"][DOT]["last_status"])
        self.assertEqual({DOT, WEB}, set(self.platform("check", agent_id=None)))

    def test_confirmation_validation_and_credential_free_templates(self):
        self.start()
        for action in ("configure", "prompt", "check"):
            with self.subTest(action=action):
                error = self.api(PLATFORM, dict(action=action, agent_id=DOT), status=400)
                self.assertEqual("INVALID_ARGUMENT", error["code"])
        self.platform("configure", status=400, display_name="未知配置字段")
        self.platform("configure", status=400, account_label="api_key=synthetic-forbidden-value")
        self.platform("prompt", agent_id="unregistered", status=404)
        self.platform("configure", agent_id=WEB, enabled=True, allowed_scopes=["global"])
        with patch.dict("os.environ", {"CONTROL_PLANE_API_KEY": "synthetic-env-key-never-returned"}):
            dot = self.platform("prompt")
            web = self.platform("prompt", agent_id=WEB)
        self.assertIn("mb_agent_bridge.py", dot["prompt"])
        self.assertIn("Personal workspace", web["prompt"])
        self.assertIn("env:CONTROL_PLANE_API_KEY", web["tunnel_yaml"])
        self.assertIn("REPLACE_WITH_PERSONAL_TUNNEL_ID", web["tunnel_yaml"])
        self.assertIn("--agent web_chatgpt_memory --propose-only", web["tunnel_yaml"])
        self.assertNotIn("synthetic-", json.dumps([dot, web]))

    def test_overview_does_not_lock_or_write_external_registry(self):
        self.start()
        directory = self.root / "data/steward"
        lock = directory / "external_agents.lock"
        registry = directory / "external_agents.json"
        with patch.object(external_agent, "file_lock", side_effect=AssertionError("GET 不得加锁")), \
             patch.object(external_agent, "save_state", side_effect=AssertionError("GET 不得落盘")):
            self.assertEqual("disabled", self.api(OVERVIEW)["external_status"][DOT]["last_status"])
        self.assertFalse(lock.exists())
        self.assertFalse(registry.exists())

        self.platform("configure", enabled=True, allowed_scopes=["global"])
        row = self.hub.record("global", "fact", "合成新版本", "正文", sync=False)
        before = (registry.read_bytes(), registry.stat().st_mtime_ns)
        with patch.object(external_agent, "file_lock", side_effect=AssertionError("GET 不得加锁")), \
             patch.object(external_agent, "save_state", side_effect=AssertionError("GET 不得落盘")):
            status = self.api(OVERVIEW)["external_status"][DOT]["scopes"]["global"]
        self.assertEqual(("stale", 0), (status["last_status"], status["last_seen_max_vid"]))
        self.assertEqual(before, (registry.read_bytes(), registry.stat().st_mtime_ns))
        checked = self.platform("check")[DOT]["scopes"]["global"]
        self.assertEqual(row["vid"], checked["last_seen_max_vid"])
        self.assertNotEqual(before[0], registry.read_bytes())

    def test_external_actions_reject_invalid_ids_and_require_accept_revision(self):
        self.start()
        for action in ("accept", "ignore", "refine", "undo"):
            field = "entry_id" if action == "undo" else "proposal_id"
            for value in ([], 123, "", "../foreign", "a" * 31):
                with self.subTest(action=action, value=value):
                    params = {field: value}
                    if action == "accept":
                        params["proposal_rev"] = 1
                    self.assertEqual("INVALID_ARGUMENT", self.review(action, status=400, **params)["code"])
        for action in ("accept", "ignore"):
            for revision in ({}, {"proposal_rev": None}, {"proposal_rev": True}, {"proposal_rev": 0}):
                self.assertEqual("INVALID_ARGUMENT", self.review(action, proposal_id="a" * 32, status=400, **revision)["code"])

    def test_read_only_service_refuses_external_posts(self):
        self.hub = Service(self.root, initialize=False)
        self.start()
        for action in ("configure", "prompt", "check"):
            self.assertEqual("FORBIDDEN", self.platform(action, status=403)["code"])
        self.assertEqual("FORBIDDEN", self.review("ignore", proposal_id="x", status=403)["code"])

    def test_external_review_routes_revision_conflict_and_protected_undo(self):
        self.start()
        self.assertEqual(self.platform("configure", enabled=True, allowed_scopes=["global"])["agent"]["approval_mode"],
                         "auto_low_risk")
        self.platform("configure", status=400, approval_mode="automatic")
        self.assertEqual(self.platform("configure", approval_mode="manual_all")["agent"]["approval_mode"], "manual_all")
        row = self.hub.record("global", "fact", "原始标题", "原始正文", sync=False)

        def propose(request, target, operation="revise", **fields):
            return external_agent.submit_proposal(self.hub, DOT, scope="global", operation=operation,
                                                  request_id=request, mid=target["mid"],
                                                  expected_vuid=target["vuid"], **fields)["proposal_id"]

        proposal = propose("first", row, body="修订正文")
        competitor = propose("second", row, title="竞争标题")
        before = self.api(STEWARD)
        self.assertEqual([], before["proposals"])
        self.assertEqual([], before["external_recent"])
        self.assertEqual([proposal, competitor], [item["id"] for item in before["external_proposals"]])
        calls = []

        def execute(hub, prompt, **options):
            self.assertIs(hub, self.hub)
            calls.append((prompt, options))
            return "需核对来源"

        self.server.steward_executor = execute
        for action in ("accept", "ignore", "refine", "undo"):
            identifier = {"entry_id" if action == "undo" else "proposal_id": proposal}
            response = self.api(STEWARD, dict(action="external_" + action) | identifier, status=400)
            self.assertEqual("INVALID_ARGUMENT", response["code"])
        reviewed = self.review("refine", proposal_id=proposal)
        self.assertEqual([{"level": "L3", "manual": True}], [options for _, options in calls])
        self.assertIn("修订正文", calls[0][0])
        self.assertEqual(("需核对来源", 2), (reviewed["review_note"], reviewed["proposal_rev"]))
        self.assertEqual("原始正文", self.current(row["mid"])["body"])
        self.assertEqual("VERSION_CONFLICT", self.review("accept", proposal_id=proposal, proposal_rev=1, status=409)["code"])
        self.assertEqual("VERSION_CONFLICT", self.review("ignore", proposal_id=proposal, proposal_rev=1, status=409)["code"])
        applied = self.review("accept", proposal_id=proposal, proposal_rev=2)
        self.assertEqual("accepted", applied["status"])
        data = self.api(STEWARD)
        self.assertEqual((competitor, "conflict"), (data["external_proposals"][0]["id"], data["external_proposals"][0]["state"]))
        self.assertEqual(proposal, data["external_recent"][0]["id"])
        blocked = self.review("refine", proposal_id=competitor, status=409)
        self.assertEqual(blocked["code"], "VERSION_CONFLICT")
        self.assertIn("不可精核", blocked["message"])
        self.assertEqual(len(calls), 1)
        peer = PipePeer(self, "conflict-review", agent="codex")
        peer.initialize()
        card, = peer.call(3, "memory_resolve_proposal", action="list")["proposals"]
        self.assertEqual(card["allowed_actions"], ["ignore"])
        self.assertIn("重提", card["resolution_hint"])
        peer.rejected(4, "memory_resolve_proposal", dict(action="accept", proposal_id=competitor,
                                                        proposal_rev=card["proposal_rev"]), "VERSION_CONFLICT")
        peer.close()
        denied = self.review("accept", proposal_id=competitor, proposal_rev=2, status=409)
        self.assertEqual((denied["code"], denied["message"]), ("VERSION_CONFLICT", card["resolution_hint"]))
        self.assertEqual("ignored", self.review("ignore", proposal_id=competitor, proposal_rev=2)["status"])

        withdrawn = propose("withdraw", self.current(row["mid"]), "withdraw")
        self.assertEqual("accepted", self.review("accept", proposal_id=withdrawn, proposal_rev=1)["status"])
        self.assertTrue(self.current(row["mid"])["archived_at"])
        self.assertTrue(self.review("undo", entry_id=withdrawn)["undone"])
        self.assertIsNone(self.current(row["mid"])["archived_at"])
        self.hub.supersede(row["mid"], expected_vuid=applied["applied_vuid"], body="保留人工修改", sync=False)
        self.assertEqual("VERSION_CONFLICT", self.review("undo", entry_id=proposal, status=409)["code"])
        self.assertEqual("保留人工修改", self.current(row["mid"])["body"])


class ExternalUITests(TestCase):
    def test_fixed_navigation_and_external_sections(self):
        html = APP.with_name("index.html").read_text(encoding="utf-8")
        nav = html.split("</nav>", 1)[0]
        self.assertEqual(["projects", "profile", "steward", "external", "platforms", "tools"],
                         re.findall(r'data-page="(.*?)"', nav))
        steward_html = html.split('id="page-steward"', 1)[1].split('id="page-external"', 1)[0]
        external_html = html.split('id="page-external"', 1)[1].split('id="page-platforms"', 1)[0]
        self.assertEqual(1, steward_html.count('id="stewardPanel"'))
        for label in ("待确认", "全部", "本地管家", "外部助手", 'id="externalProposals"'):
            self.assertIn(label, steward_html)
        self.assertIn('id="externalAgents"', external_html)
        self.assertIn("外部助手", external_html)

    def test_external_platform_controls_save_check_prompt_and_copy(self):
        result = cockpit_script("""
            const result = {requests:[], clipboard:[]};
            const navigator = {clipboard:{writeText: async text => { result.clipboard.push(text); }}};
            showToast = () => {};
            state.page = 'external';
            const dot = {agent_id:'dot', display_name:'Dot', enabled:false, account_label:'仅限个人账号',
              allowed_scopes:[], capabilities:{read:true, propose:true}, scope_state:{}};
            const only = {dot};
            platformSnapshot = {platforms:{}, matrix:{}, external_agents:only,
              external_available_scopes:['global', '项目甲'], external_status:{dot:{last_status:'disabled'}}};
            platformMatrixStamp = JSON.stringify(platformSnapshot.matrix);
            refreshPlatforms = async () => {};
            api = async (path, body) => {
              result.requests.push([path, body]);
              if (body.action === 'configure') {
                Object.assign(dot, body);
                return {external_agents:only, external_status:{dot:{last_status:'stale'}}};
              }
              if (body.action === 'check') return {dot:{last_status:'healthy'}};
              return {prompt:'<img src=inject>个人 Plus', tunnel_yaml:'api_key: env:CONTROL_PLANE_API_KEY'};
            };
            (async () => {
              renderPlatformOverview();
              let form = $('externalAgents').querySelector('fieldset');
              const [enabled, label, hint, scopes, permission] = form.children;
              result.defaults = [enabled.querySelector('input').checked, label.querySelector('input').value,
                scopes.children.slice(1).map(nodeText), permission.querySelector('select').children.map(nodeText)];
              enabled.querySelector('input').checked = true;
              label.querySelector('input').value = '个人简称';
              scopes.children[2].querySelector('input').checked = true;
              permission.querySelector('select').value = 'read';
              form.oninput();
              platformSnapshot.external_status.dot = {last_status:'unconfigured'};
              renderPlatformOverview();
              result.draftKept = $('externalAgents').querySelector('fieldset') === form;
              await form.children[6].children[0].onclick();
              form = $('externalAgents').querySelector('fieldset');
              await form.children[6].children[1].onclick();
              result.status = form.children[5].textContent;
              await form.children[6].children[2].onclick();
              result.dialog = [$('externalPromptDialog').open, $('externalPromptText').textContent];
              await $('copyExternalPrompt').onclick();
            })();
        """)
        self.assertEqual([False, "仅限个人账号", ["global", "项目甲"], ["仅只读", "读取 + 提案"]], result["defaults"])
        self.assertTrue(result["draftKept"])
        self.assertEqual(["configure", "check", "prompt"], [body["action"] for _, body in result["requests"]])
        self.assertTrue(all(path == PLATFORM and body["confirm"] is True and body["agent_id"] == DOT
                            for path, body in result["requests"]))
        self.assertEqual(dict(action="configure", confirm=True, agent_id=DOT, enabled=True, account_label="个人简称",
                              allowed_scopes=["项目甲"], capabilities={"read": True, "propose": False}), result["requests"][0][1])
        self.assertEqual("本机授权和记忆状态已核对", result["status"])
        self.assertEqual([True, "<img src=inject>个人 Plus\n\napi_key: env:CONTROL_PLANE_API_KEY"], result["dialog"])
        self.assertEqual([result["dialog"][1]], result["clipboard"])

    def test_proposal_source_filter_home_notice_actions_and_safe_preview(self):
        result = cockpit_script("""
            const result = {posts:[], filters:[]};
            state.overview = {scopes:[]};
            const data = {policy:{}, hosts:[], scopes:[], checks:{}, proposals:[{id:'local', title:'本地提案',
              scope:'global', choice:{action:'review'}}], recent:[],
              rule_proposals:[{}], patrol_proposals:[{}],
              external_proposals:[{id:'ext', proposal_rev:4, title:'<img src=inject>', scope:'global',
                operation:'revise', payload:{body:'<script>literal</script>'}, target:{current_body:'原内容'},
                source:{display_name:'Dot'}, review_note:'合成复核意见', state:'queued'}],
              external_recent:[{id:'recent', title:'已采纳', operation:'withdraw', source:{display_name:'网页 ChatGPT'},
                time:'2026-12-25T00:00:00Z'}]};
            api = async (url, body) => {
              if (!body) return data;
              result.posts.push([url, body]);
              if (body.action === 'external_accept') {
                data.external_proposals[0].state = 'conflict';
                data.external_proposals[0].conflict_reason = '版本已更新';
                const err = new Error('版本已更新'); err.code = 'VERSION_CONFLICT'; throw err;
              }
              return {};
            };
            refreshAll = async () => {};
            (async () => {
              const filter = $('stewardProposalSource');
              $('ruleProposals').append(el('p', '', '规则提案'));
              await stewardAction();
              result.notice = nodeText($('projectNotices'));
              for (const value of ['all', 'local', 'external']) {
                filter.value = value;
                filter.onchange();
                result.filters.push(['ruleProposals','stewardCards','externalProposals'].map(id => !$(id).hidden));
              }
              const current = () => $('externalProposals').children[0];
              const buttons = () => current().children[current().children.length - 1].children;
              await buttons()[2].onclick();
              await buttons()[0].onclick();
              result.conflict = [buttons()[0].disabled, $('externalProposals').hidden, $('stewardError').hidden];
              result.preview = nodeText(current());
              result.buttons = Array.from(buttons(), nodeText);
              await buttons()[1].onclick();
              const recent = $('stewardRecent').children[0];
              result.recent = nodeText(recent);
              await recent.querySelector('button').onclick();
            })();
        """)
        self.assertEqual("4 项待确认", result["notice"])
        self.assertEqual([[True, True, True], [True, True, False], [False, False, True]], result["filters"])
        self.assertEqual([True, False, False], result["conflict"])
        self.assertEqual(["一键采纳", "一键忽略"], result["buttons"])
        self.assertIn("请先忽略", result["preview"])
        for term in ("来自 Dot", "修订 · global", "<img src=inject>", "<script>literal</script>", "冲突", "L3 复核建议", "合成复核意见"):
            self.assertIn(term, result["preview"])
        self.assertIn("来自 网页 ChatGPT", result["recent"])
        self.assertEqual([
            [STEWARD, dict(action="external_refine", confirm=True, proposal_id="ext")],
            [STEWARD, dict(action="external_accept", confirm=True, proposal_id="ext", proposal_rev=4)],
            [STEWARD, dict(action="external_ignore", confirm=True, proposal_id="ext", proposal_rev=4)],
            [STEWARD, dict(action="external_undo", confirm=True, entry_id="recent")],
        ], result["posts"])

    def test_disable_immediately_patches_only_enabled_and_restores_on_error(self):
        result = cockpit_script("""
            const result = {requests:[], errors:[]};
            const agent = {agent_id:'dot', display_name:'Dot', enabled:true, account_label:'旧标签',
              allowed_scopes:['global'], capabilities:{read:true, propose:true}};
            state.page = 'external';
            platformSnapshot = {platforms:{}, matrix:{}, external_agents:{dot:agent}, external_available_scopes:['global'],
              external_status:{dot:{last_status:'healthy'}}};
            platformMatrixStamp = JSON.stringify(platformSnapshot.matrix);
            refreshPlatforms = async () => {};
            showToast = message => result.errors.push(message);
            api = async (url, body) => {
              result.requests.push([url, body]);
              if (result.requests.length === 1) throw new Error('合成失败');
              return {external_agents:{dot:Object.assign({}, agent, {enabled:false})},
                external_status:{dot:{last_status:'disabled'}}};
            };
            (async () => {
              renderPlatformOverview();
              const form = $('externalAgents').querySelector('fieldset');
              const control = form.children[0].querySelector('input');
              const account = form.children[1].querySelector('input');
              account.value = '未保存标签';
              form.oninput({target:account});
              control.checked = false;
              await control.onchange();
              result.restored = control.checked;
              control.checked = false;
              await control.onchange();
              result.saved = [control.checked, account.value, form.children[5].textContent];
            })();
        """)
        self.assertEqual([[PLATFORM, dict(action="configure", confirm=True, agent_id=DOT, enabled=False)]] * 2, result["requests"])
        self.assertTrue(result["restored"])
        self.assertIn("合成失败", result["errors"])
        self.assertEqual([False, "未保存标签", "已停用"], result["saved"])

    def test_empty_body_displays_clear_action_and_keeps_original_preview(self):
        result = cockpit_script("""
            const data = {id:'ext', title:'空正文修订', scope:'global', proposal_rev:1, operation:'revise',
              target:{current_body:'上一版正文'}, source:{display_name:'Dot'}, payload:{body:''}};
            const card = renderExternalProposal(data);
            const details = card.querySelector('details');
            delete data.payload.body;
            const unchanged = renderExternalProposal(data);
            const result = [nodeText(card), nodeText(details), nodeText(unchanged)];
        """)
        self.assertIn("清空正文", result[0])
        self.assertIn("上一版正文", result[1])
        self.assertNotIn("清空正文", result[2])
        self.assertRegex(APP.with_name("app.css").read_text(encoding="utf-8"),
                         r"#externalProposals pre[^{]*\{[^}]*white-space: pre-wrap;[^}]*overflow-wrap: anywhere")
