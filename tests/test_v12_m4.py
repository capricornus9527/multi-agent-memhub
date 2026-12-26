"""M4 跨模块验收。所有云盘、设备与宿主都是当前夹具内的目录。"""
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import tomllib
import unittest
from unittest.mock import patch

from memhub import archive_backup, cli, cloud, patrols, platform_sync as platforms, prompts, retention
from memhub.archive_backup import aes_gcm_encrypt, aes_gcm_decrypt, unlock_key
from memhub.config import Runtime
from memhub.dreaming import Dreaming
from memhub.models import HubError
from memhub.service import Service
from tests.common import HubCase, isolated
from tests.test_archive_m1 import chat


class MachineBackupTests(HubCase):
    def setUp(self):
        super().setUp()
        self.cloud = self.root / "云盘"
        self.store = self.cloud / "archive_backup"
        self.target = self.root / "新电脑"
        self.password = "换机演练-离线口令"
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)
        self.archive.sync("codex", rows=[chat("one")], account_sig="a")
        self.cid = self.archive.recent_chats()["items"][0]["cid"]

    def test_full_drill_and_rebind(self):
        cloud.Cloud(self.hub).config(self.cloud)
        host = self.root / "示例宿主"
        host.mkdir()
        (host / "AGENTS.md").write_bytes(b"local rules")
        prompts.set_host_root(self.root, "codex", host)
        self.hub.local_state.update(path_to_scope={str(self.root / "项目"): "sample"})
        with self.archive._write() as db:
            db.execute("""UPDATE chapters SET summary='交接摘要', generated_by='dreaming',
                          keywords_json='["量子桥","ＳＱＬ"]'""")

        def matches(archive):
            return [(hit["cid"], hit["chapter_seq"], hit["revision"], hit["match_source"], hit.get("match_field"))
                    for query in ("archiveIndex", "量子桥", "SQL", "交接摘要", "编译")
                    for hit in archive.conversation_search(query)["items"]]

        original = matches(self.archive)
        self.assertEqual([r[3] for r in original], ["raw", "generated", "generated", "generated", "title"])
        first = self.hub.record("global", "preference", "口令", "打开检查", slot="prompt.open")
        self.hub.supersede(first["mid"], expected_vuid=first["vuid"], body="打开检查新版")
        patrols.upsert_task(self.hub, name="检查", action="readonly_alert", prompt="提醒复核", enabled=True)
        for name in ("attachments/demo.txt", "rules/backups/old.bak"):
            path = self.root / "data" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"original")
        initial = self.hub.backup_machine(self.cloud, self.password)
        code = initial["recovery_code"]
        self.assertTrue(code)
        self.assertFalse(initial["skipped"])
        files = {p: p.read_bytes() for p in (self.store / "segments").iterdir()}
        self.assertEqual(len(files), initial["added"])
        self.assertEqual(self.hub.backup_machine(self.cloud)["added"], 0)
        for path, data in files.items():
            self.assertEqual(path.read_bytes(), data)
        for path in self.store.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                for forbidden in (code, self.password, "archiveIndex", "local rules", "交接摘要", "original"):
                    self.assertNotIn(forbidden.encode(), data)
        with self.assertRaises(ValueError):
            self.hub.verify_recovery(self.cloud, "错误口令")
        self.assertFalse(retention.run(cloud.Cloud(self.hub))["verified_recovery"])
        self.assertTrue(self.hub.verify_recovery(self.cloud, self.password)["verified_recovery"])
        self.assertTrue(retention.run(cloud.Cloud(self.hub))["verified_recovery"])
        (host / "AGENTS.md").unlink()
        host.rmdir()
        report = archive_backup.restore_machine(self.cloud, code, target_root=self.target)
        self.assertFalse(report["quarantined"])
        self.assertEqual(report["pending_rebind"]["status"], "pending_rebind")
        self.assertIn("sample", report["pending_rebind"]["path_to_scope"].values())
        new = Service(self.target)
        self.assertNotEqual(new.device_id, self.hub.device_id)
        self.assertFalse(new.local_state.read()["path_to_scope"])
        self.assertFalse(new.local_state.read()["host_roots"])
        self.assertFalse(new.archive.grants())
        self.assertEqual(new.verify()["versions"], 2)
        new.archive.authorize("codex", True)
        result = new.archive.conversation_chapter(self.cid, 1)
        self.assertEqual(result["chapters"][0]["summary"], "交接摘要")
        self.assertEqual(result["turns"][0]["text"], "部署 archiveIndex")
        self.assertEqual(matches(new.archive), original)
        self.assertEqual(new.archive.verify_indexes(), dict(checked=1, different=0, orphans=0))
        self.assertEqual(Dreaming(new).current(None), [])
        base = new.db.directory
        self.assertEqual((base / "rules/imported" / self.hub.device_id / "codex/AGENTS.md").read_bytes(), b"local rules")
        self.assertEqual((base / "rules/backups/old.bak").read_bytes(), b"original")
        self.assertEqual((base / "attachments/demo.txt").read_bytes(), b"original")
        tasks = json.loads((base / "steward/custom_patrols.json").read_bytes())["tasks"]
        self.assertFalse(any(t["enabled"] for t in tasks))
        task, = [t for t in tasks if t["name"] == "检查"]
        self.assertEqual(task["prompt"], "提醒复核")
        with self.assertRaises(HubError):
            self.hub.restore_machine(self.cloud, code, target_root=self.target)

    def test_old_manifest_new_tombstones_and_missing_log(self):
        self.archive.sync("codex", rows=[chat("one"), chat("two")], account_sig="a")
        second = next(c["cid"] for c in self.archive.recent_chats()["items"] if c["cid"] != self.cid)
        source = self.hub.record("global", "fact", "来源结论", "即将清除", evidence=[dict(kind="chat", ref=self.cid)])
        child = self.hub.record("global", "fact", "衍生项", "从上一条总结")
        from memhub import lineage
        with self.hub.db.write() as db:
            lineage.link(db, child["mid"], source["mid"], source["vuid"])
        self.hub.record("global", "preference", "用户纠错", "过时说法", slot="wrong")
        self.hub.record("global", "fact", "有效结论", "可以保留")
        self.hub.backup_machine(self.cloud, self.password)
        old = (self.store / "manifest.enc").read_bytes()
        old_log = (self.store / "tombstones.enc").read_bytes()
        self.archive.purge_conversations(self.cid)
        self.archive.record_tombstone("hidden_session", second)
        self.archive.record_tombstone("retracted_belief", "wrong")
        latest = self.hub.backup_machine(self.cloud)
        self.assertEqual(latest["tombstones"], 3)
        (self.store / "manifest.enc").write_bytes(old)
        restored = archive_backup.restore_machine(self.cloud, self.password, target_root=self.target)
        self.assertEqual(restored["suppressed"], 4)
        new = Service(self.target)
        self.assertEqual(new.verify()["memories"], 1)
        new.archive.authorize("codex", True)
        new.archive.sync("codex", rows=[chat("one"), chat("two")], account_sig="a")
        self.assertEqual(new.archive.recent_chats()["items"], [])
        self.assertTrue(new.archive.is_suppressed("wrong"))
        (self.store / "tombstones.enc").write_bytes(old_log)
        fresh = self.root / "未知新机"
        for _ in range(2):
            result = archive_backup.restore_machine(self.cloud, self.password, target_root=fresh,
                                                      expected_clock=latest["clock"])
            self.assertTrue(result["quarantined"])
            self.assertFalse(result["automatic_recall"])
            self.assertIn("遗忘记录", result["message"])
            self.assertFalse((fresh / "data").exists())
            (self.store / "tombstones.enc").unlink(missing_ok=True)

    def test_restore_hidden_text_title_history_and_independent_evidence(self):
        from memhub.title_patrol import TitlePatrol

        patrol = TitlePatrol(self.hub)
        patrol.run()
        patrol.undo(self.cid)
        history = patrol.history(self.cid)
        self.assertEqual([row["action"] for row in history], ["normalize", "undo"])
        self.archive.record_tombstone("hidden_session", self.cid)
        self.hub.record("global", "fact", "双来源", "仍有文件支撑", evidence=[
            dict(kind="conversation", ref=self.cid), dict(kind="file", ref="results.csv")])
        self.hub.backup_machine(self.cloud, self.password)
        archive_backup.restore_machine(self.cloud, self.password, target_root=self.target)
        new = Service(self.target)
        new.archive.authorize("codex", True)
        self.assertEqual(new.archive.conversation_search("archiveIndex")["items"], [])
        deleted, = new.archive.conversation_search("archiveIndex", include_deleted=True)["items"]
        self.assertEqual((deleted["cid"], deleted["status"]), (self.cid, "hidden_deleted"))
        chapter = new.archive.conversation_chapter(self.cid, 1, include_deleted=True)
        self.assertEqual(chapter["turns"][0]["text"], "部署 archiveIndex")
        with new.archive._read() as db:
            self.assertEqual([dict(row) for row in db.execute("SELECT * FROM title_history ORDER BY id")], history)
        item, = new.recall("global")["items"]
        self.assertEqual(item["title"], "双来源")

    def test_tamper_rejected_before_activation(self):
        self.hub.backup_machine(self.cloud, self.password)
        path = next((self.store / "segments").glob("*.enc"))
        raw = path.read_bytes()
        path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        with self.assertRaises(ValueError):
            self.hub.verify_recovery(self.cloud, self.password)
        with self.assertRaises(ValueError):
            self.hub.restore_machine(self.cloud, self.password, target_root=self.target)
        self.assertFalse((self.target / "data").exists())
        self.assertFalse((self.root / "data/verified_recovery.json").exists())

    def test_limits_and_credentials(self):
        folder = self.root / "data/attachments"
        folder.mkdir()
        with (folder / "movie.bin").open("wb") as stream:
            stream.truncate(10 * 1024 * 1024 + 1)
        (folder / "unsafe.txt").write_bytes(b"api_key=" + b"sk-" + b"a"*20)
        result = self.hub.backup_machine(self.cloud, self.password)
        self.assertCountEqual(result["skipped"], ["oversize", "sensitive_file"])
        self.assertFalse(self.hub.verify_recovery(self.cloud, self.password)["verified_recovery"])

    def test_cli_and_service(self):
        def run(*args):
            params = vars(cli.parser().parse_args(["--root", str(self.root), *args]))
            params.pop("json")
            return cli.dispatch(**params)
        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value=self.password):
            self.assertTrue(run("cloud", "backup-machine", str(self.cloud))["recovery_code"])
            self.assertTrue(run("cloud", "verify-recovery", str(self.cloud))["verified_recovery"])
            self.assertTrue(run("cloud", "restore-machine", str(self.cloud), "--target-root", str(self.target))["ok"])
        self.assertEqual(run("platform-sync", "matrix"), self.hub.mcp_matrix())

    def test_device_heads_share_latest_forgetting_log(self):
        self.hub.record("global", "fact", "来自第一台", "有效记录")
        self.hub.backup_machine(self.cloud, self.password)
        other = Service(self.root / "另一台")
        other.archive.record_tombstone("purged_range", self.cid)
        other.backup_machine(self.cloud, self.password)
        recovered = archive_backup.restore_machine(self.cloud, self.password, target_root=self.target,
                                                   device_id=self.hub.device_id)
        self.assertEqual(set(recovered["devices"]), {self.hub.device_id, other.device_id})
        self.assertEqual(recovered["memories"], 1)
        self.assertEqual(recovered["conversations"], 0)
        self.assertTrue(Service(self.target).archive.is_suppressed(self.cid))


