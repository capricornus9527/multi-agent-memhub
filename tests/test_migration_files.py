"""只在项目内模拟旧安装、暂存数据与外部资料。"""
import hashlib
import json
import os
from pathlib import Path
import unittest
import _winapi

from memhub.config import runtime
from memhub.local_state import LocalState
from memhub.migration_files import copy_files, inspect_files
from memhub.models import HubError
from memhub import platforms, prompts
from tests.common import isolated


class MigrationFileTests(unittest.TestCase):
    def setUp(self):
        self.box = Path(self.enterContext(isolated()))
        self.old = self.box / "旧版程序"
        self.stage = runtime(self.box / "暂存用户")

    def write(self, name, content, *, base=None):
        path = (base or self.old) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_offline_manifest_preserves_user_material_without_transplanting_runtime(self):
        kept = {
            "views/demo/.item.123.recovery": b"previous edit",
            "views/demo/.item.123.tmp": b"replacement",
            "views/demo/item.md": b"pending edit\r\n",
            "data/backups/hub.sqlite3.pre_pull.bak": b"original",
            "data/pending_push.zip": b"unpublished",
            "data/unknown/custom.bin": bytes(range(256)),
            "data/pet/custom/skin.png": b"local",
            "data/ui_prefs.json": b'{"theme":"dark","hidden_prompts":["keep"]}',
            "integrations/platforms.json": b'{"custom":[]}',
            "integrations/codex.toml": b'[tool]\nuser="override"',
            "integrations/generated/manual.txt": b"keep me",
        }
        omitted = ["data/installation.json", "data/rt_mcp_hb/hb.json", "data/write.lock",
                   "data/roundtable_engine.lock", "data/governance/baseline.lock",
                   "integrations/.platforms.lock", "integrations/generated/.generate.lock",
                   "data/pet/daemon.pid", "data/pet/.desktop.lock", "data/pet/state.json", "data/pet/enabled",
                   "data/pet/events/queued.json", "data/session_grants.json"]
        omitted.extend(f"data/{name}.sqlite3{suffix}" for name in ("hub", "roundtable", "catalog")
                       for suffix in ("", "-wal", "-shm", "-journal"))
        for name, content in kept.items():
            self.write(name, content)
        for name in omitted:
            self.write(name, b"old-session")
        self.write("outside/separate.txt", b"outside")
        self.write("data/hub.sqlite3", b"consistent backup", base=self.stage.user_root)
        report = inspect_files(self.old)
        self.assertEqual(report["files"], {key: dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())
                                            for key, data in kept.items()})
        self.assertEqual(report["bytes"], sum(map(len, kept.values())))
        self.assertIn("data/unknown/custom.bin", report["unknown"])
        self.assertCountEqual(report["skipped"], omitted)
        copy_files(self.old, self.stage, report)
        self.assertEqual(inspect_files(self.stage.user_root)["files"], report["files"])
        self.assertEqual((self.stage.user_root / "data/hub.sqlite3").read_bytes(), b"consistent backup")
        self.assertFalse((self.stage.user_root / "outside").exists())
        for name in omitted:
            if name != "data/hub.sqlite3":
                self.assertFalse((self.stage.user_root / name).exists())

    def test_rebuildable_outputs_only_for_matching_target_and_format(self):
        paths = runtime(self.box / "已选用户")
        old = paths.install_root
        report = inspect_files(old, generated_for=paths)
        self.assertFalse(old.exists())
        first, second = map(Path, platforms.generate_configs(paths)["files"])
        self.assertEqual(inspect_files(old, generated_for=paths)["files"], report["files"])
        other = runtime(self.box / "其他用户")
        self.assertEqual(len(inspect_files(old, generated_for=other)["files"]), 2)
        second.write_bytes(b'manual = true')
        edited = inspect_files(old, generated_for=paths)
        self.assertEqual(list(edited["files"]), [second.relative_to(old).as_posix()])
        self.assertIn(first.relative_to(old).as_posix(), edited["skipped"])
        copy_files(old, self.stage, edited, generated_for=paths)
        self.assertEqual((self.stage.user_root / second.relative_to(old)).read_bytes(), second.read_bytes())

    def test_old_templates_and_registered_options_have_safe_migration_report(self):
        paths = runtime(self.box / "用户甲")
        old = paths.install_root
        relocated = self.box / "其他位置"
        python = relocated / ".venv/Scripts/python.exe"
        args = ["-B", "-u", "-X", "utf8", str(relocated / "hub.py"), "mcp", "--agent", "codex"]
        text = '[mcp_servers.memhub]\ncommand = ' + json.dumps(str(python)) + '\nargs = ' + json.dumps(args)
        codex = self.write("integrations/codex.toml", text.encode(), base=old)
        self.write("integrations/platforms.json",
                   b'{"overrides":{"antigravity":{"agent":"test-value","server_name":"local-alias"}}}', base=old)
        template = platforms.render_snippet(
            dict(platforms.BUILTIN_PLATFORMS["antigravity"], agent="test-value", server_name="local-alias"),
            root=paths)[1]
        self.write("integrations/antigravity.json", template.encode(), base=old)
        report = inspect_files(old, generated_for=paths)
        self.assertEqual(report["blocking_snippets"], ["integrations/codex.toml"])
        entries = {item["path"]: item for item in report["snippets"]}
        stale = entries["integrations/codex.toml"]
        self.assertEqual((stale["status"], stale["template"], stale["root"], stale["script"], stale["action"]),
                         ("modified", "legacy", "implicit", "relocated", "merge"))
        self.assertNotIn("server_rename", stale)
        self.assertTrue({"command", "script", "root"} <= set(stale["differences"]))
        current = entries["integrations/antigravity.json"]
        self.assertEqual((current["template"], current["root"], current["status"], current["action"]),
                         ("current", "target", "compatible", "keep"))
        self.assertCountEqual(current["overrides"], ["agent", "server_name"])
        for text in ("test-value", "local-alias", "用户甲", "其他位置", self.box.parent.parent.name):
            self.assertNotIn(text, json.dumps(report["snippets"], ensure_ascii=False))
        copy_files(old, self.stage, report, generated_for=paths)
        self.assertEqual((self.stage.user_root / "integrations/codex.toml").read_bytes(), codex.read_bytes())

    def test_modified_unknown_and_invalid_snippets_block_without_exposing_values(self):
        paths = runtime(self.box / "已选用户")
        old = paths.install_root
        json_name = "integrations/antigravity.json"
        toml_name = "integrations/codex.toml"
        config = json.loads(platforms.render_snippet(platforms.BUILTIN_PLATFORMS["antigravity"], root=paths)[1])
        params = config["mcpServers"].pop("capricornus_memobridge")
        config["mcpServers"]["private-alias"] = params
        params["env"] = {"private-header": "private-string"}
        params["args"][params["args"].index("--agent") + 1] = "private-actor"
        first = self.write(json_name, json.dumps(config).encode(), base=old)
        second = self.write(toml_name, b"[another]\npassword='private-string'", base=old)
        original = [f.read_bytes() for f in (first, second)]
        report = inspect_files(old, generated_for=paths)
        self.assertCountEqual(report["blocking_snippets"], [json_name, toml_name])
        entries = {item["path"]: item for item in report["snippets"]}
        self.assertEqual(entries[json_name]["status"], "modified")
        self.assertEqual(entries[json_name]["action"], "merge")
        self.assertCountEqual(entries[json_name]["differences"], ["server_name", "agent", "extra_fields"])
        self.assertEqual(entries[toml_name]["status"], "unknown")
        self.assertNotIn("private-", repr(report))
        self.assertEqual([f.read_bytes() for f in (first, second)], original)
        first.write_bytes(b'{"mcpServers":{},"mcpServers":{"private-alias":[]}}')
        second.write_bytes(b"[mcp_servers.memhub\n")
        report = inspect_files(old, generated_for=paths)
        self.assertEqual([s["status"] for s in report["snippets"]], ["invalid", "invalid"])
        self.assertCountEqual(report["blocking_snippets"], [json_name, toml_name])
        self.assertNotIn("private-", repr(report))

    def test_only_verified_legacy_key_gets_a_rename_preview(self):
        paths = runtime(self.box / "已选用户")
        old = paths.install_root
        name = "integrations/codex.toml"
        text = platforms.render_snippet(dict(id="codex", server_name="memhub"), root=paths)[1]
        path = self.write(name, text.encode(), base=old)
        preview, = inspect_files(old, generated_for=paths)["snippets"]
        self.assertEqual(preview["server_rename"], {"from": "memhub", "to": "capricornus_memobridge"})
        self.assertEqual(preview["differences"], ["server_name"])
        self.assertEqual(preview["action"], "regenerate")
        for reason, changed in (
            ("子表", text + '[mcp_servers.memhub.env]\nTOKEN = "private-value"'),
            ("其他服务", text + '[mcp_servers.extra]\ncommand = "private-value"'),
            ("新键占用", text + '[mcp_servers.capricornus_memobridge]\ncommand = "private-value"'),
            ("第三方同名", '[mcp_servers.memhub]\nurl = "https://private-value.invalid"'),
            ("隔离模式", text.replace(', "--isolated"', "")),
            ("次序", text.replace('"-B", "-u"', '"-u", "-B"')),
            ("来源身份", text.replace('"codex"', '"private-value"')),
        ):
            with self.subTest(reason=reason):
                path.write_bytes(changed.encode())
                report = inspect_files(old, generated_for=paths)
                self.assertEqual(report["blocking_snippets"], [name])
                self.assertNotIn("server_rename", report["snippets"][0])
                self.assertNotIn("private-value", repr(report))
                self.assertEqual(path.read_bytes(), changed.encode())

    def test_partial_override_is_not_a_registered_template(self):
        paths = runtime(self.box / "已选用户")
        old = paths.install_root
        self.write("integrations/platforms.json",
                   b'{"overrides":{"codex":{"server_name":"local-alias","agent":"custom"}}}', base=old)
        hybrid = dict(platforms.BUILTIN_PLATFORMS["codex"], agent="custom")
        text = platforms.render_snippet(hybrid, root=paths)[1]
        self.write("integrations/codex.toml", text.encode(), base=old)
        report = inspect_files(old, generated_for=paths)
        self.assertEqual(report["blocking_snippets"], ["integrations/codex.toml"])
        self.assertEqual(report["snippets"][0]["differences"], ["server_name"])

    def test_unknown_lock_and_pid_are_preserved_alongside_process_locks(self):
        keep = ["data/user-project.lock", "data/notes.pid", "data/pet/character.lock", "data/pet/demo.pid"]
        transient = ["data/roundtable_codex.lock", "data/roundtable_agy.lock",
                     "data/request.lock", "data/pet/desktop.pid", "data/pet/.control.lock"]
        for name in keep + transient:
            self.write(name, b"keep only user files")
        report = inspect_files(self.old)
        self.assertCountEqual(report["files"], keep)
        self.assertCountEqual(report["unknown"], keep)
        self.assertCountEqual(report["skipped"], transient)
        copy_files(self.old, self.stage, report)
        self.assertTrue(all((self.stage.user_root / name).is_file() for name in keep))

    def test_missing_or_damaged_configuration_is_not_replaced_with_defaults(self):
        self.assertEqual(inspect_files(self.old)["files"], {})
        self.assertFalse(self.old.exists())
        bad = {"data/local_state.json": b'{"device_id":"not-a-uuid"}',
               "data/ui_prefs.json": b'{"prompt_usage":{"x":{"count":-1}}}',
               "integrations/platforms.json": b'{"overrides":{},"overrides":{}}',
               "data/governance/baseline.json": b'{"assets":[]}',
               "data/pet/config.json": b'not JSON'}
        for name, raw in bad.items():
            with self.subTest(name=name):
                path = self.write(name, raw)
                with self.assertRaises(HubError):
                    inspect_files(self.old)
                self.assertEqual(path.read_bytes(), raw)
                path.unlink()
        self.assertFalse(self.stage.user_root.exists())

    def test_only_lexically_validate_sources_and_reject_internal_ones(self):
        local = LocalState(self.old)
        local.update(cloud_dir=str(self.box / "暂时离线的盘"), scan_roots=[str(self.box)])
        report = inspect_files(self.old)
        copy_files(self.old, self.stage, report)
        self.assertEqual(local.read_readonly(), LocalState(self.stage.user_root).read_readonly())
        self.assertFalse((self.box / "暂时离线的盘").exists())
        for key, value in (("cloud_dir", str(self.old / "data" / "private")),
                           ("cloud_dir", "\\\\?\\" + str(self.old / "data")),
                           ("host_roots", {"codex": str(self.old / "host")}),
                           ("scan_roots", [str(self.old)])):
            with self.subTest(key=key):
                old = local.read_readonly()[key]
                local.update(**{key: value})
                with self.assertRaises(HubError):
                    inspect_files(self.old)
                local.update(**{key: old})

    def test_duplicate_preference_cannot_shadow_a_user_setting(self):
        original = b'{"theme":"light","theme":"dark"}'
        path = self.write("data/ui_prefs.json", original)
        with self.assertRaises(HubError):
            inspect_files(self.old)
        self.assertEqual(path.read_bytes(), original)

    def test_governance_references_and_skill_hashes_are_verified_offline(self):
        for host in ("antigravity", "codex"):
            folder = self.box / host
            self.write("AGENTS.md", b"shared\n", base=folder)
            self.write("skills/example/SKILL.md", b"shared skill\n", base=folder)
            self.write("skills/example/source.py", b"answer = 42\n", base=folder)
            prompts.set_host_root(self.old, host, folder)
        report = prompts.check_prompts(self.old, export=False)
        self.assertCountEqual(report["advanced"], ["global_rules", "skills/example"])
        baseline = self.old / "data/governance/baseline.json"
        saved = baseline.read_bytes()
        assets = json.loads(saved)["assets"]
        for host in ("antigravity", "codex"):
            (self.box / host).rename(self.box / (host + "-offline"))
        copy_files(self.old, self.stage, inspect_files(self.old))
        self.assertEqual(prompts.GovernanceBaseline(self.stage).read_ancestor("skills/example"), "shared skill")
        for asset in assets.values():
            path = baseline.parent / asset["ancestor_file"]
            original = path.read_bytes()
            path.write_bytes(b"tampered")
            with self.assertRaises(HubError):
                inspect_files(self.old)
            path.unlink()
            with self.assertRaises(HubError):
                inspect_files(self.old)
            path.write_bytes(original)
        for field in ("source.py", "skill.md"):
            edited = json.loads(saved)
            edited["assets"]["skills/example"]["file_hashes"][field] = "a" * 64
            baseline.write_text(json.dumps(edited), "utf-8")
            with self.assertRaises(HubError):
                inspect_files(self.old)

    def test_changed_source_or_destination_is_not_overwritten(self):
        name = "views/draft.md"
        path = self.write(name, b"first")
        before = inspect_files(self.old)
        path.write_bytes(b"later")
        with self.assertRaises(HubError) as changed:
            copy_files(self.old, self.stage, before)
        self.assertEqual(changed.exception.code, "MIGRATION_CHANGED")
        self.assertFalse(self.stage.user_root.exists())
        current = inspect_files(self.old)
        copy_files(self.old, self.stage, current)
        dest = self.stage.user_root / name
        mtime = dest.stat().st_mtime_ns
        copy_files(self.old, self.stage, current)
        self.assertEqual(dest.stat().st_mtime_ns, mtime)
        dest.write_bytes(b"unrelated")
        with self.assertRaises(HubError):
            copy_files(self.old, self.stage, current)
        self.assertEqual(dest.read_bytes(), b"unrelated")

    def test_existing_unrelated_files_block_copy_before_any_change(self):
        self.write("views/draft.md", b"work")
        collision = self.write("data/pet/custom_packs/user.asset", b"other", base=self.stage.user_root)
        with self.assertRaises(HubError):
            copy_files(self.old, self.stage, inspect_files(self.old))
        self.assertFalse((self.stage.user_root / "views").exists())
        self.assertEqual(collision.read_bytes(), b"other")

    def test_links_are_rejected_even_under_excluded_subtrees(self):
        bait = self.write("external/private", b"outside")
        self.write("views/user.md", b"edit")
        link = self.old / "views" / "extra"
        os.link(bait, link)
        with self.assertRaises(HubError):
            inspect_files(self.old)
        link.unlink()
        link = self.old / "data/pet/events"
        link.parent.mkdir(parents=True)
        _winapi.CreateJunction(str(bait.parent), str(link))
        try:
            with self.assertRaises(HubError):
                inspect_files(self.old)
        finally:
            link.rmdir()
        target = self.stage.user_root / "views"
        target.parent.mkdir()
        _winapi.CreateJunction(str(bait.parent), str(target))
        try:
            with self.assertRaises(HubError):
                copy_files(self.old, self.stage, inspect_files(self.old))
            self.assertEqual(list(bait.parent.iterdir()), [bait])
        finally:
            target.rmdir()
