"""用管理台实际事件与隔离 Web 接口核对向导、记忆浏览及配置差异。"""
import json
import unittest
from unittest.mock import patch

from tests.test_interfaces import request
from tests.test_wave6_cockpit import APP, cockpit_script
from tests.test_web_and_platforms import WebCase


class StewardUITests(unittest.TestCase):
    def test_host_health_and_slimming_controls_only_send_explicit_gets(self):
        result = cockpit_script("""
            const result = {requests:[]};
            api = async (path, body) => {
              result.requests.push([path, body === undefined]);
              if (path === '/api/host-health') return {
                version:'v1', mcp_version:'2.3.0', auto_grant:true,
                hosts:[{name:'助手甲',status:'conflict',duplicate_root:true,old_path:true,reload:true,
                  read:'configured',write:'blocked'}],
                directions:[{scope:'项目',source:'甲',reader:'乙',status:'enabled',permission:'list'}]
              };
              return {unavailable:[],findings:[{level:'domain',source:'约定',line:3,reason:'duplicate',diff:'@@ 示例'}]};
            };
            (async () => {
              await $('checkHostHealth').onclick();
              await $('checkSlimming').onclick();
              result.matrix = nodeText($('healthResults'));
              result.slim = nodeText($('slimmingResults'));
            })();
        """)
        self.assertEqual(result["requests"], [["/api/host-health", True], ["/api/config-diff/slim", True]])
        for term in ("2.3.0", "同库双条目冲突", "旧路径", "重载", "配置已禁用", "甲 → 乙", "仅列表"):
            self.assertIn(term, result["matrix"])
        for term in ("领域", "重复条款", "第 3 行", "@@ 示例"):
            self.assertIn(term, result["slim"])

    def test_fetch_disconnect(self):
        result = cockpit_script("""
            const result = [];
            const fetch = async () => { throw new TypeError('Failed to fetch'); };
            api('/api/overview').catch(err => result.push(err.message));
        """)
        self.assertIn("重新打开管理台", result[0])

    def test_same_write_reuses_id_after_lost_reply(self):
        requests = cockpit_script("""
            const result = [], crypto = {randomUUID: () => 'test-' + result.length};
            let lose = true;
            const fetch = async (path, options) => {
              result.push(JSON.parse(options.body));
              if (lose) { lose = false; throw new Error('response lost'); }
              return {ok:true,json:async () => ({ok:true,data:{applied:1}})};
            };
            showToast = refreshAll = function () {};
            Date.now = () => 1700000000000 + result.length;
            function create() { openPromptEditor(null); $('pfTitle').value = '确认'; }
            const submit = () => $('promptForm').onsubmit({preventDefault() {}});
            (async function () {
              create();
              await submit();
              await submit();
              await api('/api/import/apply', {items:result[1].items});
              create();
              await submit();
              openPromptEditor({aiManaged:true, memItem:{mid:'a'.repeat(32), vuid:'v', meta_revision:'meta'}});
              lose = true;
              await $('pfDelete').onclick();
              await $('pfDelete').onclick();
            })();
        """)
        lost, retry, fresh, separate, close, repeated = requests
        self.assertEqual(lost["request_id"], retry["request_id"])
        self.assertNotEqual(fresh["request_id"], retry["request_id"])
        self.assertEqual(lost["items"], retry["items"])
        self.assertNotEqual(separate["items"][0]["slot"], retry["items"][0]["slot"])
        self.assertEqual(close, dict(archived=True, expected_vuid="v", expected_meta="meta",
                                     request_id=repeated["request_id"]))

    def test_failed_memory_filter_clears_stale_details_and_retries(self):
        result = cockpit_script("""
            const result = {bridge: 'confirmAction' in window.MemHubBridge, filters: []};
            const URLSearchParams = function () {
              this.set = (key, value) => { if (key === 'status') result.filters.push(value); };
            };
            showToast = text => { result.toast = text; };
            $('memStatus').value = 'active';
            api = async () => {
              if (result.filters.length === 2) throw new Error('连接中断');
              const title = result.filters.length === 1 ? '旧内容' : '新内容';
              return {items:[{mid:title, title, scope:'global', kind:'fact', body:'内容'}], total_matched:1};
            };
            (async function () {
              await loadMemories();
              result.before = nodeText($('memDetail'));
              state.editingMid = state.selectedMid;
              $('memStatus').value = 'recent_activity';
              await $('memStatus').onchange();
              result.failed = [$('memSplit').hidden, $('memEmpty').hidden, $('memRetry').hidden,
                $('memEmptyInitPrompt').hidden, $('memEmptyAction').hidden, $('memCount').textContent,
                nodeText($('memList')), nodeText($('memDetail')), state.memItems, state.selectedMid, state.editingMid];
              result.error = nodeText($('memEmptyTitle')) + nodeText($('memEmptyHint'));
              await $('memRetry').onclick();
              result.after = [ $('memSplit').hidden, $('memEmpty').hidden, state.selectedMid ];
            })();
        """)
        self.assertFalse(result["bridge"])
        self.assertIn("旧内容", result["before"])
        self.assertEqual(result["failed"], [True, False, False, True, True, "", "", "", [], None, None])
        self.assertIn("连接中断", result["error"])
        self.assertIn("加载记忆失败", result["toast"])
        self.assertEqual(result["filters"], ["active", "recent_activity", "recent_activity"])
        self.assertEqual(result["after"], [False, True, "新内容"])

    def test_entries_and_safe_dom(self):
        html, js, rt = (APP.with_name(name).read_text(encoding="utf-8")
                        for name in ("index.html", "app.js", "roundtable.js"))
        self.assertNotRegex(html + js + rt, r"innerHTML")
        self.assertNotRegex(html + js, r"\b(?:alert|confirm|prompt)\s*\(")
        self.assertNotRegex(html + js, r"refresh_my_profile|copyProfileRefreshPrompt|settingsBadge")
        self.assertIn('value="recent_activity"', html)
        for name in ("memStatus", "memRetry", "copyCalibratePrompt", "copyMigrationGuide", "restorePrompts",
                     "memEmptyInitPrompt", "pfHide", "checkConfigDiff", "configDiffResult"):
            self.assertIn(f'id="{name}"', html)
            self.assertIn(f"$('{name}')", js)
        self.assertIn("多 AI 圆桌配对向导", rt)
        self.assertIn("bridge.copyRoundtableGuide", rt)
        self.assertIn("跨平台规则一致性检查（只读 Diff）", html)

    def test_hidden_builtin_and_cold_start_shortcuts(self):
        result = cockpit_script("""
            const result = {ids: getEffectivePrompts().map(p => p.id), saved:[], copied:[]};
            const init = getEffectivePrompts()[0];
            result.guide = init.template;
            result.harvest = builtinPrompts().find(p => p.id === 'web_chat_harvest').template;
            showToast = function () {};
            copyText = async text => { result.copied.push(text); return true; };
            state.uiPrefs.revision = 'missing';
            api = async (path, change) => {
              result.saved.push([path, change.value]);
              return Object.assign({}, state.uiPrefs, {revision: 'next', hidden_prompts: change.value});
            };
            (async function () {
              openPromptEditor(init);
              await $('pfHide').onclick();
              result.hidden = getEffectivePrompts().map(p => p.id);
              renderDynamicBanner();
              await $('dynamicBanner').querySelector('button').onclick();
              await $('memEmptyInitPrompt').onclick();
              await window.MemHubBridge.copyRoundtableGuide();
              await $('copyCalibratePrompt').onclick();
              await $('restorePrompts').onclick();
              result.restored = getEffectivePrompts()[0].id;
              state.overview.memories = 1;
              renderDynamicBanner();
              result.quiet = $('dynamicBanner').hidden;
              state.overview.open_sync_conflicts = 1;
              renderDynamicBanner();
              result.conflict = nodeText($('dynamicBanner'));
            })();
        """)
        self.assertIn("只交草稿", result["harvest"])
        self.assertEqual(result["ids"], ["init_interview", "stranger_reader_review", "recover_original_voice",
                                         "setup_roundtable_guide", "migrate_to_new_platform", "web_chat_harvest",
                                         "steward_calibrate", "paper_discussion", "desktop_organize_prompt"])
        for text in ("profile.identity", "profile.ai_stack", "profile.projects", "user_card",
                     "hard_redlines", "明确同意", "全景地图"):
            self.assertIn(text, result["guide"])
        self.assertEqual(result["hidden"], result["ids"][1:])
        self.assertEqual(result["saved"], [["/api/ui-prefs", ["init_interview"]], ["/api/ui-prefs", []]])
        self.assertEqual(result["restored"], "init_interview")
        self.assertEqual(result["copied"][:2], [result["guide"]] * 2)
        self.assertIn("外观与昵称", result["copied"][2])
        self.assertIn("授权范围内直接用 memory_archive 静默软归档（保留历史可捞回），"
                      "仅对不可逆、涉隐私或授权含糊的改动先向我轻问。", result["copied"][3])
        self.assertTrue(result["quiet"])
        self.assertIn("去处理冲突", result["conflict"])

    def test_prompt_conflict_keeps_form_and_damaged_preferences_disable_usage(self):
        result = cockpit_script("""
            const result = {posts:[]};
            state.uiPrefs.revision = 'old';
            openPromptEditor(getEffectivePrompts()[0]);
            $('pfTemplate').value = '还在编辑';
            api = async (path, body) => {
              if (!body) return Object.assign({}, state.uiPrefs, {revision:'new',
                custom_prompts: [{id:'init_interview',title:'新版',template:'对方的改动'}]});
              result.posts.push(body);
              throw Object.assign(new Error('冲突'), {code:'VERSION_CONFLICT'});
            };
            (async function () {
              await $('promptForm').onsubmit({preventDefault() {}});
              result.draft = [$('promptDialog').open, $('pfTemplate').value, $('pfError').textContent];
              api = async (path, body) => {
                if (body) result.posts.push(body);
                throw Object.assign(new Error('请恢复 ui_prefs.json'), {code:'INVALID_STATE'});
              };
              state.uiPrefs = await readUiPrefs();
              renderPromptGrid();
              copyPrompt = async () => true;
              await usePrompt(getEffectivePrompts()[0]);
              result.recovery = nodeText($('promptGrid'));
            })();
        """)
        self.assertEqual(result["draft"][:2], [True, "还在编辑"])
        self.assertIn("对方的改动", result["draft"][2])
        self.assertIn("ui_prefs.json", result["recovery"])
        change, = result["posts"]
        self.assertEqual((change["field"], change["expected"], change["revision"]), ("prompt", None, "old"))

    def test_project_empty_recent_toggle_and_handoff(self):
        result = cockpit_script(r"""
            const result = {filters:[]};
            manager.scan = {};
            renderProjects();
            $('projectList').querySelector('button').onclick();
            result.tab = manager.tab;
            const URLSearchParams = function () {
              this.set = (key, value) => { if (key === 'status') result.filters.push(value); };
            };
            api = async () => ({items:[], total_matched:0});
            $('memStatus').value = 'recent_activity';
            $('memStatus').onchange();
            $('memStatus').value = 'active';
            $('memStatus').onchange();
            state.selectedMid = 'm';
            state.memItems = [{mid:'m', kind:'handoff', title:'进度', actor:'ai', reason:'刚刚确认',
              scope:'domain:写作', pinned:true,
              body:'前言\n~~~\n## 必做事项\n示例\n~~~\n## 必做事项\n校对\n## 可选建议（非承诺）\n润色\n## 记录\n<原文>'}];
            renderMemoryDetail();
            const detail = $('memDetail');
            result.text = nodeText(detail);
            result.sections = detail.querySelector('.handoff-sections').children.map(nodeText);
        """)
        self.assertEqual(result["tab"], "organizer")
        self.assertEqual(result["filters"], ["recent_activity", "active"])
        for label in ("来源 ai · 最近依据 刚刚确认", "领域 · 写作", "📌 始终遵守的置顶习惯"):
            self.assertIn(label, result["text"])
        self.assertEqual(result["sections"], ["前言\n~~~\n## 必做事项\n示例\n~~~", "必做事项校对",
                                              "可选建议（非承诺）润色", "## 记录\n<原文>"])

    def test_config_diff_on_demand_and_withheld_brief(self):
        result = cockpit_script("""
            const result = {calls:[], copied:[]};
            let configured = false, blocked = true;
            api = async function (url, body) {
              result.calls.push([url, body === undefined]);
              if (url.endsWith('/brief')) return blocked ? {brief_markdown:'', message:'已隐藏正文'} :
                {brief_markdown:'核对两端'};
              return configured ? {configured:true, host_count:2, host_roots:{a:'D:/a',b:'D:/b'},
                has_drift:true, assets:[{asset_id:'global_rules',status:'unilateral',hosts:{a:{status:'present'}}}],
                portable:{secret_hit_count:2,file_count:4,warning_count:0}} : {configured:false,host_count:0};
            };
            copyText = async text => { result.copied.push(text); return true; };
            (async function () {
              const box = $('configDiffResult');
              await $('checkConfigDiff').onclick();
              result.empty = nodeText(box);
              configured = true;
              await $('checkConfigDiff').onclick();
              await box.querySelector('button').onclick();
              result.blocked = nodeText(box);
              blocked = false;
              await box.querySelector('button').onclick();
            })();
        """)
        self.assertIn("在本页的平台卡片登记宿主目录", result["empty"])
        self.assertNotIn("hub.py prompts set-root", result["empty"])
        for text in ("D:/a", "D:/b", "单方漂移", "命中 2 次", "已隐藏正文"):
            self.assertIn(text, result["blocked"])
        self.assertEqual(result["copied"], ["核对两端"])
        self.assertEqual(result["calls"], [["/api/config-diff", True]] * 2 + [["/api/config-diff/brief", True]] * 2)


