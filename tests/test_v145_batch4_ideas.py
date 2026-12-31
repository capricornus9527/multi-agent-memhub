"""批次 4 只使用本机隔离根和合成内容。"""
import json
import zipfile

from memhub.cloud import Cloud
from memhub.models import HubError, compact
from memhub.service import Service
from tests.common import HubCase, environment
from tests.test_mcp import PipePeer
from tests.test_web_and_platforms import WebCase, request


def target(item):
    return dict(mid=item["mid"], expected_vuid=item["vuid"], expected_meta=item["meta_revision"])


class PersonalIdeas(HubCase):
    def test_personal_origin_and_undo_survive_physical_scope_change(self):
        from memhub import external_agent as external
        from memhub.dreaming import Dreaming
        from tests.test_v145_batch5_steward_ideas import QUESTION, extract, session

        hub = self.hub
        hub.archive.authorize("codex", True)
        lines = [("user", QUESTION), ("user", "稳定节点能否减少内存消耗？")]
        hub.archive.sync("codex", rows=[session("switch", *lines)], account_sig="a")
        Dreaming(hub, extract).backfill()
        removed, kept = [hub.idea_search(text)["items"][0] for _, text in lines]
        self.assertEqual(removed["scope"], "domain:ideas")
        hub.idea_manage(action="undo", request_id="undo", **target(removed))
        external.save_agent(hub, "dot", dict(enabled=True, allowed_scopes=["domain:ideas"],
                                             approval_mode="manual_all"))
        lines.append(("user", "稳定节点能否改用稀疏编码？"))
        hub.archive.sync("codex", rows=[session("switch", *lines)], account_sig="a")
        Dreaming(hub, extract).backfill()
        self.assertEqual(hub.idea_search(QUESTION)["total"], 0)
        self.assertEqual([r["mid"] for r in hub.idea_search(state="archived")["items"]], [removed["mid"]])
        self.assertCountEqual([(r["title"], r["scope"]) for r in hub.idea_search()["items"]],
                              [(kept["title"], "domain:ideas"), (lines[-1][1], "domain:ideas.local1")])

    def test_lifecycle(self):
        hub = self.hub
        raw = "能否让稳定节点少算几轮？"
        first = hub.idea_save(raw, request_id="a")
        self.assertEqual(first, hub.idea_save(raw, request_id="a"))
        self.assertEqual(first["scope"], "domain:ideas")
        with self.assertRaisesRegex(HubError, "request_id"):
            hub.idea_save("另一个想法", request_id="a")
        initial = hub.idea_detail(first["mid"])
        self.assertEqual((initial["title"], initial["source"], initial["proposer"]), (raw, "手动保存", "user"))
        revised = hub.idea_save("追加对照", request_id="b", **target(first))
        self.assertEqual(first["mid"], revised["mid"])
        self.assertNotEqual(first["vuid"], revised["vuid"])
        self.assertEqual(hub.idea_save(raw, request_id="a"), first)
        detail = hub.idea_detail(first["mid"])
        self.assertEqual([r["vuid"] for r in detail["history"]], [revised["vuid"], first["vuid"]])
        self.assertEqual(hub.idea_detail(first["mid"], original=True)["body"], raw)
        self.assertEqual(hub.idea_detail(first["mid"], vuid=first["vuid"])["body"], raw)
        for key in ("expected_meta", "expected_vuid"):
            args = {**target(revised), key: target(first)[key]}
            with self.assertRaisesRegex(HubError, "内容或授权有变化"):
                hub.idea_save("覆盖旧稿", request_id=key, **args)
        current = revised
        for i, (action, state, hidden) in enumerate([
                ("defer", "deferred", False), ("archive", "deferred", True),
                ("restore", "considering", False), ("undo", "deferred", True)]):
            current = hub.idea_manage(action=action, request_id=str(i), **target(current))
            self.assertEqual((current["state"], current["archived"]), (state, hidden))
            self.assertEqual(hub.idea_search()["total"], int(not hidden))
        self.assertEqual(hub.idea_search(state="archived")["total"], 1)
        self.assertEqual(hub.recall(first["scope"])["items"], [])

    def test_project_and_reserved_collision_filtered_before_page(self):
        hub = self.hub
        old = hub.record("domain:ideas", "fact", "灵感：旧的", "不同用途", slot="idea.batch0",
                         tags=["灵感"], state="considering", sync=False)
        personal = hub.idea_save("甲方向的研究？", request_id="p")
        self.assertNotEqual(personal["scope"], "domain:ideas")
        self.assertEqual(hub.idea_search(scope="domain:ideas")["items"][0]["mid"], personal["mid"])
        with self.assertRaises(HubError):
            hub.idea_detail(old["mid"])
        for name in ("global", "未知项目", "domain:其他"):
            with self.assertRaises(HubError):
                hub.idea_save("测试未授权", scope=name, request_id=name)
        project = hub.create_project("空目录研究")["scope"]
        body = "稳定分支的节点怎样减少重复运算？"
        saved = hub.idea_save(body, scope=project, request_id="1", tags=["算力"], title="分支问题")
        other = hub.idea_save(body, scope=project, request_id="2", tags=["独立"])
        self.assertNotEqual(saved["mid"], other["mid"])
        detail = hub.idea_detail(saved["mid"], limit=4)
        self.assertEqual(detail["suggestions"][0]["mid"], other["mid"])
        self.assertTrue(detail["truncated"])
        self.assertEqual(detail["body"] + hub.idea_detail(saved["mid"], offset=detail["next_offset"])["body"], body)
        day = detail["created_at"][:10]
        args = dict(scope=project, tags=["算力"], source="manual", since=day, until=day)
        for query in ("找还没确定的想法", "还没确定的想法", "分支问题", "节点怎样", "算力"):
            row, = hub.idea_search(query, **args)["items"]
            self.assertEqual(row["mid"], saved["mid"])
        self.assertFalse(hub.idea_search(until="2000-01-01")["items"])
        self.assertFalse(hub.idea_search(source="web_ui")["items"])
        page = hub.idea_search(scope=project, limit=1)
        self.assertEqual((page["total"], page["next_offset"]), (2, 1))
        rest = hub.idea_search(scope=project, offset=page["next_offset"])
        self.assertNotEqual(rest["items"][0]["mid"], page["items"][0]["mid"])
        hub.archive_project(project)
        self.assertEqual(hub.idea_search(limit=1)["total"], 1)
        with self.assertRaises(HubError):
            hub.idea_detail(saved["mid"])

    def test_verified_quote_and_separate_ai_confirmation(self):
        from tests.test_archive_m1 import chat
        archive = self.hub.archive
        archive.authorize("codex", True)
        turns = [dict(role=role, text=text, created_at=1700000000 + i)
                 for i, (role, text) in enumerate([("assistant", "建议先试固定窗口，再比较动态窗口"),
                                                    ("user", "同意，帮我记下先试固定窗口")])]
        archive.sync("codex", rows=[chat("e", turns=turns)], account_sig="a")
        cid = archive.recent_chats()["items"][0]["cid"]
        page = archive.conversation_chapter(cid, 1)
        refs = [dict(kind="session", ref=cid, revision=page["conversation"]["revision"],
                     seq=t["seq"], role=t["role"], snippet_hash=t["snippet_hash"]) for t in page["turns"]]
        save = self.hub.idea_save
        for i, wrong in enumerate([refs[:1], [dict(refs[0], snippet_hash="0"*64), refs[1]]]):
            with self.assertRaises(HubError):
                save("先试固定窗口", evidence=wrong, request_id=str(i))
        saved = save("先试固定窗口", evidence=refs, request_id="ai")
        again = save("先试固定窗口", evidence=refs, request_id="same")
        self.assertEqual((again["mid"], again["status"]), (saved["mid"], "duplicate"))
        data = self.hub.idea_detail(saved["mid"], original=True)
        self.assertEqual((data["proposer"], data["confirmed_by"], data["evidence"]), ("ai", "user", refs))
        self.assertEqual(data["body"], turns[0]["text"])
        archive.authorize("codex", False)
        blocked = self.hub.idea_detail(saved["mid"], original=True)
        self.assertTrue(blocked["unavailable_reason"])
        self.assertEqual((blocked["evidence"], blocked["body"]), ([], ""))
        self.assertNotIn("动态窗口", compact(blocked))
        self.assertEqual(self.hub.idea_search("先试固定窗口")["total"], 1)
        archive.record_tombstone("hidden_session", cid)
        with self.assertRaisesRegex(HubError, "不可用"):
            self.hub.idea_detail(saved["mid"], original=True)
        self.assertFalse(self.hub.idea_search()["items"])

    def test_isolation_guard_and_explicit_adoption(self):
        from memhub.briefing import render_l0_pointer
        from memhub.dreaming import Dreaming
        from memhub.evidence import skill_sources
        from memhub.lineage import edges
        hub = self.hub
        project = hub.create_project("研究")["scope"]
        raw = "隐私样本能用间隔步长吗？"
        first = hub.idea_save(raw, scope=project, request_id="x")
        item = hub.idea_save(raw + "二版", request_id="y", **target(first))
        mid, version = item["mid"], item["vuid"]
        with hub.db.read_strict() as db:
            row = db.execute("SELECT * FROM memory JOIN current_version USING(mid) WHERE mid=?", (mid,)).fetchone()
            self.assertEqual(tuple(row[k] for k in ("kind", "visibility", "state", "constraint_level", "pinned",
                                                    "review_after")), ("fact", "private", "considering", "none", 0, None))
            self.assertTrue(row["slot"].startswith("idea."))
        for attempt in (
                lambda: hub.record(project, "fact", "伪装", "无效", slot=row["slot"], force=True),
                lambda: hub.supersede(mid, expected_vuid=version, state="active"),
                lambda: hub.set_visibility(mid, "shareable", expected_vuid=version, expected_meta=item["meta_revision"]),
                lambda: hub.set_pinned(mid, True),
                lambda: hub.archive_memory(mid, True, expected_vuid=version),
                lambda: hub.move_scope(mid, version, "转移"),
                lambda: hub.promote_memory(mid, version, "global"),
                lambda: hub.merge_scope(project, "新范围"),
                lambda: hub.rule_propose_or_apply(zone="l0", content=raw, reason="拒绝")):
            with self.assertRaises(HubError):
                attempt()
        report = hub.apply_import([dict(action="supersede", mid=mid, expected_vuid=version, body="覆盖")])
        self.assertEqual(report["results"][0]["error"]["code"], "FORBIDDEN")
        preview = hub.preview_import([dict(action="record", scope=project, kind="fact", title="占槽",
                                           slot=row["slot"], body="普通导入")])
        self.assertNotIn("隐私样本", compact(preview))
        self.assertIsNone(skill_sources(hub, project, [dict(mid=mid, vuid=version)]))
        all_views = [hub.browse(query="隐私样本"), hub.timeline(mid=mid), hub.meta(scope=project),
                     hub.meta(scope=project, detail="compact"), Dreaming(hub).current(project),
                     render_l0_pointer(hub), hub.context_pack(scope=project), hub.distill_pack(scope=project),
                     hub.wakeup_card(scope=project), hub.recall(project, query="隐私样本", include_superseded=True),
                     hub.recall(project, mode="independent"), hub.brief(project, mode="independent")]
        all_views.extend(hub.brief(project, tier=t) for t in ("compact", "standard", "rich"))
        hub.sync()
        for view in all_views:
            self.assertNotIn("隐私样本", json.dumps(view, ensure_ascii=False))
        for path in self.root.rglob("*.md"):
            self.assertNotIn("隐私样本", path.read_text(encoding="utf-8"))
        for kind in ("fact", "decision", "plan"):
            adopted = hub.idea_manage(action="adopt", kind=kind, request_id=kind, **target(item))
            self.assertNotEqual(adopted["mid"], mid)
            self.assertEqual(adopted["state"], "active")
            self.assertIn(adopted["mid"], [entry["mid"] for entry in hub.recall(project)["items"]])
            self.assertEqual(hub.idea_detail(mid)["vuid"], version)
            with hub.db.read_strict() as db:
                self.assertIn((adopted["mid"], mid, version), edges(db))

    def test_undo_creation_and_revision(self):
        first = self.hub.idea_save("初版", request_id="1")
        revised = self.hub.idea_save("改动", request_id="2", **target(first))
        undo = self.hub.idea_manage(action="undo", request_id="3", **target(revised))
        self.assertEqual(self.hub.idea_detail(undo["mid"])["body"], "初版")
        other = self.hub.idea_save("新想法", request_id="4")
        self.hub.idea_manage(action="undo", request_id="5", **target(other))
        self.assertEqual(self.hub.idea_search("新想法")["total"], 0)
        self.assertEqual(self.hub.idea_search(state="archived")["items"][0]["mid"], other["mid"])

    def test_concurrent_revision_and_readonly_replay(self):
        from concurrent.futures import ThreadPoolExecutor
        first = self.hub.idea_save("原件？", request_id="first")

        def revise(n):
            try:
                return self.hub.idea_save(str(n), request_id=str(n), **target(first))["status"]
            except HubError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(revise, (1, 2)), ["saved", "VERSION_CONFLICT"])
        self.assertEqual(len(self.hub.idea_detail(first["mid"])["history"]), 2)
        with self.assertRaisesRegex(HubError, "只读"):
            Service(self.root, initialize=False).idea_save("原件？", request_id="first")

    def test_external_grant_does_not_claim_ideas(self):
        from memhub import external_agent as external
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["domain:ideas", "实验"],
                                                  approval_mode="manual_all"))
        saved = self.hub.idea_save("保留问题？")
        self.assertNotEqual(saved["scope"], "domain:ideas")
        self.hub.create_project("实验")
        local = self.hub.idea_save("保留问题？", scope="实验")
        self.assertFalse(external.external_recall(self.hub, "dot", scope="实验")["items"])
        with self.assertRaises(HubError):
            external.external_timeline(self.hub, "dot", mid=local["mid"])
        with self.hub.db.read_strict() as db:
            slot, = db.execute("SELECT slot FROM memory WHERE mid=?", (local["mid"],)).fetchone()
        with self.assertRaises(HubError) as exc:
            external.submit_proposal(self.hub, "dot", scope="实验", operation="create", kind="fact",
                                     title="正式", body="普通提案", slot=slot, request_id="auto")
        self.assertEqual(exc.exception.code, "FORBIDDEN")