class ArchiveCryptoTests(unittest.TestCase):
    def test_gcm_vectors_and_authentication(self):
        key = bytes(32)
        # AES-256-GCM，零密钥、零 nonce、空消息和 AAD 的已知认证标签。
        self.assertEqual(aes_gcm_decrypt(
            key, bytes(12) + bytes.fromhex("530f8afbc74536b9a963b4f1c4cb738b"), b""), b"")
        aad = b"v1:segment:test"
        for plain in (b"", b"\x00", b"hello\x00world", bytes(range(256)) * 200):
            with self.subTest(size=len(plain)):
                data = aes_gcm_encrypt(key, plain, aad)
                self.assertEqual(len(data), len(plain) + 28)
                self.assertNotEqual(data[:12], aes_gcm_encrypt(key, plain, aad)[:12])
                self.assertEqual(aes_gcm_decrypt(key, data, aad), plain)
                for offset in (0, 12, -1):
                    changed = bytearray(data)
                    changed[offset] ^= 1
                    with self.assertRaises(ValueError):
                        aes_gcm_decrypt(key, bytes(changed), aad)
                with self.assertRaises(ValueError):
                    aes_gcm_decrypt(key, data, aad + b"x")
        with self.assertRaises(ValueError):
            aes_gcm_decrypt(key, data[:27], aad)
        with self.assertRaises(ValueError):
            aes_gcm_encrypt(key[:-1], b"", aad)

    def test_wrappers_and_dpapi(self):
        home = Path(self.enterContext(isolated()))
        root, token = home / "cloud" / "archive_backup", home / "local" / "unlock.dat"
        password = "换机 password !"
        key, code = unlock_key(root, password, token, create=True)
        self.assertEqual(len(key), 32)
        header = root / "key_check.json"
        for raw in (header.read_bytes(), token.read_bytes()):
            for private in (key, key.hex().encode(), password.encode(), code.encode()):
                self.assertNotIn(private, raw)
        self.assertEqual(unlock_key(root, None, token), (key, None))
        with self.assertRaises(ValueError):
            unlock_key(root, "wrong", token)
        with self.assertRaises(ValueError):
            unlock_key(root, password, root.parent / "token")
        token.write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            unlock_key(root, None, token)
        token.unlink()
        for secret in (password, code):
            self.assertEqual(unlock_key(root, secret), (key, None))
        obj = json.loads(header.read_bytes())
        obj["recovery"]["salt"] = "00" * 16
        header.write_text(json.dumps(obj), encoding="utf-8")
        with self.assertRaises(ValueError):
            unlock_key(root, password)


