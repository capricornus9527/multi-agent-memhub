"""R09。只在测试进程替换隧道的身份核验，生产代码没有测试开关。"""
from pathlib import Path
import json
import sys
from unittest.mock import patch

from memhub import external_agent as external
from memhub import external_ideas as channel, ideas, changes, mcp_server
from memhub.models import HubError
from tests.common import FLAGS, HubCase
from tests.test_mcp import PipePeer, arguments, frame
from tests.test_web_and_platforms import WebCase

WEB = "web_chatgpt_memory"
READ = dict(read=True, write="off")
WRITE = dict(read=False, write="write")
RW = dict(read=True, write="write")
PROPOSE = dict(read=True, write="propose")
OFF = dict(read=False, write="off")


def binding(hub, agent):
    # 唯一合成主体。测试启动器替换传输层验证器，不向产品传入可自报的身份参数。
    return agent["agent_id"] == "dot" or agent["agent_id"] == WEB and agent["account_label"] == "合成甲"


def trusted(hub, agent):
    return binding(hub, agent)


def setup_channel(case, **patches):
    case.enterContext(patch.object(external, "_verified_binding", binding))
    case.enterContext(patch.object(channel, "_trusted_submission", trusted))
    return external.save_agent(case.hub, WEB, dict(enabled=True, account_label="合成甲",
                                                  ideas=dict(RW, personal_unscoped=True)) | patches)


def client(case, name, agent=WEB):
    args = arguments(case.root)
    if agent == WEB:
        args[len(FLAGS):len(FLAGS)] = ["-c", (
            "import runpy,sys; from tests.test_v145_batch6_web_ideas import binding,trusted,external,channel; "
            "external._verified_binding=binding; channel._trusted_submission=trusted; "
            "sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name='__main__')")]
    with patch("tests.test_mcp.arguments", return_value=args), patch("tests.test_mcp.PYTHON", Path(sys.executable)):
        peer = PipePeer(case, name, agent=agent, extra_args=["--propose-only"])
    return peer, {t["name"] for t in peer.list_on_start()}


def target(item):
    return dict(mid=item["mid"], expected_vuid=item["vuid"], expected_meta=item["meta_revision"])


class WebIdeaHTTPTests(WebCase):
    def test_configure_preview_and_manual_review(self):
        self.hub.create_project("甲")
        self.hub.create_project("乙")
        self.start()
        url = "/api/platforms/external"
        params = dict(confirm=True, agent_id=WEB)
        body = dict(params, action="configure", ideas=dict(RW, personal_unscoped=True),
                    project_policies={"甲": READ, "乙": RW}, allowed_scopes=["甲"], enabled=True,
                    approval_mode="manual_all", expected_generation=0, account_label="合成甲")
        response = self.api(url, body)
        self.assertEqual(response["preview"]["ideas"], {})
        self.assertIn("本机待核", response["preview"]["diagnostic"])
        self.assertNotIn("idea_grants", response["agent"])
        self.assertEqual(self.api(url, body, status=409)["code"], "VERSION_CONFLICT")
        self.enterContext(patch.object(external, "_verified_binding", binding))
        preview = self.api(url, dict(params, action="preview"))
        self.assertEqual(preview["ordinary"], {"甲": READ})
        self.assertEqual(preview["ideas"], {"甲": READ, "乙": PROPOSE, "domain:ideas": PROPOSE})
        peer, _ = client(self, "review")
        for i, action in enumerate(("ignore", "accept"), 3):
            args = dict(request_id=action, body="核对构想" + action)
            queued = peer.call(i, "memory_idea_save", **args)
            self.assertEqual(queued, dict(status="queued", message="已提交，等待本机确认"))
            self.assertEqual(self.hub.idea_search()["total"], 0)
            card, = self.api("/api/steward")["external_proposals"]
            self.assertEqual(card["operation"], "idea")
            decision = self.api("/api/steward", dict(action="external_" + action, confirm=True,
                                                      proposal_id=card["id"], proposal_rev=card["proposal_rev"]))
            self.assertEqual(decision["status"], "ignored" if action == "ignore" else "accepted")
        item, = self.hub.idea_search()["items"]
        self.assertEqual((item["state"], item["source"]), ("considering", "网页直接提交"))
        self.assertIsNone(item["confirmed_by"])
        self.assertEqual(peer.call(6, "memory_idea_search")["total"], 1)
        self.assertFalse(self.hub.recall(scope="domain:ideas")["items"])
        self.assertNotIn(item["mid"], json.dumps(self.api("/api/platforms/overview")))
        path = "/api/ideas/" + item["mid"]
        self.assertIn("个人网页可回读", self.api(path)["visible_to"])
        changed = self.api(url, dict(params, action="configure", ideas=READ))
        generation = changed["agent"]["auth_generation"]
        self.assertEqual(self.api(path)["grant_generation"], generation)
        self.assertEqual(peer.call(7, "memory_idea_search")["total"], 0)
        self.api(url, dict(target(item), action="grant_idea", confirm=True, expected_generation=generation))
        self.assertEqual(peer.call(8, "memory_idea_search")["total"], 1)


