"""真实回环 HTTP，宿主、治理基线和本机状态均在同一隔离测试根下。"""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from memhub import platforms, prompts
from tests.common import fixture_header, isolated
from tests.test_wave5_prompts import rules, snapshot, write
from tests.test_web_and_platforms import WebCase


class ConfigDiffTests(WebCase):
    def setUp(self):
        super().setUp()
        self.start()

    def pair(self, text="共同约定"):
        self.hosts = {host: self.root / host for host in ("antigravity", "codex")}
        for host, folder in self.hosts.items():
            write(folder / "AGENTS.md", rules(text, host + "专属"))
            write(folder / ".hook-trust", "保持不变")
            prompts.set_host_root(self.root, host, folder)

    def test_health_matrix_reads_only_registered_hosts_and_labels_unverified_state(self):
        with patch("pathlib.Path.home", side_effect=AssertionError("禁止探测真实宿主")):
            data = self.api("/api/host-health")
        self.assertEqual({h["status"] for h in data["hosts"]}, {"unregistered"})
        self.pair()
        def snippet(host):
            return platforms.render_snippet(dict(platforms.BUILTIN_PLATFORMS[host]), root=self.root)[1]
        toml = snippet("codex")
        legacy = toml.replace("capricornus_memobridge", "memhub").replace("hub.py", "old\\\\hub.py")
        write(self.hosts["codex"] / "config.toml", toml + legacy + 'token = "sensitive"\n')
        agy = json.loads(snippet("antigravity"))
        agy["mcpServers"]["capricornus_memobridge"]["disabledTools"] = ["memory_record"]
        write(self.hosts["antigravity"] / "mcp_config.json", json.dumps(agy))
        self.hub.create_project("项目甲", str(self.hosts["codex"]))
        before = snapshot(self.root)
        data = self.api("/api/host-health")
        self.assertEqual(snapshot(self.root), before)
        self.assertNotIn("sensitive", json.dumps(data))
        hosts = {h["id"]: h for h in data["hosts"]}
        self.assertTrue(hosts["codex"]["duplicate_root"])
        self.assertTrue(hosts["codex"]["old_path"])
        self.assertTrue(hosts["codex"]["reload"])
        self.assertEqual(hosts["antigravity"]["read"], "configured")
        self.assertEqual(hosts["antigravity"]["write"], "blocked")
        self.assertTrue(data["version"])
        self.assertEqual(data["mcp_version"], "2.3.0")
        self.assertEqual({(d["source"], d["reader"]) for d in data["directions"]},
                         {("codex", "antigravity"), ("antigravity", "codex")})
        self.assertEqual({d["permission"] for d in data["directions"]}, {"none"})
        write(self.hosts["codex"] / "config.toml", toml + legacy.replace("--root", "--other"))
        host = next(h for h in self.api("/api/host-health")["hosts"] if h["id"] == "codex")
        self.assertFalse(host["duplicate_root"])
        write(self.hosts["codex"] / "config.toml", toml.replace('"mcp"', '"mcp", "--readonly"'))
        host = next(h for h in self.api("/api/host-health")["hosts"] if h["id"] == "codex")
        self.assertEqual((host["read"], host["write"]), ("configured", "blocked"))

    def test_slimming_diff_across_layers_no_private_or_host_only_text(self):
        self.pair("每次提交前必须运行测试。")
        self.assertEqual(self.api("/api/config-diff/slim")["findings"], [])
        for scope, text in [("global", "仅本项目：将操作步骤移入 README。"),
                            ("domain:文档", "每次提交前必须运行测试。"),
                            ("项目甲", "逐项核验。" * 70 + "\n" + "核对依据。" * 70)]:
            self.hub.record(scope, "preference", "约定", text, slot="rule", sync=False, force=True)
        self.hub.record("global", "decision", "私有", "隐私内容" * 250, slot="secret",
                        visibility="private", sync=False)
        before = snapshot(self.root)
        data = self.api("/api/config-diff/slim")
        self.assertEqual(snapshot(self.root), before)
        findings = data["findings"]
        self.assertEqual({row["level"] for row in findings}, {"global", "domain", "project"})
        self.assertEqual({row["reason"] for row in findings}, {"duplicate", "long", "move_down"})
        self.assertTrue(all("@@" in row["diff"] for row in findings))
        for hidden in ("隐私内容", "codex专属", "antigravity专属"):
            self.assertNotIn(hidden, json.dumps(data, ensure_ascii=False))
        self.api("/api/config-diff/slim", {}, status=405)

    def test_health_unreadable_host_isolated_and_slimming_hides_full_secret_source(self):
        self.pair("sk-0123456789abcdef\n本项目只用内部标识。")
        write(self.hosts["codex"] / "config.toml", "[broken")
        write(self.hosts["antigravity"] / "mcp_config.json", "[]")
        before = snapshot(self.root)
        data = self.api("/api/host-health")
        self.assertEqual({r["status"] for r in data["hosts"]}, {"unavailable"})
        self.api("/api/host-health?path=somewhere", status=400)
        slim = self.api("/api/config-diff/slim")
        self.assertEqual(slim["findings"], [])
        self.assertCountEqual(slim["unavailable"], self.hosts)
        self.assertEqual(snapshot(self.root), before)

    def read(self, suffix="", status=200):
        before = snapshot(self.root)
        result = self.api("/api/config-diff" + suffix, status=status)
        self.assertEqual(snapshot(self.root), before)
        return result

    def assert_no_drift(self, data):
        self.assertFalse(data["has_drift"])
        self.assertIsNone(data["drift_fp"])
        brief = self.read("/brief")
        self.assertIsNone(brief["asset_id"])
        self.assertIsNone(brief["drift_fp"])
        self.assertEqual((brief["affected_count"], brief["brief_markdown"]), (0, ""))
        self.assertTrue(brief["message"])

    def test_unconfigured_does_not_create_local_state(self):
        self.hub.local_state.path.unlink(missing_ok=True)
        empty = self.read()
        self.assertIs(empty["configured"], False)
        self.assertEqual((empty["host_roots"], empty["host_count"], empty["assets"]), ({}, 0, []))
        self.assertEqual(empty["portable"]["file_count"], 0)
        self.assert_no_drift(empty)

    def test_aligned_does_not_create_baseline(self):
        self.pair()
        data = self.read()
        self.assertIs(data["configured"], True)
        self.assertEqual(data["host_roots"], {k: str(v) for k, v in self.hosts.items()})
        self.assertEqual(data["host_count"], 2)
        self.assertEqual(data["assets"][0]["status"], "aligned")
        self.assertEqual(data["portable"]["file_count"], 2)
        self.assertEqual(data["portable"]["warning_count"], 0)
        self.assertEqual(data["portable"]["secret_hit_count"], 0)
        self.assert_no_drift(data)

    def test_unilateral_edit_fingerprint_and_filtered_brief(self):
        self.pair()
        prompts.check_prompts(self.root, export=False)
        write(self.hosts["codex"] / "AGENTS.md", rules("新约定", "专属内容"))
        seen = self.root / "data/drift_seen"
        write(seen / "older.codex.seen", "")
        data = self.read()
        self.assertEqual(data["command"], "hub.py prompts brief")
        self.assertTrue(data["has_drift"])
        self.assertEqual(data["drift_fp"], prompts.evaluate_prompts(self.root)["drift_fp"])
        asset, = data["assets"]
        self.assertEqual((asset["asset_id"], asset["status"], asset["warnings"]),
                         ("global_rules", "unilateral", []))
        self.assertEqual(asset["hosts"]["codex"]["status"], "present")
        self.assertNotIn("新约定", json.dumps(data, ensure_ascii=False))
        brief = self.read("/brief?asset_id=GLOBAL_RULES")
        self.assertEqual(brief["asset_id"], "global_rules")
        self.assertEqual(brief["drift_fp"], data["drift_fp"])
        self.assertEqual(brief["affected_count"], 1)
        self.assertIn("+新约定", brief["brief_markdown"])
        self.assertNotIn("专属内容", brief["brief_markdown"])
        missing = self.read("/brief?asset_id=skills%2Fabsent")
        self.assertEqual((missing["affected_count"], missing["brief_markdown"]), (0, ""))

    def test_secret_counts_masked_paths_and_no_source_excerpts(self):
        self.pair()
        write(self.hosts["codex"] / "AGENTS.md",
              rules("不能显示的上下文\napi_key=first-example\npassword=second-example"))
        write(self.hosts["antigravity"] / "skills/demo/hidden-name.txt",
              f"{fixture_header()}\nthird-example\n-----END PRIVATE KEY-----")
        data = self.read()
        plan = data["portable"]
        self.assertEqual((plan["file_count"], plan["secret_hit_count"]), (1, 3))
        self.assertEqual(plan["secret_hits"], [
            {"path": "antigravity/skills/…", "hits": {"私钥": 1}},
            {"path": "codex/AGENTS.md", "hits": {"密钥": 2}},
        ])
        brief = self.read("/brief")
        self.assertEqual(brief["affected_count"], 1)
        self.assertIn("疑似密钥", brief["message"])
        body = json.dumps([data, brief, self.read("/brief?asset_id=global_rules")], ensure_ascii=False)
        for forbidden in ("first-example", "second-example", "third-example", "hidden-name",
                          "不能显示的上下文", "PRIVATE KEY", "api_key", "password"):
            self.assertNotIn(forbidden, body)

    def test_sensitive_ancestor_is_hidden_even_after_both_hosts_are_clean(self):
        self.pair("旧版片段\nsk-0123456789abcdef")
        prompts.check_prompts(self.root, export=False)
        for host, folder in self.hosts.items():
            write(folder / "AGENTS.md", rules(host))
        self.assertEqual(self.read()["portable"]["secret_hit_count"], 0)
        brief = self.read("/brief")
        self.assertEqual(brief["brief_markdown"], "")
        self.assertIn("疑似密钥", brief["message"])

    def test_auxiliary_diff_cannot_expose_middle_lines_of_a_private_key(self):
        self.pair()
        for host, folder in self.hosts.items():
            skill = folder / "skills/demo"
            write(skill / "SKILL.md", rules("相同说明"))
            write(skill / "fixture.txt", f"{fixture_header()}\n" + "same\n" * 6
                  + f"private-line-{host}\n" + "same\n" * 6 + "-----END PRIVATE KEY-----")
        write(self.hosts["codex"] / "AGENTS.md", rules("正常改动"))
        self.assertEqual(self.read()["portable"]["secret_hit_count"], 2)
        self.assertIn("正常改动", self.read("/brief?asset_id=global_rules")["brief_markdown"])
        for suffix in ("/brief", "/brief?asset_id=skills%2Fdemo"):
            brief = self.read(suffix)
            self.assertNotIn("private-line", str(brief))
            self.assertIn("疑似密钥", brief["message"])

    def test_clean_skill_diff_remains_readable_and_filtered(self):
        self.pair()
        for host, folder in self.hosts.items():
            skill = folder / "skills/Tool"
            write(skill / "SKILL.md", rules("说明"))
            write(skill / "Sub/Example.txt", host + " sample")
        write(self.hosts["codex"] / "AGENTS.md", rules("另一项修改"))
        self.assertEqual(self.read("/brief")["affected_count"], 2)
        brief = self.read("/brief?asset_id=skills%2FTool")
        self.assertEqual(brief["affected_count"], 1)
        self.assertIn("+codex sample", brief["brief_markdown"])
        self.assertNotIn("另一项修改", brief["brief_markdown"])

    def test_same_path_replacement_withholds_stale_brief(self):
        self.pair()
        folder = self.hosts["codex"]
        for host, base in self.hosts.items():
            write(base / "skills/demo/SKILL.md", rules("说明"))
            write(base / "skills/demo/example.txt", host + " sample")
        write(folder / "AGENTS.md", rules("新约定", "本机设置"))
        for asset, name, replacement in (
            ("global_rules", "AGENTS.md", rules("新约定", "本机设置已变")),
            ("skills/demo", "skills/demo/SKILL.md", rules("说明", "专属已变")),
            ("skills/demo", "skills/demo/example.txt", "替换后的安全内容"),
        ):
            with self.subTest(name=name):
                stale = prompts.build_alignment_brief(self.root, asset_id=asset)
                self.assertTrue(stale["assets"])
                write(folder / name, replacement)
                with patch.object(prompts, "build_alignment_brief", return_value=stale):
                    result = self.read("/brief?asset_id=" + asset)
                self.assertEqual(result["brief_markdown"], "")
                self.assertIn("未通过扫描", result["message"])

    def test_case_folded_skill_names_are_redacted_in_summary_and_brief(self):
        self.pair()
        for key in ("AKIA0123456789ABCDEF", "AiZa0123456789Abcd", "eyJabc.def.ghi"):
            for host, base in self.hosts.items():
                write(base / f"skills/{key}/SKILL.md", rules(host))
            for value in (key, key.casefold()):
                self.read("/brief?asset_id=skills%2F" + value, 400)
                self.assertNotIn(value.casefold(), json.dumps(self.read()).casefold())
        self.assertEqual(self.read("/brief")["brief_markdown"], "")

    def test_secret_in_filename_cannot_leak_via_asset_id(self):
        self.pair()
        key = "sk-0123456789abcdef"
        write(self.hosts["antigravity"] / f"rules/{key}.md", f"token={key}")
        self.assertNotIn(key, json.dumps(self.read()))
        self.read("/brief?asset_id=skills%2F" + key, 400)

    def test_unavailable_host_and_invalid_state_are_not_reported_as_clean(self):
        self.pair()
        self.hosts["codex"].rename(self.root / "offline")
        data = self.read()
        self.assertEqual(data["unavailable_hosts"], ["codex"])
        self.assertIsNone(data["portable"]["file_count"])
        self.assertTrue(data["portable"]["message"])
        write(self.root / "data/governance/baseline.json", "broken-state")
        for suffix in ("", "/brief"):
            error = self.read(suffix, 409)
            self.assertEqual(error["code"], "INVALID_STATE")
            self.assertNotIn("broken-state", str(error))

    def test_get_only_strict_query(self):
        for suffix in ("?asset_id=global_rules", "/brief?extra=1", "/brief?asset_id=",
                       "/brief?asset_id=global_rules&asset_id=global_rules",
                       "/brief?asset_id=skills%2F..%2Fsecret"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.read(suffix, 400)["code"], "INVALID_ARGUMENT")
        for suffix in ("", "/brief"):
            self.api("/api/config-diff" + suffix, {}, status=405)


class CollaborationRulesTests(unittest.TestCase):
    def test_steward_triggers_fit_the_existing_template_budget(self):
        root = Path(self.enterContext(isolated()))
        for platform in platforms.BUILTIN_PLATFORMS.values():
            text = platforms.render_collaboration_rules(platform, root=root)
            self.assertNotIn("100% 静默", text)
            self.assertIn("即使召回为空也调 memory_relay", text)
            for term in ("同回合", "获准且有依据", "memory_archive", "调权", "授权含糊", "不可逆",
                         "聊过", "决定", "实际做了", "满意", "角色", "放下", "不复活",
                         "must_do", "optional_suggestions", "高权重共识", "reason", "不按时间",
                         "冷审", "对外", "docs/STEWARD_PLAYBOOK.md"):
                self.assertIn(term, text)
            self.assertLessEqual(len(text), 840)
        self.assertEqual(snapshot(root), {})
