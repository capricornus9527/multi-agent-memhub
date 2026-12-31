"""V1.3.2 热更新回归单测：虚拟盘 st_nlink=0、web 可写标志、云盘文案与前端体验修复。"""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.request import HTTPCookieProcessor, build_opener

from memhub import catalog, cli, cloud, config, evidence, external_agent, portable, prompts, scope, updates, web
from memhub.models import HubError
from memhub.service import Service
from memhub.version import CHANNEL, VERSION
from tests.common import HubCase, isolated


def _fake_stat(real, *, nlink):
    return SimpleNamespace(
        st_mode=real.st_mode,
        st_ino=real.st_ino,
        st_dev=real.st_dev,
        st_nlink=nlink,
        st_size=real.st_size,
        st_mtime_ns=real.st_mtime_ns,
        st_file_attributes=getattr(real, "st_file_attributes", 0x80),
    )


@contextmanager
def _patch_file_nlink(target, nlink):
    target_key = os.path.normcase(os.path.normpath(str(Path(target).resolve())))
    orig_lstat = Path.lstat
    orig_stat = Path.stat
    orig_fstat = os.fstat
    real_target = orig_stat(Path(target))

    def _matches(path_obj):
        return os.path.normcase(os.path.normpath(str(path_obj))) == target_key

    def _wrap_lstat(self, *args, **kwargs):
        info = orig_lstat(self, *args, **kwargs)
        if _matches(self) and stat.S_ISREG(info.st_mode):
            return _fake_stat(info, nlink=nlink)
        return info

    def _wrap_stat(self, *args, **kwargs):
        info = orig_stat(self, *args, **kwargs)
        if _matches(self) and stat.S_ISREG(info.st_mode):
            return _fake_stat(info, nlink=nlink)
        return info

    def _wrap_fstat(fd):
        info = orig_fstat(fd)
        if os.path.samestat(info, real_target):
            return _fake_stat(info, nlink=nlink)
        return info

    with mock.patch.object(Path, "lstat", _wrap_lstat), \
         mock.patch.object(Path, "stat", _wrap_stat), \
         mock.patch("os.fstat", _wrap_fstat):
        yield