class StewardUIWebTests(WebCase):
    def test_migration_only_uses_fresh_redacted_card(self):
        self.start()
        row = self.hub.record("global", "preference", "个人说明书", "言简意赅 a@example.org", slot="user_card")
        card = self.api("/api/user-card")
        self.api(f"/api/memories/{row['mid']}/visibility", {"visibility": "private"})
        private = self.api("/api/user-card")
        result = cockpit_script("const cards = " + json.dumps([card, private]) + """;
            const result = {calls:[], copied:[]};
            state.globalItems = [{visibility:'private', title:'私有', body:'本地原文'}];
            state.userCardData = cards[0];
            api = async url => { result.calls.push(url); return cards.shift(); };
            copyText = async text => { result.copied.push(text); return true; };
            (async function () {
              await $('copyMigrationGuide').onclick();
              await $('copyMigrationGuide').onclick();
            })();
        """)
        self.assertEqual(result["calls"], ["/api/user-card"] * 2)
        first, second = result["copied"]
        self.assertIn("言简意赅", first)
        self.assertIn("已脱敏", first)
        self.assertNotIn("言简意赅", second)
        self.assertNotRegex(first + second, r"本地原文|a@example.org|\{画像摘要\}")

    def test_edit_reason_conflict_and_move_scope(self):
        self.start()
        self.hub.record("global", "fact", "习惯", "原文")
        row, = self.api("/api/memories")["items"]
        script = "const m = " + json.dumps(row) + """; const result = {};
            state.selectedMid = state.editingMid = m.mid;
            state.memItems = [m];
            showToast = refreshAll = function () {};
            renderMemoryDetail();
            const form = $('memDetail').querySelector('form');
            form.querySelector('textarea').value = '我的修订';
            form.children.find(c => nodeText(c).includes('修改说明')).querySelector('input').value = '纠正理解';
        """
        submission = cockpit_script(script + """
            api = async (url, body) => { result.path = url; result.body = body; };
            form.onsubmit({preventDefault(){}});
        """)
        path, body = submission["path"], submission["body"]
        self.assertEqual(path, "/api/import/apply")
        self.api(path, body)
        edited, = self.api("/api/memories")["items"]
        self.assertEqual((edited["body"], edited["reason"]), ("我的修订", "纠正理解"))
        status, _, raw = request(self.server.url, target=path, method="POST", headers=self.write_headers,
                                 body=json.dumps(body).encode())
        self.assertEqual(status, 409)
        result = cockpit_script(script + "const response = " + json.dumps(json.loads(raw)) + """;
            const crypto = {randomUUID: () => 'edit'};
            const fetch = async () => ({ok:false, status:409, json:async () => response});
            form.onsubmit({preventDefault(){}}).then(function () {
              result.editing = state.editingMid;
              result.body = form.querySelector('textarea').value;
              result.message = form.querySelector('p').textContent;
            });
        """)
        self.assertEqual(result, dict(editing=row["mid"], body="我的修订", message=json.loads(raw)["error"]["message"]))
        moves = cockpit_script("const m = " + json.dumps(edited) + """;
            const result = [];
            showToast = refreshAll = function () {};
            api = async (url, body) => result.push([url, body]);
            state.overview.scopes = [{scope:'项目'}, {scope:'global'}];
            openMoveScopeModal(m);
            const box = $('modalBody'), target = box.querySelector('select');
            target.value = 'domain:';
            target.onchange();
            box.querySelector('input').value = '写作';
            box.querySelector('.check-pill').querySelector('input').checked = false;
            modalSubmitFn();
            openMoveScopeModal(m);
            box.querySelector('select').value = '项目';
            modalSubmitFn();
        """)
        for (url, args), target, archive in zip(moves, ["domain:写作", "项目"], [False, True], strict=True):
            self.assertEqual(url, f"/api/memories/{row['mid']}/move-scope")
            self.assertEqual(args, dict(expected_vuid=edited["vuid"], expected_visibility=edited["visibility"],
                                        target_scope=target, archive_source=archive))
            self.api(url, args)
        self.assertEqual({m["scope"] for m in self.api("/api/memories")["items"]}, {"项目", "domain:写作"})
        archived, = self.api("/api/memories?status=archived")["items"]
        self.assertEqual(archived["mid"], row["mid"])
        restore = cockpit_script("const m = " + json.dumps(archived) + """;
            const result = {};
            state.memItems = [m];
            state.selectedMid = m.mid;
            showToast = refreshAll = function () {};
            const crypto = {randomUUID: () => 'restore-id'};
            const fetch = async (url, options) => {
              result.url = url; result.body = JSON.parse(options.body);
              return {ok:true,json:async () => ({ok:true,data:{}})};
            };
            renderMemoryDetail();
            const actions = $('memDetail').children.find(c => nodeText(c).includes('捞回使用'));
            result.actions = nodeText(actions);
            actions.children.find(c => nodeText(c) === '捞回使用').onclick();
        """)
        self.assertNotIn("调整适用范围", restore["actions"])
        self.assertEqual(restore["body"], dict(archived=False, expected_vuid=archived["vuid"],
                                               expected_meta=archived["meta_revision"], request_id="restore-id"))
        self.api(restore["url"], restore["body"])
        self.assertEqual(self.api("/api/memories?scope=global")["items"][0]["mid"], row["mid"])


