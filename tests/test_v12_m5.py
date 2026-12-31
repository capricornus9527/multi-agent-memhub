"""M5 管理台公开接口、更新节奏和页面契约，使用隔离运行目录。"""
from datetime import UTC, datetime, timedelta
import json
import re
from urllib.parse import urlencode
from unittest.mock import patch

from memhub import prompts, updates
from memhub.cloud import Cloud
from memhub.config import Runtime
from memhub.coordination import read_state, save_state
from memhub.service import Service
from tests.test_archive_m1 import chat
from tests.test_interfaces import request
from tests.test_wave6_cockpit import cockpit_script
from tests.test_web_and_platforms import WebCase


class V12WebTests(WebCase):
    def post(self, endpoint, action, **fields):
        return self.api(endpoint, dict(action=action, confirm=True, **fields))

    def test_backup_secret_survives_confirmation_and_failure(self):
        result = cockpit_script("""
          const result = {requests:[]};
          const form = $('backupForm'), secret = {value:'isolated test phrase'};
          form.elements = {cloud_dir:{value:''}, secret, target_root:{value:' '}, expected_clock:{value:''}};
          let confirmation, fail = true;
          confirmAction = (_title, _detail, callback) => { confirmation = callback; };
          loadBackupStatus = async () => {};
          api = async (_path, body) => {
            result.requests.push(body);
            if (fail) throw new Error('offline');
            return {ok:true};
          };
          const submit = () => form.onsubmit({preventDefault(){}, currentTarget:form, submitter:{value:'restore'}});
          (async () => {
            submit();
            result.blank = [Boolean(confirmation), secret.value, nodeText($('backupResult'))];
            form.elements.target_root.value = 'restore';
            submit();
            result.confirm = secret.value;
            try { await confirmation(); } catch (error) {}
            result.failed = secret.value;
            fail = false;
            await confirmation();
            result.saved = secret.value;
          })();
        """)
        self.assertFalse(result["blank"][0])
        self.assertIn("目录", result["blank"][2])
        self.assertEqual([result["blank"][1], result["confirm"], result["failed"]], ["isolated test phrase"] * 3)
        self.assertEqual(result["saved"], "")
        self.assertEqual([item["secret"] for item in result["requests"]], ["isolated test phrase"] * 2)

    def test_markdown_resolution_blocks_double_submit_and_displays_error(self):
        result = cockpit_script("""
          const result = {};
          let reject, calls = 0;
          api = async (path, body) => {
            if (body) {
              calls++;
              return new Promise((_resolve, fail) => { reject = fail; });
            }
            return {items:[{id:4, memory:{scope:'global'}, current:{title:'record', vid:1}, can_use_file:true}]};
          };
          (async () => {
            await loadMdConflicts();
            const card = $('mdConflicts').children[0], buttons = card.querySelector('.row wrap gap-xs').children;
            const request = buttons[0].onclick();
            result.busy = buttons.every(button => button.disabled);
            if (result.busy) await buttons[1].onclick();
            reject(new Error('stale version'));
            try { await request; } catch (error) {}
            result.calls = calls;
            result.ready = buttons.every(button => !button.disabled);
            result.error = nodeText(card);
          })();
        """)
        self.assertTrue(result["busy"])
        self.assertEqual(result["calls"], 1)
        self.assertTrue(result["ready"])
        self.assertIn("stale version", result["error"])

    def test_prompt_description_round_trips_through_editor_and_preferences(self):
        self.start()
        path, slot = "/api/ui-prefs", "prompt.u_test"
        before = self.api(path)
        saved = self.api(path, dict(revision=before["revision"], field="prompt_descriptions",
                                    id=slot, expected=None, value="用于保存一句话说明"))
        self.assertEqual(self.api(path)["prompt_descriptions"], {slot: "用于保存一句话说明"})
        self.api(path, dict(revision=before["revision"], field="prompt_descriptions",
                            id=slot, expected=None, value="旧窗口"), status=409)
        result = cockpit_script("""
          const result = {writes:[]};
          state.uiPrefs = Object.assign(state.uiPrefs, %s);
          state.globalItems = [{slot:'prompt.u_test', mid:'test', title:'口令', actor:'human',
            body:'正文', tags:['快捷口令','常用']}];
          api = async (path, body) => {
            result.writes.push([path, body]);
            return Object.assign({}, state.uiPrefs, {prompt_descriptions:{[body.id]:body.value}});
          };
          refreshAll = async () => {};
          (async () => {
            openPromptEditor(getEffectivePrompts().find(p => p.id === 'u_test'));
            result.before = $('pfDesc').value;
            $('pfDesc').value = '再次修改的说明';
            await $('promptForm').onsubmit({preventDefault() {}});
            openPromptEditor(getEffectivePrompts().find(p => p.id === 'u_test'));
            result.after = $('pfDesc').value;
          })();
        """ % json.dumps(saved, ensure_ascii=False))
        self.assertEqual(result["before"], "用于保存一句话说明")
        self.assertEqual(result["after"], "再次修改的说明")
        (path, body), = result["writes"]
        self.assertEqual(path, "/api/ui-prefs")
        self.assertEqual((body["id"], body["value"]), (slot, "再次修改的说明"))

    def test_title_history_reuses_panel_and_keeps_open_archive_row(self):
        result = cockpit_script("""
          const result = {actions:[]};
          let locked = false, title = '巡查后的标题', confirmation;
          confirmAction = (_label, _message, callback) => { confirmation = callback; };
          const info = {cid:'chat', platform:'codex', title, updated_at:'2026-12-22'};
          v3Query = async (_path, params) => params.action === 'chapter'
            ? {conversation:{title}, chapters:[]}
            : {title, locked, items:[{previous:'原题', title, action:title === '原题' ? 'undo' : 'rename'}]};
          v3Post = async (_path, action) => {
            result.actions.push(action);
            if (action === 'title_lock') locked = true;
            if (action === 'title_undo') title = '原题';
          };
          (async () => {
            const box = $('archiveResults');
            renderArchiveList(box, [info], true);
            const row = box.children[0], content = row.children[1];
            row.open = true;
            await row.ontoggle();
            const controls = content.querySelector('.row wrap gap-xs');
            const toggle = controls.children.find(button => nodeText(button) === '标题记录');
            const history = content.children[content.children.length - 1];
            await toggle.onclick();
            toggle.onclick();
            await toggle.onclick();
            result.panels = content.children.filter(child => child.className === 'stack-sm').length;
            history.querySelector('button').onclick();
            await confirmation();
            result.locked = nodeText(history);
            history.children[3].onclick();
            await confirmation();
            result.expanded = row.open && !history.hidden && box.children[0] === row;
            result.title = nodeText(row.children[0]);
          })().catch(err => { result.scriptError = err.message; });
        """)
        self.assertNotIn("scriptError", result)
        self.assertEqual(result["panels"], 1)
        self.assertEqual(result["actions"], ["title_lock", "title_undo"])
        self.assertIn("解锁标题", result["locked"])
        self.assertTrue(result["expanded"])
        self.assertIn("原题", result["title"])

    def test_project_drill_shows_redline_and_waits_for_rules(self):
        result = cockpit_script("""
          const result = {};
          v3Query = async (path, options) => ({items: path === '/api/projects/rules' && options.scope === 'file'
            ? [{status:'ok', workspace:'E:/project', text:'本地规则'}]
            : path === '/api/memories' && options.scope === 'restricted'
              ? [{title:'限制', body:'项目红线', constraint_level:'redline'}] : []});
          (async () => {
            for (const scope of ['file', 'restricted', 'empty']) {
              await openProjectDrill({scope});
              result[scope] = nodeText($('projectDrillBody'));
            }
          })();
        """)
        self.assertIn("本地规则", result["file"])
        self.assertIn("项目红线", result["restricted"])
        for key in ("file", "restricted"):
            self.assertNotIn("暂无项目规则与置顶共识", result[key])
        self.assertIn("暂无项目规则与置顶共识", result["empty"])

    def test_navigation_loads_only_the_open_page_and_shows_version_notice(self):
        result = cockpit_script("""
          const result = {calls:[]};
          Object.hasOwn = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
          state.overview.csrf_token = 'test';
          loadAboutMe = () => result.calls.push('about');
          loadMemories = () => result.calls.push('entries');
          loadContextPack = () => {};
          loadRelaySettings = () => result.calls.push('relay');
          loadBackupStatus = () => result.calls.push('backup');
          loadUpdates = action => result.calls.push(action);
          switchSettingsTab = () => {};
          updateReport = {cleanup_message:'旧版文件待清理'};
          renderDynamicBanner();
          browseProject('past');
          result.profile = $('oldVersionNotice').hidden;
          navigate('projects');
          result.home = [$('oldVersionNotice').hidden, nodeText($('oldVersionNotice'))];
          navigate('settings');
          result.settings = $('oldVersionNotice').hidden;
        """)
        self.assertEqual(result["calls"], ["entries", "backup", "status"])
        self.assertTrue(result["profile"])
        self.assertEqual(result["home"], [False, "旧版文件待清理"])
        self.assertFalse(result["settings"])

    def test_cross_page_directory_prompt_opens_visible_picker(self):
        result = cockpit_script("""
          const result = {};
          Object.hasOwn = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
          state.overview.scopes = [{scope:'project', paths:['E:/one','E:/two']}];
          state.cmdScope = 'project';
          state.page = 'profile';
          loadContextPack = renderDynamicBanner = () => {};
          showToast = message => { result.notice = message; };
          const picker = el('select');
          picker.focus = () => { result.focus = state.page; };
          $('cmdPath').append(picker);
          result.stopped = promptReader({id:'custom', template:'{目录}'}) === null;
          result.page = state.page;
        """)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["page"], "command")
        self.assertEqual(result["focus"], "command")
        self.assertIn("目录", result["notice"])
    def test_backup_and_archive_copy_and_recovery_clock_form(self):
        self.start()
        status, _, page = request(self.server.url, target="/", headers=self.auth)
        self.assertEqual(status, 200)
        html = page.decode("utf-8")
        for copy in ("查看已删除或已排除档案", r'placeholder="例如：D:\Downloads\chatgpt-export.zip"',
                     "☁️ 云盘同步与备份", "加密换机备份", "普通云盘快照同步（未加密）",
                     "活跃数据库始终留在本机", "推送的兼容快照不可变、未加密，可能包含私有记忆",
                     "如需端到端加密，请使用上方「加密换机备份」", "暂停上方加密换机自动备份不会暂停兼容快照",
                     "拉取合并前如需写入含私有记忆的检查点，会先请你确认",
                     "预期最低遗忘序号（选填，新机防旧备份回滚）", 'name="expected_clock"', "全部条目"):
            self.assertTrue(copy in html, copy)
        result = cockpit_script("""
          const result = {requests:[]};
          const form = $('backupForm');
          form.elements = {cloud_dir:{value:''}, secret:{value:''},
            target_root:{value:'restore'}, expected_clock:{value:''}};
          v3Query = path => api(path);
          let confirmation;
          confirmAction = (title, detail, callback) => { confirmation = callback; };
          api = async (path, body) => {
            if (body) result.requests.push(body);
            return {ok:true, configured:true, backed_up:true, clock:0};
          };
          (async () => {
            for (const [action, value] of [['verify','0'], ['restore','25'], ['backup','25'],
                ['verify',''], ['verify','-1'], ['verify','1.5']]) {
              form.elements.expected_clock.value = value;
              form.onsubmit({preventDefault(){}, currentTarget:form, submitter:{value:action}});
              await confirmation();
            }
            result.status = nodeText($('backupStatus'));
          })();
        """)
        self.assertEqual([r.get("expected_clock") for r in result["requests"]], [0, 25, None, None, None, None])
        self.assertIn("当前已记录的遗忘序号 0", result["status"])

    def test_steward_and_matrix_keep_explicit_runtime(self):
        sandbox = self.hub.runtime.sandbox
        self.hub = Service(Runtime(sandbox / "custom-install", self.root, sandbox))
        self.start()
        with patch("memhub.config.test_host", return_value=None):
            for path, key in (("/api/steward", "rule_journal"), ("/api/platforms/matrix", "rows")):
                with self.subTest(path=path):
                    self.assertIn(key, self.api(path))

    def test_archive_select_defaults_and_query_preserves_filters(self):
        result = cockpit_script("""
            const result = {migration: [$('migrationSource').value, $('migrationTarget').value], queries: []};
            state.overview.scopes = [{scope:'project'}, {scope:'closed', archived_at:'2026-12-22'}];
            const platform = $('archivePlatform'), scope = $('archiveScope');
            for (const selector of [platform, scope]) {
              const replace = selector.replaceChildren;
              selector.replaceChildren = function (...options) {
                replace.apply(this, options);
                const defaults = options.filter(option => option.defaultSelected);
                this.value = (defaults[defaults.length - 1] || options[options.length - 1]).value;
              };
            }
            function FormData() { return [['platform', platform.value], ['scope', scope.value]]; }
            v3Query = async (_path, params) => { result.queries.push(params); return {items:[]}; };
            (async () => {
              await loadArchive();
              result.scopes = scope.children.map(item => item.value);
              platform.value = 'codex';
              scope.value = 'project';
              await $('archiveSearch').onsubmit({preventDefault() {}});
              state.overview.scopes = [];
              await loadArchive();
            })();
        """)
        self.assertEqual(result["migration"], ["codex", "antigravity"])
        self.assertEqual(result["scopes"], ["", "global", "project", "closed"])
        self.assertEqual(result["queries"], [{}, {"platform": "codex", "scope": "project"}, {"platform": "codex"}])

    def test_memory_and_archive_second_pages_preserve_filters_and_order(self):
        self.start()
        for number in range(4):
            self.hub.record("global", "fact", f"paged memory {number}", f"pagination marker {number}", sync=False)
        self.post("/api/archive", "authorize", platform="codex", enabled=True)
        self.hub.archive.sync("codex", rows=[chat(str(i), f"paged chat {i}")
                                            for i in range(4)], account_sig="test")
        for path, key in (("/api/memories?scope=global&status=active", "mid"),
                          ("/api/memories?scope=global&query=pagination", "mid"),
                          ("/api/archive?scope=global&platform=codex", "cid"),
                          ("/api/archive?scope=global&q=archiveIndex", "cid")):
            with self.subTest(path=path):
                expected = [row[key] for row in self.api(path + "&limit=4")["items"]]
                self.assertEqual(len(set(expected)), 4)
                first = self.api(path + "&limit=2")
                second = self.api(path + "&limit=2&offset=2")
                self.assertEqual([row[key] for row in first["items"] + second["items"]], expected)
                if "has_more" in first:
                    self.assertTrue(first["has_more"])
                    self.assertFalse(second["has_more"])
                else:
                    self.assertEqual(second["total_matched"], 4)
                self.assertEqual(self.api(path + "&limit=2&offset=4")["items"], [])
                self.api(path + "&offset=-1", status=400)

    def test_archive_backup_enforces_expected_clock(self):
        self.start()
        path = "/api/archive-backup"
        secret = "isolated-clock-test-passphrase"
        directory = str(self.root / "clock-backup")
        backup = self.post(path, "set_key", secret=secret, cloud_dir=directory)
        for action in ("verify", "restore"):
            args = dict(secret=secret, cloud_dir=directory)
            if action == "restore":
                args["target_root"] = str(self.root / "clock-restore")
            with self.subTest(action=action):
                for clock in (-1, True, "1", 1.5):
                    self.api(path, dict(action=action, confirm=True, expected_clock=clock, **args), status=400)
                report = self.post(path, action, expected_clock=backup["clock"] + 1, **args)
                self.assertTrue(report["quarantined"])
                self.assertFalse(report["automatic_recall"])
        self.assertFalse((self.root / "clock-restore" / "data").exists())

    def test_form_theme_and_profile_toolbar(self):
        self.start()
        html, css = (request(self.server.url, target=asset, headers=self.auth)[2].decode("utf-8")
                     for asset in ("/", "/assets/app.css"))
        for theme in ("dark", "auto"):
            self.assertRegex(css, rf'html\[data-theme="{theme}"\]\s*\{{[^}}]*color-scheme:\s*dark')
        controls = re.search(r'input:not\(\[type="checkbox"\]\):not\(\[type="radio"\]\).*?\{([^}]+)', css, re.S)
        self.assertIsNotNone(controls)
        for prop in ("background", "color", "border", "border-radius", "padding"):
            self.assertRegex(controls[1], rf"\b{prop}:")
        self.assertRegex(css, r"(?s)\.stack > \.btn.*?\.card > \.btn\s*\{[^}]*align-self: flex-start")
        self.assertRegex(css, r"(?s)#archiveSearch > label.*?#backupForm > label\s*\{[^}]*gap:")
        self.assertRegex(html, r'(?s)<div class="row wrap gap-xs">\s*<button id="copyCalibratePrompt"[^>]*>[^<]+</button>')
        self.assertNotIn('id="profileAddBtn"', html)
        self.assertNotIn('id="profileCards"', html)

    def test_archive_filters_source_authorization_and_tombstone(self):
        path = "/api/archive"
        self.start()
        self.assertEqual(self.api(path)["items"], [])
        self.post(path, "authorize", platform="codex", enabled=True)
        self.hub.archive.sync("codex", rows=[chat("one", "<img onerror=evil()>")], account_sig="test")
        item, = self.api(path + "?date_from=2023-11-01&date_to=2023-12-01")["items"]
        cid = item["cid"]
        self.assertEqual(self.api(path + "?q=archiveIndex")["items"][0]["cid"], cid)
        self.assertEqual(self.api(path + "?action=recent")["items"][0]["cid"], cid)
        result = self.api(path + "?" + urlencode(dict(action="chapter", cid=cid, chapter_seq=1)))
        self.assertEqual(result["turns"][0]["text"], "部署 archiveIndex")
        self.post("/api/steward", "title_lock", cid=cid, locked=True)
        self.assertTrue(self.api("/api/steward?action=title_history&cid=" + cid)["locked"])
        self.post(path, "exclude", cid=cid)
        self.assertEqual(self.api(path)["items"], [])
        self.assertEqual(self.api(path + "?include_deleted=true")["items"][0]["status"], "hidden_deleted")
        self.post(path, "purge", cid=cid)
        self.assertEqual(self.api(path + "?include_deleted=true")["items"], [])
        self.assertTrue(self.hub.archive.is_suppressed(cid, "purged_range"))
        export = self.root / "conversations.json"
        export.write_text(json.dumps([dict(id="exported", title="导出",
            create_time=1700000000, current_node="node", mapping={"node":dict(parent=None, message=dict(
                author=dict(role="user"), content=dict(parts=["导入正文"]), create_time=1700000000))})]),
            encoding="utf-8")
        self.post(path, "import", path=str(export))
        self.assertEqual(self.api(path + "?platform=chatgpt")["items"][0]["title"], "导出")
        self.post(path, "sync")

    def test_about_me_cache_and_source(self):
        entry = self.hub.record("global", "preference", "<script>惯例</script>", "按项目归档",
                                slot="profile.test", sync=False)
        self.start()
        path = "/api/about-me"
        first = self.api(path)
        cache = self.root / "data/steward/about_me_cache.json"
        saved = cache.stat().st_mtime_ns
        self.assertEqual(self.api(path), first)
        self.assertEqual(cache.stat().st_mtime_ns, saved)
        self.assertEqual(self.api(path + "?mid=" + entry["mid"])["items"][0]["body"], "按项目归档")
        self.api(path + "?mid=other", status=404)
        self.api(path, {}, status=405)
        self.hub.supersede(entry["mid"], expected_vuid=entry["vuid"], body="更新惯例", sync=False)
        self.assertNotEqual(self.api(path)["source_rev"], first["source_rev"])

    def test_project_rules_only_follow_bound_workspaces(self):
        folder = self.root / "workspace"
        folder.mkdir()
        project = self.hub.create_project("示例项目", str(folder))
        self.start()
        path = "/api/projects/rules?" + urlencode(dict(scope=project["scope"]))
        self.assertEqual(self.api(path)["items"], [])
        (folder / "AGENTS.md").write_text("已绑定项目规则 <example>", encoding="utf-8")
        rule, = self.api(path)["items"]
        self.assertEqual(rule["text"], "已绑定项目规则 <example>")
        self.api(path + "&" + urlencode(dict(workspace=str(folder))), status=400)

    def test_steward_groups_pause_models_and_prompt_protection(self):
        from memhub.patrols import upsert_task
        upsert_task(self.hub, task_id="sample", name="样例", prompt="只读提示", action="readonly_alert")
        self.start()
        path = "/api/steward"
        first = self.api(path)
        self.assertEqual(set(first["builtin"]), {"timeline", "dreaming", "live_brief_sync"})
        self.assertEqual(set(first["models"]), {"L2", "L3"})
        self.post(path, "dreaming_pause")
        self.assertTrue(self.api(path)["builtin"]["dreaming"]["progress"]["paused"])
        self.post(path, "dreaming_resume")
        self.post(path, "configure_groups", models={"L2":dict(platform="dsh"), "L3":dict(platform="workbuddy")})
        self.assertEqual(self.api(path + "?action=models&platform=dsh")["default"], "default")
        self.assertEqual(self.api(path + "?action=patrol_logs&task_id=sample")["logs"], [])
        self.api(path, dict(action="patrol_configure", confirm=True, task_id="sample",
                            changes=dict(prompt="覆盖")), status=400)
        self.post(path, "patrol_configure", task_id="sample", changes=dict(enabled=True, interval_minutes=15))
        self.assertEqual(self.api(path)["custom_patrols"][-1]["prompt"], "只读提示")
        self.api(path + "?action=rule_preview&op_id=missing", status=404)
        self.assertIn("rule_journal", self.api(path))

    def test_matrix_toggle_sync_and_migration_preview_revision(self):
        source, target = self.root.parent / "codex", self.root.parent / "agy"
        source.mkdir()
        target.mkdir()
        (source / "config.toml").write_text('[mcp_servers.sample]\ncommand = "python"\n', encoding="utf-8")
        (target / "mcp_config.json").write_text('{"mcpServers":{}}', encoding="utf-8")
        prompts.set_host_root(self.root, "codex", source)
        prompts.set_host_root(self.root, "antigravity", target)
        self.start()
        matrix, migration = "/api/platforms/matrix", "/api/platforms/migrate"
        first = self.api(matrix)
        self.assertEqual(len(first["platforms"]), 4)
        self.assertEqual(first["rows"][0]["states"]["codex"], "enabled")
        self.post(matrix, "toggle", host_id="codex", server="sample", enabled=False)
        self.assertEqual(self.api(matrix)["rows"][0]["states"]["codex"], "disabled")
        options = dict(source="codex", target="antigravity")
        preview = self.api(migration + "?" + urlencode(options))
        self.api(migration, dict(action="apply", confirm=True, revision="incorrect", **options), status=409)
        receipt = self.post(migration, "apply", revision=preview["revision"], **options)
        self.assertEqual(receipt["status"], "applied", receipt)
        self.post(migration, "undo", op_id=receipt["op_id"])
        self.post(matrix, "sync", servers=["sample"], **options)
        self.assertEqual(self.api(matrix)["rows"][0]["states"]["antigravity"], "disabled")
        self.assertEqual(self.post(migration, "export", source="codex", target="dsh")["status"], "manual")

    def test_rule_proposal_preview_write_and_exact_undo(self):
        from memhub.rules_writer import propose_or_apply
        folder = self.root.parent / "codex"
        folder.mkdir()
        prompts.set_host_root(self.root, "codex", folder)
        rules = folder / "AGENTS.md"
        before = b"top\r\n<!-- MEMOBRIDGE:SHARED:START -->\r\nold\r\n<!-- MEMOBRIDGE:SHARED:END -->\r\n"
        rules.write_bytes(before)
        self.start()
        path = "/api/steward"
        self.post(path, "rule_policy", policy="strict")
        op = propose_or_apply(self.hub, host_id="codex", content="禁止自动写入", change="explicit", reason="隔离验证")
        preview = self.api(path + "?action=rule_preview&op_id=" + op["op_id"])
        self.assertTrue(preview["hunks"])
        self.assertEqual(rules.read_bytes(), before)
        self.post(path, "rule_confirm", op_id=op["op_id"])
        self.assertIn("禁止自动写入".encode(), rules.read_bytes())
        rules.write_bytes(rules.read_bytes() + b"local\r\n")
        self.post(path, "rule_undo", op_id=op["op_id"])
        self.assertEqual(rules.read_bytes(), before + b"local\r\n")

    def test_backup_drill_restore_and_pending_rebind(self):
        cloud = self.root / "cloud"
        Cloud(self.hub).config(str(cloud))
        old = self.root / "old-project"
        old.mkdir()
        project = self.hub.create_project("示例项目", str(old))
        self.hub.record(project["scope"], "fact", "示例", "换机恢复", sync=False)
        self.start()
        path = "/api/archive-backup"
        self.assertFalse(self.api(path)["key_configured"])
        self.api(path, dict(action="retention_enable", confirm=True), status=409)
        secret = "isolated-test-passphrase"
        first = self.post(path, "set_key", secret=secret)
        self.assertTrue(self.api(path)["key_configured"])
        self.assertEqual(self.post(path, "backup")["added"], 0)
        self.assertTrue(self.post(path, "verify", secret=secret)["verified_recovery"])
        self.assertTrue(self.api(path)["retention"]["verified_recovery"])
        Cloud(self.hub).manage_devices("register", confirm=True)
        self.post(path, "retention_enable")
        self.assertTrue(self.api(path)["retention"]["enabled"])
        self.post(path, "retention_disable")
        target = self.root / "new-machine"
        report = self.post(path, "restore", secret=first["recovery_code"], target_root=str(target))
        self.assertTrue(report["ok"])
        self.hub = Service(target)
        self.start()
        pending = self.api(path)["pending_rebind"]
        previous, = pending["path_to_scope"]
        new = self.root / "new-project"
        new.mkdir()
        result = self.post(path, "rebind", old_path=previous, workspace_path=str(new))
        self.assertEqual(result["status"], "complete")
        self.assertIn(project["scope"], self.hub.local_state.project_snapshot()["path_to_scope"].values())

    def test_local_api_guards_and_static_assets(self):
        self.start()
        path = "/api/archive"
        body = b'{"action":"sync","confirm":true}'
        status, _, _ = request(self.server.url, target=path, method="POST",
                               headers={**self.write_headers, "X-MemHub-CSRF":"wrong"}, body=body)
        self.assertEqual(status, 403)
        status, _, _ = request(self.server.url, target=path, headers={**self.auth, "Host":"example.invalid"})
        self.assertEqual(status, 403)
        html, app, css, rt = (request(self.server.url, target=asset, headers=self.auth)[2].decode("utf-8")
                              for asset in ("/", "/assets/app.js", "/assets/app.css", "/assets/roundtable.js"))
        nav = re.search(r"<nav\b.*?</nav>", html, re.S)[0]
        self.assertEqual(re.findall(r'data-page="([^"]+)"', nav), ["projects", "profile", "steward", "external", "platforms", "tools"])
        self.assertNotRegex(html + app + rt, r"innerHTML|outerHTML|insertAdjacentHTML|document\.write")
        self.assertNotRegex(html, r'(?i)<script(?![^>]*\bsrc=)|\son\w+\s*=|<style\b')
        for name in ("--bg", "--plate", "--plate-user", "--plate-deep", "--card"):
            self.assertIn(name, css)
        self.assertIn("name(m.initiator) : '当前主聊'", rt)