class WebIdeaTests(HubCase):
    def denied(self, call, *args, **kwargs):
        with self.assertRaises(HubError) as error:
            call(self.hub, WEB, *args, **kwargs)
        self.assertEqual(error.exception.code, "FORBIDDEN")

    def test_category_project_intersection(self):
        self.hub.create_project("甲")
        setup_channel(self, project_policies={"甲": RW})
        search, save = channel.external_idea_search, channel.external_idea_save
        sample = save(self.hub, WEB, scope="甲", request_id="seed", body="纸质原型", tags=["设计"])
        for i, category in enumerate((OFF, READ, WRITE, PROPOSE, RW)):
            for j, project in enumerate((None, READ, RW, PROPOSE)):
                with self.subTest(category=category, project=project):
                    policy = external.save_agent(self.hub, WEB, dict(
                        ideas=dict(category, personal_unscoped=False),
                        project_policies={"甲": project} if project else {}))
                    allowed_read = bool(project and project["read"] and category["read"])
                    allowed_write = bool(project and project["write"] != "off" and category["write"] != "off")
                    tools = mcp_server._tools(WEB, hub=self.hub, propose_only=True)
                    self.assertEqual("memory_idea_search" in tools, allowed_read)
                    self.assertEqual("memory_idea_save" in tools, allowed_write)
                    if allowed_read:
                        channel.grant_readback(self.hub, expected_generation=policy["auth_generation"], **target(sample))
                        self.assertEqual(search(self.hub, WEB, tags=["设计"])["items"][0]["mid"], sample["mid"])
                    else:
                        self.denied(search, mid=sample["mid"])
                    args = dict(request_id=f"{i}-{j}", body="尝试配色", scope="甲")
                    if allowed_write:
                        result = save(self.hub, WEB, **args)
                        expected = "queued" if "propose" in (category["write"], project["write"]) else "saved"
                        self.assertEqual(result["status"], expected)
                        if not allowed_read:
                            self.assertEqual(set(result), {"status", "message"})
                    else:
                        self.denied(save, **args)
                    if not (allowed_write and allowed_read):
                        self.denied(save, body="盲写", request_id="blind", **target(sample))
                    self.denied(save, body="不能改归属", request_id="unscoped")

    def test_project_search_and_revision_with_local_regrant(self):
        for name in ("甲", "乙", "丙"):
            self.hub.create_project(name)
        setup_channel(self, project_policies={s: RW for s in "甲乙丙"})
        search, save = channel.external_idea_search, channel.external_idea_save
        rows = {s: save(self.hub, WEB, scope=s, request_id=s, body="各自的想法" + s, tags=["共同", s])
                for s in "甲乙丙"}
        private = self.hub.idea_save("本机原件", scope="乙")
        policy = external.save_agent(self.hub, WEB, dict(project_policies={"甲": READ, "乙": RW}))
        generation = policy["auth_generation"]
        for row in (private, rows["丙"]):
            with self.assertRaises(HubError):
                channel.grant_readback(self.hub, expected_generation=generation, **target(row))
            self.denied(search, mid=row["mid"])
        for name in "甲乙":
            channel.grant_readback(self.hub, expected_generation=generation, **target(rows[name]))
        self.assertEqual(search(self.hub, WEB, tags=["共同"], limit=1)["total"], 2)
        self.assertEqual(search(self.hub, WEB, tags=["丙"])["total"], 0)
        self.assertEqual(search(self.hub, WEB, query="丙")["total"], 0)
        self.denied(search, scope="丙")
        self.denied(save, body="不可改甲", request_id="a", **target(rows["甲"]))
        revised = save(self.hub, WEB, body="允许改乙", request_id="b", **target(rows["乙"]))
        self.assertEqual(revised["mid"], rows["乙"]["mid"])
        stale = save(self.hub, WEB, body="旧版本", request_id="stale", **target(rows["乙"]))
        self.assertEqual(stale["status"], "queued")
        conflict, = external.list_proposals(self.hub)
        self.assertEqual(conflict["allowed_actions"], ["ignore"])
        with self.assertRaises(HubError):
            external.accept_proposal(self.hub, conflict["id"], proposal_rev=1)
        self.assertEqual(self.hub.idea_detail(revised["mid"])["body"], "允许改乙")
        self.hub.archive_project("乙")
        self.denied(search, mid=revised["mid"])
        self.assertEqual(search(self.hub, WEB)["total"], 1)

    def test_idea_only_stdio_modes_and_minimal_receipt(self):
        setup_channel(self)
        peer, names = client(self, "only")
        self.assertEqual(names, {"memory_idea_save", "memory_idea_search"})
        first = peer.call(3, "memory_idea_save", body="核对分组方式", request_id="original")
        policy = external.save_agent(self.hub, WEB, dict(ideas=READ))
        channel.grant_readback(self.hub, expected_generation=policy["auth_generation"], **target(first))
        peer.send(frame("tools/list", 4))
        self.assertEqual([t["name"] for t in peer.receive(4)["tools"]], ["memory_idea_search"])
        self.assertEqual(peer.call(5, "memory_idea_search", mid=first["mid"])["total"], 1)
        peer.rejected(6, "memory_idea_save", dict(body="错", request_id="r"), "FORBIDDEN")
        external.save_agent(self.hub, WEB, dict(ideas=WRITE))
        peer.send(frame("tools/list", 7))
        self.assertEqual([t["name"] for t in peer.receive(7)["tools"]], ["memory_idea_save"])
        args = dict(request_id="write", body="核对分组方式")
        result = peer.call(8, "memory_idea_save", **args)
        self.assertEqual(result, dict(status="saved", message="已记为待验证灵感"))
        self.assertEqual(peer.call(9, "memory_idea_save", **args), result)
        peer.rejected(10, "memory_idea_save", dict(args, request_id="blind", **target(first)), "FORBIDDEN")
        peer.rejected(11, "memory_idea_search", dict(mid=first["mid"]), "FORBIDDEN")
        peer.rejected(12, "memory_propose", {}, "FORBIDDEN")
        self.assertEqual(self.hub.idea_search()["total"], 2)
        self.assertFalse(external.get_agent(self.hub, WEB)["idea_grants"])
        external.save_agent(self.hub, WEB, dict(ideas=PROPOSE))
        args["request_id"] = "wait"
        queued = peer.call(13, "memory_idea_save", **args)
        self.assertEqual(queued, dict(status="queued", message="已提交，等待本机确认"))
        self.assertEqual(peer.call(14, "memory_idea_save", **args), queued)
        self.assertEqual(len(external.list_proposals(self.hub)), 1)
        self.assertEqual(self.hub.idea_search()["total"], 2)

    def test_legacy_strict_upgrade_and_damage(self):
        path = external._path(self.hub, "agents")
        for caps in (dict(read=True, propose=False), dict(read=False, propose=True), dict(read=False, propose=False)):
            legacy = dict(agent_id=WEB, display_name="个人", enabled=True, provider_family="openai",
                          transport="official_tunnel", account_label="合成甲", capabilities=caps,
                          allowed_scopes=["global", "甲"], scope_state={}, approval_mode="manual_all")
            path.parent.mkdir(exist_ok=True, parents=True)
            external.save_state(path, {"agents": {WEB: legacy}})
            upgraded = external.save_agent(self.hub, WEB, {"display_name": "网页"})
            self.assertEqual(upgraded["ideas"], dict(OFF, personal_unscoped=False))
            for key in ("capabilities", "allowed_scopes", "approval_mode"):
                self.assertEqual(upgraded[key], legacy[key])
            self.assertFalse(external.read_state(path)["agents"][WEB]["enabled"])
        doc = external.read_state(path)
        for key in ("policy_version", "ideas", "approval_mode", "auth_generation", "project_policies"):
            broken = json.loads(json.dumps(doc))
            del broken["agents"][WEB][key]
            external.save_state(path, broken)
            with self.assertRaises(HubError) as error:
                external.get_agent(self.hub, WEB)
            self.assertEqual(error.exception.code, "RECOVERY_REQUIRED")

    def test_pending_cannot_escape_review(self):
        self.hub.create_project("乙")
        setup_channel(self, project_policies={"乙": RW}, allowed_scopes=["乙"])
        args = dict(body="归属不明", request_id="unknown")
        with patch.object(channel, "_trusted_submission", return_value=False):
            queued = channel.external_idea_save(self.hub, WEB, **args)
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(channel.external_idea_save(self.hub, WEB, **args), queued)
        with self.assertRaises(HubError):
            channel.external_idea_save(self.hub, WEB, scope="乙", **args)
        with self.assertRaises(HubError):
            external.submit_proposal(self.hub, WEB, scope="乙", operation="create", title="绕过", kind="fact", **args)
        ordinary = external.submit_proposal(self.hub, WEB, scope="乙", operation="create", title="绕过",
                                            kind="fact", body=args["body"], request_id="ordinary")
        self.assertEqual(ordinary["status"], "queued")
        card = external.list_proposals(self.hub)[0]
        with self.assertRaises(HubError):
            external.refine_proposal(self.hub, card["id"])
        external.save_agent(self.hub, WEB, dict(ideas=OFF))
        with self.assertRaises(HubError):
            external.accept_proposal(self.hub, card["id"], proposal_rev=1)
        self.assertFalse(self.hub.idea_search()["items"])

    def test_revocation_during_search(self):
        setup_channel(self)
        channel.external_idea_save(self.hub, WEB, request_id="read", body="临时数据")
        project = channel._project

        def revoke(row, clean):
            external.save_agent(self.hub, WEB, dict(ideas=OFF))
            external.save_agent(self.hub, WEB, dict(ideas=RW))
            return project(row, clean)

        with patch.object(channel, "_project", side_effect=revoke):
            self.denied(channel.external_idea_search)
        self.assertFalse(channel.external_idea_search(self.hub, WEB)["items"])

    def test_two_stdio_peers_and_live_changes(self):
        self.hub.create_project("乙")
        setup_channel(self, allowed_scopes=["乙"], project_policies={"乙": RW})
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["乙"]))
        web, tools = client(self, "personal")
        dot, other = client(self, "ordinary", "dot")
        self.assertTrue({"memory_idea_search", "memory_idea_save"} <= tools)
        self.assertFalse({"memory_record", "memory_supersede"} & tools)
        self.assertFalse({"memory_idea_search", "memory_idea_save"} & other)
        args = dict(request_id="first", scope="乙", body="遥感提取河道", tags=["水体"])
        saved = web.call(3, "memory_idea_save", **args)
        self.assertEqual(saved["state"], "considering")
        mid = saved["mid"]
        self.assertEqual(self.hub.idea_search("河道")["items"][0]["mid"], mid)
        entry, = web.call(4, "memory_idea_search", tags=["水体"])["items"]
        self.assertEqual(set(entry), {"title", "body", "mid", "vuid", "meta_revision", "state", "status",
                                      "created_at", "updated_at"})
        self.assertEqual(entry["status"], "待验证")
        for peer in (web, dot):
            for i, name in enumerate(("memory_recall", "memory_timeline", "memory_brief"), 5):
                self.assertEqual(peer.call(i, name, scope="乙")["items"], [])
            self.assertEqual(peer.call(8, "memory_meta")["scopes"], [dict(scope="乙", count=0)])
            peer.rejected(9, "memory_timeline", dict(mid=mid), "FORBIDDEN")
            normal = dict(args, operation="create", title="冒充事实", request_id="wrong", kind="fact")
            peer.rejected(10, "memory_propose", dict(normal, state="considering"))
            peer.rejected(11, "memory_propose", dict(normal, slot=ideas.PREFIX + mid), "FORBIDDEN")
            peer.rejected(12, "memory_propose", dict(operation="revise", scope="乙", body="绕过",
                                                     request_id="replace", **target(saved)), "FORBIDDEN")
        dot.rejected(13, "memory_idea_search", dict(mid=mid), "UNKNOWN_TOOL")
        web.rejected(14, "memory_idea_save", dict(args, state="active"))
        revised = web.call(15, "memory_idea_save", body="改用雷达", request_id="second", **target(saved))
        self.assertEqual(revised["mid"], mid)
        self.assertNotEqual(revised["vuid"], saved["vuid"])
        self.assertEqual(web.call(16, "memory_idea_search", mid=mid)["items"][0]["body"], "改用雷达")
        external.save_agent(self.hub, WEB, dict(ideas=OFF, project_policies={}))
        web.rejected(17, "memory_idea_search", dict(mid=mid), "FORBIDDEN")
        web.send(frame("tools/list", 18))
        self.assertEqual(web.receive(18)["tools"], [])
        again, tools = client(self, "reconnected")
        self.assertFalse(tools)
        external.save_agent(self.hub, WEB, dict(ideas=RW, project_policies={"乙": RW}))
        again.rejected(19, "memory_idea_search", dict(mid=mid), "FORBIDDEN")
        external.save_agent(self.hub, WEB, dict(account_label="合成乙"))
        wrong, tools = client(self, "wrong")
        self.assertFalse(tools)
        for peer in (web, again, wrong):
            peer.rejected(20, "memory_idea_save", args, "FORBIDDEN")
            peer.rejected(21, "memory_meta", {}, "FORBIDDEN")
        external.save_agent(self.hub, WEB, dict(enabled=False))
        web.rejected(22, "memory_idea_search", {}, "NOT_ENABLED")

    def test_restricted_search_continues_with_next_offset(self):
        setup_channel(self)
        peer, _ = client(self, "pages")
        mids = {peer.call(i, "memory_idea_save", body=f"候选{i}", request_id=f"row{i}")["mid"]
                for i in (3, 4)}
        first = peer.call(5, "memory_idea_search", limit=1)
        self.assertEqual(first["next_offset"], 1)
        second = peer.call(6, "memory_idea_search", limit=1, offset=first["next_offset"])
        self.assertEqual({page["items"][0]["mid"] for page in (first, second)}, mids)
        self.assertIsNone(second["next_offset"])
        for i, offset in enumerate((-1, 2**31), 7):
            peer.rejected(i, "memory_idea_search", dict(offset=offset))

    def test_blind_proposal_receipt_does_not_disclose_slot_checks(self):
        self.hub.create_project("甲")
        setup_channel(self, allowed_scopes=["甲"], project_policies={"甲": dict(read=False, write="propose")})
        self.hub.record("甲", "fact", "私密", "本机私有资料", slot="private", visibility="private")
        self.hub.record("甲", "fact", "公开", "共享项目档案", slot="shared", visibility="shareable")
        peer, _ = client(self, "blind")
        receipts = []
        for i, slot in enumerate(("free", "private", "shared")):
            args = dict(scope="甲", operation="create", kind="fact", title="投稿", body="新候选",
                        request_id=f"blind{i}", slot=slot)
            for j in (3, 4):
                receipts.append(peer.call(j + 2 * i, "memory_propose", **args))
        self.assertEqual(receipts, [dict(status="submitted", message="已提交，请在本机查看处理结果")] * 6,
                         [r.get("code") for r in receipts])
        checks = {c["payload"]["slot"]: c["checks"] for c in external.list_proposals(self.hub)}
        self.assertFalse(checks["free"]["slot_occupied"])
        self.assertTrue(checks["private"]["private_conflict"])
        self.assertTrue(checks["shared"]["slot_occupied"])
        self.assertFalse(checks["shared"]["private_conflict"])

    def test_adopted_web_idea_recalled_privately_until_source_retracted(self):
        self.hub.create_project("甲")
        setup_channel(self, allowed_scopes=["甲"], project_policies={"甲": RW})
        source = channel.external_idea_save(self.hub, WEB, request_id="seed", body="降雨与流量", scope="甲")
        self.assertFalse(self.hub.recall("甲")["items"])
        adopted = self.hub.idea_manage(action="adopt", kind="fact", request_id="adopt", **target(source))
        self.assertEqual([r["mid"] for r in self.hub.recall("甲")["items"]], [adopted["mid"]])
        self.assertFalse(external.external_recall(self.hub, WEB, scope="甲")["items"])
        self.hub.archive.record_tombstone("retracted_belief", source["vuid"])
        self.assertFalse(self.hub.recall("甲")["items"])

    def _interrupted_grant(self):
        setup_channel(self)
        with patch.object(external, "_store_agents", side_effect=OSError("断电")), self.assertRaises(OSError):
            channel.external_idea_save(self.hub, WEB, request_id="cut", body="原始内容")
        card, = external.list_proposals(self.hub)
        row, = self.hub.idea_search()["items"]
        return card, row

    def test_committed_idea_closes_after_generation_changed(self):
        card, row = self._interrupted_grant()
        external.save_agent(self.hub, WEB, dict(ideas=WRITE))
        result = external.accept_proposal(self.hub, card["id"], proposal_rev=1)
        self.assertEqual((result["mid"], result["applied_vuid"]), (row["mid"], row["vuid"]))
        self.assertEqual(result["readback"], "authorization_changed")
        self.assertFalse(external.list_proposals(self.hub))
        self.assertFalse(external.get_agent(self.hub, WEB)["idea_grants"])
        self.assertEqual(external.accept_proposal(self.hub, card["id"], proposal_rev=1), result)
        self.denied(channel.external_idea_save, request_id="cut", body="原始内容")

    def test_committed_idea_closes_after_manual_revision(self):
        card, row = self._interrupted_grant()
        revised = self.hub.idea_save("手工修改", **target(row))
        result = external.accept_proposal(self.hub, card["id"], proposal_rev=1)
        self.assertEqual((result["mid"], result["applied_vuid"]), (row["mid"], row["vuid"]))
        self.assertEqual(result["readback"], "version_changed")
        self.assertFalse(external.list_proposals(self.hub))
        self.assertFalse(channel.external_idea_search(self.hub, WEB)["items"])
        self.assertEqual(self.hub.idea_detail(row["mid"])["vuid"], revised["vuid"])

    def test_ignore_after_primary_commit_only_confirms_saved_version(self):
        card, row = self._interrupted_grant()
        result = external.ignore_proposal(self.hub, card["id"], proposal_rev=1)
        self.assertEqual((result["mid"], result["applied_vuid"]), (row["mid"], row["vuid"]))
        self.assertEqual(result["readback"], "declined")
        self.assertFalse(external.list_proposals(self.hub))
        self.assertFalse(channel.external_idea_search(self.hub, WEB)["items"])

    def test_primary_commit_then_grant_failure(self):
        setup_channel(self)
        args = dict(request_id="retry", body="换个角度")
        with patch.object(external, "_store_agents", side_effect=OSError("断电")), self.assertRaises(OSError):
            channel.external_idea_save(self.hub, WEB, **args)
        row, = self.hub.idea_search()["items"]
        self.assertEqual(channel.external_idea_search(self.hub, WEB)["total"], 0)
        with patch.object(channel.ext, "_writable_hub", side_effect=AssertionError("重复写库")):
            saved = channel.external_idea_save(self.hub, WEB, **args)
            self.assertEqual(channel.external_idea_save(self.hub, WEB, **args), saved)
        self.assertEqual(saved["mid"], row["mid"])
        self.assertEqual(channel.external_idea_search(self.hub, WEB)["total"], 1)
        self.assertEqual(len(self.hub.idea_detail(saved["mid"])["history"]), 1)
        with self.hub.db.read_strict() as db:
            changes.validate_changes(db)
        self.hub.idea_save("本机私有修订", **target(saved))
        self.assertFalse(channel.external_idea_search(self.hub, WEB)["items"])

    def test_projection_retraction_and_ordinary_queue_in_same_scope(self):
        self.hub.create_project("隔离设计")
        self.hub.create_project("甲")
        setup_channel(self, project_policies={"甲": RW}, allowed_scopes=["甲"])
        args = dict(request_id="source", scope="甲", title="隔离设计",
                    body=r"讨论隔离设计，session_id=inner-123 主题:隐藏名，路径 C:\private\local.md")
        queued = channel.external_idea_save(self.hub, WEB, **args)
        self.assertEqual(queued["status"], "queued")
        card, = external.list_proposals(self.hub)
        external.save_agent(self.hub, "dot", dict(enabled=True, allowed_scopes=["甲"]))
        self.assertNotIn("pending_attention", external.external_meta(self.hub, "dot"))
        ordinary = external.submit_proposal(self.hub, "dot", scope="甲", request_id="other", operation="create",
                                            kind="fact", title="独立记录", slot="test", body="普通内容")
        self.assertEqual(ordinary["status"], "auto_applied")
        external.accept_proposal(self.hub, card["id"], proposal_rev=1)
        data = channel.external_idea_search(self.hub, WEB)
        item, = data["items"]
        for marker in ("inner-123", "隐藏名", "private", "local.md", "隔离设计"):
            self.assertNotIn(marker, json.dumps(data, ensure_ascii=False))
            self.assertEqual(channel.external_idea_search(self.hub, WEB, query=marker)["total"], 0)
        self.hub.archive.record_tombstone("retracted_belief", item["vuid"])
        self.denied(channel.external_idea_search, mid=item["mid"])
        self.denied(channel.external_idea_save, **args)
        self.assertEqual(channel.external_idea_search(self.hub, WEB)["total"], 0)

    def test_recovered_root_has_candidate_but_no_issuer(self):
        from memhub import archive_backup
        from memhub.cloud import Cloud
        from memhub.service import Service

        setup_channel(self)
        entry = channel.external_idea_save(self.hub, WEB, request_id="before", body="离线草案")
        folder, target_root = self.root / "换机盘", self.root / "恢复"
        Cloud(self.hub).config(folder)
        backup = self.hub.backup_machine(folder, "批次六合成口令")
        archive_backup.restore_machine(folder, backup["recovery_code"], target_root=target_root)
        restored = Service(target_root)
        self.assertEqual(restored.idea_search()["items"][0]["mid"], entry["mid"])
        agent = external.get_agent(restored, WEB)
        self.assertFalse(agent["enabled"])
        self.assertEqual(agent["idea_grants"], {})
        self.assertFalse(external.preview(restored, WEB)["ideas"])
        self.assertFalse(external.list_proposals(restored))

    def test_real_entry_without_exclusive_binding(self):
        external.save_agent(self.hub, WEB, dict(enabled=True, allowed_scopes=["global"],
                                                account_label="个人 Plus"))
        with patch("tests.test_mcp.PYTHON", Path(sys.executable)):
            peer = PipePeer(self, "unverified", agent=WEB, extra_args=["--propose-only"])
        self.assertEqual([t["name"] for t in peer.list_on_start()], [])
        for i, tool in enumerate(("memory_recall", "memory_propose", "memory_idea_save"), 3):
            error = peer.rejected(i, tool, {}, "FORBIDDEN")
            self.assertIn("本机待核", error["error"]["message"])
