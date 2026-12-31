"""Wave 6 驾驶舱管理台新增接口（ui-prefs、安全打开白名单资料）与前端安全契约测试。"""
import io
import json
from pathlib import Path
import re
import shutil
import subprocess

from memhub.config import ROOT
from tests.common import environment
from tests.test_interfaces import request
from tests.test_wave3_web import run_dialog_script
from tests.test_web_and_platforms import WebCase


APP = ROOT / "memhub/web_assets/app.js"


def cockpit_script(scenario):
    """执行实际控件事件，仅提供所需的浏览器节点，省略页面启动请求。"""
    return run_dialog_script("""
        function node() {
          return {children: [], value: '', dataset: {}, setAttribute() {}, removeAttribute() {}, addEventListener() {},
            scrollIntoView() {}, focus() {}, showModal() { this.open = true; }, close() { this.open = false; },
            appendChild(child) { this.children.push(child); return child; },
            contains(target) { return this === target || this.children.some(child => child.contains(target)); },
            matches(selector) { return selector.split(', ').includes(this.tag); },
            querySelector(tag) {
              for (const child of this.children) {
                const found = child.tag === tag || '.' + child.className === tag ? child : child.querySelector(tag);
                if (found) return found;
              }
            },
            append() { this.children.push.apply(this.children, arguments); },
            replaceChildren() { this.children = Array.from(arguments); }};
        }
        function nodeText(n) { return (n.textContent || '') + n.children.map(nodeText).join(''); }
        const nodes = {}, windowEvents = {}, documentEvents = {}, intervals = new Map();
        const window = {addEventListener(name, action) { windowEvents[name] = action; }}, document = {
          documentElement: node(), querySelectorAll() { return []; },
          addEventListener(name, action) { documentEvents[name] = action; },
          createElement(tag) { return Object.assign(node(), {tag:tag}); },
          createTextNode(text) { return Object.assign(node(), {textContent:text}); },
          createElementNS: node,
          getElementById(id) { return nodes[id] || (nodes[id] = node()); }
        };
        function setInterval(action, delay) { intervals.set(delay, action); }
    """ + APP.read_text(encoding="utf-8").rsplit("refreshAll();", 1)[0] + scenario)


