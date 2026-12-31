"""V1.3.1 批次 1 的隔离入口回归。"""

import codecs
from dataclasses import replace
import json
import os
import shutil
from pathlib import Path
import subprocess
import uuid
from unittest.mock import patch

from memhub import external_agent as external, platforms, prompts, rules_writer, steward
from memhub.cli import main
from memhub.config import runtime
from memhub.coordination import journal_path, key, read_state, save_state
from memhub.installation import layout_path, read_layout
from memhub.models import HubError, compact
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment
from tests.test_mcp import PipePeer, frame


PROJECT = "批次一样例"
OUTSIDE = "未授权样例"
DOT = "dot"


class ProposalTests(HubCase):
    def setUp(self):
        super().setUp()
        self.enable()

    def enable(self, agent=DOT, *, scopes=(PROJECT,), **patch):
        return external.save_agent(self.hub, agent, dict(enabled=True, allowed_scopes=list(scopes)) | patch)

    def propose(self, request_id, *, scope=PROJECT, agent=DOT, operation="create", **fields):
        defaults = dict(kind="fact", title="合成标题", body="合成正文") if operation == "create" else {}
        return external.submit_proposal(self.hub, agent, scope=scope, request_id=request_id,
                                        operation=operation, **(defaults | fields))

    def edit(self, request_id, row, *, operation="revise", **fields):
        return self.propose(request_id, scope=row["scope"], operation=operation, mid=row["mid"],
                            expected_vuid=row["vuid"], expected_meta=row["meta_revision"], **fields)

    def current(self, result):
        return self.hub.timeline(mid=result["mid"], limit=1)["items"][0]

    def record(self, title, body="合成正文", *, scope=PROJECT, **fields):
        return self.current(self.hub.record(scope, "fact", title, body, force=True, sync=False, **fields))

    def test_duplicate_cleanup_preserves_card_blocked_by_core_slot(self):
        self.record("独立核心规则", "本机授权规则", slot="occupied", constraint_level="core")
        ordinary = self.record("Windows 编译缓存说明", "编译工具读取缓存标识符，冷启动需要重建索引。")
        queued = self.propose("cross conflict", slot="occupied", title=ordinary["title"], body=ordinary["body"])
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(self.edit("ordinary edit", ordinary, body="当前编译已完成")["status"], "auto_applied")
        self.assertIn(queued["proposal_id"], [card["id"] for card in external.list_proposals(self.hub)])

    def test_revise_cannot_duplicate_another_record(self):
        target = self.record("目标条目", "初始正文")
        other = self.record("Windows 编译缓存说明", "编译工具读取缓存标识符，冷启动需要重建索引。")
        result = self.edit("becomes duplicate", target, title=other["title"], body=other["body"])
        self.assertEqual((result["status"], result["code"]), ("queued", "NEAR_DUPLICATE"))
        self.assertEqual(self.current(target)["vuid"], target["vuid"])

    def test_default_legacy_registry_and_auto_create_revise_withdraw_undo(self):
        path = self.root / "data/steward/external_agents.json"
        legacy = read_state(path)
        # 构造真正的旧注册表。新版缺失审批字段应按配置损坏拒绝。
        agent = legacy["agents"][DOT]
        self.assertEqual(agent.pop("approval_mode"), "auto_low_risk")
        agent["enabled"] = agent.pop("policy_enabled")
        for field in ("policy_version", "auth_generation", "ideas", "project_policies", "idea_grants"):
            del agent[field]
        save_state(path, legacy)
        self.assertEqual(external.get_agent(self.hub, DOT)["approval_mode"], "auto_low_risk")
        with self.assertRaisesRegex(HubError, "approval_mode"):
            self.enable(approval_mode=None)

        created = self.propose("create")
        row = self.current(created)
        self.assertEqual((created["status"], created["vuid"]), ("auto_applied", row["vuid"]))
        self.assertEqual((row["visibility"], row["constraint_level"], row["pinned"]), ("shareable", "none", 0))
        self.assertEqual(self.propose("create"), created)
        self.assertTrue(external.undo_proposal(self.hub, created["proposal_id"])["undone"])
        self.assertTrue(self.current(created)["archived_at"])

        original = self.record("供修订的内容", "原始正文")
        revision = self.edit("revise", original, body="修改正文")
        current = self.current(original)
        recent = external.list_recent(self.hub)[0]
        self.assertEqual((recent["before_vuid"], recent["after_vuid"], recent["after_meta"]),
                         (original["vuid"], revision["vuid"], current["meta_revision"]))
        self.assertEqual(current["body"], "修改正文")
        external.undo_proposal(self.hub, revision["proposal_id"])
        self.assertEqual(self.current(original)["body"], "原始正文")
        withdrawn = self.edit("withdraw", self.current(original), operation="withdraw")
        self.assertEqual(withdrawn["status"], "auto_applied")
        self.assertTrue(self.current(original)["archived_at"])
        external.undo_proposal(self.hub, withdrawn["proposal_id"])
        self.assertIsNone(self.current(original)["archived_at"])
        self.assertEqual(external.list_proposals(self.hub), [])

    def test_high_risk_keeps_protection_visibility_and_conflicts(self):
        for label, fields in (("core", {"constraint_level": "core"}),
                              ("redline", {"constraint_level": "redline"}), ("pinned", {})):
            with self.subTest(label=label):
                row = self.record(label, **fields)
                if label == "pinned":
                    # 兼容早期导入中可能独立存在的 pinned 标志。
                    with self.hub.db.write() as conn:
                        conn.execute("UPDATE memory SET pinned=1 WHERE mid=?", (row["mid"],))
                    row = self.current(row)
                for op, changes in (("revise", {"body": "修订"}), ("withdraw", {})):
                    queued = self.edit(f"{label}-{op}", row, operation=op, **changes)
                    self.assertEqual((queued["status"], queued["code"]), ("queued", "PROTECTED_TARGET"))
                self.assertEqual(self.current(row)["vuid"], row["vuid"])

        occupied = self.record("占槽条目", slot="唯一槽位")
        slot = self.propose("slot", slot=occupied["slot"])
        self.assertEqual(slot["code"], "SLOT_CONFLICT")
        credential = self.propose("sensitive", body="api_key=synthetic-placeholder-only")
        self.assertEqual(credential["code"], "SENSITIVE_CONTENT")
        self.assertNotIn("synthetic-placeholder-only", (self.root / "data/steward/external_proposals.json").read_text("utf-8"))
        with self.assertRaisesRegex(HubError, "凭据已脱敏"):
            external.accept_proposal(self.hub, credential["proposal_id"], proposal_rev=1)

        private = self.record("私有锚点", visibility="private")
        archived = self.record("归档锚点")
        self.hub.archive_memory(archived["mid"], archived=True, expected_vuid=archived["vuid"], sync=False)
        for row in (private, archived):
            with self.subTest(target=row["title"]):
                with self.assertRaises(HubError) as failure:
                    self.edit("unavailable", row, body="修订")
                self.assertEqual(failure.exception.code, "FORBIDDEN")
        self.hub.archive_project(PROJECT)
        with self.assertRaises(HubError) as failure:
            self.propose("archived scope")
        self.assertEqual(failure.exception.code, "FORBIDDEN")

    def test_reproposal_clears_only_obsolete_ordinary_cards(self):
        row = self.record("Windows 编译缓存冷启动说明", "编译工具读取缓存标识符，冷启动需要重建索引。", slot="编译")
        dup = self.propose("duplicate", title=row["title"], body=row["body"], slot=row["slot"])
        self.assertEqual((dup["status"], dup["code"]), ("queued", "SLOT_CONFLICT"))
        near = self.propose("near only", title=row["title"], body=row["body"])
        self.assertEqual((near["status"], near["code"]), ("queued", "NEAR_DUPLICATE"))
        latest = self.hub.supersede(row["mid"], expected_vuid=row["vuid"], body="本地已修订", sync=False)
        stale = self.edit("stale", row, body="迟到正文")
        self.assertEqual((stale["status"], stale["code"]), ("queued", "VERSION_CONFLICT"))
        current = self.current(latest)
        bad_meta = self.edit("metadata stale", dict(current, meta_revision="0" * 64), body="旧元数据")
        self.assertEqual(bad_meta["code"], "VERSION_CONFLICT")
        unrelated = self.propose("only-slot", slot=row["slot"], body="完全不同的说明")
        self.assertEqual(unrelated["code"], "SLOT_CONFLICT")
        for refile_manual in (False, True):
            with self.subTest(manual=refile_manual):
                self.enable(approval_mode="manual_all" if refile_manual else "auto_low_risk")
                outcome = self.edit(f"fresh-{refile_manual}", self.current(row), body=f"合规修订 {refile_manual}")
                if refile_manual:
                    self.assertEqual(outcome["code"], "MANUAL_ALL")
                    outcome = external.accept_proposal(self.hub, outcome["proposal_id"], proposal_rev=1)
                self.assertEqual(outcome["status"], "accepted" if refile_manual else "auto_applied")
                self.assertEqual([c["id"] for c in external.list_proposals(self.hub)], [unrelated["proposal_id"]])
                box = read_state(self.root / "data/steward/external_proposals.json")
                self.assertEqual([box["ledger"][f"dot:{req}"]["status"]
                                  for req in ("duplicate", "near only", "stale", "metadata stale")], ["auto_resolved"] * 4)
                if not refile_manual:
                    again = self.edit("new stale", current, body="又迟到")
                    self.assertEqual(again["code"], "VERSION_CONFLICT")
                else:
                    self.assertEqual(box["ledger"]["dot:new stale"]["status"], "auto_resolved")

    def test_auto_recovery_conflict_during_refine_discards_stale_note(self):
        row = self.record("待恢复修订", "保留原文")
        with patch.object(external, "_accept_write", side_effect=OSError("提交前中断")), self.assertRaises(OSError):
            self.edit("resume", row, body="待审核修订")
        card, = external.list_proposals(self.hub)
        self.assertEqual((card["state"], card["proposal_rev"]), ("queued", 1))

        def resume_during_review(hub, prompt, **options):
            hub.set_pinned(row["mid"], True)
            receipt = self.edit("resume", row, body="待审核修订")
            self.assertEqual(receipt["code"], "VERSION_CONFLICT")
            return "过期复核建议"

        with self.assertRaisesRegex(HubError, "不可精核") as blocked:
            external.refine_proposal(self.hub, card["id"], executor=resume_during_review)
        self.assertEqual(blocked.exception.code, "VERSION_CONFLICT")
        current, = external.list_proposals(self.hub)
        self.assertEqual((current["state"], current["proposal_rev"]), ("conflict", 2))
        self.assertEqual((current["reviewed"], current["review_note"]), (False, ""))
        self.assertEqual(self.current(row)["body"], "保留原文")

    def test_transaction_rechecks_slot_protection_and_recovers_after_commit(self):
        row = self.record("稍后会升为核心")
        write = external._accept_write

        def promote_before_transaction(*args, **kwargs):
            self.hub.set_pinned(row["mid"], True)
            return write(*args, **kwargs)

        with patch.object(external, "_accept_write", side_effect=promote_before_transaction):
            risk = self.edit("became protected", row, body="不应入库")
        self.assertEqual(risk["code"], "VERSION_CONFLICT")
        self.assertEqual(self.current(row)["body"], row["body"])

        def take_slot(*args, **kwargs):
            self.record("先占用槽位", slot="race")
            return write(*args, **kwargs)

        with patch.object(external, "_accept_write", side_effect=take_slot):
            self.assertEqual(self.propose("slot race", slot="race")["code"], "SLOT_CONFLICT")

        def interrupt_recent(path, box):
            if box["recent"]:
                raise OSError("合成提交后中断")
            save_state(path, box)

        with patch.object(external, "save_state", side_effect=interrupt_recent), self.assertRaises(OSError):
            self.propose("retry", slot="recover")
        retry = self.propose("retry", slot="recover")
        self.assertEqual(retry["status"], "auto_applied")
        self.assertEqual(self.propose("retry", slot="recover"), retry)
        self.assertEqual(len(external.list_recent(self.hub)), 1)
        self.assertTrue(external.undo_proposal(self.hub, retry["proposal_id"])["undone"])

    def test_chat_reminders_dedup_across_external_reads_and_keep_local_reviews(self):
        outside_agent = "outside_agent"
        self.enable(outside_agent, scopes=(OUTSIDE,))
        core = self.record("本机敏感标题 Q:/synthetic/secret.txt", constraint_level="core")
        visible = self.edit("visible", core, body="提案私密细节 Q:/synthetic/b.txt")
        hidden = self.record("已收回项目内分享", constraint_level="core")
        hidden_card = self.edit("hidden", hidden, body="编辑私有项")
        self.hub.set_visibility(hidden["mid"], "private")
        outside = self.propose("outside", scope=OUTSIDE, agent=outside_agent, body="Q:/synthetic/outside.txt")
        host = self.root.parent / "rules-host"
        host.mkdir()
        (host / "AGENTS.md").write_text("<!-- MEMOBRIDGE:SHARED:START -->\n旧规则\n<!-- MEMOBRIDGE:SHARED:END -->\n", "utf-8")
        prompts.set_host_root(self.hub.runtime, "codex", host)
        rule = rules_writer.propose_or_apply(self.hub, host_id="codex", content="待确认规则", reason="测试", change="redline")
        local_state = self.root / "data/steward.json"
        steward.run(self.hub, "configure", host="codex", scopes=[PROJECT], confirm=True)
        saved = read_state(local_state)
        saved["patrol"]["proposals"] = [dict(id="local-review", mid=core["mid"], choice=dict(action="edit"))]
        save_state(local_state, saved)

        meta = external.external_meta(self.hub, DOT, session_id="external-chat")
        self.assertEqual([i["proposal_id"] for i in meta["pending_attention"]], [visible["proposal_id"]])
        encoded = compact(meta)
        for secret in ("synthetic", "私密细节", OUTSIDE, outside["proposal_id"], hidden_card["proposal_id"], str(host)):
            self.assertNotIn(secret, encoded)
        self.assertFalse(external.external_brief(self.hub, DOT, scope=PROJECT,
                                                session_id="external-chat").get("pending_attention"))
        self.assertEqual(external.external_brief(self.hub, DOT, scope=PROJECT,
                                                 session_id="other-chat")["pending_attention"][0]["proposal_id"],
                         visible["proposal_id"])
        local = self.hub.meta(scope=PROJECT, detail="compact", session_id="local-chat")["pending_changes"]
        self.assertEqual({i["proposal_id"] for i in local},
                         {visible["proposal_id"], hidden_card["proposal_id"], rule["op_id"], "local-review"})
        self.assertEqual(self.hub.meta(scope=PROJECT, detail="compact", session_id="local-chat")["pending_changes"], [])

    def test_real_mcp_trusted_resolution_and_external_denial(self):
        self.enable(approval_mode="manual_all")
        first = self.propose("accept here")
        second = self.propose("ignore here", title="第二份提案")
        peer = PipePeer(self, "trusted", agent="antigravity")
        self.assertIn("memory_resolve_proposal", peer.initialize())
        operation = "memory_resolve_proposal"
        for agent in ("user", "dsh"):
            untrusted = PipePeer(self, agent, agent=agent)
            self.assertNotIn(operation, untrusted.initialize())
            untrusted.rejected(3, operation, dict(action="list"), "UNKNOWN_TOOL")
        codex = PipePeer(self, "codex", agent="codex")
        self.assertIn(operation, codex.initialize())
        self.assertEqual(len(codex.call(3, operation, action="list")["proposals"]), 2)
        for offset, action in enumerate(("accept", "ignore"), 10):
            target = dict(action=action, proposal_id=first["proposal_id"])
            codex.rejected(offset, operation, target)
            codex.rejected(offset + 10, operation, dict(target, proposal_rev=2), "VERSION_CONFLICT")
        self.assertEqual([c["id"] for c in peer.call(3, operation, action="list")["proposals"]],
                         [first["proposal_id"], second["proposal_id"]])
        peer.rejected(4, operation, dict(action="accept", proposal_id=first["proposal_id"], proposal_rev=2), "VERSION_CONFLICT")
        self.assertEqual(peer.call(5, operation, action="accept", proposal_id=first["proposal_id"], proposal_rev=1)["status"], "accepted")
        args = [*FLAGS, str(ENTRY), "--root", str(self.root), "mcp", "--agent", DOT, "--propose-only"]
        with patch("tests.test_mcp.arguments", return_value=args):
            remote = PipePeer(self, "restricted")
        remote.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                          clientInfo=dict(name="isolated-dot", version="1")))
        remote.receive(1)
        remote.send(frame("notifications/initialized") + frame("tools/list", 2))
        self.assertNotIn(operation, [tool["name"] for tool in remote.receive(2)["tools"]])
        remote.rejected(3, operation, dict(action="ignore", proposal_id=second["proposal_id"]), "UNKNOWN_TOOL")
        self.assertEqual(peer.call(6, operation, action="ignore", proposal_id=second["proposal_id"], proposal_rev=1)["status"], "ignored")