class V132HotfixTests(HubCase):
    def test_virtual_drive_st_nlink_zero_allowed_and_hardlink_blocked(self):
        sample = self.root / "virtual-drive-file.json"
        sample.write_text('{"ok": true}', encoding="utf-8")

        with _patch_file_nlink(sample, 0):
            self.assertEqual(config.checked_path(sample), sample)
            info = catalog.plain_file(sample)
            self.assertEqual(info.st_nlink, 0)
            with sample.open("rb") as stream:
                verified = catalog.verified_info(stream, info)
                self.assertEqual(verified.st_nlink, 0)

        with _patch_file_nlink(sample, 2):
            with self.assertRaises(HubError):
                config.checked_path(sample)
            with self.assertRaises(HubError):
                catalog.plain_file(sample)

    def test_verified_info_rejects_nlink_drop_from_one_to_zero(self):
        sample = self.root / "race.txt"
        sample.write_text("hello", encoding="utf-8")
        expected = catalog.plain_file(sample)
        self.assertEqual(expected.st_nlink, 1)

        with sample.open("rb") as stream:
            dropped = _fake_stat(os.fstat(stream.fileno()), nlink=0)
            with mock.patch("os.fstat", return_value=dropped):
                with self.assertRaises(HubError):
                    catalog.verified_info(stream, expected)

    def test_scope_config_accepts_nlink_zero_and_rejects_race_or_hardlink(self):
        project_dir = self.root.parent.parent / "virtual-proj"
        project_dir.mkdir(exist_ok=True)
        cfg = project_dir / ".memhub.json"
        cfg.write_text(json.dumps({"scope": "vdrive"}), encoding="utf-8")

        with _patch_file_nlink(cfg, 0):
            self.assertEqual(scope._config([project_dir]), ("vdrive", str(project_dir)))

        with _patch_file_nlink(cfg, 2):
            self.assertEqual(scope._config([project_dir]), (None, None))

        before = cfg.lstat()
        self.assertEqual(before.st_nlink, 1)
        orig_fstat = os.fstat

        def _drop_on_open(fd):
            info = orig_fstat(fd)
            if os.path.samestat(info, before):
                return _fake_stat(info, nlink=0)
            return info

        with mock.patch("os.fstat", _drop_on_open):
            self.assertEqual(scope._config([project_dir]), (None, None))

    def test_evidence_and_prompts_accept_nlink_zero_and_reject_hardlink(self):
        sandbox = self.root.parent.parent
        doc = sandbox / "notes.md"
        doc.write_text("line1\nline2\n", encoding="utf-8")

        digest = sha256(doc.read_bytes()).hexdigest()
        with _patch_file_nlink(doc, 0):
            self.assertEqual(evidence._file({"kind": "file", "ref": "notes.md", "digest": digest}, sandbox), evidence.MATCH)

        with _patch_file_nlink(doc, 2):
            self.assertEqual(evidence._file({"kind": "file", "ref": "notes.md", "digest": digest}, sandbox), evidence.INVALID_REFERENCE)

        host_dir = sandbox / "host-vdrive"
        host_dir.mkdir(exist_ok=True)
        agents = host_dir / "AGENTS.md"
        agents.write_text("# rules\n", encoding="utf-8")
        scanner = prompts._HostScan(host_dir, prompts.HostLayout("codex", "AGENTS.md", None, None), [], None)
        with _patch_file_nlink(agents, 0):
            self.assertIsNotNone(scanner.file(agents, markdown=True))
        with _patch_file_nlink(agents, 2):
            self.assertIsNone(scanner.file(agents, markdown=True))

        layouts = {"codex": prompts.HostLayout("codex", "AGENTS.md", None, None)}
        with _patch_file_nlink(agents, 0):
            plan, _ = portable._collect({"codex": host_dir}, layouts)
            self.assertEqual([f["path"] for f in plan["files"]], ["codex/AGENTS.md"])
            self.assertEqual(plan["skipped"], [])
        with _patch_file_nlink(agents, 2):
            plan, _ = portable._collect({"codex": host_dir}, layouts)
            self.assertEqual(plan["files"], [])
            self.assertTrue(any(item["reason"] == "not_plain_file" for item in plan["skipped"]))

    def test_cloud_message_universal_and_overview_reports_writable(self):
        self.assertNotIn("Google Drive", cloud.MESSAGE)
        self.assertIn("网盘客户端", cloud.MESSAGE)

        def _fetch_overview(hub):
            with web.make_server(hub, 0) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    opener = build_opener(HTTPCookieProcessor())
                    opener.open(server.url, timeout=5).read()
                    base = server.url.split("?")[0]
                    return json.loads(opener.open(base + "api/overview", timeout=5).read().decode("utf-8"))
                finally:
                    server.shutdown()
                    thread.join(timeout=5)

        self.assertTrue(_fetch_overview(self.hub)["data"]["writable"])
        readonly_hub = Service(self.root, initialize=False)
        self.assertFalse(readonly_hub._writable)
        self.assertFalse(_fetch_overview(readonly_hub)["data"]["writable"])

    def test_cli_web_on_initialized_db_is_writable_without_auto_initializing_blank(self):
        captured = {}

        def _fake_serve(hub, port, **options):
            captured["writable"] = hub._writable
            captured["db_exists"] = hub.db.path.exists()
            return {"ok": True}

        with mock.patch.dict(os.environ, {"MEMHUB_TEST_ROOT": str(self.root)}), \
             mock.patch("memhub.web.serve", side_effect=_fake_serve):
            cli.main(["--isolated", "--root", str(self.root), "web", "--no-pet", "--port", "0"])
        self.assertTrue(captured["writable"])
        self.assertTrue(captured["db_exists"])

        with isolated() as blank:
            captured.clear()
            with mock.patch.dict(os.environ, {"MEMHUB_TEST_ROOT": blank}), \
                 mock.patch("memhub.web.serve", side_effect=_fake_serve):
                cli.main(["--isolated", "--root", blank, "web", "--no-pet", "--port", "0"])
            self.assertTrue(captured["writable"])
            self.assertFalse(captured["db_exists"])

    def test_current_version_and_previous_release_notes(self):
        self.assertEqual(updates.CURRENT, VERSION)
        self.assertEqual(CHANNEL, "stable")
        notes = updates._current_notes(SimpleNamespace(install_root=config.ROOT), {})
        self.assertIn(f"{VERSION.upper()} 更新亮点", notes)
        self.assertIn("Schema v6", notes)
        self.assertNotIn("官方可选组件", notes)
        with mock.patch.object(updates, "CURRENT", "v1.4.4"):
            notes = updates._current_notes(SimpleNamespace(install_root=config.ROOT), {})
        self.assertIn("V1.4.4 更新亮点", notes)
        self.assertIn("官方可选组件", notes)
        self.assertIn("实用工具 → AI 娘办公区", notes)
        self.assertNotIn("64 MiB", notes)
        with mock.patch.object(updates, "CURRENT", "v1.4.3"):
            previous = updates._current_notes(SimpleNamespace(install_root=config.ROOT), {})
        self.assertIn("64 MiB", previous)
        self.assertIn("Schema v5", notes)
        with mock.patch.object(updates, "CURRENT", "v1.3.2"):
            previous = updates._current_notes(SimpleNamespace(install_root=config.ROOT), {})
        self.assertIn("st_nlink=0", previous)
        self.assertIn("3 步快速上手引导卡", previous)

    def test_frontend_assets_v132_hotfix_markers(self):
        assets = Path(__file__).resolve().parents[1] / "memhub" / "web_assets"
        html = (assets / "index.html").read_text(encoding="utf-8")
        js = (assets / "app.js").read_text(encoding="utf-8")
        css = (assets / "app.css").read_text(encoding="utf-8")

        for marker in ('id="onboardingGuide"', 'id="readonlyBanner"', 'id="encryptedBackupCard"',
                       'id="sidebarStatusBtn"', 'id="qaAdvancedBox"', '开发者人工核对表'):
            self.assertIn(marker, html)
        self.assertIn("c.last_push.time", js)
        self.assertNotIn("上次已写入 · 包体摘要未核验", js)
        self.assertIn("updateSidebarHealth", js)
        self.assertIn("dot.classList.add('online')", js)
        self.assertIn("标准推荐（每天）", js)
        self.assertIn(".dot.warn", css)
        self.assertIn(".onboarding-card", css)

    def test_propose_only_auto_revise_and_withdraw_with_archive_do_not_report_target_changed(self):
        # 复现真实 Dot 远程 MCP (--propose-only) 场景：存在 archive.sqlite3 且 hub._writable=False。
        self.hub.archive.initialize()
        external_agent.save_agent(self.hub, "dot", dict(
            enabled=True,
            allowed_scopes=["LLMBook"],
            capabilities={"read": True, "propose": True},
            approval_mode="auto_low_risk",
        ))
        created = self.hub.record(
            scope="LLMBook", kind="fact", title="学习进度", body="已完成第一章",
            visibility="shareable", actor="human",
        )
        with self.hub.db.read_strict() as conn:
            row = conn.execute("SELECT * FROM memory WHERE mid=?", (created["mid"],)).fetchone()
            from memhub.models import meta_revision
            meta = meta_revision(row)

        propose_hub = Service(self.root, initialize=False)
        self.assertFalse(propose_hub._writable)
        _ = propose_hub.archive  # 预热缓存 _conversation_archive，验证不会持有只读 hub 引用

        receipt = external_agent.submit_proposal(
            propose_hub, "dot",
            scope="LLMBook",
            operation="revise",
            request_id="dot-revise-1",
            mid=created["mid"],
            expected_vuid=created["vuid"],
            expected_meta=meta,
            title="学习进度",
            body="已完成第二章",
            reason="Dot 自动更新进度",
        )
        self.assertEqual(receipt["status"], "auto_applied")
        self.assertIsNone(receipt.get("code"))
        self.assertIsNotNone(receipt.get("applied_vuid"))
        self.assertNotEqual(receipt["applied_vuid"], created["vuid"])
        self.assertEqual(external_agent.list_proposals(self.hub), [])

        # 验证归档副库已正确写入旧版本纠错墓碑
        with self.hub.archive._read() as db:
            stones = db.execute("SELECT reason FROM tombstones WHERE target_key IN (?, ?)",
                                (created["mid"], created["vuid"])).fetchall()
            self.assertTrue(stones)

        # 验证低风险 withdraw 同样正常 auto_applied
        with self.hub.db.read_strict() as conn:
            row2 = conn.execute("SELECT * FROM memory WHERE mid=?", (created["mid"],)).fetchone()
            meta2 = meta_revision(row2)
        withdraw_receipt = external_agent.submit_proposal(
            propose_hub, "dot",
            scope="LLMBook",
            operation="withdraw",
            request_id="dot-withdraw-1",
            mid=created["mid"],
            expected_vuid=receipt["applied_vuid"],
            expected_meta=meta2,
            reason="过时进度归档",
        )
        self.assertEqual(withdraw_receipt["status"], "auto_applied")
        self.assertEqual(external_agent.list_proposals(self.hub), [])

    def test_accept_proposal_heals_stale_target_changed_card_already_committed(self):
        # 模拟旧版 v1.3.1 留下的错位卡片：主库已通过 ext-auto-<id> 提交，但提案盒被降级为 conflict/TARGET_CHANGED。
        self.hub.archive.initialize()
        external_agent.save_agent(self.hub, "dot", dict(
            enabled=True,
            allowed_scopes=["LLMBook"],
            capabilities={"read": True, "propose": True},
            approval_mode="auto_low_risk",
        ))
        created = self.hub.record(
            scope="LLMBook", kind="fact", title="旧版残留测试", body="旧正文",
            visibility="shareable", actor="human",
        )
        with self.hub.db.read_strict() as conn:
            row = conn.execute("SELECT * FROM memory WHERE mid=?", (created["mid"],)).fetchone()
            from memhub.models import meta_revision
            meta = meta_revision(row)

        # 手动构造“主库已提交但提案盒留成 TARGET_CHANGED 冲突卡”的状态
        propose_hub = Service(self.root, initialize=False)
        receipt = external_agent.submit_proposal(
            propose_hub, "dot",
            scope="LLMBook", operation="revise", request_id="stale-card-1",
            mid=created["mid"], expected_vuid=created["vuid"], expected_meta=meta,
            title="旧版残留测试", body="新正文",
        )
        self.assertEqual(receipt["status"], "auto_applied")
        proposal_id = receipt["proposal_id"]

        # 将提案盒人工回退模拟旧版错位：恢复卡片为 conflict/TARGET_CHANGED 且 ledger 为 queued
        from memhub.coordination import save_state
        path = external_agent._path(self.hub, "proposals")
        box = external_agent._box(self.hub)
        recent = box["recent"].pop(0)
        box["proposals"].append(dict(
            id=proposal_id, type="external_proposal_v1", time=recent["time"],
            scope="LLMBook", operation="revise", title="旧版残留测试", source=recent["source"],
            request_id="stale-card-1", payload={"scope": "LLMBook", "operation": "revise", "request_id": "stale-card-1",
                                                "mid": created["mid"], "expected_vuid": created["vuid"],
                                                "expected_meta": meta, "title": "旧版残留测试", "body": "新正文"},
            payload_digest=box["ledger"]["dot:stale-card-1"]["payload_digest"],
            target={"mid": created["mid"], "expected_vuid": created["vuid"], "expected_meta": meta,
                    "current_title": "旧版残留测试", "current_body": "旧正文"},
            checks={"duplicate": False, "duplicate_mids": [], "slot_occupied": False, "private_conflict": False},
            state="conflict", conflict_reason="目标或原授权已变化，请在本机核对",
            review_codes=["TARGET_CHANGED"], credentials_redacted=False, proposal_rev=1,
            reviewed=False, review_note="",
        ))
        box["ledger"]["dot:stale-card-1"]["status"] = "queued"
        box["ledger"]["dot:stale-card-1"]["code"] = "TARGET_CHANGED"
        box["ledger"]["dot:stale-card-1"]["applied_vuid"] = None
        save_state(path, box)

        healed = external_agent.accept_proposal(self.hub, proposal_id, proposal_rev=1)
        self.assertEqual(healed["status"], "auto_applied")
        self.assertEqual(healed["applied_vuid"], receipt["applied_vuid"])
        self.assertEqual(external_agent.list_proposals(self.hub), [])




if __name__ == "__main__":
    unittest.main()
