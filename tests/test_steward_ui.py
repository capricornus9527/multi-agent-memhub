"""用管理台实际事件与隔离 Web 接口核对向导、记忆浏览及配置差异。"""
import json
import unittest

from tests.test_interfaces import request
from tests.test_wave6_cockpit import APP, cockpit_script
from tests.test_web_and_platforms import WebCase


class StewardUITests(unittest.TestCase):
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
              await $('memRecent').onclick();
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
        for name in ("memRecent", "memRetry", "copyCalibratePrompt", "copyMigrationGuide", "restorePrompts",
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
            showToast = function () {};
            copyText = async text => { result.copied.push(text); return true; };
            api = async (path, prefs) => { result.saved.push([path, prefs.hidden_prompts]); return prefs; };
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
        self.assertEqual(result["ids"], ["init_interview", "stranger_reader_review", "recover_original_voice",
                                         "setup_roundtable_guide", "migrate_to_new_platform", "web_chat_harvest",
                                         "steward_calibrate", "desktop_organize_prompt"])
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
            $('memRecent').onclick();
            $('memRecent').onclick();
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
        for label in ("来源 ai · 最近依据 刚刚确认", "领域 · 写作", "📌 高权重共识"):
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
        self.assertIn("hub.py prompts set-root", result["empty"])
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
            self.assertEqual(args, dict(expected_vuid=edited["vuid"], target_scope=target, archive_source=archive))
            self.api(url, args)
        self.assertEqual({m["scope"] for m in self.api("/api/memories")["items"]}, {"项目", "domain:写作"})
        archived, = self.api("/api/memories?status=archived")["items"]
        self.assertEqual(archived["mid"], row["mid"])
        restore = cockpit_script("const m = " + json.dumps(archived) + """;
            const result = {};
            state.memItems = [m];
            state.selectedMid = m.mid;
            showToast = refreshAll = function () {};
            api = async (url, body) => { result.url = url; result.body = body; };
            renderMemoryDetail();
            const actions = $('memDetail').children.find(c => nodeText(c).includes('捞回使用'));
            result.actions = nodeText(actions);
            actions.children.find(c => nodeText(c) === '捞回使用').onclick();
        """)
        self.assertNotIn("调整适用范围", restore["actions"])
        self.assertEqual(restore["body"], {"archived": False})
        self.api(restore["url"], restore["body"])
        self.assertEqual(self.api("/api/memories?scope=global")["items"][0]["mid"], row["mid"])
