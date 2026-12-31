"""V1.3 外部记忆门禁，全部使用项目内合成数据库和子进程。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from hashlib import sha256
import json
import subprocess
from threading import Barrier
from unittest.mock import patch
import _winapi

from memhub import external_agent as external, mcp_server, steward
from memhub.db import SCHEMA_VERSION
from memhub.models import HubError, compact
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment
from tests.test_mcp import PipePeer, frame


PROJECT = "合成甲"
OTHER = "合成乙"
AGENT = "dot"
READ_TOOLS = {"memory_meta", "memory_brief", "memory_recall", "memory_timeline"}


class ExternalAgentTests(HubCase):
    def enable(self, scopes=(PROJECT,), **patches):
        config = dict(enabled=True, allowed_scopes=list(scopes), approval_mode="manual_all")
        return external.save_agent(self.hub, AGENT, config | patches)

    def code(self, code, function, *args, **kwargs):
        with self.assertRaises(HubError) as ctx:
            function(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)
        return str(ctx.exception)

    def submit(self, request, operation="create", **fields):
        defaults = dict(kind="decision", slot="部署", title="合成部署说明", body="需要人工核对") if operation == "create" else {}
        return external.submit_proposal(self.hub, AGENT, scope=PROJECT, operation=operation,
                                        request_id=request, **(defaults | fields))

    def propose_change(self, request, row, operation="revise", **fields):
        return self.submit(request, operation, mid=row["mid"], expected_vuid=row["vuid"], **fields)

    def accept(self, proposal):
        return external.accept_proposal(self.hub, proposal["proposal_id"], proposal_rev=1)

    def current(self, row):
        return self.hub.timeline(mid=row["mid"], limit=1)["items"][0]

    def version(self, title, body="", *, scope=PROJECT, **fields):
        return self.hub.record(scope, "fact", title, body, force=True, sync=False, **fields)

    def snapshot(self):
        with self.hub.db.read_strict() as conn:
            return tuple(conn.iterdump())

    def test_a1_explicit_scopes_redaction_archive_and_private_history(self):
        for name in (PROJECT, OTHER):
            workspace = self.root / name
            workspace.mkdir()
            self.hub.create_project(name, str(workspace))
        self.enable()
        secret = "synthetic-credential-42"
        mail = "synthetic@example.test"
        path = "Q:/synthetic-local/深层目录.txt"
        visible = self.version(f"合成可读正文 {mail}", f"配置 api_key={secret}\n路径 {path}",
                               tags=[mail], slot=f"task:api-key-{secret}", reason=f"Bearer {secret}",
                               evidence=[dict(kind="file", ref=path)])
        private = self.version("仅本机标题", visibility="private")
        outside = self.version("乙项目独有标题", "乙项目独有正文", scope=OTHER)
        global_row = self.version("全局独有标题", scope="global")
        archived = self.version("归档独有标题")
        self.hub.archive_memory(archived["mid"], True, expected_vuid=archived["vuid"], sync=False)
        later_private = self.version("收回分享前的版本")
        self.hub.set_visibility(later_private["mid"], "private")
        old_private = self.version("私有历史旧版", "私有历史内容", visibility="private")
        revised = self.hub.supersede(old_private["mid"], expected_vuid=old_private["vuid"],
                                     title="只分享新版", body="新版合成内容", sync=False)
        stamp = self.current(revised)
        self.hub.set_visibility(revised["mid"], "shareable", expected_vuid=revised["vuid"],
                                expected_meta=stamp["meta_revision"])

        self.assertEqual(external.external_meta(self.hub, AGENT), {"scopes": [{"scope": PROJECT, "count": 2}]})
        operations = (external.external_brief, external.external_recall, external.external_timeline)
        for read in operations:
            with self.subTest(read=read.__name__):
                projection = read(self.hub, AGENT, scope=PROJECT)
                self.assertEqual({x["mid"] for x in projection["items"]}, {visible["mid"], revised["mid"]})
                wire = compact(projection)
                for excluded in (secret, mail, path, OTHER, "global", "乙项目独有标题", "私有历史内容",
                                 "workspace_path", "dir_hints", "primary_workspace", "workspaces", "origin_device",
                                 "meta_device", "scope_alignment", "relay_hint", "Dreaming", "dormant",
                                 "prompt_drift", "stable_version"):
                    self.assertNotIn(excluded, wire)
                row = next(item for item in projection["items"] if item["mid"] == visible["mid"])
                for text in (row["title"], row["body"], row["slot"], row["tags"][0],
                             row["reason"], row["evidence"][0]["ref"]):
                    self.assertIn("已脱敏", text)
                self.code("FORBIDDEN", read, self.hub, AGENT, scope=OTHER)
        for value in (secret, mail, path):
            self.assertEqual(external.external_recall(self.hub, AGENT, query=value)["items"], [])
        self.assertEqual(len(external.external_recall(self.hub, AGENT, query="合成可读")["items"]), 1)
        failures = {self.code("FORBIDDEN", external.external_timeline, self.hub, AGENT, mid=mid)
                    for mid in ("0" * 32, outside["mid"], private["mid"], later_private["mid"], archived["mid"])}
        self.assertEqual(len(failures), 1)
        history = external.external_timeline(self.hub, AGENT, mid=revised["mid"])["items"]
        self.assertEqual([r["vuid"] for r in history], [revised["vuid"]])
        self.enable(scopes=(PROJECT, "global"))
        for read in (external.external_recall, external.external_brief):
            self.assertIn(global_row["mid"], {r["mid"] for r in read(self.hub, AGENT, scope=PROJECT)["items"]})
            self.assertNotIn(global_row["mid"], {r["mid"] for r in
                                                read(self.hub, AGENT, scope=PROJECT, include_global=False)["items"]})
            self.assertNotIn(global_row["mid"], {r["mid"] for r in read(self.hub, AGENT, include_global=False)["items"]})
        self.hub.archive_project(PROJECT)
        self.code("FORBIDDEN", external.external_timeline, self.hub, AGENT, mid=visible["mid"])

    def test_registry_default_validation_and_access_templates(self):
        agents = external.get_agents(self.hub)
        self.assertEqual(set(agents), {"dot", "web_chatgpt_memory"})
        self.assertTrue(all(not a["enabled"] and a["account_label"] == "仅限个人账号" for a in agents.values()))
        self.assertFalse((self.root / "data/steward/external_agents.json").exists())
        for agent in ("user", "codex", "antigravity", "workbuddy", "dsh", "work", "web_chatgpt", "../../dot", "Dot"):
            self.code("INVALID_ARGUMENT", external.save_agent, self.hub, agent, {})
        self.code("INVALID_ARGUMENT", self.enable, account_label="api_key=synthetic-secret")
        gemini = external.save_agent(self.hub, "gemini_agent", {"provider_family": "google"})
        self.assertEqual((gemini["provider_family"], gemini["enabled"]), ("google", False))
        self.enable(account_label="个人账号测试")
        dot = external.build_access_prompt(self.hub, AGENT)["prompt"]
        for term in ("个人账号测试", PROJECT, "一键停用", "外部助手", "-Xutf8", "mb_agent_bridge.py", "--python-entry"):
            self.assertIn(term, dot)
        external.save_agent(self.hub, "web_chatgpt_memory", {"allowed_scopes": ["global"]})
        web = external.build_access_prompt(self.hub, "web_chatgpt_memory")
        for term in ("env:CONTROL_PLANE_API_KEY", "--agent web_chatgpt_memory --propose-only",
                     "一键停用", "global", "channel: main", "-Xutf8"):
            self.assertIn(term, web["tunnel_yaml"])
        self.assertNotIn("\\", web["tunnel_yaml"].replace('\\"', ""))

    def test_outbound_cli_credentials_and_unquoted_directory_labels(self):
        from memhub.context_pack import redact_outbound_text

        for flag in ("api-key", "token", "secret", "password", "MY-access-token"):
            for value in ("synthetic-credential-42", '"synthetic two words"', "'synthetic two words'"):
                sample = f"run --{flag}\t{value} --limit 2"
                with self.subTest(sample=sample):
                    self.assertEqual(("run [已脱敏:密钥] --limit 2", {"密钥": 1}), redact_outbound_text(sample))
                    self.code("INVALID_ARGUMENT", self.enable, account_label=sample)
        for path in (r"C:\Users\Demo\My Private Project", r"C:\Users\Example Team\Secret Folder 42",
                     "/home/example team/My Private Project", "/var/tmp/Secret -Folder 42"):
            with self.subTest(path=path):
                self.assertEqual(("--dir=[已脱敏:本机路径] --quiet", {"本机路径": 1}),
                                 redact_outbound_text(f"--dir={path} --quiet"))
                self.code("INVALID_ARGUMENT", self.enable, account_label=f"--dir={path}")
        self.code("INVALID_ARGUMENT", self.enable, account_label="task:token-synthetic")

    def test_legacy_sensitive_label_is_hidden_and_does_not_block_revocation(self):
        web = "web_chatgpt_memory"
        external.save_agent(self.hub, web, {"enabled": True, "allowed_scopes": ["global"]})
        agents = external.get_agents(self.hub)
        agents[web]["account_label"] = "--token synthetic-legacy-label"
        external.save_state(external._path(self.hub, "agents"), {"agents": agents})
        prompt = external.build_access_prompt(self.hub, web)
        for field in ("prompt", "tunnel_yaml"):
            self.assertIn("[已脱敏]", prompt[field])
            self.assertNotIn("synthetic-legacy-label", prompt[field])
        saved = external.save_agent(self.hub, web, {"enabled": False})
        self.assertEqual((False, ["global"]), (saved["enabled"], saved["allowed_scopes"]))
        self.code("NOT_ENABLED", external.assert_authorized, self.hub, web, capability="read")

    def test_a2_create_ledger_validation_and_old_patrol_isolation(self):
        self.enable()
        before = self.snapshot()
        self.code("INPUT_TOO_LARGE", self.submit, "大", body="汉" * (64 * 1024 // 3))
        self.code("INVALID_ARGUMENT", external.submit_proposal, self.hub, AGENT,
                  scope=PROJECT, request_id="无槽", operation="create", kind="handoff", title="题", body="")
        self.code("INVALID_ARGUMENT", self.submit, "越权字段", visibility="private")
        self.code("INVALID_ARGUMENT", self.submit, "缺目标", "revise", title="题")
        args = dict(scope=PROJECT, operation="create", request_id="初次", kind="decision",
                    slot="部署", title="合成部署说明", body="需要人工核对")
        queued = external.submit_proposal(self.hub, AGENT, **args)
        self.assertEqual(external.submit_proposal(self.hub, AGENT, **dict(reversed(list(args.items())))), queued)
        self.code("ID_REUSE", self.submit, "初次", body="不同载荷")
        ignored = self.submit("忽略", slot="另一个槽位")
        terminal = external.ignore_proposal(self.hub, ignored["proposal_id"], proposal_rev=1)
        self.assertEqual(self.submit("忽略", slot="另一个槽位"), terminal)
        self.assertEqual(self.snapshot(), before)
        card, = external.list_proposals(self.hub)
        self.assertEqual(set(card), {"id", "type", "time", "scope", "operation", "title", "source", "request_id",
                                     "payload", "payload_digest", "target", "checks", "state", "conflict_reason",
                                     "proposal_rev", "reviewed", "review_note", "review_codes", "credentials_redacted"})
        self.assertEqual(card["type"], "external_proposal_v1")
        canonical = json.dumps(card["payload"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.assertEqual(queued["payload_digest"], sha256(canonical.encode("utf-8")).hexdigest())
        box = self.root / "data/steward/external_proposals.json"
        original = box.read_bytes()
        steward.run(self.hub, "configure", host="codex", scopes=[PROJECT], confirm=True)
        steward.run(self.hub, "policy", host="codex", policy={"auto_upgrade": True}, confirm=True)
        steward.run(self.hub, "patrol", host="codex", confirm=True)
        self.assertEqual(box.read_bytes(), original)
        accepted = self.accept(queued)
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(self.accept(queued), accepted)
        self.assertEqual(self.submit("初次"), accepted)
        self.assertEqual(external.list_proposals(self.hub), [])
        current = self.current(accepted)
        self.assertEqual((current["actor"], current["visibility"]), ("external/dot", "shareable"))
        with self.hub.db.read_strict() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        undone = external.undo_proposal(self.hub, queued["proposal_id"])
        self.assertTrue(undone["undone"])
        self.assertTrue(self.current(accepted)["archived_at"])
        self.assertEqual(self.submit("初次"), accepted)

    def test_a2_competing_revisions_withdraw_restore_and_metadata_guard(self):
        self.enable()
        row = self.version("原始版本", "最初内容")
        other = self.version("无权限", scope=OTHER)
        private = self.version("私有", visibility="private")
        for target in (other, private, dict(mid="0" * 32, vuid=row["vuid"])):
            self.code("FORBIDDEN", self.propose_change, "不可见", target, title="改")
        stale = self.propose_change("旧版", dict(row, vuid=other["vuid"]), title="改")
        self.assertEqual((stale["status"], stale["code"]), ("queued", "VERSION_CONFLICT"))
        one = self.propose_change("竞争一", row, title="第一份修订", tags=["改"])
        two = self.propose_change("竞争二", row, title="第二份修订")
        barrier = Barrier(2)

        def compete(proposal):
            barrier.wait(timeout=5)
            try:
                return self.accept(proposal)
            except HubError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, (one, two)))
        self.assertEqual(results.count("VERSION_CONFLICT"), 1)
        winner = next(result for result in results if isinstance(result, dict))
        conflict, = external.list_proposals(self.hub)
        self.assertEqual((conflict["state"], conflict["proposal_rev"]), ("conflict", 2))
        self.assertEqual(self.current(row)["vuid"], winner["applied_vuid"])
        self.assertTrue(external.undo_proposal(self.hub, winner["proposal_id"])["undone"])
        restored = self.current(row)
        self.assertEqual((restored["title"], restored["body"], restored["tags"]), ("原始版本", "最初内容", []))
        self.assertEqual(restored["parent_vuid"], winner["applied_vuid"])
        self.assertEqual(restored["changes"][0]["operation"], "undo")

        withdraw = self.propose_change("撤回", restored, "withdraw", reason="合成撤回理由")
        self.assertEqual(self.accept(withdraw)["status"], "accepted")
        self.assertTrue(self.current(row)["archived_at"])
        self.assertTrue(external.undo_proposal(self.hub, withdraw["proposal_id"])["undone"])
        self.assertIsNone(self.current(row)["archived_at"])
        pending = self.propose_change("元数据变更", self.current(row), title="改")
        self.hub.set_pinned(row["mid"], True)
        self.code("VERSION_CONFLICT", self.accept, pending)
        edited = self.propose_change("批准后又有人编辑", self.current(row), body="临时")
        applied = self.accept(edited)
        self.hub.supersede(row["mid"], expected_vuid=applied["applied_vuid"], body="人工修改", sync=False)
        self.code("VERSION_CONFLICT", external.undo_proposal, self.hub, edited["proposal_id"])
        self.assertEqual(self.current(row)["body"], "人工修改")

    def test_a2_refine_is_manual_revoke_conflicts_and_approval_receipt_recovers(self):
        self.enable()
        proposal = self.submit("精核")
        baseline = self.snapshot()
        with patch.object(steward, "complete", return_value="建议确认原始出处") as executor:
            card = external.refine_proposal(self.hub, proposal["proposal_id"])
        self.assertEqual(executor.call_args.kwargs, {"manual": True, "level": "L3"})
        self.assertTrue(card["reviewed"])
        self.assertEqual(card["review_note"], "建议确认原始出处")
        self.assertEqual(self.snapshot(), baseline)
        self.code("VERSION_CONFLICT", self.accept, proposal)
        self.enable(scopes=(OTHER,))
        self.code("VERSION_CONFLICT", external.accept_proposal, self.hub, proposal["proposal_id"], proposal_rev=2)
        self.assertEqual(external.list_proposals(self.hub)[0]["state"], "conflict")

        self.enable()
        interrupted = self.submit("中断", slot="恢复")
        with patch.object(external, "save_state", side_effect=OSError("合成断点")):
            with self.assertRaises(OSError):
                self.accept(interrupted)
        with self.hub.db.read_strict() as conn:
            row, = conn.execute("SELECT mid FROM memory WHERE scope=? AND slot=?", (PROJECT, "恢复")).fetchone()
        self.hub.set_pinned(row, True)
        self.enable(scopes=(OTHER,))
        accepted = self.accept(interrupted)
        self.assertEqual((accepted["mid"], accepted["status"]), (row, "accepted"))
        self.code("VERSION_CONFLICT", external.undo_proposal, self.hub, interrupted["proposal_id"])

    def test_r4_manual_watermarks_and_backoff(self):
        self.assertEqual(external.coordinator_check(self.hub)[AGENT]["last_status"], "disabled")
        self.code("INVALID_ARGUMENT", external.coordinator_check, self.hub, persist=1)
        self.enable()
        row = self.version("可见版本")
        self.version("私有更高版本", visibility="private")
        self.version("其他更高版本", scope=OTHER)
        self.submit("待审")

        def check(**kwargs):
            return external.coordinator_check(self.hub, AGENT, **kwargs)[AGENT]["scopes"][PROJECT]

        preview = check(advance_watermark=False)
        self.assertEqual((preview["last_status"], preview["max_vid"], preview["pending_count"]), ("stale", row["vid"], 1))
        self.assertTrue(preview["has_changes"])
        self.assertEqual(preview["last_seen_max_vid"], 0)
        self.assertEqual(check()["last_seen_max_vid"], row["vid"])
        self.assertFalse(check()["has_changes"])
        added = self.version("新增版本")
        stamp = "2030-01-01T00:00:00.000000Z"
        with patch.object(external, "now", return_value=stamp):
            for _ in range(8):
                failure = external.record_agent_outcome(self.hub, AGENT, PROJECT, ok=False,
                                                        error="Bearer synthetic-placeholder", max_vid=added["vid"])
                self.assertEqual(failure["last_seen_max_vid"], row["vid"])
                self.assertNotIn("synthetic-placeholder", failure["last_error"])
                if failure["failures"] == 1:
                    self.assertEqual(datetime.fromisoformat(failure["backoff_until"]) - datetime.fromisoformat(stamp),
                                     timedelta(seconds=60))
            self.assertEqual(datetime.fromisoformat(failure["backoff_until"]) - datetime.fromisoformat(stamp),
                             timedelta(hours=1))
            self.assertEqual(check()["last_status"], "error")
            self.assertEqual(check()["last_seen_max_vid"], row["vid"])
            success = external.record_agent_outcome(self.hub, AGENT, PROJECT, ok=True, max_vid=added["vid"])
            self.assertEqual((success["backoff_until"], success["failures"], success["last_seen_max_vid"]),
                             (None, 0, added["vid"]))
        self.enable(capabilities={"read": False})
        self.assertEqual(check()["last_status"], "denied")

    def test_unverified_recovery_never_finishes_external_actions(self):
        self.enable()
        key = self.submit("不可核实回执")["proposal_id"]

        def set_unverified(action, value):
            with self.hub.db.write() as db:
                count = db.execute("""UPDATE request_log SET result_json=json_set(result_json,'$._unverified',?)
                                      WHERE request_id=?""", (value, f"ext-{action}-{key}")).rowcount
                self.assertEqual(1, count)

        with patch.object(external, "save_state", side_effect=OSError("合成状态文件保存中断")):
            with self.assertRaises(OSError):
                external.accept_proposal(self.hub, key, proposal_rev=1)
        set_unverified("accept", 1)
        self.code("RECEIPT_UNVERIFIED", external.accept_proposal, self.hub, key, proposal_rev=1)
        self.code("RECEIPT_UNVERIFIED", external.ignore_proposal, self.hub, key, proposal_rev=1)
        self.assertEqual([key], [item["id"] for item in external.list_proposals(self.hub)])
        self.assertEqual([], external.list_recent(self.hub))

        set_unverified("accept", 0)
        self.assertEqual("accepted", external.accept_proposal(self.hub, key, proposal_rev=1)["status"])
        with patch.object(external, "save_state", side_effect=OSError("合成状态文件保存中断")):
            with self.assertRaises(OSError):
                external.undo_proposal(self.hub, key)
        set_unverified("undo", 1)
        self.code("RECEIPT_UNVERIFIED", external.undo_proposal, self.hub, key)
        self.assertFalse(external.list_recent(self.hub)[0]["undone"])

    def test_committed_retractions_recover_before_accept_and_undo(self):
        self.enable()
        self.hub.archive.initialize()
        row = self.version("可修订的正文", "修改前")
        key = self.propose_change("补发纠错", row, body="修改后")["proposal_id"]

        def tombstones():
            with self.hub.archive._read() as db:
                return db.execute("SELECT count(*) FROM tombstones WHERE kind='retracted_belief'").fetchone()[0]

        for action, operation, expected in (("accept", external.accept_proposal, 2),
                                             ("undo", external.undo_proposal, 4)):
            args = {"proposal_rev": 1} if action == "accept" else {}
            with self.subTest(action=action):
                with patch.object(self.hub, "_publish_retractions", side_effect=OSError("合成副库断点")):
                    with self.assertRaises(OSError):
                        operation(self.hub, key, **args)
                prior = expected - 2
                self.assertEqual(prior, tombstones())
                with patch.object(external, "save_state", side_effect=OSError("合成状态文件保存中断")):
                    with self.assertRaises(OSError):
                        operation(self.hub, key, **args)
                self.assertEqual(expected, tombstones())
                result = operation(self.hub, key, **args)
                self.assertEqual(expected, tombstones())
                self.assertEqual("accepted" if action == "accept" else True,
                                 result.get("status") if action == "accept" else result["undone"])

    def test_real_stdio_mode_and_live_revocation(self):
        self.enable()
        self.version("STDIO 合成可读版本", "初始内容")
        before = self.snapshot()
        startup_probe = self.root / "unexpected-startup"
        bootstrap = (
            "import sys,runpy; from pathlib import Path; import memhub.mcp_server as m; "
            "probe=Path(sys.argv.pop(1)); m._startup=lambda hub: probe.touch(); "
            "sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name='__main__')"
        )
        args = [*FLAGS, "-c", bootstrap, str(startup_probe), str(ENTRY),
                "--root", str(self.root), "mcp", "--agent", AGENT, "--propose-only"]
        with patch("tests.test_mcp.arguments", return_value=args):
            peer = PipePeer(self, "v13-external")
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo={"name": "isolated-external", "version": "1"}))
        self.assertEqual(peer.receive(1)["protocolVersion"], "2025-11-25")
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        tools = peer.receive(2)["tools"]
        self.assertEqual({tool["name"] for tool in tools}, READ_TOOLS | {"memory_propose"})
        for tool in tools:
            self.assertEqual(tool["annotations"]["readOnlyHint"], tool["name"] in READ_TOOLS)
            self.assertNotIn("workspace_path", tool["inputSchema"]["properties"])
        self.assertEqual(len(peer.call(3, "memory_recall", scope=PROJECT)["items"]), 1)
        peer.rejected(4, "roundtable_act", {}, "UNKNOWN_TOOL")
        peer.rejected(5, "memory_recall", {"workspace_path": str(self.root)})
        valid = dict(scope=PROJECT, request_id="拒绝非法参数", operation="create", kind="fact", title="样例", body="正文")
        for offset, payload in enumerate((valid | {"hub": "invalid"}, valid | {"agent_id": "invalid"},
                                          valid | {"body": False}, {"operation": "create"}), start=11):
            peer.rejected(offset, "memory_propose", payload)
        external.save_agent(self.hub, AGENT, {"capabilities": {"propose": False}})
        peer.send(frame("tools/list", 6))
        self.assertEqual({tool["name"] for tool in peer.receive(6)["tools"]}, READ_TOOLS)
        peer.rejected(7, "memory_propose", {}, "FORBIDDEN")
        self.enable(scopes=(OTHER,))
        peer.rejected(8, "memory_meta", {"scope": PROJECT}, "FORBIDDEN")
        external.save_agent(self.hub, AGENT, {"enabled": False})
        peer.rejected(9, "memory_recall", {}, "NOT_ENABLED")
        peer.send(frame("tools/list", 10))
        self.assertEqual(peer.receive(10)["tools"], [])
        peer.proc.stdin.close()
        self.assertEqual(peer.proc.wait(timeout=10), 0)
        peer.assert_end()
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(startup_probe.exists())
        self.assertFalse((self.root / "data/steward/sessions.json").exists())

    def test_cli_rejects_unknown_disabled_and_missing_identity_before_initialization(self):
        for flags, code in (([], "INVALID_ARGUMENT"), (["--agent", AGENT], "NOT_ENABLED"),
                            (["--agent", "gemini_agent"], "NOT_ENABLED")):
            command = [PYTHON, *FLAGS, str(ENTRY), "--root", str(self.root), "--json",
                       "mcp", "--propose-only", *flags]
            with self.subTest(flags=flags):
                proc = subprocess.run(command, cwd=ROOT, env=environment(self.root),
                                      capture_output=True, timeout=15)
                self.assertEqual((proc.returncode, proc.stdout), (2, b""))
                self.assertEqual(json.loads(proc.stderr)["error"]["code"], code)
        with patch("memhub.prompt_drift.PromptDriftWatcher", side_effect=AssertionError("启动了监视器")):
            self.code("NOT_ENABLED", mcp_server.run, self.hub, AGENT, propose_only=True)

    def test_cli_propose_only_does_not_upgrade_v4(self):
        from memhub.installation import create_layout
        from memhub.service import Service
        from tests.test_v5_migration import legacy_v4

        self.root = self.root / "v4"
        db = legacy_v4(self.root)
        create_layout(self.root)
        self.hub = Service(self.root, initialize=False, writable=True)
        self.enable()
        command = [PYTHON, *FLAGS, str(ENTRY), "--root", str(self.root), "--json",
                   "mcp", "--propose-only", "--agent", AGENT]
        proc = subprocess.run(command, cwd=ROOT, env=environment(self.root), capture_output=True, timeout=15)
        self.assertEqual((proc.returncode, proc.stdout), (2, b""))
        self.assertEqual(json.loads(proc.stderr)["error"]["code"], "UPGRADE_REQUIRED")
        with db.inspect_schema() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 4)
        self.assertFalse(list(self.hub.db.directory.glob("*.bak")))

    def test_real_bridge_list_read_propose_and_read_accepted(self):
        self.enable()
        self.version("桥接中文", "合成记录")
        bridge = [PYTHON, *FLAGS, str(ROOT / "tools/mb_agent_bridge.py"),
                  "--python-entry", str(ENTRY), "--root", str(self.root)]

        def invoke(*args, data=None, status=0):
            child = subprocess.run([*bridge, *args], cwd=ROOT, env=environment(self.root),
                                   input=None if data is None else compact(data).encode("utf-8"),
                                   capture_output=True, timeout=20)
            self.assertEqual(child.returncode, status, (child.stdout, child.stderr))
            return json.loads(child.stdout)

        listed = invoke("list-tools")
        self.assertEqual({tool["name"] for tool in listed["tools"]}, READ_TOOLS | {"memory_propose"})
        self.assertEqual(invoke("recall", "--scope", PROJECT, "--query", "桥接")["items"][0]["title"], "桥接中文")
        submitted = invoke("propose", "--stdin", data=dict(scope=PROJECT, operation="create", kind="fact",
                                                           request_id="桥接请求", title="桥接提案", body="待确认"))
        self.assertEqual(invoke("call", "memory_meta", "--json", compact({"scope": PROJECT}))["scopes"][0]["count"], 1)
        accepted = self.accept(submitted)
        self.assertEqual(invoke("timeline", "--mid", accepted["mid"])["items"][0]["vuid"], accepted["applied_vuid"])
        self.assertEqual(len(invoke("brief", "--scope", PROJECT)["items"]), 2)
        self.assertEqual(invoke("recall", "--scope", OTHER, status=2)["error"]["code"], "FORBIDDEN")

    def test_bridge_timeout_reaps_child_without_resubmitting(self):
        fake_entry = self.root / "合成阻塞入口.py"
        attempted = self.root / "attempted.txt"
        fake_entry.write_text(
            "import json,os,sys,time\n"
            "from pathlib import Path\n"
            "initial=json.loads(sys.stdin.readline())\n"
            "print(json.dumps(dict(jsonrpc='2.0', id=initial['id'], result={})), flush=True)\n"
            "sys.stdin.readline()\n"
            "call=json.loads(sys.stdin.readline())\n"
            "with Path(__file__).with_name('attempted.txt').open('a') as log:\n"
            "    print(os.getpid(), call['params']['name'], file=log)\n"
            "time.sleep(30)\n", encoding="utf-8")
        command = [PYTHON, *FLAGS, str(ROOT / "tools/mb_agent_bridge.py"), "--python-entry", str(fake_entry),
                   "--root", str(self.root), "--timeout", "3", "propose", "--json", "{}"]
        proc = subprocess.run(command, cwd=ROOT, env=environment(self.root), capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 2, (proc.stdout, proc.stderr))
        self.assertEqual(json.loads(proc.stdout)["error"]["code"], "TIMEOUT")
        line, = attempted.read_text("utf-8").splitlines()
        pid, method = line.split()
        self.assertEqual(method, "memory_propose")
        try:
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, int(pid))
        except OSError as exc:
            self.assertEqual(exc.winerror, 87)  # PID 已退出并回收。
        else:
            try:
                self.assertEqual(_winapi.WaitForSingleObject(handle, 3000), _winapi.WAIT_OBJECT_0)
            finally:
                _winapi.CloseHandle(handle)

    def test_bridge_reaps_grandchild_after_launcher_exits(self):
        launcher = self.root / "合成启动器.py"
        child_pid = self.root / "pipe-holder.pid"
        launcher.write_text(
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            "worker = subprocess.Popen([sys._base_executable, '-B', '-c', 'import time; time.sleep(30)'],\n"
            "                          stdin=sys.stdin.buffer, stdout=sys.stdout.buffer)\n"
            "Path(__file__).with_name('pipe-holder.pid').write_text(str(worker.pid))\n",
            encoding="utf-8")
        command = [PYTHON, *FLAGS, str(ROOT / "tools/mb_agent_bridge.py"), "--python-entry", str(launcher),
                   "--root", str(self.root), "--timeout", "3", "list-tools"]
        handle = None
        try:
            proc = subprocess.run(command, cwd=ROOT, env=environment(self.root), stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=15)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(json.loads(proc.stdout)["error"]["code"], "TIMEOUT")
            pid = int(child_pid.read_text("utf-8"))
            try:
                handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 0x1, False, pid)  # PROCESS_TERMINATE
            except OSError as exc:
                self.assertEqual(87, exc.winerror)
            else:
                self.assertEqual(_winapi.WAIT_OBJECT_0, _winapi.WaitForSingleObject(handle, 1000))
        finally:
            if handle is not None:
                try:
                    if _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_OBJECT_0:
                        _winapi.TerminateProcess(handle, 1)
                        _winapi.WaitForSingleObject(handle, 3000)
                finally:
                    _winapi.CloseHandle(handle)