class V12UpdatesTests(WebCase):
    def test_upgrade_welcome_waits_until_projects_is_visible(self):
        result = cockpit_script("""
          const result = {pages:[]};
          Object.hasOwn = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
          state.page = 'settings';
          state.overview.csrf_token = 'test';
          renderProjectHome = () => {};
          api = async (path, body) => {
            if (body && body.action === 'welcome_seen') {
              result.pages.push(state.page);
              return {welcomed:'v1.2.0', welcome_notes:'## 本版亮点\\n- **断点续传**'};
            }
            return {cockpit:true, welcome:'v1.2.0', current:'v1.2.0'};
          };
          (async () => {
            await loadUpdates('status');
            result.before = nodeText($('upgradeWelcome'));
            navigate('projects');
            navigate('projects');
            await Promise.resolve();
            result.after = nodeText($('upgradeWelcome'));
            $('upgradeWelcome').children.find(node => nodeText(node) === '查看更新亮点').onclick();
            result.notes = $('upgradeWelcome').children.find(node => node.id === 'upgradeWelcomeNotes').children
              .map(node => [node.tag, nodeText(node)]);
          })();
        """)
        self.assertEqual(result["before"], "")
        self.assertEqual(result["pages"], ["projects"])
        self.assertIn("v1.2.0", result["after"])
        self.assertEqual(result["notes"], [["h4", "本版亮点"], ["ul", "断点续传"]])

    def test_one_automatic_reminder_after_week_and_new_version(self):
        path = self.root / "updates" / "state.json"
        path.parent.mkdir()
        clock = datetime(2026, 12, 21, tzinfo=UTC)
        new = "v1.3.0"
        release = dict(version=new, summary="亮点", source_versions="v1.2.0", risk="兼容")
        with patch.object(updates, "CURRENT", "v1.2.0"):
            save_state(path, dict(current=updates.CURRENT, channel=updates.CHANNEL, enabled=True, consent=2,
                                  status="available", release=release))
            run = lambda *args, **kwargs: updates.run(self.hub.runtime, *args, **kwargs)
            self.assertTrue(run(at=clock)["notify"])
            self.assertTrue(run("shown", version=new, at=clock)["claimed"])
            self.assertFalse(run("shown", version=new, at=clock)["claimed"])
            deferred = run("defer", version=new, confirm=True, at=clock)
            self.assertEqual(deferred["defer_count"], 1)
            week = clock + timedelta(days=7)
            self.assertFalse(run(at=week - timedelta(seconds=1))["notify"])
            self.assertTrue(run("shown", version=new, at=week)["claimed"])
            self.assertFalse(run(at=week + timedelta(days=14))["notify"])
            run("defer", version=new, confirm=True, at=week)
            self.assertFalse(run(at=week + timedelta(days=14))["notify"])
            saved = read_state(path)
            saved["release"]["version"] = "v1.4.0"
            save_state(path, saved)
            self.assertTrue(run(at=week)["notify"])

    def test_upgrade_welcome_claimed_once_from_legacy_state(self):
        path = self.root / "updates" / "state.json"
        path.parent.mkdir()
        save_state(path, dict(current="v1.1.0", consent=2, enabled=False))
        self.start()
        with patch.object(updates, "CURRENT", "v1.2.0"):
            self.assertEqual(self.api("/api/updates")["welcome"], "v1.2.0")
            self.assertEqual(self.api("/api/updates", dict(action="welcome_seen"))["welcomed"], "v1.2.0")
            self.assertIsNone(self.api("/api/updates", dict(action="welcome_seen"))["welcomed"])
        self.assertEqual(read_state(path)["last_seen_version"], "v1.2.0")

    def test_update_dialog_one_click_and_welcome(self):
        result = cockpit_script("""
          const result = {calls:[]};
          let poll, progress, complete;
          window.setInterval = callback => { poll = callback; return 1; };
          window.clearInterval = () => { result.stopped = true; };
          api = async (path, body) => {
            if (!body) return progress;
            result.calls.push([path, body]);
            return new Promise(resolve => { complete = resolve; });
          };
          const release = {version:'v1.3.0', package_sha256:'a', manifest_sha256:'b',
            body:['# 版本', '## 新增', '### 下载', '- **断点续传**', '3. 校验 `ZIP`', '',
              '<img onerror=evil()>', '', '末尾说明'].join('\\n')};
          openUpdateDialog({release, current:'v1.2.2', desktop_host:true, mode:'desktop', status:'available'});
          (async () => {
            const pending = $('updateNow').onclick();
            progress = {stage:'downloading', percent:25, downloaded_bytes:1048576, total_bytes:4194304, speed_bps:524288};
            await poll();
            result.transfer = [$('updateProgressBar').value, $('updateMetrics').textContent, $('updateCancel').disabled];
            progress = Object.assign({}, progress, {stage:'verifying', percent:100, downloaded_bytes:4194304, speed_bps:0});
            await poll();
            result.verify = $('updatePhase').textContent;
            complete({restarting:true});
            await pending;
            result.open = $('updateDialog').open;
            result.status = $('updatePhase').textContent;
            result.summary = nodeText($('updateHighlights'));
            result.tags = $('updateHighlights').children.map(node => node.tag);
            result.inline = ['strong', 'code', 'img'].map(tag => {
              const node = $('updateHighlights').querySelector(tag);
              return node ? nodeText(node) : null;
            });
            result.version = [$('updateTargetVersion').textContent, $('updateCurrentVersion').textContent];
            progress = Object.assign({}, progress, {stage:'failed', error_detail:'桌面更新器未能启动，请重试。'});
            await poll();
            result.handoff = [$('updateFailure').textContent, $('updateNow').disabled];
          })();
        """)
        self.assertEqual(result["calls"], [["/api/updates", dict(action="install", confirm=True, version="v1.3.0")]])
        self.assertTrue(result["open"])
        self.assertEqual(result["version"], ["v1.3.0", "当前版本 v1.2.2，新版本已可用。"])
        self.assertEqual(result["transfer"], [25, "25% · 已下载 1.00 MB / 4.00 MB · 512.0 KB/s", True])
        self.assertIn("校验", result["verify"])
        self.assertIn("安全重启", result["status"])
        self.assertIn("<img onerror=evil()>", result["summary"])
        self.assertTrue(result["summary"].endswith("末尾说明"))
        self.assertEqual(result["tags"], ["h3", "h4", "h5", "ul", "ol", "p", "p"])
        self.assertEqual(result["inline"], ["断点续传", "ZIP", None])
        self.assertTrue(result["stopped"])
        self.assertEqual(result["handoff"], ["桌面更新器未能启动，请重试。", False])

    def test_update_failure_offers_browser_download_and_offline_upgrade(self):
        result = cockpit_script("""
          const result = {calls:[]};
          window.setInterval = () => 1;
          window.clearInterval = () => {};
          const zip = 'https://example.test/MemoBridge-portable.zip';
          const data = {desktop_host:true, mode:'desktop', status:'available', current:'v1.2.2',
            release:{version:'v1.2.3', package_sha256:'a', manifest_sha256:'b', asset_url:zip}};
          api = async (path, body) => {
            result.calls.push([path, body]);
            if (body.action === 'install') throw new Error('更新包校验失败，请重新下载。');
            if (body.action === 'install_local') throw new Error('本地路径不可用。');
            return Object.assign({}, data, {skipped:true});
          };
          copyText = async text => { result.url = text; return true; };
          (async () => {
            openUpdateDialog(data);
            await $('updateNow').onclick();
            result.failed = [$('updateFailure').textContent, $('updateFallback').hidden, $('updateNow').disabled];
            await $('updateBrowserDownload').onclick();
            $('updateChooseLocal').onclick();
            result.form = [$('updateLocalForm').hidden, $('updateDownloadStatus').textContent];
            $('updateLocalPath').value = '  C:/Downloads/MemoBridge-portable.zip  ';
            $('updateLocalSha').value = 'c'.repeat(64);
            await $('updateLocalForm').onsubmit({preventDefault() {}});
            await $('updateLater').onclick();
            result.skipped = [$('updateDialog').open, $('updateStatus').textContent];
            renderUpdates(Object.assign({}, data, {release:null, status:'current'}));
            $('installLocalUpdate').onclick();
            result.offline = [$('installLocalUpdate').hidden, $('updateDialogTitle').textContent,
              $('updateLocalForm').hidden, $('updateLocalPath').value];
          })();
        """)
        self.assertEqual(result["failed"], ["更新包校验失败，请重新下载。", False, False])
        self.assertEqual(result["url"], "https://example.test/MemoBridge-portable.zip")
        self.assertEqual(result["form"], [False, "已复制下载地址，请在浏览器打开。"])
        self.assertEqual(result["calls"], [
            ["/api/updates", dict(action="install", version="v1.2.3", confirm=True)],
            ["/api/updates", dict(action="install_local", path="C:/Downloads/MemoBridge-portable.zip",
                                  sha256="c" * 64, confirm=True)],
            ["/api/updates", dict(action="skip", version="v1.2.3", confirm=True)],
        ])
        self.assertFalse(result["skipped"][0])
        self.assertIn("已跳过 v1.2.3", result["skipped"][1])
        self.assertEqual(result["offline"], [False, "本地包升级", False, ""])