class DotAndDshTests(HubCase):
    def test_installed_wrapper_resolves_upgraded_active_version(self):
        install = self.root.parent / "安装 & 目录 %测试%"
        old = install / "versions/v1.3.0"
        new = install / "versions/v1.3.1"
        for version in (old, new):
            (version / "runtime").mkdir(parents=True)
            (version / "tools").mkdir()
            (version / "MANIFEST.json").write_text("{}", "utf-8")
            (version / "MemoBridgeWindow.exe").touch()
            shutil.copyfile(PYTHON, version / "runtime/python.exe")
            shutil.copyfile(PYTHON.parent.parent / "pyvenv.cfg", version / "runtime/pyvenv.cfg")
            (version / "tools/mb_agent_bridge.py").write_text(
                "import json, sys\nfrom pathlib import Path\n"
                "print(json.dumps([Path(__file__).parents[1].name, *sys.argv[1:]]))\n", "utf-8")
        binary = install / "MemoBridgeMcp.exe"
        binary.touch()
        custom = self.root.parent / "custom"
        self.hub.runtime = replace(self.hub.runtime, install_root=old, local_app_data=custom)
        pointer = install / "active.json"
        save_state(pointer, {"active": old.name})
        wrapper = external.write_dot_wrapper(self.hub)
        env = environment(self.root)

        def invoke(version):
            proc = subprocess.run([env["COMSPEC"], "/d", "/c", wrapper.name, "list-tools"], cwd=self.root,
                                  env=env, capture_output=True, timeout=25)
            self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
            self.assertEqual(json.loads(proc.stdout), [version.name, "--mcp-exe", str(binary), "--root", str(self.root),
                                                      "--local-app-data", str(custom), "list-tools"])

        invoke(old)
        save_state(pointer, {"active": new.name})
        self.assertEqual(old.resolve().parent, (install / "versions").resolve())
        shutil.rmtree(old)  # 仅移除本用例创建的旧版本目录。
        invoke(new)

    def test_dot_bridge_and_wrapper_find_custom_receipt_from_another_directory(self):
        custom = self.root.parent / "本机应用 & 数据 %目录%"
        paths = runtime(self.root, isolated=True, local_app_data=custom)
        external.save_agent(self.hub, DOT, {"enabled": True, "allowed_scopes": [PROJECT]})
        layout = read_layout(self.root)
        batch, source = str(uuid.uuid4()), key(self.hub.runtime.install_root)
        save_state(layout_path(self.root), dict(layout, batch=batch, migrated_from=source))
        # 模拟历史自定义 --local-app-data 协调区中的迁移回执，验证兼读路径与桥接传参。
        receipt = paths.control_root / journal_path(paths).name
        receipt.parent.mkdir(parents=True)
        save_state(receipt, dict(batch=batch, dataset=layout["dataset"], source=source, target=key(self.root),
                                 original="fixture", verified="fixture", phase="active"))
        with patch("memhub.web.serve", return_value=None) as serve:
            self.assertEqual(main(["--root", str(self.root), "web", "--local-app-data", str(custom), "--no-pet"]), 0)
            self.assertEqual(serve.call_args.args[0].runtime.control_root, receipt.parent)
        cli = [PYTHON, *FLAGS, ENTRY, "--root", self.root, "--isolated", "mcp", "--agent", DOT, "--propose-only"]
        env = environment(self.root)
        missing = subprocess.run(cli, cwd=self.root, env=env, input=b"", capture_output=True, timeout=20)
        self.assertEqual(json.loads(missing.stderr)["error"]["code"], "RECOVERY_REQUIRED")
        escaped = subprocess.run([*cli, "--local-app-data", env["LOCALAPPDATA"]], cwd=self.root, env=env,
                                 input=b"", capture_output=True, timeout=20)
        self.assertEqual(json.loads(escaped.stderr)["error"]["code"], "INVALID_ARGUMENT")
        probe = self.root / "bridge_probe.py"
        environment_log = self.root / "bridge_env.json"
        probe.write_text("import json, os, runpy, sys\nfrom pathlib import Path\n"
                         f"Path({str(environment_log)!r}).write_text(json.dumps(os.environ['LOCALAPPDATA']), 'utf-8')\n"
                         f"sys.path.insert(0, {str(ROOT)!r})\nrunpy.run_path({str(ENTRY)!r}, run_name='__main__')\n", "utf-8")
        bridge = [PYTHON, *FLAGS, ROOT / "tools/mb_agent_bridge.py", "--python-entry", probe,
                  "--root", self.root, "--local-app-data", custom]
        payload = dict(scope=PROJECT, operation="create", request_id="real stdio", kind="fact",
                       title="真实隔离自动入库", body="桥接正文")
        proc = subprocess.run([*bridge, "propose", "--stdin"], cwd=self.root, env=env,
                              input=compact(payload).encode(), capture_output=True, timeout=25)
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        applied = json.loads(proc.stdout)
        self.assertEqual(json.loads(environment_log.read_text("utf-8")), str(custom))
        self.assertEqual(applied["status"], "auto_applied")
        self.assertEqual(self.hub.timeline(mid=applied["mid"], limit=1)["items"][0]["vuid"], applied["vuid"])
        pending = external.submit_proposal(self.hub, DOT, scope=PROJECT, operation="create", request_id="dot alert",
                                           kind="fact", title="需审核的路径", body="Q:/synthetic/review-only.txt")
        for operation in ("meta", "brief"):
            read = subprocess.run([*bridge, operation, "--scope", PROJECT, "--session-id", "same-dot-chat"],
                                  cwd=self.root, env=env, capture_output=True, timeout=25)
            self.assertEqual(read.returncode, 0, (read.stdout, read.stderr))
            expected = [pending["proposal_id"]] if operation == "meta" else []
            self.assertEqual([i["proposal_id"] for i in json.loads(read.stdout).get("pending_attention", [])], expected)
        configured = type(self.hub)(paths, initialize=False)
        self.assertIn(custom.as_posix(), external.build_access_prompt(configured, DOT)["command"])
        folder = self.root.parent / "wrapper"
        wrapper = external.write_dot_wrapper(configured, target_dir=folder)
        self.assertEqual(wrapper.name, "dot-memobridge.cmd")
        proc = subprocess.run([env["COMSPEC"], "/d", "/c", wrapper.name, "list-tools"], cwd=folder, env=env,
                              capture_output=True, timeout=25)
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertIn("memory_propose", [t["name"] for t in json.loads(proc.stdout)["tools"]])

    def test_dsh_rules_bom_newlines_and_skill_baseline(self):
        dsh = self.root.parent / "dsh"
        dsh.mkdir()
        with patch.dict(os.environ, DSH_HOME=str(dsh)), patch.object(Path, "home", return_value=self.root.parent):
            self.assertEqual(list(platforms._discovery_paths("dsh")), [dsh, self.root.parent / ".dsh"])
        raw = codecs.BOM_UTF8 + "# 用户规则\r\n\r\n## 宿主专属\r\n保留原文".encode("utf-8")
        file = dsh / "AGENTS.md"
        file.write_bytes(raw)
        prompts.set_host_root(self.hub.runtime, "dsh", dsh)
        snapshot = steward.groups(self.hub)["builtin"]["live_brief_sync"]["host_roots_snapshot"]
        steward.configure_groups(self.hub, builtin={"live_brief_sync": dict(enabled=True, hosts=["dsh"],
                                                                           tier="standard", host_roots_snapshot=snapshot)})
        self.assertEqual(self.hub.steward_tick()["live_brief_sync"], {"dsh": "applied"})
        updated = file.read_bytes()
        self.assertTrue(updated.startswith(codecs.BOM_UTF8 + b"<!-- MEMOBRIDGE:L0:START -->\r\n"))
        self.assertTrue(updated.endswith(raw[len(codecs.BOM_UTF8):]))
        self.assertNotIn(b"\n", updated.replace(b"\r\n", b""))
        self.assertEqual(self.hub.steward_tick()["live_brief_sync"], {"dsh": "unchanged"})
        self.assertFalse((dsh / "skills").exists())
        for host in ("codex", "antigravity"):
            folder = self.root.parent / host
            skill = folder / "skills/check/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("# Shared Skill\n", "utf-8")
            prompts.set_host_root(self.hub.runtime, host, folder)
        report = prompts.check_prompts(self.hub.runtime, export=False)
        self.assertIn("skills/check", report["advanced"])
        self.assertNotIn("dsh", report["assets"]["skills/check"]["hosts"])
        self.assertIn("dsh", report["assets"]["global_rules"]["hosts"])
        entry, = rules_writer.journal(self.hub)
        self.assertEqual(rules_writer.undo(self.hub, entry["op_id"])["status"], "applied")
        self.assertEqual(file.read_bytes(), raw)
        shared = b"<!-- MEMOBRIDGE:SHARED:START -->\r\nold\r\n<!-- MEMOBRIDGE:SHARED:END -->\r\n\r\n"
        file.write_bytes(codecs.BOM_UTF8 + shared + raw[len(codecs.BOM_UTF8):])
        change = rules_writer.propose_or_apply(self.hub, host_id="dsh", change="explicit", reason="测试写入",
                                               content="新增示例规则")
        self.assertEqual(change["status"], "applied")
        self.assertIn("新增示例规则\r\n".encode(), file.read_bytes())
        self.assertTrue(file.read_bytes().endswith(raw[len(codecs.BOM_UTF8):]))