class PlatformDiscoveryTests(HubCase):
    def test_cli_probe_passes_refresh_and_never_starts_adapter_in_isolation(self):
        with patch("memhub.roundtable.adapters.get_adapter") as adapter:
            self.assertEqual(self.hub.probe_platform("codex", refresh=True)["cli"], {"status": "isolated"})
            adapter.assert_not_called()
            with patch("memhub.platforms._isolated", return_value=False):
                probe = self.hub.probe_platform("codex", refresh=True)
            adapter.assert_called_once_with("codex_cli", self.hub.runtime, {})
            adapter.return_value.check_execution.assert_called_once_with(refresh=True)
            self.assertEqual(probe["cli"], {"status": "available"})
            self.assertEqual(self.hub.platform_overview()["platforms"]["codex"]["cli"], probe["cli"])

    def test_four_hosts_are_discovered_without_external_writes_or_registration(self):
        from memhub import platforms as registry

        home = self.root.parent / "fake-home"
        codex = home / "custom-codex"
        gemini = home / "custom-gemini"
        dsh = home / "custom-dsh"
        files = {
            codex / "config.toml": b'[mcp_servers.sample]\ncommand="runner"\n',
            gemini / "antigravity/mcp_config.json": b'{"mcpServers":{"sample":{"command":"runner"}}}',
            home / ".workbuddy/mcp.json": b'{"mcpServers":{"sample":{"command":"runner"}}}',
            dsh / "profiles/desktop/cordis.patch.yml": b"- id: mcp-server-sample\n  disabled: false\n",
        }
        for path, data in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        def snapshot():
            return {path.relative_to(home): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
                    for path in home.rglob("*")}

        before = snapshot()
        with patch.dict("os.environ", CODEX_HOME=str(codex), GEMINI_HOME=str(gemini), DSH_HOME=str(dsh)), \
                patch("memhub.platforms.Path.home", return_value=home), \
                patch("memhub.platforms._isolated", return_value=False):
            overview = self.hub.platform_overview()
            self.assertFalse(overview["matrix"]["rows"])
            for host, row in overview["platforms"].items():
                self.assertIsNone(row["root"])
                self.assertEqual(row["root_status"], "discovered", (host, row["candidates"]))
                self.assertEqual([Path(entry["path"]) for entry in row["candidates"]],
                                 [dict(codex=codex, antigravity=gemini / "antigravity",
                                       workbuddy=home / ".workbuddy", dsh=dsh)[host]])
            self.assertEqual(snapshot(), before)
            (home / ".workbuddy/mcp.json").write_bytes(b"{invalid")
            self.assertEqual(self.hub.platform_overview()["platforms"]["workbuddy"]["root_status"], "conflict")
        self.assertEqual(prompts.get_prompt_roots(self.root)["host_roots"], {})
        with patch.object(registry, "_discovery_paths", side_effect=AssertionError("touched external roots")):
            self.hub.platform_overview()
            with patch("memhub.platforms.test_host", return_value=home):
                self.assertTrue(registry._isolated(type("Runtime", (), {"isolated": False})()))

    def test_dsh_yaml_read_path_and_markdown_layout(self):
        from memhub import platforms as registry, rules_writer
        from memhub.models import HubError

        root = self.root.parent / "dsh"
        file = root / "profiles/desktop/cordis.patch.yml"
        file.parent.mkdir(parents=True)
        file.write_text("- id: mcp-server-capricornus_memobridge\n  disabled: false\n", encoding="utf-8")
        rules = root / "AGENTS.md"
        rules.write_text("# DSH 私有文件\n", encoding="utf-8")
        prompts.set_host_root(self.root, "dsh", root)
        status = self.hub.platform_overview()
        self.assertTrue(status["platforms"]["dsh"]["rules_writable"])
        self.assertEqual(status["matrix"]["rows"][0]["states"]["dsh"], "enabled")
        self.assertEqual(next(h for h in registry.host_health(self.hub)["hosts"] if h["id"] == "dsh")["status"],
                         "configured")
        self.assertEqual(prompts.resolve_host_layout("dsh").rules_file, "AGENTS.md")
        self.assertIsNone(prompts.resolve_host_layout("dsh").skills_dir)
        with self.assertRaisesRegex(HubError, "托管边界"):
            rules_writer.propose_or_apply(self.hub, host_id="dsh", change="explicit",
                                         content="自定义写入", reason="测试")
        self.assertEqual(rules.read_text(encoding="utf-8"), "# DSH 私有文件\n")
        for host in ("codex", "antigravity"):
            directory = self.root.parent / host
            directory.mkdir()
            (directory / "AGENTS.md").write_text("# 共享规则\n\n- 保留现有改动\n", encoding="utf-8")
            prompts.set_host_root(self.root, host, directory)
        report = prompts.check_prompts(self.root, export=False)
        self.assertEqual(report["assets"]["global_rules"]["status"], "conflict")
        rules.write_text("# 共享规则\n\n- 保留现有改动\n", encoding="utf-8")
        report = prompts.check_prompts(self.root, export=False)
        self.assertEqual(report["advanced"], ["global_rules"])
        self.assertEqual(set(report["assets"]["global_rules"]["hosts"]), {"codex", "antigravity", "dsh"})