class Wave6CockpitTests(WebCase):
    def test_paper_prompt_update_keeps_personal_text_and_hidden_choice(self):
        result = cockpit_script("""
            const id = 'paper_discussion';
            const result = {builtin:getEffectivePrompts().find(p => p.id === id)};
            const mine = {id:id, title:'我自己的伴读', template:'只讲两分钟'};
            state.uiPrefs.custom_prompts = [mine];
            const before = JSON.stringify(state.uiPrefs);
            renderPromptGrid();
            const card = $('promptGrid').children.find(n => nodeText(n).includes(mine.title));
            result.diff = nodeText(card.querySelector('details'));
            result.effective = getEffectivePrompts().find(p => p.id === id).template;
            result.unchanged = before === JSON.stringify(state.uiPrefs);
            state.uiPrefs.hidden_prompts = [id];
            renderPromptGrid();
            result.hidden = !nodeText($('promptGrid')).includes(mine.title) &&
              !getEffectivePrompts().some(p => p.id === id);
        """)
        self.assertIn("组会伴读", result["builtin"]["title"])
        for term in ("预告", "原文", "版本", "只有摘要", "跨方向", "证据", "迁移", "会中", "正式报告"):
            self.assertIn(term, result["builtin"]["template"])
        for term in ("v1 → v2", "- 我会发", "+ 我会发", "只讲两分钟"):
            self.assertIn(term, result["diff"])
        self.assertEqual(result["effective"], "只讲两分钟")
        self.assertTrue(result["unchanged"] and result["hidden"])

    def test_search_add_once_and_surface_archived_match(self):
        result = cockpit_script("""
            const result = {calls:[]};
            state.overview.scopes = [{scope:'old', paths:[], archived_at:'stamp'}];
            api = async (path, body) => { result.calls.push([path,body]); return {status:'ok'}; };
            refreshProjects = async function () {};
            (async function () {
              $('projectSearch').value = 'OLD';
              renderProjects();
              result.other = nodeText($('projectList'));
              $('projectList').querySelector('button').onclick();
              result.tab = manager.tab;
              $('projectSearch').value = '  NewAI  ';
              renderProjects();
              const add = $('archivedList').querySelector('button');
              await Promise.all([add.onclick(), add.onclick()]);
              result.after = [manager.tab, $('projectSearch').value];
            })();
        """)
        self.assertIn("归档", result["other"])
        self.assertEqual(result["tab"], "archivedList")
        self.assertEqual(result["calls"], [["/api/projects", {"display_name": "NewAI"}]])
        self.assertEqual(result["after"], ["projectList", ""])

    def test_archived_handoff_hint_is_optional_and_only_for_new_handoffs(self):
        result = cockpit_script("""
            const result = {calls:[], quiet:[]};
            state.overview.scopes = [{scope:'old', archived_at:'stamp'}, {scope:'live'}];
            api = async (url, body) => { result.calls.push([url,body]); return {status:'ok'}; };
            refreshAll = async function () {};
            showToast = function () {};
            const hint = $('qaArchiveHint');
            (async function () {
              openQuickAdd({scope:'old', kind:'handoff', slot:'task', title:'交接'});
              $('qaBody').value = '进度';
              result.hint = nodeText(hint);
              hint.children.find(n => nodeText(n) === '保持归档').onclick();
              result.quiet.push(hint.hidden);
              await $('quickAddForm').onsubmit({preventDefault() {}});
              for (const args of [{scope:'old',kind:'fact'}, {scope:'live',kind:'handoff'},
                                  {scope:'old',editItem:{kind:'handoff'}}]) {
                openQuickAdd(args);
                result.quiet.push(hint.hidden);
              }
              openQuickAdd({scope:'old',kind:'handoff'});
              await hint.children.find(n => nodeText(n) === '恢复使用').onclick();
            })();
        """)
        self.assertIn("已归档", result["hint"])
        self.assertEqual(result["quiet"], [True] * 4)
        save, restore = result["calls"]
        self.assertEqual(save[0], "/api/import/apply")
        item, = save[1]["items"]
        self.assertEqual((item["action"], item["scope"], item["task"]), ("handoff", "old", "task"))
        self.assertEqual(restore, ["/api/projects/update", dict(scope="old", restore=True, expected_archived_at="stamp")])

    def test_empty_start_to_platform_recall(self):
        result = cockpit_script("""
            state.overview = {memories:0};
            renderDynamicBanner();
            const result = {welcome:nodeText($('dynamicBanner'))};
            result.card = nodeText(renderPlatformCard({id:'a', name:'A', builtin_host:true,
              format:'cli', previews:{cli:'example'}, root:null, root_status:'not_found', candidates:[],
              health:{status:'unregistered'}, cli:{status:'unchecked'}}));
        """)
        self.assertIn("接入两位助手", result["welcome"])
        self.assertIn("选择稳定版提醒", result["welcome"])
        self.assertIn("在宿主中调用忆桥工具验证连接", result["card"])

    def test_platform_refresh_preserves_inputs_and_matrix_reports_locally(self):
        result = cockpit_script("""
            const result = {calls:[]};
            const matrix = {platforms:['codex', 'antigravity'], rows:[
              {server:'sample', states:{codex:'enabled', antigravity:'disabled'}}]};
            const second = {platforms:{}, matrix};
            let finish, fail = false;
            state.page = 'platforms';
            api = async (path, body) => {
              result.calls.push(path);
              if (path === '/api/platforms/overview') {
                if (!finish) return new Promise(resolve => { finish = resolve; });
                return second;
              }
              if (fail) throw new Error('配置已被编辑');
              return {status:'applied'};
            };
            confirmAction = (title, message, submit) => submit();
            (async () => {
              const first = refreshPlatforms(), quiet = refreshPlatforms({quiet:true});
              result.coalesced = first === quiet;
              finish(second);
              await first;
              const box = $('mcpMatrix');
              const input = box.querySelector('input');
              input.checked = true;
              input.onchange();
              document.activeElement = input;
              matrix.rows[0].different = true;
              await refreshPlatforms();
              result.keptFocus = box.querySelector('input') === input;
              document.activeElement = null;
              renderPlatformOverview();
              result.keptSelection = box.querySelector('input').checked;
              $('migrationResult').textContent = '迁移预览';
              await box.querySelector('button').onclick();
              result.toggle = nodeText($('mcpMatrixResult'));
              fail = true;
              await box.children[1].querySelector('button').onclick();
              result.sync = nodeText($('mcpMatrixResult'));
              result.migration = nodeText($('migrationResult'));
            })();
        """)
        self.assertTrue(result["coalesced"] and result["keptFocus"] and result["keptSelection"])
        self.assertEqual((result["toggle"], result["sync"], result["migration"]),
                         ("已写入", "配置已被编辑", "迁移预览"))
        self.assertEqual(result["calls"].count("/api/platforms/matrix"), 2)

    def test_platform_periodic_and_focus_refresh_only_when_visible(self):
        result = cockpit_script("""
            const result = {calls:[]};
            let timer;
            function setTimeout(action, delay) { timer = action; result.delay = delay; return 1; }
            function clearTimeout() { timer = null; }
            refreshPlatforms = options => { result.calls.push(options); };
            const periodic = intervals.get(45000);
            state.page = 'projects';
            periodic();
            state.page = 'platforms';
            document.hidden = true;
            periodic();
            windowEvents.focus();
            timer();
            document.hidden = false;
            windowEvents.focus();
            windowEvents.focus();
            result.beforeTimer = result.calls.length;
            timer();
            periodic();
            documentEvents.visibilitychange();
            timer();
        """)
        self.assertEqual(result["beforeTimer"], 0)
        self.assertEqual(result["delay"], 350)
        self.assertEqual(result["calls"], [{"quiet": True}] * 3)

    def test_copy_waits_for_server_and_ignores_previous_scope(self):
        result = cockpit_script("""
            const result = {copies:[]};
            let finish;
            copyText = async text => { result.copies.push(text); return true; };
            api = async (path, body) => {
              if (body.expected === 'old') return new Promise(resolve => { finish = resolve; });
              return {revision:'new', markdown:'current', items:[{}]};
            };
            (async function () {
              state.packData = {revision:'old', markdown:'cached'};
              const old = $('copyPackBtn').onclick();
              state.cmdScope = 'new';
              await loadContextPack();
              finish({revision:'old', markdown:'stale'});
              await old;
              await $('copyPackBtn').onclick();
            })();
        """)
        self.assertEqual(result["copies"], ["current"])

    def test_project_switch_and_archived_browsing(self):
        result = cockpit_script(r"""
            const result = {};
            renderDynamicBanner = renderCommandStats = renderPromptGrid = loadContextPack = function () {};
            const demo = {scope:'demo', display_name:'同名', paths:['D:/a/demo', 'D:/b'], active_count:1};
            const past = {scope:'old', display_name:'同名', paths:['E:/old/demo'], pinned:true, archived_at:'t'};
            state.overview.scopes = [demo, past, {scope:'global'}, {scope:'domain:x'}];
            state.cmdScope = 'demo';
            $('memScope').value = 'old';
            populateScopeControls();
            const paths = $('cmdPath').querySelector('select');
            result.airdrop = [$('airdropTargetDir').value];
            paths.value = 'D:/b';
            paths.onchange();
            result.airdrop.push($('airdropTargetDir').value);
            $('cmdScopePills').children[0].onclick();
            result.airdrop.push($('airdropTargetDir').value);
            result.selection = [state.cmdScope, $('memScope').value];
            result.hints = scopeHintsMap().demo;
            demo.active_count = 0;
            result.active = window.MemHubBridge.getScopes().map(x => x.scope);
            result.labels = $('memScope').children.filter(x => x.value === 'demo' || x.value === 'old')
                .map(x => x.textContent);
        """)
        self.assertEqual(result["selection"], ["", "old"])
        self.assertEqual(result["airdrop"], ["", "D:/b", ""])
        self.assertEqual(result["active"], ["demo"])
        self.assertEqual(result["hints"], ["D:/a/demo", "D:/b"])
        self.assertIn("a/demo", result["labels"][0])
        self.assertIn("old/demo", result["labels"][1])

    def test_stable_project_order_uses_real_activity(self):
        result = cockpit_script("""
            const result = [];
            const projects = ['A','B','C','D','E','F','G','H','I'].map((scope, i) => ({
              scope: scope, pinned: i < 2, archived_at: i === 1 ? 'stamp' : null,
              actors: [{last_active_at: '2026-12-0' + (i+1)}]
            }));
            state.overview.scopes = projects;
            state.topIds = projectOrder(activeProjectScopes(), []);
            const snapshot = () => result.push(topProjectScopes().map(p => p.scope));
            snapshot();
            state.cmdScope = 'G';
            $('memScope').value = 'B';
            projects[2].actors[0].last_active_at = '2027-01-01';
            snapshot();
            projects[0].archived_at = 'stamp';
            snapshot();
        """)
        self.assertEqual(result, [list("AIHGFED"), list("AIHGFED"), list("IHGFED")])

    def test_late_status_and_changed_paths_do_not_override(self):
        result = cockpit_script("""
            const result = [], waiting = [];
            const project = {scope:'one', paths:['new']};
            state.overview.scopes = [project];
            $('projectsDialog').open = true;
            renderProjects = function () {};
            api = function () {return new Promise(resolve => waiting.push(resolve));};
            function respond(i, path, status) {
              waiting[i]({scopes:[{scope:'one', paths:[{path:path, status:status}], status:status}]});
            }
            (async function () {
              const first = probeProjects(), second = probeProjects();
              respond(1,'new','ok'); await second;
              respond(0,'new','missing'); await first;
              result.push(manager.statuses.get('one').status);
              const changed = probeProjects();
              project.paths = ['other'];
              respond(2,'new','ok'); await changed;
              result.push(manager.statuses.size);
              const closed = probeProjects();
              $('projectsDialog').open = false;
              respond(3,'other','ok'); await closed;
              result.push(manager.statuses.size);
            })();
        """)
        self.assertEqual(result, ["ok", 0, 0])

    def test_restore_only_selected_versions_and_retry_local_only(self):
        result = cockpit_script("""
            const result = [];
            $('projectsDialog').open = true;
            refreshProjects = async function () {};
            api = async function (path, body) {
              result.push([path, body]);
              if (path.endsWith('/status')) return {scopes:[{scope:'demo',paths:[]}],
                  active_handoffs:[{mid:'a',vuid:'v1'},{mid:'b',vuid:'v2'}]};
              return {status:'pending', archived_handoffs:['b'], skipped_handoffs:[]};
            };
            (async function () {
              const project = {scope:'demo', paths:[], archived_at:'stamp'};
              state.overview.scopes = [project];
              await chooseHandoffs(project);
              const rows = $('modalBody').children;
              rows[2].children[0].checked = true;
              await modalSubmitFn();
              await $('projectFeedback').children[1].onclick();
            })();
        """)
        retry = dict(scope="demo", restore=True, expected_archived_at="stamp")
        self.assertEqual(result, [
            ["/api/projects/status", {"scope": "demo"}],
            ["/api/projects/update", dict(retry, archive_handoffs=[dict(mid="b", expected_vuid="v2")])],
            ["/api/projects/update", retry],
        ])

    def test_manager_search_offline_controls_and_empty_removal(self):
        result = cockpit_script("""
            const result = [];
            const one = {scope:'a', display_name:'alpha', origin_dir_name:'Before', paths:['A'], can_remove:true};
            const two = {scope:'b', display_name:'beta', paths:[], archived_at:'stamp', can_remove:false};
            state.overview.scopes = [one, two];
            manager.statuses.set('a', {scope:'a',status:'missing',paths:[{path:'A',status:'missing'}],
              actors:[{actor:'human',kind:'human',last_active_at:'2026-12-13T12:00:00Z'},
                      {actor:'example',kind:'agent',last_active_at:'2026-12-12T12:00:00Z'}]});
            function text(n) { return [n.textContent].concat(n.children.map(text)).join(' '); }
            for (const query of ['before','BETA']) {
              $('projectSearch').value = query;
              renderProjects();
              const stats = $('projectList').querySelector('.project-stats');
              result.push([text($('projectList')),text($('archivedList')),stats && stats.title]);
            }
        """)
        for term in ("alpha", "重新定位", "直接归档", "暂未连接（可能离线或已移动）", "移出清单", "复制路径",
                     "人工记录", "12-13"):
            self.assertIn(term, result[0][0])
        self.assertIn("example · 2026-12-12", result[0][2])
        self.assertNotIn("beta", result[0][1])
        self.assertNotIn("alpha", result[1][0])
        self.assertIn("恢复使用", result[1][1])
        self.assertNotIn("移出清单", result[1][1])

    def test_tabs_pure_titles_menu_and_history(self):
        result = cockpit_script(r"""
            const result = [];
            const path = 'e:/work/llmbook';
            const current = {scope:'now', display_name:'LLMBook', paths:[path], can_remove:true};
            const history = {scope:'past', display_name:'LLMBook', paths:[], archived_at:'t'};
            state.overview.scopes = [current, history];
            api = async () => ({scopes:[{scope:'now',paths:[{path:path,display_path:'E:/Work/LLMBook'}]}]});
            selectCommandScope = id => { state.cmdScope = id; };
            navigate = page => result.push(page);
            (async function () {
              $('manageProjects').onclick();
              await probeProjects();
              const list = $('projectList'), past = $('archivedList');
              result.push([list.hidden, $('organizer').hidden, past.hidden]);
              result.push([nodeText(list.querySelector('.project-name')), nodeText(list.querySelector('.project-detail')),
                nodeText(list.querySelector('.path-text'))]);
              const menu = list.querySelector('details');
              result.push([menu.className, nodeText(menu), !!menu.open]);
              list.querySelector('.project-name').onclick();
              result.push([state.cmdScope, $('projectsDialog').open]);
              $('manageProjects').onclick();
              $('archiveTab').onclick();
              result.push([list.hidden, past.hidden, nodeText(past.querySelector('.project-name'))]);
              past.querySelector('.project-name').onclick();
              result.push([state.cmdScope, $('memScope').value, $('projectsDialog').open]);
            })();
        """)
        self.assertEqual(result[:2], [[False, True, True], ["LLMBook", "Work/LLMBook", "E:/Work/LLMBook"]])
        self.assertEqual(result[2][0::2], ["project-menu", False])
        for item in ("改显示名", "关联文件夹", "重新定位", "解绑", "归档", "移出清单"):
            self.assertIn(item, result[2][1])
        self.assertEqual(result[3:], [["now", False], [True, False, "LLMBook"], "profile", ["now", "past", False]])

    def test_picker_prefill_cancel_and_cloud(self):
        result = cockpit_script(r"""
            const result = [], picks = ['LLMBook', 'Other', '', 'Cloud', 'Move', 'Link'];
            api = async (url, body) => {
              const name = picks.shift();
              if (url !== '/api/pick-directory') throw new Error(url);
              return {cancelled:!name, path:'E:\\Work\\' + name, normalized_path:name.toLowerCase()};
            };
            (async function () {
              $('projectAdd').onclick();
              const box = $('modalBody');
              const input = box.querySelector('input'), button = box.querySelector('button');
              const path = box.querySelector('.directory-field').querySelector('input');
              await button.onclick();
              result.push([input.value, path.value]);
              input.value = '手填';
              await button.onclick();
              await button.onclick();
              result.push([input.value, path.value]);
              const project = {scope:'demo', paths:[]};
              $('backupForm').elements = {cloud_dir:$('backupDirectory')};
              await $('backupPick').onclick();
              result.push($('backupDirectory').value);
              for (const open of [() => editProject(project,'old'), () => editProject(project,'')]) {
                open();
                await box.querySelector('button').onclick();
                result.push(box.querySelector('input').value);
              }
            })();
        """)
        self.assertEqual(result, [["LLMBook", r"E:\Work\LLMBook"], ["手填", r"E:\Work\Other"],
                                  r"E:\Work\Cloud", r"E:\Work\Move", r"E:\Work\Link"])

    def test_scan_chips_choices_and_link_payload(self):
        result = cockpit_script(r"""
            const result = [], root = {path:'e:/work',display_path:'E:/Work'};
            const match = {scope:'one',display_name:'One',memory_count:2};
            let roots = [];
            api = async (url, body) => {
              if (url.endsWith('pick-directory')) return {path:root.display_path,normalized_path:root.path};
              if (body.action === 'save_scan_roots') {
                result.push(body.scan_roots);
                roots = body.scan_roots.length ? [root] : [];
                return {};
              }
              return {roots:roots, ignored_dirs:[], moved_candidates:[], untracked_dirs:[], link_candidates:roots.length ? [
                {path:'one',display_path:'One',matches:[match],ambiguous:false},
                {path:'two',display_path:'Two',matches:[match, {scope:'two',display_name:'One',memory_count:1}],ambiguous:true}
              ] : []};
            };
            organizeProjects = (action, items) => result.push([action, items]);
            (async function () {
              $('projectsDialog').open = true;
              await $('scanTab').onclick();
              await $('pickScanRoot').onclick();
              const group = $('scanResults').children[0];
              const choices = group.children.slice(1).map(c => c.querySelector('input'));
              result.push(choices.map(c => !!c.checked));
              await group.querySelector('button').onclick();
              choices[1].checked = true; choices[1].onchange();
              choices[2].checked = true; choices[2].onchange();
              result.push(choices.map(c => !!c.checked));
              await $('scanRoots').querySelector('button').onclick();
              result.push($('scanRoots').children.length);
            })();
        """)
        self.assertEqual(result, [["E:/Work"], [True, False, False], ["link_existing", [dict(scope="one", new_path="one")]],
                                  [True, False, True], [], 0])

    def test_scan_same_destination_exclusive_and_add_count(self):
        result = cockpit_script(r"""
            const result = [];
            const folder = {path:'d:/demo', display_path:'D:/Demo'};
            renderScan({
              roots:[{path:'d:/parent'}], ignored_dirs:[],
              link_candidates:[Object.assign({},folder,{ambiguous:false,
                matches:[{scope:'demo',display_name:'Demo',memory_count:2}]})],
              moved_candidates:[Object.assign({},folder,{candidates:[{scope:'old',old_path:'F:/Demo'}]})],
              untracked_dirs:[{name:'Book',path:'d:/book',display_path:'D:/Book'}]
            });
            const groups = $('scanResults').children;
            const link = groups[0].querySelector('input'), move = groups[1].querySelector('input');
            result.push([!!link.checked,!!move.checked]);
            function select(check) { check.checked = true; check.onchange(); }
            select(link);
            select(move);
            result.push([!!link.checked,!!move.checked]);
            select(link);
            result.push([!!link.checked,!!move.checked]);
            const add = groups[2].querySelector('button');
            result.push([add.textContent, add.disabled]);
            select(groups[2].querySelector('input'));
            result.push([add.textContent, add.disabled]);
            organizeProjects = (action, items) => result.push([action, items]);
            add.onclick();
        """)
        self.assertEqual(result, [[False, False], [False, True], [True, False], ["添加所选（0）", True],
                                  ["添加所选（1）", False],
                                  ["batch_add", [dict(workspace_path="d:/book", display_name="Book")]]])

    def test_node_syntax_and_utf8_batch_receipts(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node 不可用，仍由 JSRT 单独校验语法")
        options = dict(cwd=self.root, env=environment(self.root), capture_output=True, timeout=20)
        checked = subprocess.run([node, "--check", APP], **options)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        js = APP.read_text(encoding="utf-8")
        functions = js[js.index("function projectBatches"):js.index("async function organizeProjects")]
        script = functions + r"""
            const assert = require('node:assert/strict');
            const calls = [];
            const path = 'D:\\' + '目录🌿'.repeat(40);
            const items = Array.from({length:500}, (_, i) => ({workspace_path:path + i}));
            async function api(url, body) {
              assert.ok(Buffer.byteLength(JSON.stringify(body)) <= 48 * 1024);
              calls.push(url);
              if (body.receipts) return {results:body.receipts.map(r=>({scope:r.scope,status:'removed'}))};
              if (body.action === 'batch_add') return {results:body.items.map(i=>({status:'ok',
                receipt:{scope:i.workspace_path,workspace_path:i.workspace_path,updated_at:'s',updated_device:'d'}}))};
              return {results:body.items, receipt:{projects:[{scope:'one',
                old_paths:[body.items[0].old_path], new_paths:[body.items[body.items.length-1].new_path]}]}};
            }
            (async function () {
              const added = await submitBatches('batch_add', items);
              assert.ok(calls.length > 1 && calls.every(url=>url==='/api/projects/organize'));
              calls.length = 0;
              const removed = await submitBatches('remove',added.results.map(r=>r.receipt));
              assert.ok(calls.length > 1 && calls.every(url=>url==='/api/projects/remove'));
              assert.deepEqual(removed.results.map(r=>r.scope),items.map(i=>i.workspace_path));
              calls.length = 0;
              const linked = await submitBatches('link_existing',items.map(i=>({scope:'one',new_path:i.workspace_path})));
              assert.ok(calls.length > 1 && linked.results.length === 500);
              const moved = await submitBatches('rebind_only',items.map((i,k)=>({
                scope:'one', old_path:'old'+k, new_path:i.workspace_path})));
              assert.deepEqual(moved.projects,[{scope:'one',old_paths:['old0'],new_paths:[path+'499']}]);
            })().catch(e=>{console.error(e.message.slice(0,300));process.exitCode=1;});
        """
        ran = subprocess.run([node, "-"], input=script.encode("utf-8"), **options)
        self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_portable_shortcut_entry(self):
        script = ROOT / "创建管理台快捷方式.ps1"
        text = script.read_text(encoding="utf-8-sig")
        first = (ROOT / "README.md").read_text(encoding="utf-8").split("## Wave 4")[0]
        for term in ("$PSScriptRoot", r".venv\Scripts\python.exe", "-B -u -X utf8", "hub.py", "launcher"):
            self.assertIn(term, text)
        for term in (script.name, "hub.py web --app", "MemoBridge 管理台.lnk", "图标"):
            self.assertIn(term, first)
        self.assertNotRegex(text + first, r"(?i)\b[a-z]:[\\/]")
        self.assertIn("*.lnk", (ROOT / ".gitignore").read_text().splitlines())
        self.assertTrue((APP.parent / "icon.ico").is_file())

    def test_two_windows_merge_independent_preferences_and_keep_conflicts(self):
        route = "/api/ui-prefs"
        self.start()
        first_url, first_headers = self.server.url, self.write_headers

        def first(body, status=200):
            actual, _, raw = request(first_url, target=route, method="POST", headers=first_headers,
                                     body=json.dumps(body).encode())
            self.assertEqual(actual, status)
            return json.loads(raw).get("data")

        initial = self.api(route)
        self.start()
        saved = self.api(route, dict(custom_prompts=[dict(id="demo", title="标题", template="初稿")]))
        first(dict(field="theme", revision=initial["revision"], expected="auto", value="dark"), 409)
        first(dict(theme="light"), 409)
        before = self.api(route)
        prompt, = saved["custom_prompts"]
        first(dict(field="theme", expected="auto", value="dark", revision=saved["revision"]))
        edit = dict(field="prompt", id="demo", expected=prompt, revision=before["revision"])
        newer = self.api(route, dict(edit, value=dict(prompt, template="新版")))
        self.assertEqual(newer["theme"], "dark")
        first(dict(edit, value=dict(prompt, template="另一窗口的草稿")), 409)
        use = dict(field="usage", id="demo", revision=before["revision"])
        first(use)
        result = self.api(route, use)
        self.assertEqual(result["prompt_usage"]["demo"]["count"], 2)
        self.assertEqual(result["custom_prompts"][0]["template"], "新版")

        path = self.root / "data/ui_prefs.json"
        damaged = b'{"custom_prompts":'
        path.write_bytes(damaged)
        self.assertEqual(self.api(route, status=409)["code"], "INVALID_STATE")
        first(use, 409)
        self.assertEqual(path.read_bytes(), damaged)

    def test_ui_prefs_readonly_zero_write_and_validation(self):
        self.start()
        prefs_file = self.root / "data" / "ui_prefs.json"
        prefs_lock = self.root / "data" / "ui_prefs.lock"
        self.assertFalse(prefs_file.exists())
        self.assertFalse(prefs_lock.exists())

        initial = self.api("/api/ui-prefs")
        self.assertEqual(initial.pop("revision"), "missing")
        self.assertEqual(initial, dict(theme="auto", close_action="tray", custom_prompts=[], prompt_usage={}, hidden_prompts=[]))
        self.assertFalse(prefs_file.exists())
        self.assertFalse(prefs_lock.exists())

        payload = dict(
            theme="dark",
            custom_prompts=[dict(
                id="weekly_retro",
                title="每周五复盘",
                desc="生成周报",
                template="今天是 {日期}，帮我复盘 {项目}",
                category="日常"
            )],
            prompt_usage={"init_interview": dict(count=2, last_used_at="2026-12-13T10:00:00Z")},
            hidden_prompts=[],
        )
        saved = self.api("/api/ui-prefs", payload)
        self.assertEqual(saved["theme"], "dark")
        self.assertEqual(len(saved["custom_prompts"]), 1)
        self.assertEqual(self.api("/api/ui-prefs"), saved)
        self.assertTrue(prefs_file.is_file())

        for bad in (
            dict(theme="neon"),
            dict(theme="light", unknown_key=1),
            dict(theme="light", custom_prompts=[dict(id="bad id!", title="x", template="y")]),
            dict(theme="light", prompt_usage={"ok": dict(count=-1, last_used_at="")}),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.api("/api/ui-prefs", bad, status=400)["code"], "INVALID_ARGUMENT")

    def test_catalog_open_whitelist_and_security_boundaries(self):
        opened = []

        def offline_zotero(url, *, timeout):
            return io.BytesIO(b'[{"key":"Z1","data":{"title":"PaperA"}}]')

        self.start(md_opener=opened.append, catalog_http_opener=offline_zotero)
        proj = self.root / "demo_proj"
        proj.mkdir()
        readme = proj / "README.md"
        readme.write_text("# Demo\nhello", encoding="utf-8")

        doc_src = self.api("/api/catalog/sources", dict(source_type="project_docs", path=str(proj), label="示例项目"))
        self.api("/api/catalog/sources", dict(
            source_type="zotero", api_url="http://127.0.0.1:23119/api/users/0/items/top?limit=100", label="Zotero"
        ))
        self.api("/api/catalog/scan", {})
        items = self.api("/api/catalog/search")["items"]
        file_item = next(i for i in items if i["source_type"] == "project_docs")
        api_item = next(i for i in items if i["source_type"] == "zotero")

        res_file = self.api("/api/catalog/open", dict(id=file_item["id"], mode="file"))
        self.assertTrue(res_file["opened"])
        self.assertEqual(Path(opened[-1]), readme.resolve())

        res_dir = self.api("/api/catalog/open", dict(id=file_item["id"], mode="folder"))
        self.assertTrue(res_dir["opened"])
        self.assertEqual(Path(opened[-1]), proj.resolve())

        # Zotero API 条目不可当作本地文件打开
        self.assertEqual(self.api("/api/catalog/open", dict(id=api_item["id"]), status=400)["code"], "INVALID_ARGUMENT")
        # 非法参数拒绝
        self.assertEqual(self.api("/api/catalog/open", dict(id=file_item["id"], mode="exec"), status=400)["code"],
                         "INVALID_ARGUMENT")
        self.assertEqual(self.api("/api/catalog/open", dict(id=999999), status=404)["code"], "NOT_FOUND")

        # 移出白名单后不能再打开
        self.api("/api/catalog/sources/" + doc_src["id"], {}, method="DELETE")
        self.assertEqual(self.api("/api/catalog/open", dict(id=file_item["id"]), status=404)["code"], "NOT_FOUND")

    def test_cockpit_assets_safe_dom_and_jsrt_syntax(self):
        self.start()
        html, js, css = (request(self.server.url, target=u, headers=self.auth)[2].decode("utf-8")
                         for u in ("/", "/assets/app.js", "/assets/app.css"))
        nav, = re.findall(r"<nav\b[^>]*>(.*?)</nav>", html, re.S)
        self.assertEqual(re.findall(r'data-page="([^"]+)"', nav),
                         ["projects", "profile", "steward", "external", "platforms", "tools"])
        for label in ("项目进展", "个人记忆", "记忆管家", "外部助手", "平台与 MCP", "工具与设置"):
            self.assertIn(label, nav)
        ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)), "DOM id 不能重复")
        self.assertNotRegex(html, r'(?i)<script(?![^>]*\bsrc=)|\son\w+\s*=|<style\b|(?:href|src)="https?://')
        self.assertNotRegex(css, r"@import|https?://")
        self.assertNotRegex(html + js + css, r"(?i)innerHTML|outerHTML|insertAdjacentHTML|document\.write")
        self.assertNotRegex(html + js, r"(?i)\.memhub\.json|staleDays|天未更新进展")
        # 普通记忆分页按匹配数计，灵感搜索有独立的 total 和 next_offset。
        memories = js.split("async function loadMemories(", 1)[1].split("\n}", 1)[0]
        self.assertNotRegex(memories, r"data\.total\b")
        self.assertIn("data.total_matched", memories)
        self.assertIn("state.overview.open_sync_conflicts", js)
        self.assertIn("去处理冲突", js)
        manager = html.split('<dialog id="projectsDialog"', 1)[1].split('</dialog>', 1)[0]
        self.assertEqual(manager.count('role="tab"'), 3)
        self.assertEqual(manager.count('role="tabpanel"'), 3)
        self.assertNotRegex(manager, r"<textarea|<details")
        self.assertNotRegex(html + js, r"\b(?:alert|confirm)\s*\(")
        for text in ("管理项目", "我的项目", "扫描与整理", "已归档", "仅修改在忆桥中的称呼，不动硬盘目录",
                     "手动输入路径", "选择文件夹…", "/api/pick-directory", "link_existing", "project-menu",
                     "复制当前路径", "纯主题项目", "恢复使用", "移出清单", "撤销本次添加", "善后回执",
                     "undo_archive", "save_scan_roots", "rebind_and_archive", "ignore_dir", "unignore_dir"):
            self.assertIn(text, html + js)
        for suffix in ("", "/status", "/update", "/remove", "/scan-dirs", "/organize"):
            self.assertIn("'/api/projects" + suffix + "'", js)
        for url in ("/api/ui-prefs", "/api/catalog/open", "/api/context-pack", "/api/import/apply",
                    "/api/inbox/apply", "/api/cloud/status", "/api/platforms", "/api/lifecycle"):
            self.assertIn(url, js)
        self.assertTrue(run_dialog_script("const result = !!new Function(" + json.dumps(js) + ");"))