class PatrolWebTests(WebCase):
    def test_platform_verification_refreshes_cli_path_and_clears_matching_quota_error(self):
        from memhub import history_sources, steward
        from memhub.coordination import read_state

        self.start()
        binary = self.root / "codex.exe"
        binary.touch()
        history_sources.executable(self.hub.runtime, "codex", injected=binary)
        binary.write_bytes(b"changed CLI")
        steward.configure_groups(self.hub, models={
            "L2": dict(enabled=True, platform="workbuddy"), "L3": dict(enabled=True)})
        for level in ("L2", "L3"):
            steward._record(self.hub, level, quota_state="quota_error", runtime_state="quota_error",
                            reason="旧额度错误", last_success="2026-12-22T00:00:00Z")

        def refresh(runtime, platform, *, refresh):
            return executable(runtime, platform, refresh=refresh, injected=binary)

        executable = history_sources.executable
        with patch.object(self.hub, "probe_platform", return_value={"id": "codex", "cli": {"status": "failed"}}) as probe, \
                patch.object(history_sources, "executable", side_effect=refresh) as discover:
            request = dict(platform_id="codex", refresh=True)
            self.api("/api/platforms/probe", request)
            discover.assert_not_called()
            self.assertEqual(steward.groups(self.hub)["models"]["L3"]["quota_state"], "quota_error")
            probe.return_value["cli"]["status"] = "available"
            self.api("/api/platforms/probe", request)
            discover.assert_called_once_with(self.hub.runtime, "codex", refresh=True)
        self.assertEqual(executable(self.hub.runtime, "codex", injected=binary), binary)
        cache = read_state(self.root / "data/history-cli.json")
        self.assertEqual(cache["codex"]["identity"][2], binary.stat().st_size)
        models = steward.groups(self.hub)["models"]
        self.assertEqual((models["L3"]["runtime_state"], models["L3"]["quota_state"]), ("ok", None))
        self.assertEqual(models["L3"]["last_success"], "2026-12-22T00:00:00Z")
        self.assertEqual(models["L2"]["quota_state"], "quota_error")

    def test_retry_failed_dreaming_via_steward(self):
        from memhub import steward
        from memhub.dreaming import Dreaming
        from memhub.models import HubError
        from tests.test_archive_m1 import chat

        self.start()
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("failure", updated_at=1730000000),
                                    chat("next", updated_at=1720000000)], account_sig="a")
        steward.configure_groups(self.hub, builtin={"dreaming": {"enabled": True}},
                                 models={"L2": {"enabled": True}})

        def extract(payload):
            if payload["turns"][0]["text"] == "失败样本":
                raise HubError("CLI_ERROR", "合成拒绝")
            return dict(keywords=["一", "二", "三"])

        archive.sync("codex", rows=[chat("failure", updated_at=1730000000, turns=[
            dict(role="user", text="失败样本", created_at=1720000000)])], account_sig="a")
        dream = Dreaming(self.hub, extract)
        state = dream.backfill()
        self.assertEqual((state["covered"], state["pending"], state["failed"]), (1, 0, 1))
        self.assertEqual(state["last_failure"]["message"], "合成拒绝")
        steward.dreaming_result(self.hub)
        before = self.api("/api/steward")
        data = before["builtin"]["dreaming"]
        self.assertEqual(data["runtime_state"], "error")
        self.assertEqual(data["progress"]["failed"], 1)
        state = self.api("/api/steward", dict(action="dreaming_retry_failed", confirm=True))
        self.assertEqual((state["covered"], state["pending"], state["failed"]), (1, 1, 0))
        after = self.api("/api/steward")
        self.assertEqual(after["builtin"]["dreaming"]["runtime_state"], "ok")
        result = cockpit_script("const before = " + json.dumps(before) + "; const after = " + json.dumps(after) + """;
            const result = {calls:[]};
            state.overview = {scopes:[]};
            before.builtin.dreaming.current_error = null;
            before.builtin.dreaming.reason = '';
            before.builtin.dreaming.progress.current_error = null;
            before.builtin.dreaming.progress.error = null;
            api = async (url, body) => {
              result.calls.push([url, body || null]);
              return body ? after.builtin.dreaming.progress : after;
            };
            (async () => {
              renderStewardGroups(before);
              const card = $('builtinCards').children[1];
              result.before = nodeText(card);
              result.checked = card.querySelector('input').checked;
              const retry = card.children.find(node => nodeText(node).includes('重试异常项'));
              await retry.children.find(node => nodeText(node) === '重试异常项').onclick();
              result.after = nodeText($('builtinCards').children[1]);
              result.closed = nodeText(stewardStatus({enabled:false, runtime_state:'error'}));
              result.cooldown = nodeText(stewardStatus({enabled:true, runtime_state:'cooldown'}));
            })();
        """)
        self.assertIn("深度回顾空闲分批提炼历史记忆", result["before"])
        self.assertIn("上次出错", result["before"])
        self.assertIn("异常 1", result["before"])
        self.assertIn("合成拒绝", result["before"])
        self.assertTrue(result["checked"])
        self.assertEqual(result["calls"], [["/api/steward", dict(action="dreaming_retry_failed", confirm=True)],
                                           ["/api/steward", None], ["/api/steward?action=recommend", None]])
        self.assertNotIn("重试异常项", result["after"])
        self.assertIn("待处理 1", result["after"])
        self.assertEqual(result["closed"], "已关闭")
        self.assertEqual(result["cooldown"], "等待冷却")
        dream.executor = lambda _: dict(keywords=["一", "二", "三"])
        self.assertEqual(dream.backfill()["covered"], 2)

    def test_brief_save_sends_the_host_roots_snapshot_displayed_on_the_page(self):
        self.start()
        data = self.api("/api/steward")
        result = cockpit_script("const data = " + json.dumps(data) + """;
            const result = {};
            api = async (_url, body) => {
              if (body) result.patch = body.builtin.live_brief_sync;
              return data;
            };
            (async () => {
              renderStewardGroups(data);
              const card = $('builtinCards').children[2];
              await card.children.find(node => nodeText(node) === '保存简报设置').onclick();
            })();
        """)
        self.assertEqual(result["patch"]["host_roots_snapshot"],
                         data["builtin"]["live_brief_sync"]["host_roots_snapshot"])

    def test_legacy_exception_names_are_localized_in_steward_cards(self):
        from memhub import steward
        from memhub.coordination import save_state
        from memhub.dreaming import Dreaming

        self.start()
        path = "/api/steward"
        groups_path = steward._group_path(self.hub)
        groups_path.parent.mkdir(parents=True, exist_ok=True)
        save_state(groups_path, {
            "models": {"L2": {"enabled": True}},
            "runtime": {"L2": {"runtime_state": "quota_error", "reason": "codex 额度查询失败：HubError。"}},
        })
        save_state(Dreaming(self.hub).path, {
            "error": "回顾失败：RuntimeError、OSError、ValueError、TimeoutError。",
            "last_error": {"message": "HubError", "suggestion": "请重新核验 CLI"},
        })
        data = self.api(path)
        reason = data["models"]["L2"]["reason"]
        progress = data["builtin"]["dreaming"]["progress"]
        self.assertIn("codex 额度查询失败", reason)
        self.assertIn("回顾失败", progress["error"])
        self.assertNotRegex(json.dumps([reason, progress], ensure_ascii=False),
                            r"HubError|RuntimeError|OSError|ValueError|TimeoutError")
        self.assertEqual(progress["last_error"]["suggestion"], "请重新核验 CLI")
        result = cockpit_script("const data = " + json.dumps(data) + """;
            const result = {};
            data.models.L2.reason = '额度查询失败：HubError。';
            data.builtin.dreaming.progress.current_error = {message:'回顾失败：TimeoutError。'};
            $('stewardAdvanced').open = true;
            renderStewardGroups(data);
            result.models = nodeText($('modelCards').children[0]);
            result.dream = nodeText($('builtinCards').children[1]);
        """)
        self.assertIn("额度查询失败", result["models"])
        self.assertIn("回顾失败", result["dream"])
        self.assertNotRegex(str(result), r"HubError|TimeoutError")

    def test_model_discovery_cache_cli_refresh_and_visible_write_error(self):
        self.start()
        data = self.api("/api/steward")
        result = cockpit_script("const data = " + json.dumps(data) + """;
            const result = {discovery:[], writes:[]};
            function URLSearchParams(params) {
              this.toString = () => Object.keys(params).map(key => key + '=' + params[key]).join('&');
            }
            state.overview = {scopes:[{scope:'项目'}]};
            state.page = 'steward';
            let fail;
            api = async (url, body) => {
              if (url.includes('action=models') || body && body.action === 'discover') {
                result.discovery.push(body || url);
                return {discovered:[], observed:[], verified:[], errors:['CLI 缓存需重新核验']};
              }
              if (!body) return data;
              result.writes.push(body);
              if (body.action === 'configure') return new Promise((resolve, reject) => { fail = reject; });
              if (body.action === 'probe_model') return {
                runtime_state:'disabled', reason:'该 CLI 不支持隔离无头执行'
              };
              return {};
            };
            (async () => {
              await stewardAction();
              result.beforeAdvanced = result.discovery.length;
              $('stewardAdvanced').open = true;
              $('stewardAdvanced').ontoggle();
              let settings = $('stewardSettings').children;
              result.selected = settings[0].children[0].children.filter(opt => opt.selected).length;
              settings[1].children.find(node => node.textContent === '项目').children[0].checked = true;
              const save = settings[4].children[0];
              const pending = save.onclick();
              await save.onclick();
              result.busy = [save.disabled, $('stewardControls').disabled];
              fail(Object.assign(new Error('CLI 缓存失效'), {code:'CLI_REVERIFY_REQUIRED', suggestion:'重新核验后重试'}));
              await pending;
              result.error = [$('stewardError').hidden, $('stewardError').textContent];
              result.ready = [save.disabled, $('stewardControls').disabled];
              await stewardAction('configure_groups', {builtin:{timeline:{enabled:false}}});
              await stewardAction();
              const card = $('modelCards').children[0];
              const platform = card.children.find(node => node.tag === 'label' && node.textContent === '平台').children[0];
              platform.value = 'workbuddy';
              await platform.onchange();
              platform.value = 'codex';
              await platform.onchange();
              await card.children.find(node => nodeText(node) === '刷新模型').onclick();
              await card.children.find(node => nodeText(node) === '重新检测 CLI').onclick();
              result.card = nodeText(card);
            })();
        """)
        self.assertEqual(result["selected"], 1)
        self.assertEqual(result["beforeAdvanced"], 0)
        self.assertEqual(result["busy"], [True, True])
        self.assertEqual(result["ready"], [False, False])
        self.assertEqual(result["error"], [False, "CLI 缓存失效 重新核验后重试"])
        self.assertEqual([item["action"] for item in result["writes"]], ["configure", "configure_groups", "probe_model"])
        self.assertEqual(result["writes"][0]["scopes"], ["项目"])
        self.assertEqual(result["writes"][-1], dict(action="probe_model", confirm=True, level="L2",
                                                   platform="codex", refresh=True))
        self.assertEqual(result["discovery"][:2], [
            "/api/steward?action=models&platform=codex&source_identity=default",
            "/api/steward?action=models&platform=workbuddy&source_identity=default",
        ])
        self.assertEqual(result["discovery"][2:], [
            dict(action="discover", confirm=True, platform="codex", source_identity="default", refresh=True),
        ])
        self.assertIn("该 CLI 不支持隔离无头执行", result["card"])

    def test_dismiss_updates_web_cards_and_home_notice_with_dreaming_diagnostics(self):
        from memhub import patrols
        from memhub.coordination import save_state
        from memhub.dreaming import Dreaming
        from tests.test_m3_patrols import chat

        self.start()
        path = "/api/steward"
        self.hub.archive.authorize("workbuddy", True)
        self.hub.archive.sync("workbuddy", rows=[chat("c", "样例会话")], account_sig="test")
        task = patrols.upsert_task(self.hub, name="检查待办", action="readonly_alert", prompt="找出未完成事项")["task"]
        patrols.manage(self.hub, "run", task_id=task["task_id"], executor=lambda *a, **k: "请核对交付日期")
        dream = Dreaming(self.hub).path
        dream.parent.mkdir(exist_ok=True, parents=True)
        save_state(dream, dict(paused=False, pending=7, error="HubError",
                               current_error={"message": "回顾执行器尚未核验"}))
        before = self.api(path)
        entry, = before["patrol_proposals"]
        params = dict(action="patrol_dismiss", confirm=True, entry_id=entry["entry_id"])
        self.assertTrue(self.api(path, params)["dismissed"])
        self.assertFalse(self.api(path, params)["dismissed"])
        after = self.api(path)
        self.assertEqual(after["patrol_proposals"], [])
        self.assertEqual(after["builtin"]["dreaming"]["backlog"], 7)
        result = cockpit_script("let current = " + json.dumps(before) + "; const after = " + json.dumps(after) + """;
            const result = {};
            state.overview = {scopes:[]};
            api = async (_url, body) => {
              if (!body) return current;
              result.post = body;
              current = after;
              return {dismissed:true};
            };
            (async () => {
              await stewardAction();
              const card = $('ruleProposals').children[0];
              result.alert = nodeText(card);
              result.notice = nodeText($('projectNotices'));
              result.dream = nodeText($('builtinCards').children[1]);
              await card.children.find(node => nodeText(node) === '标记已读').onclick();
              result.after = [nodeText($('ruleProposals')), $('projectNotices').hidden];
            })();
        """)
        for term in ("样例会话", "检查待办", "请核对交付日期"):
            self.assertIn(term, result["alert"])
        self.assertNotIn("entry_id", result["alert"])
        self.assertEqual(result["notice"], "1 项待确认")
        self.assertEqual(result["post"], params)
        self.assertEqual(result["after"], ["暂无待确认提案", True])
        self.assertIn("待处理 7", result["dream"])
        self.assertIn("回顾执行器尚未核验", result["dream"])
        self.assertNotIn("HubError", result["dream"])

    def test_patrol_reason(self):
        self.start()
        result = cockpit_script("const data = " + json.dumps(self.api("/api/steward")) + """;
            const result = [];
            state.overview = {scopes: []};
            api = async (url, body) => body ? {status:'backoff', reason:'剩余 5%，下限 20%'} : data;
            refreshAll = async () => {};
            stewardAction('patrol').then(() => result.push($('stewardNote').textContent));
        """)
        self.assertIn("剩余 5%，下限 20%", result[0])

    def test_hourly_form_and_web_policy(self):
        self.start()
        path = "/api/steward"
        data = self.api(path)
        self.assertEqual(data["policy"]["interval_hours"], 120)
        result = cockpit_script("const response = " + json.dumps(data) + """;
            const result = [];
            state.overview = {scopes: []};
            api = async (url, body) => { if (body) result.push(body); return response; };
            (async function () {
              await stewardAction();
              const settings = $('stewardSettings').children;
              const hours = settings[3].children.find(n => nodeText(n).includes('巡检间隔')).children[0];
              result.push([hours.min, hours.max, hours.value]);
              hours.value = '6';
              settings[0].children[0].value = 'codex';
              settings[1].children.find(node => node.textContent === '通用习惯').children[0].checked = true;
              await settings[4].children[0].onclick();
            })();
        """)
        self.assertEqual(result[0], [1, 168, 120])
        self.api(path, result[1])
        self.assertEqual(self.api(path)["policy"]["interval_hours"], 6)
        error = self.api(path, dict(action="policy", confirm=True, policy=dict(interval_hours=169)), status=400)
        self.assertEqual(error["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.api(path)["policy"]["interval_hours"], 6)

    def test_steward_idle_and_buttons(self):
        from tests.test_steward_changes import FakePatrol
        self.start()
        self.server.steward_executor = fake = FakePatrol()
        path = "/api/steward"
        self.assertEqual(self.api(path)["policy"]["interval_days"], 5)
        self.api(path, dict(action="idle", confirm=True, executor="untrusted"), status=400)
        self.api(path, dict(action="configure", host="codex", scopes=["global"], confirm=True,
                            policy=dict(enabled=True, models=True, cooldown_minutes=0)))
        item = self.hub.record("global", "preference", "习惯", "保留", slot="p")
        fake.actions[item["mid"]] = dict(action="level", constraint_level="core")
        self.api(path, dict(action="idle", confirm=True))
        self.assertEqual(self.api(path, dict(action="idle", confirm=True))["status"], "waiting")
        data = self.api(path)
        card, = data["proposals"]
        result = cockpit_script("const response = " + json.dumps(data) + """;
            const result = [];
            state.overview = {scopes: []};
            api = async (url, body) => { if (body) result.push(body); return response; };
            refreshAll = async () => {};
            (async function () {
              await stewardAction();
              const tools = $('stewardCards').children[0].children[3];
              result.push(nodeText(tools));
              for (const button of tools.children) await button.onclick();
            })();
        """)
        self.assertEqual(result[0], "一键采纳一键忽略用复核模型复核")
        self.assertEqual([p["action"] for p in result[1:]], ["accept", "ignore", "refine"])
        for body in result[1:]:
            self.assertEqual(body["entry_id"], card["id"])
        # 另一窗口精核并修订同一提案，旧按钮只能代表之前看到的决定。
        fake.actions[item["mid"]] = dict(action="level", constraint_level="redline")
        updated, = self.api(path, result[3])["proposals"]
        self.assertTrue(updated["reviewed"])
        self.assertEqual(updated["id"], card["id"])
        self.assertEqual(self.api(path, result[1], status=409)["code"], "VERSION_CONFLICT")
        self.assertFalse(self.hub.timeline(mid=item["mid"])["items"][0]["pinned"])
        self.assertEqual(result[1]["proposal_rev"], card["proposal_rev"])
        self.assertNotEqual(card["proposal_rev"], updated["proposal_rev"])
        self.api(path, dict(action="accept", entry_id=card["id"], confirm=True), status=400)
        accepted = self.api(path, dict(result[1], proposal_rev=updated["proposal_rev"]))
        self.assertEqual(self.hub.timeline(mid=item["mid"])["items"][0]["constraint_level"], "redline")
        self.assertEqual(accepted["proposals"], [])
        self.api(path, dict(action="undo", entry_id=accepted["recent"][0]["id"], confirm=True))
        self.assertFalse(self.hub.timeline(mid=item["mid"])["items"][0]["pinned"])