class PlatformSyncTests(HubCase):
    def setUp(self):
        super().setUp()
        self.dirs = {}
        for host in ("codex", "antigravity", "workbuddy", "dsh"):
            directory = self.root.parent / host
            directory.mkdir()
            prompts.set_host_root(self.root, host, str(directory))
            self.dirs[host] = directory
        self.toml = self.dirs["codex"] / "config.toml"
        self.toml.write_bytes(b'# top\r\n[mcp_servers.clean] # keep\r\ncommand="runner"\r\n'
                              b'enabled = true # flag\r\n[mcp_servers.other]\r\ncommand="keep"\r\n'
                              b'[mcp_servers.private]\r\ncommand="private"\r\n'
                              b'[mcp_servers.private.env]\r\nTEST_TOKEN="sensitive-value"\r\n'
                              b'[mcp_servers.unsafe]\r\ncommand="foo"\r\nargs=["--password","12345"]\r\n')
        self.ag = self.dirs["antigravity"] / "mcp_config.json"
        self.ag.write_bytes(b'{"mcpServers":{"clean":{"command":"local","disabled":true}},"keep":1}')
        self.wb = self.dirs["workbuddy"] / "mcp.json"
        self.dsh = self.dirs["dsh"] / "profiles/desktop/cordis.patch.yml"
        self.dsh.parent.mkdir(parents=True)
        self.dsh.write_bytes(b"- id: mcp\n  config: &complex\n    servers: {}\n")

    def test_matrix_and_credentials(self):
        self.wb.write_bytes(b"{bad")
        matrix = platforms.mcp_matrix(self.hub)
        rows = {r["server"]: r for r in matrix["rows"]}
        self.assertEqual(rows["clean"]["states"], dict(codex="enabled", antigravity="disabled",
                                                       workbuddy="unreadable", dsh="unsupported"))
        self.assertTrue(rows["clean"]["different"])
        self.assertTrue(rows["private"]["blocked"])
        self.assertTrue(rows["unsafe"]["blocked"])
        self.assertEqual(rows["other"]["states"]["antigravity"], "unconfigured")
        self.assertNotIn("sensitive-value", json.dumps(matrix))
        self.wb.unlink()
        result = platforms.sync_mcp(self.hub, "codex", "workbuddy", ["unsafe", "clean", "private"],
                                    authorized=True)
        self.assertEqual(json.loads(self.wb.read_bytes())["mcpServers"],
                         {"clean": dict(command="runner", args=[], disabled=False)})
        self.assertNotIn("sensitive-value", json.dumps(result))
        self.assertNotIn("12345", json.dumps(result))
        platforms.undo_migration(self.hub, result["op_id"])
        self.assertFalse(self.wb.exists())

    def test_safe_toggle_and_undo(self):
        self.wb.write_bytes(self.ag.read_bytes())
        for host, path in (("codex", self.toml), ("antigravity", self.ag), ("workbuddy", self.wb)):
            before = path.read_bytes()
            with self.assertRaises(HubError):
                platforms.set_mcp_enabled(self.hub, host, "clean", host != "codex")
            receipt = platforms.set_mcp_enabled(self.hub, host, "clean", host != "codex", authorized=True)
            self.assertEqual(receipt["status"], "applied")
            if host == "codex":
                self.assertEqual(path.read_bytes(), before.replace(b"true # flag", b"false # flag"))
            else:
                doc = json.loads(path.read_bytes())
                self.assertFalse(doc["mcpServers"]["clean"]["disabled"])
                self.assertEqual(doc["keep"], 1)
            platforms.undo_migration(self.hub, receipt["op_id"])
            self.assertEqual(path.read_bytes(), before)

    def test_toml_add_section_and_conflict(self):
        self.wb.write_bytes(b'{"mcpServers":{"xyz":{"command":"tool","args":["x"]}}}')
        before = self.toml.read_bytes()
        result = platforms.sync_mcp(self.hub, "workbuddy", "codex", ["xyz"], authorized=True)
        self.assertTrue(self.toml.read_bytes().startswith(before))
        self.assertEqual(tomllib.loads(self.toml.read_text("utf8"))["mcp_servers"]["xyz"]["command"], "tool")
        self.toml.write_bytes(self.toml.read_bytes().replace(b'"tool"', b'"user"'))
        self.assertEqual(platforms.undo_migration(self.hub, result["op_id"])["status"], "conflict")
        self.assertIn(b'"user"', self.toml.read_bytes())

    def test_undo_keeps_new_rules_and_servers(self):
        source = self.dirs["codex"] / "AGENTS.md"
        source.write_text("共享原文\n", "utf8")
        target = self.dirs["antigravity"] / "AGENTS.md"
        target.write_text("目标\n", "utf8")
        result = platforms.apply_migration(self.hub, "codex", "antigravity", authorized=True)
        self.assertEqual(result["status"], "applied")
        target.write_bytes(target.read_bytes() + b"more\n")
        doc = json.loads(self.ag.read_bytes())
        doc["mcpServers"]["later"] = {"command": "new"}
        self.ag.write_text(json.dumps(doc), "utf8")
        response = platforms.undo_migration(self.hub, result["op_id"])
        self.assertEqual(response["status"], "applied")
        self.assertEqual(target.read_text("utf8"), "目标\nmore\n")
        expected = doc["mcpServers"]
        expected.pop("other")
        self.assertEqual(json.loads(self.ag.read_bytes())["mcpServers"], expected)

    def test_toml_insert_toggle_and_degrade_inline(self):
        before = self.toml.read_bytes()
        receipt = platforms.set_mcp_enabled(self.hub, "codex", "other", False, authorized=True)
        self.assertEqual(receipt["status"], "applied")
        self.assertEqual(self.toml.read_bytes(), before.replace(
            b"[mcp_servers.other]\r\n", b"[mcp_servers.other]\r\nenabled = false\r\n"))
        inline = b'mcp_servers = { other = {command="runner"} }\n'
        self.toml.write_bytes(inline)
        result = platforms.set_mcp_enabled(self.hub, "codex", "other", False, authorized=True)
        self.assertEqual(result["status"], "manual")
        self.assertEqual(self.toml.read_bytes(), inline)

    def test_replacement_race_preserves_editor(self):
        original = platforms.sync._replace_file
        editor = self.ag.read_bytes() + b"\n "

        def race(path, temp, recovery):
            if path == self.ag and temp.suffix == ".tmp":
                path.write_bytes(editor)
            original(path, temp, recovery)

        with patch.object(platforms.sync, "_replace_file", side_effect=race):
            with self.assertRaises(HubError):
                platforms.set_mcp_enabled(self.hub, "antigravity", "clean", True, authorized=True)
        self.assertEqual(self.ag.read_bytes(), editor)
        result = platforms.set_mcp_enabled(self.hub, "antigravity", "clean", True, authorized=True)
        self.assertEqual(result["status"], "applied")

    def test_manual_patch(self):
        before = self.dsh.read_bytes()
        receipt = platforms.sync_mcp(self.hub, "codex", "dsh", ["clean", "private"], authorized=True)
        self.assertEqual(receipt["status"], "manual")
        self.assertIn("mcp-server-clean", receipt["patch"]["profiles/desktop/cordis.patch.yml"])
        self.assertNotIn("sensitive-value", json.dumps(receipt))
        self.assertEqual(self.dsh.read_bytes(), before)
        self.dsh.write_bytes(b"- id: mcp\n  config:\n    servers:\n      clean:\n        enabled: false\n")
        rows = platforms.mcp_matrix(self.hub)["rows"]
        self.assertEqual(next(r for r in rows if r["server"] == "clean")["states"]["dsh"], "disabled")
        with patch("memhub.platform_sync._commit", side_effect=PermissionError):
            result = platforms.sync_mcp(self.hub, "codex", "workbuddy", ["clean"], authorized=True)
        self.assertEqual(result["status"], "manual")
        self.assertIn("mcp.json", result["patch"])
        self.assertFalse(self.wb.exists())

    def test_preview_migrate_and_undo(self):
        source = self.dirs["codex"] / "AGENTS.md"
        source.write_text("共享原文\n## 宿主专属\n不应复制\n", "utf8")
        skills = self.dirs["codex"] / "skills" / "demo"
        skills.mkdir(parents=True)
        (skills / "SKILL.md").write_bytes(b"# Demo")
        rules = self.dirs["antigravity"] / "AGENTS.md"
        rules.write_text("原有共享\n## 宿主专属\n保留\n", "utf8")
        old_rules, old_config = rules.read_bytes(), self.ag.read_bytes()
        preview = platforms.migration_preview(self.hub, "codex", "antigravity")
        self.assertEqual({i["group"] for i in preview["items"]},
                         {"shared_migrate", "host_adapt", "optional", "skip"})
        self.assertNotIn("sensitive-value", json.dumps(preview))
        self.assertNotIn("不应复制", str(preview))
        with self.assertRaises(HubError):
            platforms.apply_migration(self.hub, "codex", "antigravity")
        self.assertEqual((rules.read_bytes(), self.ag.read_bytes()), (old_rules, old_config))
        source.write_text("新内容", "utf8")
        with self.assertRaises(HubError):
            platforms.apply_migration(self.hub, "codex", "antigravity", authorized=True,
                                      revision=preview["revision"])
        result = platforms.apply_migration(self.hub, "codex", "antigravity", authorized=True)
        self.assertEqual(result["status"], "applied")
        self.assertIn("新内容", rules.read_text("utf8"))
        self.assertIn("## 宿主专属\n保留", rules.read_text("utf8"))
        servers = json.loads(self.ag.read_bytes())["mcpServers"]
        self.assertEqual(servers["clean"]["command"], "local")
        self.assertEqual(servers["other"]["command"], "keep")
        platforms.undo_migration(self.hub, result["op_id"])
        self.assertEqual((rules.read_bytes(), self.ag.read_bytes()), (old_rules, old_config))