class IdeaWebTests(WebCase):
    def test_editor_preserves_stale_version_and_retry_key(self):
        from tests.test_wave6_cockpit import cockpit_script
        data = cockpit_script("""
            const result = {calls:[]}, crypto = {randomUUID: () => 'request-' + result.calls.length};
            const fetch = async (path, options) => {
              result.calls.push([path, JSON.parse(options.body)]);
              if (result.calls.length === 1) throw new Error('lost');
              return {ok:false, status:409, json:async () => ({ok:false,
                error:{code:'VERSION_CONFLICT',message:'过期'}})};
            };
            state.overview = {scopes:[], writable:true};
            editIdea({mid:'id',vuid:'old',meta_revision:'old-meta',body:'想法',title:'题名',tags:['甲']});
            const body = $('modalBody').querySelector('textarea');
            body.value += '？';
            (async () => {
              for (let i=0; i<2; i++) {
                try { await modalSubmitFn(); } catch (error) { result.message = error.message; }
              }
              result.text = body.value;
            })();
        """)
        lost, retry = data["calls"]
        self.assertEqual(lost, retry)
        self.assertEqual(retry[0], "/api/ideas/save")
        self.assertEqual((retry[1]["expected_vuid"], retry[1]["expected_meta"]), ("old", "old-meta"))
        self.assertEqual((data["text"], data["message"]), ("想法？", "内容或授权有变化，请重新核对"))

    def test_personal_ui_and_api(self):
        from memhub.web import _ASSETS
        self.start()
        path = "/api/ideas/save"
        text = "<img src=x onerror=alert(1)>？"
        payload = dict(scope="", body=text, tags=["test"], request_id="web")
        for key in ("Origin", "Cookie", "X-MemHub-CSRF"):
            headers = dict(self.write_headers)
            headers[key] = "bad"
            self.assertEqual(request(self.server.url, target=path, method="POST", headers=headers,
                                     body=json.dumps(payload).encode())[0], 403)
        self.assertEqual(request(self.server.url, target=path, method="POST", headers=self.write_headers,
                                 body=b" " * 65537)[0], 413)
        for forbidden in ("_tool", "proposer", "visibility", "state", "evidence"):
            self.api(path, {**payload, forbidden: "fake"}, status=400)
        saved = self.api(path, payload)
        self.assertEqual(saved["scope"], "domain:ideas")
        self.assertIn("已记为待验证灵感", saved["message"])
        self.assertIn("本机", saved["visible_to"])
        row, = self.api("/api/ideas?tags=test&source=web_ui&state=considering")["items"]
        self.assertEqual((row["mid"], row["title"], row["proposer"]), (saved["mid"], text, "user"))
        form = dict(body="改成新问题？", **target(row))
        revised = self.api(path, dict(form, request_id="revise"))
        self.assertEqual(self.api(path, dict(form, request_id="stale"), status=409)["message"],
                         "内容或授权有变化，请重新核对")
        detail = "/api/ideas/" + row["mid"]
        self.assertEqual(self.api(detail)["body"], form["body"])
        self.assertEqual(self.api(detail + "?original=1&limit=3")["next_offset"], 3)
        self.assertEqual(self.api(detail + "?vuid=" + saved["vuid"])["body"], text)
        for action in ("defer", "archive", "restore", "undo"):
            revised = self.api("/api/ideas/manage", dict(action=action, request_id=action, **target(revised)))
        self.assertTrue(revised["archived"])
        html = (_ASSETS / "index.html").read_text(encoding="utf-8")
        js = (_ASSETS / "app.js").read_text(encoding="utf-8").split("let ideaRequest", 1)[1].split("function switchPersonal", 1)[0]
        for label in ("记灵感", "灵感与想法", "随手记"):
            self.assertIn(label, html)
        self.assertIn("content.textContent", js)
        self.assertNotIn("innerHTML", js)
        self.assertIn("内容或授权有变化，请重新核对", js)
        for label in ("撤销", "恢复", "回原话", "采纳为正式记录"):
            self.assertIn(label, js)


