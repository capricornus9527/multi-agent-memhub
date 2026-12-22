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

    def test_backup_and_archive_copy_and_recovery_clock_form(self):
        self.start()
        status, _, page = request(self.server.url, target="/", headers=self.auth)
        self.assertEqual(status, 200)
        html = page.decode("utf-8")
        for copy in ("查看已删除或已排除档案", r'placeholder="例如：D:\Downloads\chatgpt-export.zip"',
                     "☁️ 云盘同步与备份", "加密换机备份", "普通云盘快照同步（未加密）",
                     "活跃数据库始终留在本机，推送的是未加密的不可变快照（含私有记忆）；如需端到端加密换机，请使用上方「加密换机备份」",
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
            state.overview.scopes = [{scope:'project'}];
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
              platform.value = 'codex';
              scope.value = 'project';
              await $('archiveSearch').onsubmit({preventDefault() {}});
              state.overview.scopes = [];
              await loadArchive();
            })();
        """)
        self.assertEqual(result["migration"], ["codex", "antigravity"])
        self.assertEqual(result["queries"], [{}, {"platform": "codex", "scope": "project"}, {"platform": "codex"}])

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
        self.assertRegex(html, r'(?s)<div class="row wrap gap-xs">\s*<button id="copyCalibratePrompt"[^>]*>[^<]+</button>\s*<button id="profileAddBtn"')
        self.assertIn('<div id="profileCards" hidden>', html)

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
        self.assertEqual(re.findall(r'data-page="([^"]+)"', nav), ["projects", "profile", "steward", "platforms", "tools"])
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
              return {welcomed:'v1.2.0'};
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
          })();
        """)
        self.assertEqual(result["before"], "")
        self.assertEqual(result["pages"], ["projects"])
        self.assertIn("v1.2.0", result["after"])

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
          window.setInterval = () => 1;
          window.clearInterval = () => {};
          api = async (path, body) => {
            result.calls.push(body.action);
            return {restarting:true};
          };
          const release = {version:'v1.3.0', summary:'<img onerror=evil()>', package_sha256:'a', manifest_sha256:'b'};
          renderUpgradeWelcome('v1.2.0');
          openUpdateDialog({release, desktop_host:true, mode:'desktop', status:'available'});
          (async () => {
            await $('updateNow').onclick();
            result.open = $('updateDialog').open;
            result.welcome = nodeText($('upgradeWelcome'));
            result.status = $('updateProgress').textContent;
            result.summary = nodeText($('updateHighlights'));
          })();
        """)
        self.assertEqual(result["calls"], ["install"])
        self.assertTrue(result["open"])
        self.assertIn("v1.2.0", result["welcome"])
        self.assertIn("安全重启", result["status"])
        self.assertIn("<img onerror=evil()>", result["summary"])