class M4RetentionTests(HubCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "云盘"
        self.device = cloud.Cloud(self.hub)
        self.device.config(self.directory)

    def test_retention_compares_v5_version_fields(self):
        self.hub.record("global", "fact", "原记忆", "同一正文")
        before = self.device.push()
        with self.hub.db.write() as db:
            db.execute("DROP TRIGGER version_immutable_update")
        for fields in ("review_after='2026-12-31T00:00:00Z'",
                       """review_after=NULL, evidence_json='[{"kind":"file","ref":"new.py"}]'"""):
            with self.subTest(fields=fields):
                with self.hub.db.write() as db:
                    db.execute(f"UPDATE version SET {fields}")
                after = self.device.push()
                snapshots = cloud._catalog(self.directory)[0]
                with self.assertRaisesRegex(HubError, "完整覆盖"):
                    retention._verify_recovery(self.device, self.directory, snapshots[before["snapshot_id"]],
                                               snapshots[after["snapshot_id"]])

    def test_archive_stamp_is_separate_from_plaintext_snapshot(self):
        self.device.push()
        self.assertFalse(self.device.status()["dirty"])
        self.hub.archive.initialize()
        self.assertTrue(self.device.status()["archive_dirty"])
        stamp = cloud.archive_stamp(self.hub)
        cloud.record_archive_sync(self.hub, self.directory, stamp)
        self.assertFalse(self.device.status()["dirty"])
        with self.hub.archive._read() as db:
            db.execute("SELECT count(*) FROM tombstones").fetchone()
            self.hub.archive.record_tombstone("retracted_belief", "待遗忘")
            self.assertTrue(self.device.status()["dirty"])
            self.assertNotEqual(stamp, cloud.archive_stamp(self.hub))
        self.device.push()
        self.assertTrue(self.device.status()["archive_dirty"])
        self.assertFalse(self.device.auto_push(idle_seconds=601)["pushed"])

    def test_retained_evidence_keeps_old_package(self):
        self.device.manage_devices("register", confirm=True)
        self.device.push()
        sid = self.device.push()["snapshot_id"]
        self.hub.record("global", "fact", "证据", "保留原始快照",
                        evidence=[dict(kind="file", ref=f"snapshots/{sid}.zip")])
        for _ in range(7):
            self.device.push()
        retention.run(self.device, "configure", confirm=True)
        batch = retention.run(self.device, "scan", confirm=True)
        args = dict(batch_id=batch["batch_id"], confirm=True, at=datetime.now(UTC) + timedelta(days=31))
        retention.run(self.device, "ack", **args)
        with self.assertRaisesRegex(HubError, "引用"):
            retention.run(self.device, "collect", **args)
        self.assertTrue((self.directory / "snapshots" / (sid + ".zip")).exists())

    def test_nonisolated_requires_consent_drill_and_all_retained_packages(self):
        # 生产分支的安装根、用户根和云盘仍都在同一临时夹具内。
        hub = Service(Runtime(self.root / "安装", self.root / "用户"))
        machine = cloud.Cloud(hub)
        machine.config(self.directory)
        machine.manage_devices("register", confirm=True)
        ids = [machine.push()["snapshot_id"] for _ in range(9)]
        storage = self.directory / "snapshots"
        archive = self.directory / "archive_backup" / "segments"
        archive.mkdir(parents=True)
        unique = archive / (ids[1] + ".enc")
        unique.write_bytes(b"unique")
        self.assertFalse(retention.run(machine, "collect")["deletion_enabled"])
        retention.run(machine, "configure", confirm=True)
        batch = retention.run(machine, "scan", confirm=True)
        self.assertEqual(list(batch["marks"]), [ids[1]])
        args = dict(confirm=True, batch_id=batch["batch_id"])
        due = datetime.now(UTC) + timedelta(days=31)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return due

        with patch("memhub.retention.datetime", Clock):
            retention.run(machine, "ack", **args)
            self.assertEqual(retention.run(machine, "collect", **args)["status"], "preview")
            retention.record_verified_recovery(hub, self.root)
            self.assertFalse(retention.run(machine)["deletion_enabled"])
            retention.record_verified_recovery(hub, self.directory)
            self.assertTrue(retention.run(machine)["deletion_enabled"])
            retained = storage / (ids[0] + ".zip")
            original = retained.read_bytes()
            retained.write_bytes(b"incomplete")
            with self.assertRaises(HubError):
                retention.run(machine, "collect", **args)
            self.assertTrue((storage / (ids[1] + ".zip")).exists())
            retained.write_bytes(original)
            self.assertEqual(retention.run(machine, "collect", **args)["reclaimed"], [ids[1]])
            self.assertEqual({p.stem for p in storage.glob("*.zip")}, set(ids) - {ids[1]})
            self.assertEqual(unique.read_bytes(), b"unique")
            retention.run(machine, "disable", confirm=True)
            self.assertEqual(retention.run(machine, "collect", **args)["status"], "preview")