class IdeaMCPTests(HubCase):
    def test_idea_save_replay_search_and_revise(self):
        peer = PipePeer(self, "ideas", agent="codex")
        schemas = peer.initialize()
        save, search = "memory_idea_save", "memory_idea_search"
        self.assertEqual(set(schemas[save]["required"]), {"body", "request_id"})
        payload = dict(body="能否让稳定节点少算几轮？", request_id="idea1", tags=["计算"])
        for i, key in enumerate(("proposer", "actor", "state", "evidence", "_tool", "visibility"), 3):
            peer.rejected(i, save, {**payload, key: "user"})
        original = peer.call(10, save, **payload)
        self.assertEqual((original["status"], original["scope"], original["state"]),
                         ("saved", "domain:ideas", "considering"))
        again = peer.call(11, save, **payload)
        self.assertEqual((again["status"], again["vuid"]), ("duplicate", original["vuid"]))
        peer.rejected(12, save, dict(payload, body="不同内容"), "IDEMPOTENCY_CONFLICT")
        hit, = peer.call(13, search, query="找还没确定的想法", tags=["计算"])["items"]
        self.assertEqual(hit["mid"], original["mid"])
        change = dict(mid=hit["mid"], request_id="idea2", body="能否分层更新？")
        peer.rejected(14, save, change)
        change.update(expected_vuid=original["vuid"])
        peer.rejected(15, save, change)
        change.update(expected_meta=original["meta_revision"])
        latest = peer.call(16, save, **change)
        self.assertEqual(latest["mid"], original["mid"])
        self.assertNotEqual(latest["vuid"], original["vuid"])
        error = peer.rejected(17, save, dict(change, request_id="idea3"), "VERSION_CONFLICT")
        self.assertEqual(error["status"], "version_conflict")
        self.assertIn("内容或授权有变化，请重新核对", error["error"]["message"])
        old = peer.call(18, search, mid=hit["mid"], vuid=original["vuid"])
        self.assertEqual(old["body"], payload["body"])
        self.assertEqual(peer.call(19, search, mid=hit["mid"])["body"], change["body"])
        peer.rejected(20, search, dict(mid=hit["mid"], scope="其他项目"))
        peer.rejected(21, search, dict(vuid=original["vuid"]))
        independent = peer.call(22, "memory_recall", scope="domain:ideas", mode="independent",
                                include_superseded=True)
        self.assertNotIn(change["body"], compact(independent))
        peer.rejected(23, search, dict(original=True))
        peer.rejected(24, save, dict(change, scope="其他项目"))
        first = peer.call(25, search, mid=hit["mid"], original=True, limit=4)
        self.assertEqual((first["tool"], first["body"], first["next_offset"]), ("local_mcp", payload["body"][:4], 4))
        peer.close()
        peer.assert_end()

    def test_restricted_tools_absent_and_not_callable(self):
        from memhub.external_agent import save_agent
        save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["合成项目"]))
        for label, agent, flags in (
                ("readonly", "codex", ["--readonly"]), ("slim", "codex", ["--profile", "slim"]),
                ("read", "codex", ["--profile", "read"]), ("daily", "codex", ["--profile", "daily"]),
                ("external", "dot", ["--propose-only"]), ("independent", "independent", []),
                ("work", "codex", ["--work"])):
            with self.subTest(label=label):
                env = environment(self.root)
                if label == "work":
                    env.update(MEMHUB_WORK_CONNECTION_ID="fixture", MEMHUB_WORK_ACCOUNT_ID="test")
                peer = PipePeer(self, label, agent=agent, extra_args=flags, env=env)
                tools = {t["name"] for t in peer.list_on_start()}
                self.assertFalse({"memory_idea_search", "memory_idea_save"} & tools)
                peer.rejected(3, "memory_idea_search", {}, "UNKNOWN_TOOL")
                peer.rejected(4, "memory_idea_save", dict(request_id=label, body="不可写"), "UNKNOWN_TOOL")
                peer.close()
                peer.assert_end()


