from tests.test_web_and_platforms import WebCase


class ReviewTests(WebCase):
    def setUp(self):
        super().setUp()
        self.start()

    def test_review_is_private_and_receipt_checks_version(self):
        url = "/api/private-draft"
        draft = dict(scope="global", kind="preference", slot="profile.test", title="偏好",
                     body="简洁描述", source="本人本次说明", request_id="sample")
        self.api(url, draft, status=400)
        self.api(url, dict(draft, confirm=True, visibility="shareable"), status=400)
        self.assertFalse(self.hub.meta()["scopes"])
        for kind in ("preference", "handoff"):
            intent = dict(draft, kind=kind, request_id=kind, confirm=True)
            item = self.api(url, intent)
            self.assertEqual(self.api(url, intent)["vuid"], item["vuid"])
            receipt = dict(request_id=kind, vuid=item["vuid"])
            self.assertTrue(self.api("/api/check-receipt", receipt)["current"])
            self.assertFalse(self.api("/api/check-receipt", dict(receipt, request_id="other"))["verified"])
            with self.hub.db.read_strict() as conn:
                row = conn.execute("select visibility,reason from memory join current_version using(mid) where mid=?",
                                   (item["mid"],)).fetchone()
                self.assertEqual(row[0], "private")
                self.assertIn(draft["source"], row[1])
        self.assertFalse(self.api("/api/check-receipt", dict(receipt, request_id="preference"))["verified"])

    def test_each_brief_rechecks_after_correction_and_withdrawal(self):
        for purpose in ("project", "recent", "personal"):
            with self.subTest(purpose=purpose):
                scope = "global" if purpose == "personal" else "项目" + purpose
                item = self.hub.record(scope, "preference", purpose, "初次" + purpose,
                                       slot="user_card" if scope == "global" else "rule")
                params = dict(purpose=purpose, recipient="gemini", scope=scope)
                url = "/api/web-brief"
                first = self.api(url, params)
                self.assertIn("初次" + purpose, first["markdown"])
                reviewed = dict(params, expected=first["revision"])
                self.assertEqual(self.api(url, reviewed), first)
                self.api(url, dict(reviewed, confirm=True))
                self.assertFalse(self.api(url, params)["markdown"])
                changed = self.hub.supersede(item["mid"], expected_vuid=item["vuid"], body="新版" + purpose)
                delta = self.api(url, params)
                self.assertIn("新版" + purpose, delta["markdown"])
                if purpose == "recent":
                    self.hub.archive_memory(item["mid"], True, expected_vuid=changed["vuid"])
                else:
                    self.hub.set_visibility(item["mid"], "private")
                stale = dict(params, expected=delta["revision"])
                self.api(url, stale, status=409)
                self.api(url, dict(stale, confirm=True), status=409)
                text = self.api(url, params)["markdown"]
                self.assertIn("撤回", text)
                self.assertNotIn("新版", text)

    def test_concurrent_correction_and_lost_reply(self):
        from concurrent.futures import ThreadPoolExecutor
        from memhub.models import HubError
        first = self.hub.record("工作", "decision", "方案", "原决定", slot="policy", visibility="private")
        def write(actor):
            try:
                return self.hub.supersede(first["mid"], expected_vuid=first["vuid"], actor=actor,
                                          body=actor, reason="本人更正", request_id=actor)
            except HubError as error:
                return error.code
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(write, ("assistant-a", "assistant-b")))
        self.assertEqual(sum(isinstance(x, dict) for x in results), 1)
        winner = next(i for i, x in enumerate(results) if isinstance(x, dict))
        actor = ("assistant-a", "assistant-b")[winner]
        self.assertEqual(write(actor)["vuid"], results[winner]["vuid"])
        self.assertTrue(self.api("/api/check-receipt", dict(request_id=actor, vuid=results[winner]["vuid"]))["current"])
        with self.hub.db.read_strict() as conn:
            versions = conn.execute("select parent_vuid,visibility from version join memory using(mid) where mid=? order by rev",
                                    (first["mid"],)).fetchall()
            self.assertEqual([tuple(x) for x in versions], [(None, "private"), (first["vuid"], "private")])

    def test_review_and_host_matrix_in_browser_script(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {calls:[]}, crypto = {randomUUID: () => 'sample'};
            refreshAll = async () => {};
            showToast = text => { result.notice = text; };
            api = async (path, body) => {
              result.calls.push([path, body]);
              return path === '/api/private-draft' ? {vuid:'version'} : {verified:true,current:true,rev:1};
            };
            $('relayPanel').open = true;
            renderRelayHosts([{source:'a',reader:'b',hosts:['A','A CLI']},
                              {source:'b',reader:'a',hosts:['B','B CLI']}]);
            result.rows = $('hostMatrix').children.map(row => row.children[0].textContent);
            $('reviewDraft').onclick();
            result.before = result.calls.length;
            const fields = $('modalBody').children.slice(1,7);
            ['本人','工作','fact','','标记','已核实'].forEach((value,i) => fields[i].children[0].value = value);
            (async () => { await $('modalForm').onsubmit({preventDefault(){}}); })();
        """)
        self.assertEqual(result["before"], 0)
        self.assertEqual(len(set(result["rows"])), 4)
        self.assertEqual(result["calls"][1], ["/api/check-receipt", dict(request_id="sample", vuid="version")])
        self.assertIn("本机写入已核实", result["notice"])

    def test_draft_is_readonly_until_submission_finishes(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {}, crypto = {randomUUID: () => 'sample'};
            let reject;
            api = () => new Promise((resolve, fail) => {reject = fail;});
            openPrivateDraft();
            const fields = $('modalBody').children.slice(1,7).map(label => label.children[0]);
            fields[5].value = '原草稿';
            (async () => {
              const task = $('modalForm').onsubmit({preventDefault(){}});
              result.locked = fields.every(f => f.disabled);
              reject(new Error('写入未完成'));
              await task;
              result.editable = fields.every(f => !f.disabled);
              result.kept = $('modal').open && fields[5].value === '原草稿';
            })();
        """)
        self.assertTrue(result["locked"])
        self.assertTrue(result["editable"] and result["kept"])

    def test_wave_a_review_duplicate(self):
        draft = dict(kind="fact", source="本人核对", title="同项目的决策事实", body="这是一条较长的核对信息",
                     scope="工作", slot="", confirm=True, request_id="first")
        url = "/api/private-draft"
        first = self.api(url, draft)
        draft.update(request_id="second")
        self.assertEqual(self.api(url, draft)["status"], "near_duplicate")
        second = self.api(url, dict(draft, force=True))
        self.assertNotEqual(first["mid"], second["mid"])
        self.assertEqual(second["vuid"], self.api(url, dict(draft, force=True))["vuid"])

    def test_wave_a_old_submission_cannot_close_new_dialog(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {};
            let finish;
            (async () => {
              openModal('旧', () => () => new Promise(resolve => {finish = resolve;}));
              const old = $('modalForm').onsubmit({preventDefault(){}});
              $('modalCancel').onclick();
              openPrivateDraft();
              finish();
              await old;
              result.open = $('modal').open;
            })();
        """)
        self.assertTrue(result["open"])

    def test_wave_a_late_receipt(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {};
            let finish;
            $('receiptKey').value = 'r'; $('receiptVersion').value = 'v';
            api = () => new Promise(resolve => {finish = resolve;});
            (async () => {
              const old = verifyReceipt();
              api = async () => ({verified:true,current:false,rev:1});
              await verifyReceipt();
              finish({verified:true,current:true,rev:1});
              await old;
              result.text = $('receiptResult').textContent;
            })();
        """)
        self.assertIn("已被续写", result["text"])

    def test_manual_check_no_implicit_grant(self):
        directions = self.api("/api/platforms")["relay_directions"]
        self.assertEqual({host for entry in directions for host in entry["hosts"]},
                         {"Codex 桌面", "Codex CLI", "Antigravity 桌面", "agy CLI"})
        request = dict(source="codex", reader="antigravity", workspace_path=str(self.root))
        self.api("/api/relay-check", request, status=400)
        result = self.api("/api/relay-check", dict(request, confirm=True))
        self.assertIn(result["status"], ("project_conflict", "unavailable"))
        self.assertNotIn("messages", result)
