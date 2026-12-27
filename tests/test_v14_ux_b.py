"""V1.4 普通用户向导、加密备份、Web 档案。所有目录均在独立宿主内。"""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from memhub import platforms, web
from tests.test_archive_m1 import chat
from tests.test_interfaces import request
from tests.test_wave6_cockpit import APP, cockpit_script
from tests.test_web_and_platforms import WebCase


class NewUserTests(WebCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_standard_rechecks_login_and_aligns_owner_and_route(self):
        url = "/api/steward"
        self.assertTrue(self.api(url)["builtin"]["timeline"]["enabled"])
        recommend = url + "?action=recommend"
        self.assertFalse(self.api(recommend)["available"])
        body = dict(action="enable_standard", platform="workbuddy", confirm=True)
        self.api(url, body, status=409)
        self.api(url, dict(body, confirm=False), status=400)
        self.assertEqual(self.api(url)["status"], "disabled")
        cli = SimpleNamespace(headless=True, health=lambda: dict(available=True, remaining=90))
        with patch("memhub.steward._executor",
                   side_effect=lambda hub, route: cli if route["platform"] == "workbuddy" else None):
            self.assertEqual(self.api(recommend)["platform"], body["platform"])
            self.api(url, body)
            data = self.api(url)
            self.assertTrue(data["standard"])
            self.assertEqual(data["host"], "workbuddy")
            self.assertEqual(data["scopes"], ["global"])
            self.assertTrue(data["policy"]["enabled"])
            self.assertEqual(data["policy"]["interval_hours"], 24)
            self.assertTrue(data["models"]["L2"]["enabled"])
            self.assertEqual(data["models"]["L2"]["platform"], data["host"])
            self.assertFalse(data["models"]["L3"]["enabled"])
            self.assertTrue(all(data["builtin"][key]["enabled"] for key in ("timeline", "dreaming")))
            self.assertFalse(data["builtin"]["live_brief_sync"]["enabled"])
            self.assertFalse(self.hub.archive.grants())
            self.api(url, dict(action="disable", host=data["host"], confirm=True))
            stopped = self.api(url)
            self.assertFalse(stopped["models"]["L2"]["enabled"])
            self.assertFalse(stopped["builtin"]["dreaming"]["enabled"])
            self.assertTrue(stopped["builtin"]["timeline"]["enabled"])

    def test_isolated_discovery_and_pinned_preview_apply_verify_undo(self):
        home = self.root.parent / "模拟用户"
        for folder in (".codex", ".gemini", ".dsh"):
            (home / folder).mkdir(parents=True)
        path = home / ".codex" / "config.toml"
        original = b'[mcp_servers.other]\ncommand = "synthetic"\n'
        path.write_bytes(original)
        with patch.dict(os.environ, USERPROFILE=str(home), HOME=str(home),
                        CODEX_HOME="", GEMINI_HOME="", DSH_HOME=""):
            cards = self.api("/api/platforms/overview")["platforms"]
            for host in ("codex", "antigravity", "dsh"):
                self.assertTrue(cards[host]["recommended"], cards[host]["candidates"])
            self.assertFalse(cards["dsh"]["safe_write"])
            self.assertTrue(cards["codex"]["safe_write"])
        outside = self.hub.runtime.sandbox.parent / "outside-fixture"
        with patch.dict(os.environ, CODEX_HOME=str(outside)):
            self.assertFalse(self.api("/api/platforms/overview")["platforms"]["codex"]["candidates"])
        register = dict(action="set", confirm=True, expected_path=None, platform_id="codex")
        self.api("/api/platforms/roots", dict(register, path=str(outside)), status=400)
        self.api("/api/platforms/roots", dict(register, path=str(path.parent)))
        url = "/api/platforms/connect"
        preview = dict(action="preview", confirm=True, host="codex")
        headers = dict(self.write_headers, **{"X-MemHub-CSRF": "bad"})
        self.assertEqual(request(self.server.url, target=url, method="POST", headers=headers,
                                 body=json.dumps(preview).encode())[0], 403)
        plan = self.api(url, preview)
        self.assertIn(platforms.DEFAULT_SERVER_NAME, plan["diff"])
        self.assertNotIn("synthetic", plan["diff"])
        self.assertEqual(path.read_bytes(), original)
        apply = dict(preview, action="apply", revision=plan["revision"])
        self.api(url, dict(apply, confirm=False), status=400)
        changed = original + b"# user edit\n"
        path.write_bytes(changed)
        self.api(url, apply, status=409)
        self.assertEqual(path.read_bytes(), changed)
        report = self.api(url, dict(apply, revision=self.api(url, preview)["revision"]))
        self.assertEqual(report["status"], "applied")
        self.assertIn(changed, path.read_bytes())
        self.assertEqual(self.api(url, dict(preview, action="verify"), timeout=20)["status"], "verified")
        installed = path.read_bytes()
        try:
            path.write_bytes(installed + b'\nstartup_timeout_sec = 30\ndefault_tools_approval_mode = "auto"\n'
                             b'env = { PATH = "synthetic" }\n')
            self.assertEqual(self.api(url, dict(preview, action="verify"), timeout=20)["status"], "verified")
            path.write_bytes(path.read_bytes().replace(b'--root', b'--wrong-root'))
            self.api(url, dict(preview, action="verify"), status=400)
        finally:
            path.write_bytes(installed)
        self.api(url, preview, status=409)
        self.api("/api/platforms/migrate", dict(action="undo", op_id=report["op_id"], confirm=True))
        self.assertEqual(path.read_bytes(), changed)

    def test_encrypted_schedule_does_not_enable_plaintext_snapshots(self):
        url = "/api/archive-backup"
        folder = self.root.parent / "云盘"
        self.api(url, dict(action="start_auto", confirm=True, cloud_dir=str(folder),
                           secret="synthetic-backup-passphrase"))
        state = self.api(url)
        self.assertTrue(state["automatic"]["enabled"])
        self.assertEqual(state["directory"], str(folder))
        self.assertFalse(self.api("/api/cloud/status")["cloud_dir"])
        self.assertTrue((folder / "archive_backup/manifest.enc").is_file())
        # 模拟旧版只保留一个本机令牌，升级后另存不能破坏原计划。
        token, = (self.root / "data/archive_heads").glob("*.dpapi")
        token.rename(self.root / "data/archive_unlock.dpapi")
        self.api(url, dict(action="backup", confirm=True, cloud_dir=str(self.root.parent / "移动硬盘"),
                           secret="synthetic-other-passphrase"))
        with patch("memhub.web.now", return_value="2099-01-01T00:00:00.000000Z"):
            web._scheduled_backup(self.hub)
        self.assertTrue(self.api(url)["automatic"]["last_success"].startswith("2099"))
        self.assertFalse((folder / "snapshots").exists())
        self.api(url, dict(action="pause_auto", confirm=True))
        self.assertFalse(self.api(url)["automatic"]["enabled"])

    def test_pack_preview_uses_only_outbound_material(self):
        payload = dict(purpose="context", recipient="web", preset="coding", include_global=True)
        url = "/api/context-pack/prepare"
        self.assertEqual(self.api(url, payload)["preview"], "")
        self.hub.record("global", "preference", "语言", "请用中文 demo@example.org",
                        slot="language", visibility="shareable", actor="human")
        self.hub.record("global", "fact", "私有条目", "绝不能分享", visibility="private")
        pack = self.api(url, dict(payload, task="准备草稿"))
        self.assertIn("vuid=", pack["markdown"])
        for term in ("语言", "请用中文", "准备草稿"):
            self.assertIn(term, pack["preview"])
        for term in ("vuid", "mid=", "slot=", "绝不能分享", "demo@example.org"):
            self.assertNotIn(term, pack["preview"])
        section = self.api("/api/about-me")["sections"][0]
        ref = section["sources"][0]
        item = self.api("/api/about-me?" + urlencode(ref))["items"][0]
        self.assertTrue(item["meta_revision"])
        self.assertEqual(item["title"], "语言")

    def test_rebuilt_search_and_continue_long_turn(self):
        archive = self.hub.archive
        archive.authorize("codex", True)
        body = "ＳＱＬ 记录" + "边界🌱" * 810
        archive.sync("codex", account_sig="a", rows=[chat(
            "one", "项目记录", turns=[dict(role="user", text=body)])])
        with archive._write() as db:
            db.execute("""UPDATE chapters SET generated_by='dreaming', keywords_json='["量子桥"]'""")
        archive.rebuild_indexes()
        url = "/api/archive?"
        for q, source in (("sql", "raw"), ("ｓＱｌ", "raw"), ("量子桥", "generated")):
            hit, = self.api(url + urlencode(dict(action="search", q=q)))["items"]
            self.assertEqual(hit["match_source"], source)
        self.assertEqual(hit["match_field"], "keywords")
        args = dict(action="chapter", cid=hit["cid"], chapter_seq=hit["chapter_seq"],
                    max_bytes=1536, limit=2, include_deleted="false")
        parts = []
        for _ in range(32):
            page = self.api(url + urlencode(args))
            parts.extend(turn["text"] for turn in page["turns"])
            if not page.get("next_page"):
                break
            args.update(page["next_page"])
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), body)

    def test_first_run_prompts_summary_and_folded_controls(self):
        html = APP.with_name("index.html").read_text("utf-8")
        for removed in ("profileAddBtn", "memRecent", "高权重共识", "保留 global"):
            self.assertNotIn(removed, html)
        self.assertRegex(html, r"<details><summary>技术详情</summary>[^\n]+data/catalog.sqlite3</code></p></details>")
        for key in ("stewardAdvanced", "skillTrials", "matrixPanel", "migrationPanel", "stab-cloud"):
            self.assertRegex(html, rf'<details id="{key}"[^>]*?(?<! open)>')
        start, advanced = html.split('id="stewardStart"')[1].split('id="stewardAdvanced"')
        self.assertIn('id="stewardAdvancedToggle"', start.split("</article>")[0])
        advanced, _ = advanced.split('id="stewardPending"')
        for key in ("stewardSettings", "modelCards", "builtinCards", "skillTrials"):
            self.assertIn(f'id="{key}"', advanced)
        cloud = html.split('id="encryptedBackupCard"')[1].split("</article>")[0]
        self.assertEqual(html.count('name="cloud_dir"'), 1)
        self.assertIn("云盘自动备份", cloud)
        self.assertIn("高级维护 / 兼容快照", cloud)
        self.assertIn("宿主目录指配置文件夹，不是软件安装目录", html)
        self.assertIn("固定标识", html)
        self.assertIn("始终遵守的置顶习惯", html)
        result = cockpit_script("""
            const result = {};
            state.overview.memories = 0;
            renderPromptGrid();
            result.text = nodeText($('promptGrid'));
            result.version = getEffectivePrompts().find(p => p.id === 'paper_discussion').version;
            copyBuiltin = id => { result.wizard = id; };
            $('obCopyWizard').onclick();
            state.packData = {items:[], markdown:'mid=123', preview:'准备草稿'};
            renderPackPreview();
            result.pack = [$('packPreview').textContent, $('packFull').textContent];
            state.page = 'platforms';
            platformSnapshot = {platforms:{}, matrix:{}};
            platformMatrixStamp = JSON.stringify({});
            renderPlatformOverview();
            result.panels = [$('matrixPanel').open, $('migrationPanel').open];
            result.labels = [memoryScopeLabel('global'), v3Hosts.dsh];
        """)
        self.assertEqual(result["version"], 2)
        self.assertNotIn("内置口令更新", result["text"])
        self.assertEqual(result["wizard"], "init_interview")
        self.assertEqual(result["pack"], ["准备草稿", "mid=123"])
        self.assertEqual(result["panels"], [False, False])
        self.assertEqual(result["labels"], ["通用习惯", "DeepSeek Harness (DSH)"])

    def test_web_steps_gate_scripts_and_copy_without_credentials(self):
        result = cockpit_script("""
            const result = {};
            const agent = {agent_id:'web_chatgpt_memory', display_name:'网页 ChatGPT', enabled:false,
              account_label:'个人', allowed_scopes:[], capabilities:{read:true, propose:false}};
            const card = renderExternalAgent(agent, ['global']).card;
            const [title, first, second, third] = card.children;
            const check = first.querySelector('input');
            result.steps = [nodeText(first), nodeText(second), nodeText(third)];
            result.url = second.querySelector('a').href;
            result.before = [check.checked, second.disabled, third.disabled];
            check.checked = true;
            check.onchange();
            result.after = [second.disabled, third.disabled];
            const debug = third.querySelector('details');
            result.folded = !debug.open;
            result.debug = nodeText(debug);
            copyText = text => { result.guide = text; };
            third.children.find(child => nodeText(child).includes('一键复制白话')).onclick();
        """)
        self.assertEqual(result["before"], [False, True, True])
        self.assertEqual(result["after"], [False, False])
        self.assertTrue(result["folded"])
        self.assertIn("仅限个人 Plus 账号（严禁用于实验室/团队 Pro）", result["steps"][0])
        self.assertTrue(result["url"].endswith("/settings/organization/tunnels"))
        self.assertIn("Tunnel ID", result["steps"][1])
        self.assertIn("Runtime Key", result["steps"][1])
        self.assertIn("开发者调试与完整脚本", result["debug"])
        self.assertIn("个人 Plus", result["guide"])
        self.assertNotRegex(result["guide"], r"PowerShell|YAML|expected_vuid|api_key")

    def test_cross_platform_steward_status(self):
        result = cockpit_script("""
            const result = {requests:[]};
            api = async path => { result.requests.push(path); return {available:false}; };
            const L2 = {enabled:true, platform:'antigravity', runtime_state:'ok'};
            const L3 = {enabled:true, platform:'workbuddy', runtime_state:'quota_error', reason:'额度查询失败'};
            const timeline = {enabled:true, runtime_state:'ok'};
            const dreaming = {enabled:false, runtime_state:'error', reason:'过期异常', progress:{paused:true}};
            const data = {host:'codex', policy:{enabled:true}, models:{L2,L3}, builtin:{timeline,dreaming}};
            async function read() {
              await showStewardStart(data, true);
              return nodeText($('stewardQuick'));
            }
            (async () => {
              result.timeline = await read();
              L3.enabled = timeline.enabled = false;
              dreaming.enabled = true;
              dreaming.reason = '回顾失败';
              result.dream = await read();
              timeline.enabled = true;
              timeline.runtime_state = 'cooldown';
              L2.runtime_state = 'paused_quota';
              result.both = await read();
              result.activeRequests = result.requests.length;
              timeline.enabled = dreaming.enabled = false;
              result.off = await read();
            })();
        """)
        self.assertEqual(result["activeRequests"], 0)
        for label in ("自动记忆已开启", "Codex", "Antigravity", "WorkBuddy", "额度查询失败", "时间线"):
            self.assertIn(label, result["timeline"])
        for label in ("一键开启", "过期异常", "深度回顾"):
            self.assertNotIn(label, result["timeline"])
        self.assertIn("回顾失败", result["dream"])
        self.assertNotIn("额度查询失败", result["dream"])
        self.assertIn("等待冷却", result["both"])
        self.assertIn("额度不足", result["both"])
        self.assertIn("一键开启", result["off"])
        self.assertEqual(result["requests"], ["/api/steward?action=recommend"])

    def test_advanced_shortcut_loads_models_once(self):
        result = cockpit_script("const data = " + json.dumps(self.api("/api/steward")) + """;
            const result = {loads:0, scrolls:0};
            const panel = $('stewardAdvanced'), button = $('stewardAdvancedToggle');
            panel.scrollIntoView = () => result.scrolls++;
            renderModels = () => result.loads++;
            renderStewardGroups(data);
            result.before = result.loads;
            button.onclick();
            result.open = [panel.open, button.textContent, result.loads];
            button.onclick();
            result.closed = [panel.open, button.textContent];
            panel.open = true;
            panel.ontoggle();
            result.manual = button.textContent;
        """)
        self.assertEqual(result["before"], 0)
        self.assertEqual(result["open"], [True, "收起高级设置", 1])
        self.assertEqual(result["closed"], [False, "打开高级设置"])
        self.assertEqual(result["manual"], "收起高级设置")
        self.assertEqual((result["loads"], result["scrolls"]), (1, 1))

    def test_start_button_and_manual_about_actions(self):
        result = cockpit_script("""
            const result = {};
            state.overview.writable = true;
            api = async path => path.includes('recommend') ? {available:true, platform:'codex'} :
              {sections:[{heading:'习惯', paragraph:'中文', sources:[{mid:'m'}]}]};
            stewardAction = (action, options) => { result.start = [action, options.platform]; };
            v3Query = async () => ({items:[{mid:'m', title:'习惯'}]});
            openQuickAdd = opts => { result.edit = opts.editItem.mid; };
            confirmAction = (title, message, accept) => { result.confirm = title; };
            (async () => {
              await showStewardStart({}, false);
              const start = $('stewardQuick').querySelector('button');
              result.label = nodeText(start);
              start.onclick();
              await loadAboutMe();
              const box = $('aboutContent');
              result.about = nodeText(box);
              const actions = box.querySelector('article').querySelector('div');
              await actions.children[0].onclick();
              await actions.children[1].onclick();
            })();
        """)
        self.assertEqual(result["label"], "一键开启自动记忆（标准推荐）")
        self.assertEqual(result["start"], ["enable_standard", "codex"])
        self.assertNotIn("查看来源", result["about"])
        self.assertEqual(result["edit"], "m")
        self.assertIn("删除", result["confirm"])

    def test_viewer_appends_continued_turn(self):
        result = cockpit_script("""
            const result = [];
            const box = node(), info = {conversation:{cid:'c', revision:'r'}, chapters:[{seq:1}]};
            v3Query = async (url, args) => {
              result.push([args.revision, args.text_offset || 0]);
              return args.text_offset ? {turns:[{role:'user', seq:1, text_offset:2, text:'下半'}]} :
                {turns:[{role:'user', seq:1, text:'上半'}], next_page:{revision:'r', text_offset:2}};
            };
            (async () => {
              renderChapters(box, info, false);
              const chapter = box.querySelector('details');
              chapter.open = true;
              await chapter.ontoggle();
              const content = chapter.querySelector('div');
              const footer = content.children[1];
              footer.remove = () => content.children.pop();
              result.push(nodeText(footer));
              await footer.querySelector('button').onclick();
              result.push([content.children.length, nodeText(content.querySelector('pre'))]);
            })();
        """)
        self.assertEqual(result, [["r", 0], "继续加载更多", ["r", 2], [1, "上半下半"]])

    def test_add_to_existing_json_preserves_unrelated_data(self):
        folder = self.root.parent / ".gemini"
        target = folder / "antigravity/mcp_config.json"
        target.parent.mkdir(parents=True)
        original = (b'{"nested":{"mcpServers":{}}, "weight":0.123456789123456789,'
                    b' "mcpServers":{"other":{"command":"synthetic"}}}')
        target.write_bytes(original)
        self.api("/api/platforms/roots", dict(action="set", confirm=True, platform_id="antigravity",
                                             expected_path=None, path=str(folder)))
        url = "/api/platforms/connect"
        request_body = dict(action="preview", host="antigravity", confirm=True)
        plan = self.api(url, request_body)
        self.assertNotIn("synthetic", plan["diff"])
        self.api(url, dict(request_body, action="apply", revision=plan["revision"]))
        raw = target.read_bytes()
        self.assertIn(b'0.123456789123456789', raw)
        self.assertEqual(json.loads(raw)["nested"], {"mcpServers": {}})
        self.assertEqual(set(json.loads(raw)["mcpServers"]), {platforms.DEFAULT_SERVER_NAME, "other"})
        legacy = json.loads(raw)
        entry = legacy["mcpServers"][platforms.DEFAULT_SERVER_NAME]
        entry["args"] = entry["args"][:-len(platforms.ANTIGRAVITY_HOST_ARGS)]
        from dataclasses import replace
        local = self.root.parent / "本机"
        local.mkdir()
        self.hub.runtime = replace(self.hub.runtime, local_app_data=local)
        entry["command"] = entry["command"][0].upper() + entry["command"][1:]
        entry["env"] = {"LOCALAPPDATA": str(local), "PATH": "synthetic"}
        target.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(self.api(url, dict(request_body, action="verify"), timeout=20)["status"], "verified")
        entry["env"]["LOCALAPPDATA"] = str(self.root.parent / "另一处")
        target.write_text(json.dumps(legacy), encoding="utf-8")
        self.api(url, dict(request_body, action="verify"), status=400)

    def test_connection_requires_preview_modal_then_offers_verification(self):
        result = cockpit_script("""
            const result = {calls:[]}, platform = {id:'codex', name:'Codex', health:{status:'missing'},
              mcp:'configured'}, view = {};
            let submit;
            openModal = (title, build) => {
              const box = node();
              submit = build(box);
              result.preview = nodeText(box);
            };
            refreshPlatforms = async () => { platform.health.status = 'configured'; };
            api = async (url, body) => {
              result.calls.push(body);
              if (body.action === 'preview') return {revision:'original', diff:'+ <x>', path:'config.toml'};
              if (body.action === 'apply') return {status:'applied'};
              return {message:'握手成功'};
            };
            (async () => {
              await connectionControls(platform, view).querySelector('button').onclick();
              result.before = result.calls.length;
              await submit();
              const group = connectionControls(platform, view);
              await group.querySelector('button').onclick();
              result.after = nodeText(group);
            })();
        """)
        self.assertEqual(result["before"], 1)
        self.assertIn("+ <x>", result["preview"])
        self.assertEqual([r["action"] for r in result["calls"]], ["preview", "apply", "verify"])
        self.assertEqual(result["calls"][1]["revision"], "original")
        self.assertTrue(result["calls"][1]["confirm"])
        self.assertIn("握手成功", result["after"])