class IdeaTransferTests(HubCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "云盘"
        self.cloud = Cloud(self.hub)
        self.cloud.config(self.directory)
        self.first = self.hub.idea_save("稳定节点能否减少计算？", request_id="idea-create")

    def revise(self, hub, body, key):
        return hub.idea_save(body, request_id=key, mid=self.first["mid"],
                             expected_vuid=self.first["vuid"], expected_meta=self.first["meta_revision"])

    def test_legacy_prefix_ordinary_record_roundtrip(self):
        from memhub import archive_backup, cloud_history

        hub = self.hub
        old = hub.record("global", "fact", "存量普通记录", "前缀保留前写入", slot="legacy", sync=False)
        # 模拟旧库的同名槽位。普通记录仍有自己的创建事件，没有灵感凭据。
        with hub.db.write() as db:
            db.execute("UPDATE memory SET slot='idea.local.test' WHERE mid=?", (old["mid"],))
        with self.assertRaisesRegex(HubError, "灵感"):
            hub.record("global", "fact", "新建", "新占槽", slot="idea.local.new", sync=False)

        def check(reader):
            item, = reader.recall("global")["items"]
            self.assertEqual((item["mid"], item["slot"]), (old["mid"], "idea.local.test"))
            self.assertFalse(reader.idea_search("存量普通记录")["items"])
            self.assertEqual(reader.idea_search()["items"][0]["mid"], self.first["mid"])

        with self.subTest(source="原库"):
            check(hub)
        with self.subTest(source="快照"):
            sid = self.cloud.push()["snapshot_id"]
            self.assertEqual(cloud_history.history(self.cloud, sid, mid=old["mid"])["total"], 1)
            other = Cloud(Service(self.root / "快照新机"))
            other.config(self.directory)
            other.pull(sid)
            check(other.hub)
        with self.subTest(source="加密换机"):
            directory, password = self.root / "密文", "普通记录和灵感并存的隔离口令"
            self.assertFalse(hub.backup_machine(directory, password)["skipped"])
            dest = self.root / "换机新根"
            self.assertTrue(archive_backup.restore_machine(directory, password, target_root=dest)["ok"])
            check(Service(dest))

    def test_encrypted_and_snapshot_restore_into_two_empty_roots(self):
        from memhub import archive_backup, cloud_history
        from tests.test_archive_m1 import chat

        mid = self.first["mid"]
        newer = self.revise(self.hub, "稳定节点能否隔两轮重新计算？", "idea-revise")
        archive = self.hub.archive
        archive.authorize("codex", True)
        archive.sync("codex", rows=[chat("q", turns=[dict(role="user", text="仅保存片段。其他原话")])],
                     account_sig="a")
        cid = archive.recent_chats()["items"][0]["cid"]
        page = archive.conversation_chapter(cid, 1)
        ref = dict(kind="session", ref=cid, revision=page["conversation"]["revision"], role="user", seq=1,
                   snippet_hash=page["turns"][0]["snippet_hash"])
        quoted = self.hub.idea_save("仅保存片段", evidence=[ref])
        snapshot = self.cloud.push()
        sid = snapshot["snapshot_id"]
        password = "合成灵感换机验收口令"
        # 两个独立介质，快照新机没有换机密钥，也不能借另一份备份补齐字段。
        backup_dir = self.root / "加密换机盘"
        packed = self.hub.backup_machine(backup_dir, password)
        self.assertFalse(packed["skipped"])
        encrypted, plain = self.root / "换机新根", self.root / "快照新根"
        for root in (encrypted, plain):
            self.assertFalse(root.exists())
        restored = archive_backup.restore_machine(backup_dir, password, target_root=encrypted)
        self.assertTrue(restored["ok"])
        self.assertFalse(restored["missing"])
        other = Cloud(Service(plain))
        other.config(self.directory)
        self.assertFalse(other.pull(sid)["merged"])
        for reader in (Service(encrypted), other.hub):
            with self.subTest(root=reader.root):
                item, = reader.idea_search("稳定节点")["items"]
                self.assertEqual((item["mid"], item["vuid"]), (mid, newer["vuid"]))
                current = reader.idea_detail(mid)
                kept = reader.idea_detail(quoted["mid"])
                self.assertEqual((kept["body"], kept["source"]), ("仅保存片段", "会话原话"))
                raw = reader.idea_detail(quoted["mid"], original=True)
                self.assertTrue(raw["unavailable_reason"])
                self.assertNotIn("其他原话", compact(raw))
                self.assertEqual((current["body"], current["state"], current["source"]),
                                 ("稳定节点能否隔两轮重新计算？", "considering", "手动保存"))
                self.assertIn(self.first["vuid"], [row["vuid"] for row in current["history"]])
                old = reader.idea_detail(mid, vuid=self.first["vuid"])
                self.assertEqual((old["body"], old["source"]), ("稳定节点能否减少计算？", "手动保存"))
                for tier in ("compact", "standard", "rich"):
                    self.assertNotIn("稳定节点", compact(reader.brief("domain:ideas", tier=tier)))
                self.assertEqual(reader.sync()["pending"], 0)
                self.assertFalse(list((reader.root / "views").rglob(mid + ".md")))

        # SQLite 保留完整原件，普通快照预览、单条取回与摘要不能代替灵感入口。
        with zipfile.ZipFile(self.directory / "snapshots" / (sid + ".zip")) as package:
            self.assertNotIn("稳定节点", package.read("memories_latest.jsonl").decode())
        preview = cloud_history.history(other, sid)
        self.assertEqual((preview["total"], preview["items"]), (0, []))
        with self.assertRaises(HubError) as error:
            cloud_history.history(other, sid, mid=mid)
        self.assertEqual(error.exception.code, "NOT_FOUND")
        with self.assertRaises(HubError) as error:
            cloud_history.restore(other, sid, mid, self.first["vuid"], confirm=True,
                                  expected_sha256=snapshot["zip_sha256"], expected_vuid=newer["vuid"],
                                  expected_meta=newer["meta_revision"])
        self.assertEqual(error.exception.code, "NOT_FOUND")
        self.assertEqual(other.hub.idea_detail(mid)["vuid"], newer["vuid"])

    def test_fork_resolution_cannot_overwrite_idea_via_regular_memory(self):
        other = Cloud(Service(self.root / "第二台"))
        other.config(self.directory)
        other.pull(self.cloud.push()["snapshot_id"])
        self.revise(self.hub, "稳定节点按次数跳过？", "left")
        right = self.revise(other.hub, "稳定节点按误差跳过？", "right")
        remote = other.push()["snapshot_id"]
        warning = self.cloud.pull(remote)
        self.assertTrue(warning["confirmation_required"])
        self.assertTrue(self.cloud.pull(remote, confirm_checkpoint=warning["checkpoint_token"])["merged"])
        conflict, = self.cloud.conflicts()["items"]
        for resolution in ("merged", "keep_local", "archive_both"):
            with self.assertRaises(HubError):
                self.cloud.resolve(conflict["id"], resolution, body="绕道改写")
        self.cloud.resolve(conflict["id"], "keep_remote")
        current = self.hub.idea_detail(self.first["mid"])
        self.assertEqual((current["vuid"], current["state"]), (right["vuid"], "considering"))
        other.pull(self.cloud.push()["snapshot_id"])
        self.assertEqual(other.hub.idea_detail(self.first["mid"])["vuid"], right["vuid"])

    def test_alias_on_other_device_cannot_move_project_idea(self):
        scope = self.hub.create_project("未绑定项目")["scope"]
        other = Cloud(Service(self.root / "另一端"))
        other.config(self.directory)
        other.pull(self.cloud.push()["snapshot_id"])
        saved = self.hub.idea_save("是否保留？", request_id="project", scope=scope)
        other.hub.merge_scope(scope, "新范围")
        left, right = self.cloud.push(), other.push()
        for cloud, remote in ((self.cloud, right), (other, left)):
            with self.assertRaises(HubError) as error:
                cloud.pull(remote["snapshot_id"])
            self.assertEqual(error.exception.code, "FORBIDDEN")
        self.assertEqual(self.hub.idea_detail(saved["mid"])["scope"], scope)
