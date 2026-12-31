"""只在隔离项目内构造宿主、基线和真实 stdio 对端。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from unittest.mock import patch
import _winapi
import zipfile

from memhub import portable, prompts as p
from memhub.cloud import Cloud
from memhub.config import runtime
from memhub.local_state import LocalState
from memhub.models import HubError, compact
from memhub.prompt_drift import PromptDriftWatcher, cleanup_stale_seen
from memhub.service import Service
from tests.common import fixture_header, ENTRY, FLAGS, PYTHON, ROOT, HubCase, environment, isolated
from tests.test_mcp import PipePeer, arguments, frame


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes()) if p.is_file() else None
            for p in root.rglob("*")}


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.state = LocalState(self.root)

    def error(self, code, fn, *args, **kwargs):
        with self.assertRaises(HubError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)


class StateTests(IsolatedCase):
    def test_duplicate_config_keys_never_discard_saved_choices(self):
        device = self.state.read()["device_id"]
        original = ('{"device_id":"%s","host_roots":{"codex":"first","codex":"second"}}' % device).encode()
        self.state.path.write_bytes(original)
        self.error("INVALID_STATE", self.state.read_readonly)
        self.error("INVALID_STATE", self.state.update, host_roots={})
        self.assertEqual(self.state.path.read_bytes(), original)

    def test_duplicate_baseline_cannot_hide_an_ancestor(self):
        baseline = p.GovernanceBaseline(self.root)
        original = b'{"schema_version":1,"normalization":1,"assets":{"old":{}},"assets":{}}'
        write(baseline.path, original)
        self.error("INVALID_STATE", baseline.read_readonly)
        self.assertEqual(baseline.path.read_bytes(), original)

    def test_legacy_and_offline_state_do_not_probe_hosts(self):
        old = self.state.read()
        old.pop("host_roots")
        old.pop("host_only_overrides")
        self.state.path.write_text(compact(old), "utf-8")
        before = snapshot(self.root)
        self.assertEqual(self.state.read_readonly(), dict(old, host_roots={}, host_only_overrides=[]))
        self.assertEqual(snapshot(self.root), before)
        roots = {"codex": str(self.root / "离线")}
        self.state.update(host_roots=roots, host_only_overrides=["skills/Straße", "skills/STRASSE"])
        # 本机状态读取需逐级排除重解析点，只允许核对状态文件及其上级。
        lstat = Path.lstat

        def local_only(path):
            self.assertTrue(self.state.path.is_relative_to(path), "只读加载不得探测宿主")
            return lstat(path)

        with patch.object(Path, "lstat", local_only):
            saved = self.state.read_readonly()
        self.assertEqual(saved["host_roots"], roots)
        self.assertEqual(saved["host_only_overrides"], ["skills/strasse"])

    def test_invalid_on_disk_and_in_edits_preserves_state(self):
        valid = self.state.read()
        cases = [dict(host_roots=v) for v in (None, [], {"baseline": "x"}, {"CODEX": "x"},
                 {"com1": "x"}, {"a" * 49: "x"},
                 *({"codex": p} for p in (42, "", " ", "a\nb", "x\0", "a\u2028")))]
        cases += [dict(host_only_overrides=v) for v in (None, {}, "global_rules",
                  *([p] for p in (3, "", "rules", "skills/", "skills/a/b", "skills/.sys",
                                  "skills/a..b", "skills/a\\b", "skills/a\t", "skills/x\x7f")))]
        for changes in cases:
            with self.subTest(changes=changes):
                self.state.path.write_bytes(compact(valid).encode())
                self.error("INVALID_ARGUMENT", self.state.update, **changes)
                self.assertEqual(json.loads(self.state.path.read_bytes()), valid)
                bad = compact(valid | changes).encode()
                self.state.path.write_bytes(bad)
                self.error("INVALID_STATE", self.state.read_readonly)
                self.error("INVALID_STATE", self.state.read)
                self.assertEqual(self.state.path.read_bytes(), bad)

    def test_atomic_edits_do_not_lose_concurrent_changes(self):
        def edit(i):
            state = LocalState(self.root)
            if i < 2:
                host = ("antigravity", "codex")[i]
                state.edit_host_roots(lambda roots: roots | {host: str(self.root / host)})
            else:
                state.edit_host_only_overrides(lambda ids: ids + [f"skills/{i}"])

        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(edit, range(12)))
        saved = self.state.read_readonly()
        self.assertCountEqual(saved["host_roots"], ["antigravity", "codex"])
        self.assertCountEqual(saved["host_only_overrides"], [f"skills/{i}" for i in range(2, 12)])
        self.error("INVALID_ARGUMENT", self.state.edit_host_roots, lambda _: {"-bad": "x"})
        self.error("INVALID_ARGUMENT", self.state.edit_host_only_overrides, lambda _: ["skills/.."])
        self.assertEqual(self.state.read_readonly(), saved)


class SectionTests(unittest.TestCase):
    def test_yaml_comments_cannot_open_a_private_section(self):
        header = "---\nname: demo\n# ## 宿主专属\ntags:\n- one\ndescription: |\n  简介\n...\n"
        item = p.split_markdown_sections(header + rules("说明"), allow_frontmatter=True)
        self.assertEqual(item["shared"], header + "说明\n")
        self.assertEqual(item["warnings"], [])

    def test_horizontal_rules_cannot_reset_markdown_state(self):
        text = "---\n~~~python\n---\n## 宿主专属"
        self.assertEqual(p.split_markdown_sections(text)["warnings"], ["unclosed_code_fence"])
        for raw, reason in ((text, "unclosed_code_fence"),
                            ("---\nname: demo\n## 宿主专属\n---\n## 宿主专属", "duplicate_host_section"),
                            ("---\n  ```python\n...\n## 宿主专属", "unclosed_code_fence")):
            item = p.split_markdown_sections(raw, allow_frontmatter=True)
            self.assertEqual((item["status"], item["warnings"]), ("unclassified", [reason]))

    def test_fences_frontmatter_and_return_to_shared(self):
        head = "---\nname: demo\n---\n   ````py\n```\n## 宿主专属\n~~~~\n````text\n## 宿主专属\n`````  \n"
        private = "##\t宿主专属 \t\n### 附录\n甲\n~~~\n## 代码\n ~~~\n"
        for tail in ("# 公共\n后文", "## 公共\n后文", "#\n后文"):
            sections = p.split_markdown_sections(head + private + tail)
            self.assertEqual(sections["shared"], head + tail)
            self.assertEqual(sections["host_only"], private)
            self.assertEqual(sections["warnings"], ["content_after_host_section"])

    def test_unclassified_never_guesses_a_section(self):
        for text, reason in (("## 宿主专属\n## 宿主专属", "duplicate_host_section"),
                             ("  ~~~~\n~~~\n## 宿主专属", "unclosed_code_fence"),
                             ("```\n```x", "unclosed_code_fence")):
            result = p.split_markdown_sections(text)
            self.assertEqual((result["status"], result["warnings"]), ("unclassified", [reason]))

    def test_exact_section_and_normalization(self):
        raw = "    ```\n ## 宿主专属\n## 宿主专属（B）\n##宿主专属\n"
        result = p.split_markdown_sections(raw)
        self.assertEqual((result["shared"], result["warnings"]), (raw, ["missing_host_section"]))
        self.assertEqual(p.normalize_shared_text("\ufeff\r\n  A  \t\r\n\nB\rC\t\n"), "  A\n\nB\nC")
        one = p.split_markdown_sections("\ufeff## 宿主专属\r\n### 子标题\n#非标题")
        self.assertEqual((one["warnings"], one["shared"]), ([], ""))


def junction(case, link, target):
    link.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link.relative_to(case.root)),
                    str(target.relative_to(case.root))], cwd=case.root, env=environment(case.root),
                   check=True, capture_output=True)
    case.addCleanup(link.rmdir)
    case.assertTrue(link.is_junction())
    case.assertTrue(link.samefile(target))


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return path


def rules(text, private="本机"):
    return f"{text}\n## 宿主专属\n{private}"


class PromptCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.a = self.root / "甲"
        self.b = self.root / "乙"
        for host, folder in (("antigravity", self.a), ("codex", self.b)):
            folder.mkdir()
            p.set_host_root(self.root, host, folder)
        self.left = self.a / "AGENTS.md"
        self.right = self.b / "AGENTS.md"
        self.governance = self.root / "data/governance"

    def pair(self, a="基线", b="基线"):
        write(self.left, rules(a, "甲"))
        write(self.right, rules(b, "乙"))


class RootTests(IsolatedCase):
    def test_replaced_user_root_cannot_create_data_in_another_fixture(self):
        user = self.root / "用户"
        user.mkdir()
        paths = runtime(user)
        other = self.root / "未授权"
        other.mkdir()
        user.rmdir()
        junction(self, user, other)
        with self.assertRaises(HubError):
            p.remove_host_root(paths, "codex")
        self.assertEqual(list(other.iterdir()), [])

    def test_cross_fixture_host_is_rejected_before_scan_or_receipt(self):
        other = Path(self.enterContext(isolated()))
        write(other / "AGENTS.md", rules("不同用户"))
        self.error("INVALID_ARGUMENT", p.set_host_root, self.root, "codex", other)
        a = self.root / "甲"
        write(a / "AGENTS.md", rules("本机"))
        self.state.update(host_roots={"antigravity": str(a), "codex": str(other)})
        self.assertEqual(p.evaluate_prompts(self.root)["unavailable_hosts"], ["codex"])
        self.assertIsNone(PromptDriftWatcher().check_for_meta(self.root, agent="codex"))
        self.assertFalse((self.root / "data/drift_seen").exists())
        self.error("INVALID_ARGUMENT", portable.collect_portable_plan, self.root)

    def test_host_id_boundaries_and_injected_layout(self):
        for key in ("0", "2nd_agent", "a-" * 24, "com10", "baseline-2"):
            self.assertEqual(p.validate_host_id(key), key)
            self.assertEqual(p.resolve_host_layout(key), p.HostLayout(key, "AGENTS.md", None, "skills"))
        for key in (None, 2, "", "_x", "-x", "A", "a.b", "a\n", "x" * 49, "baseline",
                    "con", "prn", "aux", "nul", *(f"{prefix}{i}" for prefix in ("com", "lpt")
                                                   for i in range(1, 10))):
            with self.subTest(key=key):
                self.error("INVALID_ARGUMENT", p.validate_host_id, key)
        custom = p.HostLayout("2nd_agent", "MAIN.md", None, "tools")
        self.assertEqual(p.resolve_host_layout("2nd_agent", layouts={"2nd_agent": custom}), custom)
        self.error("INVALID_ARGUMENT", p.resolve_host_layout, "other", layouts={"other": custom})

    def test_set_remove_and_reject_overlaps_and_real_junction(self):
        host = self.root / "宿主"
        host.mkdir()
        link = self.root / "入口"
        junction(self, link, host)
        self.assertTrue(p.is_reparse_or_link(link))
        for name in ("data", "views", "integrations"):
            (self.root / name).mkdir(exist_ok=True)
        for path in (link, self.root, self.root / "不存在", "相对目录", self.root / "data",
                     self.root / "views", self.root / "integrations", link / ".." / "宿主"):
            self.error("INVALID_ARGUMENT", p.set_host_root, self.root, "codex", path)
        self.error("INVALID_ARGUMENT", p.set_host_root, self.root, "baseline", host)
        self.assertFalse(self.state.path.exists())
        p.set_host_root(self.root, "codex", host)
        self.assertEqual(p.get_prompt_roots(self.root)["host_roots"], {"codex": str(host)})
        p.remove_host_root(self.root, "codex")
        self.assertEqual(self.state.read_readonly()["host_roots"], {})
        self.assertFalse((self.root / "data/hub.sqlite3").exists())


class ScanTests(PromptCase):
    def test_unmanageable_skill_name_excluded_on_both_hosts(self):
        for folder in (self.a, self.b):
            write(folder / "skills/demo..v2/SKILL.md", rules("共同"))
        result = p.check_prompts(self.root)
        self.assertNotIn("skills/demo..v2", result["assets"])
        self.assertEqual({(r["host"], r["path"], r["reason"]) for r in result["excluded"]},
                         {(h, "skills/demo..v2", "invalid_asset_name") for h in ("antigravity", "codex")})
        self.assertFalse(self.governance.exists())

    def test_horizontal_rule_in_fence_is_not_a_yaml_terminator(self):
        for folder in (self.a, self.b):
            write(folder / "AGENTS.md", "---\n~~~python\n---\n## 宿主专属")
            write(folder / "skills/x/SKILL.md", "---\nname: x\n# ## 宿主专属\n---\n" + rules("说明"))
        result = p.check_prompts(self.root)
        self.assertEqual(result["assets"]["global_rules"]["status"], "unclassified")
        self.assertEqual(result["advanced"], ["skills/x"])
        self.assertIn("# ## 宿主专属", p.GovernanceBaseline(self.root).read_ancestor("skills/x"))

    def test_whitelist_directory_hash_and_hard_exclusions(self):
        for root, name in ((self.a, "DEMO"), (self.b, "demo")):
            skill = root / "skills" / name
            write(skill / "sKiLL.Md", rules("---\nname: demo\n---\n公共", root.name))
            write(skill / "sub/bin", b"\xff\r\n")
            write(skill / "limit", b"x" * p.MAX_FILE_BYTES)
        a = self.a / "skills/DEMO"
        write(a / "Lib.py", "脚本 \t\r\n")
        write(self.b / "skills/demo/lib.py", "脚本\n")
        for name in (".system/SKILL.md", ".hidden/foo", "__pycache__/x", "DEMO/.env",
                     "DEMO/.git/a", "DEMO/x.KEY", "DEMO/data.pyc", "DEMO/__pycache__/x"):
            write(self.a / "skills" / name, "绝不纳入")
        write(a / "large", b"x" * (p.MAX_FILE_BYTES + 1))
        write(self.a / "rules/专属.md", "仅甲")
        write(self.a / "rules/deep/extra.md", "不递归")
        write(self.b / "rules/忽略.md", "未授权")
        write(self.b / "project/AGENTS.md", "项目规则")
        write(self.b / "skills/solo/SKILL.md", "单机")
        report = p.evaluate_prompts(self.root)
        self.assertCountEqual(report["assets"], ["skills/demo", "skills/solo", "host_rules/antigravity/rules/专属.md"])
        self.assertEqual(report["assets"]["skills/solo"]["scope"], "host_only")
        self.assertIsNone(report["drift_fp"])
        item = report["assets"]["skills/demo"]
        self.assertEqual(item["status"], "aligned")
        hashes = item["hosts"]["antigravity"]["file_hashes"]
        self.assertCountEqual(hashes, ["lib.py", "skill.md", "sub/bin", "limit"])
        self.assertEqual(hashes["sub/bin"], hashlib.sha256(b"\xff\r\n").hexdigest())
        self.assertEqual(hashes["skill.md"], hashlib.sha256("---\nname: demo\n---\n公共".encode()).hexdigest())
        write(a / "sub/bin", b"\xff\n")
        self.assertEqual(p.evaluate_prompts(self.root)["assets"]["skills/demo"]["status"], "conflict")

    def test_real_linked_skill_and_nested_junction_and_hardlink(self):
        external = self.root / "外部"
        target = write(external / "不读取", "越界")
        for host in (self.a, self.b):
            write(host / "skills/x/SKILL.md", rules("一致"))
        junction(self, self.a / "skills/x/sub/link", external)
        (self.a / "skills/x/alias").hardlink_to(target)
        junction(self, self.b / "skills/指针", external)
        write(self.a / "skills/指针/SKILL.md", rules("另一端"))
        report = p.check_prompts(self.root)
        self.assertEqual(report["assets"]["skills/指针"]["status"], "linked")
        self.assertEqual(report["assets"]["skills/x"]["status"], "aligned")
        self.assertIsNone(report["drift_fp"])
        self.assertTrue({"skills/x/sub/link", "skills/x/alias"} <= {e["path"] for e in report["excluded"]})
        self.assertNotIn("越界", compact(report))
        self.assertEqual(set(p.GovernanceBaseline(self.root).read_readonly()["assets"]), {"skills/x"})

    def test_single_host_inventory_threshold_and_readonly(self):
        self.pair("12345", "12345")
        p.remove_host_root(self.root, "codex")
        before = snapshot(self.root)
        report = p.check_prompts(self.root, char_warn_threshold=4)
        item = report["assets"]["global_rules"]
        self.assertEqual(item["warnings"], ["global_rules_char_limit_exceeded"])
        self.assertEqual(item["hosts"]["antigravity"]["chars"], 5)
        self.assertIsNone(report["drift_fp"])
        self.assertEqual(snapshot(self.root), before)
        p.set_host_root(self.root, "codex", self.b)
        before = snapshot(self.root)
        over = p.check_prompts(self.root, readonly=True, char_warn_threshold=4)
        self.assertTrue(over["drift_fp"])
        self.assertIsNone(p.evaluate_prompts(self.root, char_warn_threshold=5)["drift_fp"])
        self.assertEqual(snapshot(self.root), before)


class BaselineTests(IsolatedCase):
    def test_absent_state_and_baseline_create_nothing(self):
        store = p.GovernanceBaseline(self.root)
        self.assertEqual(store.read_readonly()["assets"], {})
        self.assertIsNone(store.read_ancestor("global_rules"))
        self.assertEqual(p.evaluate_prompts(self.root)["assets"], {})
        self.assertIsNone(p.check_prompts(self.root)["drift_fp"])
        self.assertEqual(snapshot(self.root), {})


class AlignmentTests(PromptCase):
    def test_uninitialized_skill_shows_only_real_auxiliary_differences(self):
        for folder, code, binary in ((self.a, "return 1", b"\xffA"), (self.b, "return 2", b"\xffB")):
            skill = folder / "skills/Tool"
            write(skill / "SKILL.md", rules("相同说明"))
            write(skill / "common.txt", "不变 \r\n" if folder == self.a else "不变\n")
            write(skill / "Straße/Lib.py", f"def answer():\n    {code}\n")
            write(skill / "raw.bin", binary)
        write(self.a / "skills/Tool/only.txt", "只有甲")
        before = snapshot(self.root)
        brief = p.build_alignment_brief(self.root, asset_id="skills/tool")
        self.assertEqual(snapshot(self.root), before)
        item = brief["assets"]["skills/tool"]
        self.assertEqual(item["reason"], "uninitialized_conflict")
        self.assertNotIn("source_host", item)
        self.assertNotIn("common.txt", compact(brief))
        self.assertCountEqual(item["file_diffs"], ["strasse/lib.py", "raw.bin", "only.txt"])
        text = brief["brief_markdown"]
        self.assertIn("-    return 1\n+    return 2", text)
        self.assertIn("-只有甲", text)
        self.assertIn("raw.bin", text)
        for content in (b"\xffA", b"\xffB"):
            self.assertIn(hashlib.sha256(content).hexdigest(), text)
        self.assertFalse(item["file_diffs"]["raw.bin"]["diffs"])

    def test_missing_or_emptied_main_is_neutral_even_with_scripts(self):
        key = "skills/tool"
        self.pair()
        for folder in (self.a, self.b):
            write(folder / "skills/tool/SKILL.md", rules("用法"))
            write(folder / "skills/tool/lib.py", "v1")
        p.check_prompts(self.root)
        main = self.a / "skills/tool/SKILL.md"
        before = snapshot(self.governance)
        for content in (None, "", "## 宿主专属\n只有本机内容"):
            with self.subTest(content=content):
                if content is None:
                    main.unlink()
                else:
                    write(main, content)
                write(self.left, content or "")
                report = p.check_prompts(self.root)
                for asset in (key, "global_rules"):
                    item = report["assets"][asset]
                    self.assertEqual((item["status"], item["reason"]), ("unilateral", "single_host_delete"))
                    self.assertNotIn("source_host", item)
                self.assertEqual(snapshot(self.governance), before)
        write(main, rules("用法"))
        write(self.a / "skills/tool/lib.py", "v2")
        item = p.evaluate_prompts(self.root)["assets"][key]
        self.assertEqual((item["reason"], item["source_host"]), ("single_host_edit", "antigravity"))

    def test_scripts_alone_never_establish_or_advance_baseline(self):
        for folder in (self.a, self.b):
            write(folder / "skills/tool/lib.py", "v1")
        single = write(self.a / "skills/tool/SKILL.md", rules("用法"))
        self.assertEqual(p.check_prompts(self.root)["assets"]["skills/tool"]["status"], "unclassified")
        single.unlink()
        for initialized in (False, True):
            with self.subTest(initialized=initialized):
                if initialized:
                    for folder in (self.a, self.b):
                        write(folder / "skills/tool/SKILL.md", rules("用法"))
                    p.check_prompts(self.root)
                    for folder in (self.a, self.b):
                        (folder / "skills/tool/SKILL.md").unlink()
                before = snapshot(self.governance)
                result = p.check_prompts(self.root)
                item = result["assets"]["skills/tool"]
                self.assertEqual(item["status"], "unclassified")
                self.assertIn("missing_skill_md", item["warnings"])
                self.assertFalse(item["hosts"]["codex"]["has_main"])
                self.assertEqual(result["advanced"], [])
                self.assertEqual(snapshot(self.governance), before)

    def test_old_baseline_without_file_hashes_can_use_nonempty_ancestor(self):
        for folder in (self.a, self.b):
            write(folder / "skills/tool/SKILL.md", rules("用法"))
            write(folder / "skills/tool/lib.py", "v1")
        p.check_prompts(self.root)
        meta = self.governance / "baseline.json"
        data = json.loads(meta.read_bytes())
        del data["assets"]["skills/tool"]["file_hashes"]
        meta.write_bytes(compact(data).encode())
        (self.b / "skills/tool/SKILL.md").unlink()
        item = p.evaluate_prompts(self.root)["assets"]["skills/tool"]
        self.assertEqual((item["reason"], item["missing_host"]), ("single_host_delete", "codex"))

    def test_excluded_main_never_looks_like_an_edit_or_a_deletion(self):
        for folder in (self.a, self.b):
            write(folder / "skills/tool/SKILL.md", rules("用法"))
            write(folder / "skills/tool/lib.py", "v1")
        p.check_prompts(self.root)
        before = snapshot(self.governance)
        main = self.a / "skills/tool/SKILL.md"
        for exclusion in ("oversize", "hardlink", "junction"):
            with self.subTest(exclusion=exclusion):
                main.unlink()
                if exclusion == "oversize":
                    write(main, b"x" * (p.MAX_FILE_BYTES + 1))
                elif exclusion == "hardlink":
                    main.hardlink_to(write(self.root / "外部", "隐藏"))
                else:
                    junction(self, main, self.b)
                item = p.check_prompts(self.root)["assets"]["skills/tool"]
                self.assertEqual(item["status"], "unclassified")
                self.assertTrue(item["hosts"]["antigravity"]["main_excluded"])
                self.assertIn("skill_md_excluded", item["warnings"])
                self.assertEqual(snapshot(self.governance), before)

    def test_advance_idempotence_and_failed_publication(self):
        self.pair("共同 \t\r\n正文", "\ufeff共同\n正文\n")
        store = p.GovernanceBaseline(self.root)
        self.assertEqual(p.check_prompts(self.root)["advanced"], ["global_rules"])
        initial = store.read_readonly()
        self.assertEqual((initial["schema_version"], initial["normalization"]), (1, 1))
        entry = initial["assets"]["global_rules"]
        self.assertEqual(entry["aligned_hosts"], ["antigravity", "codex"])
        self.assertEqual(entry["aligned_sha256"], hashlib.sha256("共同\n正文".encode()).hexdigest())
        self.assertTrue(entry["aligned_at"])
        self.assertEqual(store.read_ancestor("global_rules"), "共同\n正文")
        before = snapshot(self.governance)
        self.assertEqual(p.check_prompts(self.root)["advanced"], [])
        self.assertEqual(snapshot(self.governance), before)
        self.pair("下一版", "下一版")
        replace = os.replace

        def fail_publish(src, dst):
            if Path(dst).name == "baseline.json":
                raise PermissionError("模拟元数据发布失败")
            replace(src, dst)

        with patch.object(os, "replace", fail_publish), self.assertRaises(PermissionError):
            p.check_prompts(self.root)
        self.assertEqual(store.read_readonly(), initial)
        self.assertEqual(store.read_ancestor("global_rules"), "共同\n正文")
        self.assertEqual(snapshot(self.governance), before)
        p.check_prompts(self.root)
        self.assertEqual(store.read_ancestor("global_rules"), "下一版")
        self.assertEqual(len(list((self.governance / "ancestors").glob("*.txt"))), 1)

    def test_conflict_single_edit_and_three_way_brief_do_not_guess_from_mtime(self):
        self.pair("初稿甲", "初稿乙")
        first = p.check_prompts(self.root)
        self.assertEqual(first["assets"]["global_rules"]["reason"], "uninitialized_conflict")
        self.assertFalse(self.governance.exists())
        brief = p.build_alignment_brief(self.root)
        self.assertIn("未初始化分歧", brief["brief_markdown"])
        self.assertIsNone(brief["assets"]["global_rules"].get("source_host"))
        self.pair()
        p.check_prompts(self.root)
        write(self.left, rules("新甲"))
        os.utime(self.left, (1_700_000_000, 1_700_000_000))
        stable = snapshot(self.governance)
        item = p.check_prompts(self.root)["assets"]["global_rules"]
        self.assertEqual((item["status"], item["reason"], item["source_host"]),
                         ("unilateral", "single_host_edit", "antigravity"))
        write(self.right, rules("新乙"))
        self.assertEqual(p.check_prompts(self.root)["advanced"], [])
        before = snapshot(self.root)
        brief = p.build_alignment_brief(self.root, asset_id="global_rules")
        self.assertEqual(snapshot(self.root), before)
        result = brief["assets"]["global_rules"]
        self.assertEqual(result["reason"], "multi_host_conflict")
        self.assertIsNone(result.get("source_host"))
        self.assertEqual(result["ancestor"], "基线")
        self.assertIn("-基线\n+新甲", result["diffs"]["antigravity"])
        self.assertIn("-基线\n+新乙", result["diffs"]["codex"])
        for text in ("多端分歧", "共同祖先", p.SHARED_RULE_PLACEMENT_NOTE, "指定基准端", "@@"):
            self.assertIn(text, brief["brief_markdown"])
        self.assertNotIn("宿主专属\n甲", brief["brief_markdown"])
        self.assertEqual(snapshot(self.governance), stable)

    def test_baselined_skill_missing_override_and_unshare(self):
        for host in (self.a, self.b):
            write(host / "skills/Tool/SKILL.md", rules("共同"))
        p.check_prompts(self.root)
        tool = self.b / "skills/Tool"
        (tool / "SKILL.md").unlink()
        tool.rmdir()
        key = "skills/tool"
        item = p.check_prompts(self.root)["assets"][key]
        self.assertEqual((item["scope"], item["reason"], item["missing_host"]),
                         ("shared", "single_host_delete", "codex"))
        brief = p.build_alignment_brief(self.root, asset_id="skills/Tool")
        self.assertIsNone(brief["assets"][key].get("source_host"))
        for option in ("恢复", "同步删除", "移出共享"):
            self.assertIn(option, brief["brief_markdown"])
        p.update_host_only_override(self.root, "skills/TOOL", action="add")
        self.assertIsNone(p.check_prompts(self.root)["drift_fp"])
        self.assertEqual(p.GovernanceBaseline(self.root).read_ancestor(key), "共同")
        p.update_host_only_override(self.root, key, action="remove")
        self.assertTrue(p.evaluate_prompts(self.root)["drift_fp"])
        p.unshare_asset(self.root, key)
        self.assertIsNone(p.GovernanceBaseline(self.root).read_ancestor(key))
        self.assertEqual(p.evaluate_prompts(self.root)["assets"][key]["scope"], "host_only")
        write(tool / "SKILL.md", rules("共同"))
        self.assertEqual(p.check_prompts(self.root)["advanced"], [key])
        p.unshare_asset(self.root, key, add_override=True)
        self.assertEqual(p.check_prompts(self.root)["advanced"], [])
        self.assertEqual(p.get_prompt_roots(self.root)["host_only_overrides"], [key])
        self.assertEqual(list((self.governance / "ancestors").iterdir()), [])

    def test_new_host_missing_or_default_never_reverses_direction(self):
        self.pair()
        p.check_prompts(self.root)
        before = snapshot(self.governance)
        third = self.root / "丙"
        third.mkdir()
        layouts = dict(p.HOST_LAYOUTS, workbuddy=p.HostLayout("workbuddy", "MAIN.md", None, "tools"))
        p.set_host_root(self.root, "workbuddy", third, layouts=layouts)
        for default in (None, "", "新机默认"):
            if default is not None:
                write(third / "MAIN.md", rules(default))
            entry = p.check_prompts(self.root, layouts=layouts)["assets"]["global_rules"]
            self.assertEqual((entry["status"], entry["reason"]), ("unilateral", "new_host_onboarding"))
            self.assertEqual(entry["target_hosts"], ["workbuddy"])
            self.assertIn(entry["source_host"], ("antigravity", "codex"))
            brief = p.build_alignment_brief(self.root, layouts=layouts)
            self.assertIn("基线", brief["brief_markdown"])
            self.assertEqual(brief["assets"]["global_rules"]["target_hosts"], ["workbuddy"])
            self.assertEqual(snapshot(self.governance), before)
        write(self.left, rules("老端也变了"))
        self.assertEqual(p.check_prompts(self.root, layouts=layouts)["assets"]["global_rules"]["reason"],
                         "multi_host_conflict")
        self.pair()
        write(third / "MAIN.md", rules("基线"))
        self.assertEqual(p.check_prompts(self.root, layouts=layouts)["advanced"], ["global_rules"])
        entry = p.GovernanceBaseline(self.root).read_readonly()["assets"]["global_rules"]
        self.assertEqual(entry["aligned_hosts"], ["antigravity", "codex", "workbuddy"])

    def test_offline_unclassified_and_linked_never_advance(self):
        self.pair()
        for host in (self.a, self.b):
            write(host / "skills/x/SKILL.md", rules("共同"))
        p.check_prompts(self.root)
        before = snapshot(self.governance)
        for path in (self.left, self.right):
            write(path, "未闭合\n~~~")
        skill = self.b / "skills/x"
        skill.rename(self.b / "真实")
        junction(self, skill, self.b / "真实")
        report = p.check_prompts(self.root)
        self.assertEqual(report["assets"]["skills/x"]["status"], "linked")
        self.assertEqual(report["assets"]["global_rules"]["status"], "unclassified")
        self.assertTrue(report["drift_fp"])
        self.a.rename(self.root / "临时离线")
        item = p.check_prompts(self.root)["assets"]["global_rules"]
        self.assertEqual(item["status"], "host_unavailable")
        self.assertEqual(snapshot(self.governance), before)

    def test_warning_fingerprint_uses_status_and_sorted_warning_set_only(self):
        write(self.left, "共享")
        write(self.right, "## 宿主专属\n# 追加")
        fp = p.evaluate_prompts(self.root)["drift_fp"]
        expected = [("global_rules", "conflict", ("content_after_host_section", "missing_host_section"))]
        self.assertEqual(fp, hashlib.sha256(compact(expected).encode()).hexdigest()[:16])
        write(self.left, "更多正文")
        self.assertEqual(p.evaluate_prompts(self.root)["drift_fp"], fp)
        write(self.right, "更多正文")
        aligned = p.evaluate_prompts(self.root)
        self.assertEqual(aligned["assets"]["global_rules"]["status"], "aligned")
        self.assertTrue(aligned["drift_fp"])
        self.assertNotEqual(aligned["drift_fp"], fp)
        self.pair()
        self.assertIsNone(p.evaluate_prompts(self.root)["drift_fp"])


class MetaTests(HubCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.root / "甲", self.root / "乙"
        self.data = self.root / "data"
        self.seen = self.data / "drift_seen"
        self.left = write(self.a / "AGENTS.md", rules("甲端"))
        self.right = write(self.b / "AGENTS.md", rules("乙端"))

    def configure(self):
        p.set_host_root(self.root, "antigravity", self.a)
        p.set_host_root(self.root, "codex", self.b)

    def initialized_peer(self, name, agent=None):
        # M2 的 tools/list 不等待启动同步。真实子进程完成同步后才取只读断言的基线。
        ready = self.root.parent / (name + ".ready")
        bootstrap = """
import runpy, sys
from pathlib import Path
import memhub.mcp_server as server
ready = Path(sys.argv.pop(1))
startup = server._startup
def observed(hub):
    startup(hub)
    ready.touch()
server._startup = observed
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        args = arguments(self.root)
        args[len(FLAGS):len(FLAGS)] = ["-c", bootstrap, str(ready)]
        with patch("tests.test_mcp.arguments", return_value=args):
            peer = PipePeer(self, name, agent=agent)
        peer.initialize()
        deadline = time.monotonic() + 15
        while not ready.exists():
            if time.monotonic() >= deadline or peer.proc.poll() is not None:
                self.fail("未收到启动同步完成信号 " + peer.log.read_text("utf-8"))
            time.sleep(.02)
        return peer

    def test_empty_legacy_and_missing_state_no_files_or_host_reads(self):
        peer = self.initialized_peer("disabled", "codex")
        state = self.hub.local_state
        original = state.read_readonly()
        legacy = dict(original)
        del legacy["host_roots"], legacy["host_only_overrides"]
        for i, saved in enumerate((original, legacy, None), 3):
            if saved is None:
                state.path.unlink()
                state.lock.unlink()
            else:
                state.path.write_bytes(compact(saved).encode())
            before = snapshot(self.root)
            with patch.object(p, "resolve_host_root_dir", side_effect=AssertionError("禁扫")) as probe:
                self.assertFalse(p.evaluate_prompts(self.root)["assets"])
                self.assertFalse(p.check_prompts(self.root)["assets"])
                expected = self.hub.meta()
                self.assertIsNone(PromptDriftWatcher().check_for_meta(self.root, agent="codex"))
                probe.assert_not_called()
            self.assertEqual(peer.call(i, "memory_meta"), expected)
            self.assertEqual(before, snapshot(self.root))

    def test_service_and_unconfigured_agents_skip_scans_and_writes(self):
        default = self.initialized_peer("default")
        unknown = self.initialized_peer("unknown", "../unknown")
        p.set_host_root(self.root, "codex", self.b)
        watcher = PromptDriftWatcher()
        with patch.object(p, "resolve_host_root_dir", side_effect=AssertionError("禁扫")) as probe:
            before = snapshot(self.root)
            self.assertIsNone(watcher.check_for_meta(self.root, agent="codex"))
            self.assertEqual(before, snapshot(self.root))
            self.hub.local_state.update(host_roots={"codex": str(self.b), "antigravity": str(self.a)})
            before = snapshot(self.root)
            expected = self.hub.meta()
            self.assertNotIn("prompt_drift", expected)
            for agent in ("user", "WorkBuddy", "..\\x", "fake"):
                self.assertIsNone(watcher.check_for_meta(self.root, agent=agent))
            probe.assert_not_called()
            self.assertEqual(default.call(3, "memory_meta"), expected)
            self.assertEqual(unknown.call(3, "memory_meta"), expected)
            self.assertEqual(before, snapshot(self.root))

    def test_real_stdio_concurrent_receipts_fingerprint_and_cleanup(self):
        self.configure()
        peers = [self.initialized_peer(f"race-{i}", host) for i, host in
                 enumerate((" CoDeX ", "codex", "antigravity"))]
        before = snapshot(self.root)
        expected = self.hub.meta()
        self.assertEqual(before, snapshot(self.root))
        self.assertFalse(self.seen.exists())
        for peer in peers:
            peer.send(frame("tools/call", 3, name="memory_meta", arguments={}))
        results = [peer.payload(3) for peer in peers]
        alerts = [result.pop("prompt_drift", None) for result in results]
        self.assertEqual(results, [expected] * 3)
        self.assertEqual(sum(a is not None for a in alerts[:2]), 1)
        self.assertEqual(alerts[2]["host"], "antigravity")
        fp = p.evaluate_prompts(self.root)["drift_fp"]
        for alert in filter(None, alerts):
            self.assertEqual(alert["drift_fp"], fp)
            self.assertEqual(alert["command"], "hub.py prompts brief")
            self.assertEqual(alert["assets"][0]["asset_id"], "global_rules")
            self.assertNotIn("甲端", compact(alert))
        self.assertCountEqual([f.name for f in self.seen.iterdir()],
                              [f"{fp}.codex.seen", f"{fp}.antigravity.seen"])
        self.assertEqual({k: v for k, v in snapshot(self.root).items() if "drift_seen" not in k.parts}, before)
        write(self.left, rules("编辑中多写了一行"))
        for peer in peers:
            self.assertEqual(peer.call(4, "memory_meta"), expected)
        write(self.left, "编辑中缺少分区")
        new = peers[0].call(5, "memory_meta")["prompt_drift"]["drift_fp"]
        self.assertNotEqual(fp, new)
        unrelated = write(self.seen / "保留.txt", "不清理")
        before = snapshot(self.root)
        p.check_prompts(self.root, readonly=True)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(p.check_prompts(self.root)["cleaned_seen"], 2)
        self.assertCountEqual(list(self.seen.iterdir()), [unrelated, self.seen / f"{new}.codex.seen"])
        write(self.left, rules("乙端"))
        self.assertEqual(p.check_prompts(self.root)["cleaned_seen"], 1)
        self.assertEqual(list(self.seen.iterdir()), [unrelated])

    def test_db_busy_does_not_consume_receipt(self):
        self.configure()
        peer = self.initialized_peer("retry", "codex")
        wal = self.data / "hub.sqlite3-wal"
        # 启动同步可能留下空 WAL 和 shm。模拟 WAL 已出现、shm 尚未就绪的窗口。
        if wal.exists():
            self.assertEqual(wal.stat().st_size, 0)
        (self.data / "hub.sqlite3-shm").unlink(missing_ok=True)
        write(wal, b"pending")
        try:
            peer.rejected(3, "memory_meta", {}, code="DB_BUSY")
        finally:
            wal.unlink()
        self.assertFalse(self.seen.exists())
        self.assertEqual(peer.call(4, "memory_meta")["prompt_drift"]["host"], "codex")

    def test_stdio_read_only_directory_degrades_and_can_retry(self):
        self.configure()
        self.seen.mkdir()
        # 仅对这个真实子进程的首次回执创建注入只读错误，不修改目录 ACL。
        bootstrap = """
import os, runpy, sys
from pathlib import Path
seen = Path(sys.argv.pop(1))
def deny_once(event, args):
    global seen
    if event == 'open' and seen and isinstance(args[0], str) and args[2] & os.O_CREAT:
        if Path(args[0]).parent == seen:
            seen = None
            raise PermissionError(13, 'read-only directory')
sys.addaudithook(deny_once)
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        args = arguments(self.root)
        args[len(FLAGS):len(FLAGS)] = ["-c", bootstrap, str(self.seen)]
        with patch("tests.test_mcp.arguments", return_value=args):
            peer = PipePeer(self, "denied", agent="codex")
        peer.initialize()
        self.assertEqual(peer.call(3, "memory_meta"), self.hub.meta())
        self.assertEqual(list(self.seen.iterdir()), [])
        self.assertEqual(peer.call(4, "memory_meta")["prompt_drift"]["host"], "codex")


class GovernanceGuardTests(PromptCase):
    def test_only_unchanged_pre_scan_receipts_are_removed(self):
        self.pair()
        # 先建立稳定基线，让扫描期间和扫描后的变更同为单端编辑。
        p.check_prompts(self.root)
        seen = self.root / "data/drift_seen"
        stale, replaced, touched = [write(seen / (c * 16 + ".codex.seen"), "") for c in "abc"]
        original = p.evaluate_prompts

        def during_scan(*args, **kwargs):
            report = original(*args, **kwargs)
            # 同名替换且保留 mtime，另一个同文件仅时间戳变化。
            stamp = replaced.stat().st_mtime_ns
            replaced.rename(self.root / "此前回执")
            write(replaced, "")
            os.utime(replaced, ns=(stamp, stamp))
            os.utime(touched, (1_700_000_000, 1_700_000_000))
            write(self.left, rules("并发修改"))
            alert = PromptDriftWatcher().check_for_meta(self.root, agent="codex")
            self.assertIsNotNone(alert)
            return report

        with patch.object(p, "evaluate_prompts", during_scan):
            report = p.check_prompts(self.root)
        self.assertEqual(report["cleaned_seen"], 1)
        self.assertFalse(stale.exists())
        active = original(self.root)["drift_fp"]
        self.assertCountEqual(list(seen.iterdir()), [replaced, touched, seen / f"{active}.codex.seen"])
        self.assertIsNone(PromptDriftWatcher().check_for_meta(self.root, agent="codex"))

    def test_rebinding_or_override_during_scan_cancels_baseline_publication(self):
        self.pair()
        p.check_prompts(self.root)
        before = snapshot(self.governance)
        self.pair("新共同内容", "新共同内容")
        other = self.root / "另一个根"
        write(other / "AGENTS.md", rules("另一份规则"))
        original = p.evaluate_prompts

        def change_after_read(*args, **kwargs):
            report = original(*args, **kwargs)
            if change == "root":
                p.set_host_root(self.root, "codex", other)
            else:
                p.update_host_only_override(self.root, "skills/另一个资产", action="add")
            return report

        for change in ("root", "override"):
            p.set_host_root(self.root, "codex", self.b)
            with self.subTest(change=change), patch.object(p, "evaluate_prompts", change_after_read):
                self.assertEqual(p.check_prompts(self.root)["advanced"], [])
                self.assertEqual(snapshot(self.governance), before)

    def test_locked_ancestor_does_not_undo_committed_advance_or_unshare(self):
        self.pair()
        p.check_prompts(self.root)
        store = p.GovernanceBaseline(self.root)
        prior = self.governance / store.read_readonly()["assets"]["global_rules"]["ancestor_file"]
        self.pair("新版本", "新版本")
        with prior.open("rb"):
            self.assertEqual(p.check_prompts(self.root)["advanced"], ["global_rules"])
            self.assertEqual(store.read_ancestor("global_rules"), "新版本")
            self.assertTrue(prior.exists())
        current = self.governance / store.read_readonly()["assets"]["global_rules"]["ancestor_file"]
        with current.open("rb"):
            self.assertTrue(p.unshare_asset(self.root, "global_rules")["removed"])
            self.assertNotIn("global_rules", store.read_readonly()["assets"])
            self.assertTrue(current.exists())

    def test_brief_survives_ancestor_retired_after_scan(self):
        self.pair()
        p.check_prompts(self.root)
        self.pair("改动甲", "改动乙")
        original = p.evaluate_prompts

        def retire(*args, **kwargs):
            report = original(*args, **kwargs)
            p.unshare_asset(self.root, "global_rules")
            return report

        with patch.object(p, "evaluate_prompts", retire):
            brief = p.build_alignment_brief(self.root)
        self.assertIsNone(brief["assets"]["global_rules"]["ancestor"])
        self.assertIn("改动甲", brief["brief_markdown"])
        self.assertIn("改动乙", brief["brief_markdown"])

    def test_watch_cache_hit_with_exclusive_file_handle_and_edit_invalidation(self):
        self.pair("甲", "乙")
        watcher = PromptDriftWatcher()
        first = watcher.check_for_meta(self.root, agent="codex")
        handle = _winapi.CreateFile(str(self.left), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            with self.assertRaises(PermissionError):
                self.left.read_bytes()
            second = watcher.check_for_meta(self.root, agent="antigravity")
            self.assertEqual(second["drift_fp"], first["drift_fp"])
        finally:
            _winapi.CloseHandle(handle)
        write(self.left, "缺失专属区")
        third = watcher.check_for_meta(self.root, agent="antigravity")
        self.assertNotEqual(third["drift_fp"], first["drift_fp"])

    def test_real_seen_and_data_junctions_are_never_written_or_cleaned(self):
        self.pair("甲", "乙")
        receipt = write(self.b / "0000000000000000.codex.seen", "保护")
        junction(self, self.root / "data/drift_seen", self.b)
        watcher = PromptDriftWatcher()
        self.assertIsNone(watcher.check_for_meta(self.root, agent="codex"))
        self.assertEqual(cleanup_stale_seen(self.root, active_fp=None), 0)
        self.assertEqual(receipt.read_text("utf-8"), "保护")
        self.assertEqual(list(self.b.glob("*.seen")), [receipt])
        alternate = self.root / "新项目"
        junction(self, alternate / "data", self.root / "data")
        self.assertIsNone(watcher.check_for_meta(alternate, agent="codex"))
        self.assertEqual(cleanup_stale_seen(alternate, active_fp=None), 0)
        self.assertFalse(self.governance.exists())

    def test_recheck_protected_paths_after_configuration(self):
        self.pair()
        p.check_prompts(self.root)
        self.state.update(host_roots={"codex": str(self.root / "data"), "antigravity": str(self.a)})
        report = p.evaluate_prompts(self.root)
        self.assertEqual(report["assets"]["global_rules"]["status"], "host_unavailable")
        self.assertTrue(report["drift_fp"])
        self.assertIsNone(PromptDriftWatcher().check_for_meta(self.root, agent="codex"))
        self.assertFalse((self.root / "data/drift_seen").exists())

    def test_ancestors_cannot_be_redirected_and_cloud_export_is_deferred(self):
        self.pair()
        self.state.update(cloud_dir=str(self.root / "云盘"))
        p.check_prompts(self.root)
        self.assertFalse((self.root / "云盘").exists())
        self.assertFalse((self.root / "data/hub.sqlite3").exists())
        ancestors = self.governance / "ancestors"
        ancestors.rename(self.governance / "旧版本")
        junction(self, ancestors, self.a)
        self.pair("变动", "变动")
        before = snapshot(self.a)
        self.error("INVALID_ARGUMENT", p.check_prompts, self.root)
        self.assertEqual(snapshot(self.a), before)

    def test_third_host_and_explicit_cleanup_use_same_registry(self):
        self.pair()
        third = self.root / "新宿主"
        write(third / "MAIN.md", rules("其他"))
        layouts = dict(p.HOST_LAYOUTS, workbuddy=p.HostLayout("workbuddy", "MAIN.md", None, "tools"))
        p.set_host_root(self.root, "workbuddy", third, layouts=layouts)
        alert = PromptDriftWatcher().check_for_meta(self.root, agent="workbuddy", layouts=layouts)
        self.assertEqual(alert["host"], "workbuddy")
        write(third / "MAIN.md", rules("基线"))
        self.assertEqual(p.check_prompts(self.root, layouts=layouts)["cleaned_seen"], 1)

    def test_receipt_creation_cannot_be_redirected_after_validation(self):
        self.pair("甲", "乙")
        seen = self.root / "data/drift_seen"
        seen.mkdir()
        moved = self.root / "旧回执"
        new = self.root / "转向"
        junction(self, new, self.b)
        original = os.open

        def try_redirect(path, flags, *args, **kwargs):
            if Path(path).parent == seen:
                try:
                    seen.rename(moved)
                except PermissionError:
                    pass
                else:
                    new.rename(seen)
                    self.addCleanup(seen.rename, new)
            return original(path, flags, *args, **kwargs)

        with patch.object(os, "open", try_redirect):
            alert = PromptDriftWatcher().check_for_meta(self.root, agent="codex")
        self.assertEqual(list(self.b.glob("*.seen")), [])
        self.assertTrue((seen / f"{alert['drift_fp']}.codex.seen").is_file())

    def test_new_host_cannot_be_source_when_an_old_host_was_removed(self):
        self.pair()
        p.check_prompts(self.root)
        p.remove_host_root(self.root, "codex")
        third = self.root / "替换端"
        write(third / "MAIN.md", rules("全新默认值"))
        layouts = dict(p.HOST_LAYOUTS, workbuddy=p.HostLayout("workbuddy", "MAIN.md", None, "tools"))
        p.set_host_root(self.root, "workbuddy", third, layouts=layouts)
        item = p.evaluate_prompts(self.root, layouts=layouts)["assets"]["global_rules"]
        self.assertNotEqual(item.get("source_host"), "workbuddy")
        self.assertNotEqual(item.get("reason"), "new_host_onboarding")


class CloudBoundaryTests(HubCase):
    def test_only_memory_namespaces_block_pull(self):
        directory = self.root / "云盘"
        source, dest = Cloud(self.hub), Cloud(Service(self.root / "新机"))
        for cloud in (source, dest):
            cloud.config(directory)
        write(directory / "portable/foo (1).zip", "独立冷备")
        write(directory / "其它目录/file (1).txt", "无关")
        self.hub.record("项目", "fact", "记忆", "同步")
        sid = source.push()["snapshot_id"]
        self.assertEqual(dest.status()["warnings"], [])
        self.assertFalse(dest.pull(sid)["merged"])
        self.assertEqual(dest.hub.meta(scope="项目")["kind_counts"]["fact"], 1)
        relatives = ("根 (1).json", "snapshots/sub/包 (1).zip", "heads/头 (1).json")
        for name in relatives:
            copy = write(directory / name, "冲突")
            self.assertEqual(dest.status()["warnings"], [str(Path(name))])
            with self.assertRaises(HubError) as caught:
                dest.pull(sid)
            self.assertEqual(caught.exception.code, "CLOUD_CONFLICT_COPY")
            copy.unlink()
        for name in reversed(relatives):
            write(directory / name, "冲突")
        self.assertEqual(dest.status()["warnings"], sorted(str(Path(name)) for name in relatives))


class PortableCase(PromptCase):
    def setUp(self):
        super().setUp()
        self.temp_base = runtime(self.root).sandbox
        self.cloud = self.root / "模拟云盘"
        self.cloud.mkdir()
        self.portable = self.cloud / "portable"
        self.device = self.state.update(cloud_dir=str(self.cloud))["device_id"]
        self.pair()


class ExportTests(PortableCase):
    def test_same_size_corrupt_zip_is_replaced_only_by_real_export(self):
        first = portable.export_portable(self.root)
        path = self.portable / (first["bundle_id"] + ".zip")
        original = path.read_bytes()
        path.write_bytes(b"X" + original[1:])
        before = snapshot(self.cloud)
        # ZIP 独占时元数据仍可读，但任何内容读取都会失败。
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            self.assertEqual(len(portable.list_portable_bundles(self.root)["bundles"]), 1)
            preview = portable.export_portable(self.root, dry_run=True)
            self.assertTrue(preview["unchanged"])
            self.assertFalse(preview["exported"])
        finally:
            _winapi.CloseHandle(handle)
        self.assertEqual(snapshot(self.cloud), before)
        fresh = portable.export_portable(self.root)
        self.assertTrue(fresh["exported"])
        self.assertNotEqual(fresh["bundle_id"], first["bundle_id"])
        self.assertEqual(path.read_bytes(), b"X" + original[1:])
        self.assertEqual(portable.build_restore_brief(self.root)["bundle_id"], fresh["bundle_id"])
        self.assertEqual(portable.export_portable(self.root)["reason"], "unchanged")

    def test_central_directory_over_budget_stops_before_cloud_publish(self):
        for i in range(12):
            write(self.a / "skills/demo" / (f"{i}-" + "a" * 100), b"x")
        # 小清单仍合法，仅 ZIP 中央目录的路径和头部总长超过预算。
        with patch.object(portable, "_MAX_METADATA", 1024), self.assertRaisesRegex(HubError, "中央目录"):
            portable.export_portable(self.root)
        self.assertFalse(self.portable.exists())
        self.assertFalse(list(self.temp_base.glob("memhub-portable-*")))

    def test_temp_candidates_never_probe_host_for_writability(self):
        # 独立的模拟程序、数据与宿主目录，仅测试临时区选址走正式模式。
        script = r"""
import json, os, sys
from pathlib import Path
from memhub import portable
from memhub.models import HubError
from memhub.config import Runtime, checked_path, worker_root
root, host = worker_root(sys.argv[1]), Path(sys.argv[2])
if not host.is_relative_to(root) or not checked_path(host).is_dir():
    raise RuntimeError("隔离工作进程宿主不属于样例")
paths = Runtime(root / "程序", root / "个人数据")
# Windows 沙箱可向继承的 LOCALAPPDATA 追加包目录，在子进程内指定待测候选。
for key, candidate in zip(("TMPDIR", "TEMP", "TMP", "LOCALAPPDATA"), map(Path, sys.argv[3:]), strict=True):
    if not candidate.is_relative_to(root) or not checked_path(candidate).is_dir():
        raise RuntimeError(f"{key} 必须指向隔离样例")
    os.environ[key] = str(candidate)
writes = []
def observe(event, args):
    if event == "open" and not args[2] & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC):
        return
    if event in ("open", "os.mkdir", "os.remove") and isinstance(args[0], str):
        if Path(args[0]).is_relative_to(host):
            writes.append(event)
sys.addaudithook(observe)
try:
    portable.export_portable(paths)
except HubError as exc:
    print(str(exc), file=sys.stderr)
    print(json.dumps([exc.code, writes]))
else:
    print(json.dumps(["exported", writes]))
"""
        (self.a / "Temp").mkdir()
        (self.root / "程序").mkdir()
        LocalState(self.root / "个人数据").update(host_roots=self.state.read_readonly()["host_roots"],
                                                cloud_dir=str(self.cloud))
        before = snapshot(self.a)
        def export(*candidates):
            result = subprocess.run([PYTHON, *FLAGS, "-c", script, self.root, self.a, *candidates], cwd=ROOT,
                                    env=environment(self.root), capture_output=True, encoding="utf-8", timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout), result.stderr

        report, diagnostic = export(self.a, self.a, self.a, self.a)
        self.assertEqual(report, ["INVALID_ARGUMENT", []], diagnostic)
        self.assertFalse(self.portable.exists())
        # 第一项指向宿主，第二项指向云盘，第三项包含两者，最后一个候选安全。
        (self.root / "用户/Temp").mkdir(parents=True)
        report, diagnostic = export(self.a, self.cloud, self.root, self.root / "用户")
        self.assertEqual(report, ["exported", []], diagnostic)
        self.assertEqual(snapshot(self.root / "用户/Temp"), {})
        self.assertEqual(snapshot(self.a), before)

    def test_path_segments_and_query_parameters_cannot_mask_secrets(self):
        samples = ["/v1/files?token=DEMO_ONLY", "GET /items?api_key=sk-TESTONLY000000",
                   "/items?id=2&client_secret=SYNTHETIC", "/v1/auth/Bearer FAKE_ONLY",
                   "/profile/Basic c2FtcGxl", "C:/cfg/eyJdummy.payload.signature"]
        samples.extend("/cache/" + prefix + "TESTONLY000000" for prefix in
                       ("sk-", "AIza", "ghp_", "github_pat_", "xoxb-", "AKIA", "ASIA", "glpat-"))
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertEqual(portable.scan_secret_hits(sample.encode())[:2], (True, {"密钥": 1}))
        normal = r"C:/notes/demo.txt E:\codex\项目\AGENTS.md sample@example.org 13812345678"
        self.assertEqual(portable.scan_secret_hits(normal.encode())[:2], (False, {}))
        write(self.left, normal)
        write(self.right, samples[0])
        write(self.a / "rules/query.md", samples[1])
        report = portable.export_portable(self.root)
        self.assertEqual([s["hits"] for s in report["skipped"]], [{"密钥": 1}, {"密钥": 1}])
        self.assertNotIn("DEMO_ONLY", compact(report))
        with zipfile.ZipFile(self.portable / (report["bundle_id"] + ".zip")) as package:
            self.assertEqual(package.namelist(), ["antigravity/AGENTS.md"])
            self.assertEqual(package.read("antigravity/AGENTS.md"), normal.encode())

    def test_selective_skip_single_read_and_raw_bytes(self):
        raw = b"\xef\xbb\xbf" + "C:\\Users\\Demo\\note.txt\r\na@example.org 13812345678  \r\n".encode()
        write(self.left, raw)
        write(self.a / "rules/one.md", "宿主专属")
        write(self.b / "rules/excluded.md", "不在白名单")
        home = self.b / "skills/工具"
        write(home / "SKILL.md", "工具")
        write(home / "data.bin", b"\xff\x80\x00")
        write(home / "password.txt", "sk-0123456789abcde\nsk-1234567890abcde")
        write(home / "pem.txt", f"{fixture_header()}\nNEVER_PRINT\n-----END PRIVATE KEY-----")
        write(home / "opaque.bin", b"\xff" + fixture_header('RSA').encode("ascii") + b"\x00")
        for name in ("local_state.json", "baseline/x.txt", ".git/config", "x.key", "a.pyc", "__pycache__/x"):
            write(home / name, "不能入包")
        write(home / "huge.bin", b"x" * (p.MAX_FILE_BYTES + 1))
        write(self.b / "skills/.system/SKILL.md", "隐藏")
        (home / "hard").hardlink_to(write(self.root / "外部", "绝不读取"))
        junction(self, self.b / "skills/链接", self.a)
        junction(self, home / "嵌套", self.a)
        plan = portable.collect_portable_plan(self.root)
        self.assertFalse(self.portable.exists())
        self.assertNotIn("NEVER_PRINT", compact(plan))
        # 在敏感扫描时替换源文件。发布必须沿用已核验过的字节。
        original = portable.scan_secret_hits

        def swap(data):
            if data == raw:
                write(self.left, "sk-0123456789abcde")
            return original(data)

        with patch.object(portable, "scan_secret_hits", swap):
            report = portable.export_portable(self.root)
        self.assertNotEqual(self.left.read_bytes(), raw)
        self.assertEqual(report["content_sha256"], plan["content_sha256"])
        key = report["bundle_id"]
        with zipfile.ZipFile(self.portable / f"{key}.zip") as package:
            self.assertCountEqual(package.namelist(), ["antigravity/AGENTS.md", "antigravity/rules/one.md",
                                  "codex/AGENTS.md", "codex/skills/工具/SKILL.md", "codex/skills/工具/data.bin"])
            self.assertEqual(package.read("antigravity/AGENTS.md"), raw)
            self.assertEqual(package.read("codex/skills/工具/data.bin"), b"\xff\x80\x00")
        manifest = json.loads((self.portable / f"{key}.manifest.json").read_bytes())
        self.assertEqual(manifest["skipped"], report["skipped"])
        skipped = {s["path"]: s for s in report["skipped"]}
        for name, hits in (("password.txt", {"密钥": 2}), ("pem.txt", {"私钥": 1}), ("opaque.bin", {"私钥": 1})):
            path = "codex/skills/工具/" + name
            self.assertEqual(skipped[path], dict(path=path, hits=hits))
        self.assertEqual(skipped["codex/skills/链接"]["reason"], "linked_skill_dir")
        for secret in ("sk-0123456789", "NEVER_PRINT", "PRIVATE KEY-----", str(self.root), "a@example.org"):
            self.assertNotIn(secret, compact([manifest, report]))

    def test_check_dry_run_publish_order_dedup_and_latest_valid_pair(self):
        before = snapshot(self.root)
        preview = portable.export_portable(self.root, dry_run=True)
        self.assertFalse(preview["exported"])
        self.assertEqual(preview["reason"], "dry_run")
        self.assertEqual(before, snapshot(self.root))
        self.assertNotIn("export", p.check_prompts(self.root, readonly=True))
        self.assertEqual(before, snapshot(self.root))
        self.assertNotIn("export", p.check_prompts(self.root, export=False))
        self.assertFalse(self.portable.exists())
        old = self.state.path.read_bytes()
        opened, original = [], Path.open

        def watch(path, mode="r", *args, **kwargs):
            if path.is_relative_to(self.cloud) and any(c in mode for c in "wx+a"):
                opened.append((path.name, mode))
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", watch):
            first = p.check_prompts(self.root)["export"]
        key = first["bundle_id"]
        self.assertTrue(first["exported"])
        self.assertTrue(key.startswith(self.device + "_"))
        self.assertEqual(opened, [(f"{key}.zip", "xb"), (f"{key}.manifest.json", "xb")])
        self.assertEqual(first["content_sha256"], preview["content_sha256"])
        before = snapshot(self.cloud)
        unchanged = portable.export_portable(self.root)
        self.assertEqual((unchanged["exported"], unchanged["reason"]), (False, "unchanged"))
        self.assertEqual(before, snapshot(self.cloud))
        forced = portable.export_portable(self.root, force=True)
        self.assertTrue(forced["exported"])
        self.assertNotEqual(key, forced["bundle_id"])
        write(self.left, rules("基线", "只改宿主区"))
        newer = portable.export_portable(self.root)
        self.assertTrue(newer["exported"])
        self.assertNotEqual(first["content_sha256"], newer["content_sha256"])
        (self.portable / (newer["bundle_id"] + ".zip")).unlink()
        self.assertTrue(portable.export_portable(self.root)["exported"])
        self.assertEqual(self.state.path.read_bytes(), old)
        self.assertEqual([x.name for x in self.cloud.iterdir()], ["portable"])
        self.assertFalse(list(self.cloud.rglob("*.tmp")))
        self.assertFalse((self.root / "data/hub.sqlite3").exists())

    def test_export_does_not_touch_snapshots_heads_or_watermarks(self):
        hub = Service(self.root)
        cloud = Cloud(hub)
        cloud.config(self.cloud)
        hub.record("项目", "fact", "记忆", "正文")
        cloud.push()
        old = cloud.status()
        files = snapshot(self.cloud)
        state = self.state.path.read_bytes()
        self.assertTrue(portable.export_portable(self.root)["exported"])
        self.assertEqual(old, cloud.status())
        self.assertEqual(files, {k: v for k, v in snapshot(self.cloud).items() if k.parts[0] != "portable"})
        self.assertEqual(state, self.state.path.read_bytes())
        write(self.left, rules("新的待备份规则"))
        write(self.portable / "foo (1).zip", b"unrelated")
        prior = snapshot(self.portable)
        hub.record("项目", "fact", "新记忆", "自动推送")
        self.assertTrue(cloud.auto_push(idle_seconds=900)["pushed"])
        self.assertEqual(snapshot(self.portable), prior)
        self.assertFalse(cloud.status()["warnings"])

    def test_check_degrades_on_real_publish_failure_without_resetting_baseline(self):
        self.portable.write_text("普通文件占用目录名", "utf-8")
        result = p.check_prompts(self.root)
        self.assertFalse(result["export"]["exported"])
        self.assertTrue(result["warnings"])
        self.assertEqual(p.GovernanceBaseline(self.root).read_ancestor("global_rules"), "基线")
        self.assertEqual(self.portable.read_text("utf-8"), "普通文件占用目录名")

    def test_no_state_no_cloud_and_invalid_device_are_never_initialized(self):
        blank = self.root / "空白"
        blank.mkdir()
        for fn in (portable.export_portable, portable.list_portable_bundles, portable.build_restore_brief):
            self.error("NOT_CONFIGURED", fn, blank)
        self.assertEqual(snapshot(blank), {})
        self.state.update(cloud_dir=None)
        before = snapshot(self.root)
        for fn in (portable.export_portable, portable.list_portable_bundles, portable.build_restore_brief):
            self.error("NOT_CONFIGURED", fn, self.root)
        self.assertEqual(snapshot(self.root), before)
        self.state.path.write_bytes(compact(dict(self.state.read_readonly(), device_id="坏标识",
                                                 cloud_dir=str(self.cloud))).encode())
        self.error("INVALID_STATE", portable.export_portable, self.root)
        self.assertFalse(self.portable.exists())

    def test_host_cloud_and_reparse_point_guards(self):
        for path in (self.root, self.root / "data", self.a, self.root / "views", self.root / "integrations"):
            path.mkdir(exist_ok=True)
            self.state.update(cloud_dir=str(path))
            self.error("INVALID_ARGUMENT", portable.export_portable, self.root)
            self.assertFalse((path / "portable").exists())
        self.state.update(cloud_dir=str(self.cloud))
        junction(self, self.portable, self.b)
        before = snapshot(self.b)
        for fn in (portable.export_portable, portable.list_portable_bundles, portable.build_restore_brief):
            self.error("INVALID_ARGUMENT", fn, self.root)
        self.assertEqual(before, snapshot(self.b))

    def test_exclusive_publication_and_incomplete_pairs(self):
        with patch.object(portable, "now", return_value="2026-12-13T08:09:10.123456Z"):
            record = portable.export_portable(self.root)
            before = snapshot(self.cloud)
            with self.assertRaises(FileExistsError):
                portable.export_portable(self.root, force=True)
            self.assertEqual(before, snapshot(self.cloud))
        key = record["bundle_id"]
        write(self.portable / "orphan.zip", b"unpaired")
        write(self.portable / "bad.manifest.json", "{")
        self.assertEqual([b["bundle_id"] for b in portable.list_portable_bundles(self.root)["bundles"]], [key])
        (self.portable / f"{key}.zip").unlink()
        self.assertEqual(portable.list_portable_bundles(self.root)["bundles"], [])
        self.assertTrue(portable.export_portable(self.root)["exported"])
        self.assertFalse(list(self.temp_base.glob("memhub-portable-*")))

    def test_check_excludes_secret_body_from_combined_report(self):
        write(self.left, rules("sk-abcdefgh0123456789"))
        result = p.check_prompts(self.root)
        self.assertTrue(result["export"]["exported"])
        self.assertNotIn("sk-abcdefgh", compact(result))
        self.assertEqual(result["export"]["skipped"], [dict(path="antigravity/AGENTS.md", hits={"密钥": 1})])

    def test_malformed_sidecar_never_suppresses_next_export(self):
        result = portable.export_portable(self.root)
        manifest = self.portable / (result["bundle_id"] + ".manifest.json")
        data = json.loads(manifest.read_bytes())
        for broken in (dict(schema_version=True), dict(skipped="not-a-list"), dict(zip_sha256="bad")):
            manifest.write_bytes(compact(data | broken).encode())
            self.assertFalse(portable.list_portable_bundles(self.root)["bundles"])
        self.assertTrue(portable.export_portable(self.root)["exported"])

    def test_local_zip_cannot_be_rewritten_during_publication(self):
        original = Path.open
        attempted = []

        def publish(path, mode="r", *args, **kwargs):
            if path.parent == self.portable and path.suffix == ".zip" and mode == "xb":
                for local in self.temp_base.glob("memhub-portable-*/*.zip"):
                    attempted.append(local.name)
                    try:
                        local.write_bytes(b"altered")
                    except PermissionError:
                        pass
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", publish):
            item = portable.export_portable(self.root)
        package = self.portable / (item["bundle_id"] + ".zip")
        self.assertEqual(attempted, [package.name])
        self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), item["zip_sha256"])
        self.assertEqual(package.stat().st_size, item["zip_size"])
        self.assertFalse(list(self.temp_base.glob("memhub-portable-*")))


class RestoreTests(PortableCase):
    def setUp(self):
        super().setUp()
        self.source = ("使用 C:\\Users\\Demo\\doc.md 和 D:/notes/demo.txt\n\"E:\\My Files\\a.txt\"\r\n"
                       "参见F:\\中文\\目录。清单见 `G:/归档/笔记.md`，https://example.org/ 忽略。")
        write(self.left, self.source)
        write(self.b / "skills/x/SKILL.md", rules("共享"))
        write(self.b / "skills/x/img.bin", b"\xffE:/no_path")
        self.record = portable.export_portable(self.root)
        self.key = self.record["bundle_id"]
        self.archive = self.portable / f"{self.key}.zip"
        self.side = self.portable / f"{self.key}.manifest.json"
        self.new = self.root / "新机"
        self.new.mkdir()
        self.target = write(self.new / "甲/AGENTS.md", "已经存在")
        (self.new / "乙").mkdir()
        self.new_state = LocalState(self.new)
        self.new_state.update(cloud_dir=str(self.cloud))
        self.staging = self.new / "data/staging"

    def configure(self):
        p.set_host_root(self.new, "antigravity", self.new / "甲")
        p.set_host_root(self.new, "codex", self.new / "乙")

    def test_dynamic_host_scan_drift_and_portable_round_trip(self):
        key = "2nd_agent"
        third = self.root / "丙"
        source = write(third / "AGENTS.md", rules("基线"))
        skill = write(third / "skills/demo/SKILL.md", rules("工具"))
        write(third / "rules/private.md", "未授权入口")
        self.pair()
        p.set_host_root(self.root, key, third)
        self.assertEqual(self.state.read_readonly()["host_roots"][key], str(third))
        report = p.check_prompts(self.root, export=False)
        self.assertIn("global_rules", report["advanced"])
        self.assertTrue(report["assets"]["skills/demo"]["hosts"][key]["has_main"])
        write(source, rules("丙改动"))
        watcher = PromptDriftWatcher()
        self.assertIsNone(watcher.check_for_meta(self.root, agent="unbound"))
        alert = watcher.check_for_meta(self.root, agent=key)
        self.assertEqual(alert["host"], key)
        self.assertIsNone(watcher.check_for_meta(self.root, agent=key))
        self.assertEqual(p.evaluate_prompts(self.root)["assets"]["global_rules"]["source_host"], key)
        bundle = portable.export_portable(self.root)["bundle_id"]
        with zipfile.ZipFile(self.portable / f"{bundle}.zip") as archive:
            self.assertEqual({n for n in archive.namelist() if n.startswith(key + "/")},
                             {f"{key}/AGENTS.md", f"{key}/skills/demo/SKILL.md"})
        self.configure()
        brief = portable.build_restore_brief(self.new, bundle_id=bundle)
        self.assertEqual(brief["unconfigured_hosts"], [key])
        stage = Path(brief["staging_dir"]) / key
        for path in (source, skill):
            self.assertEqual((stage / path.relative_to(third)).read_bytes(), path.read_bytes())
        write(source, rules("基线"))
        self.assertEqual(p.check_prompts(self.root, export=False)["cleaned_seen"], 1)
        p.remove_host_root(self.root, key)
        self.assertNotIn(key, self.state.read_readonly()["host_roots"])

    def test_portable_injected_layout_replaces_generic_entries(self):
        third = self.root / "丙"
        write(third / "AGENTS.md", "通用规则")
        write(third / "MAIN.md", "自定义规则")
        write(third / "tools/demo/SKILL.md", "自定义工具")
        layouts = {"other": p.HostLayout("other", "MAIN.md", None, "tools")}
        p.set_host_root(self.root, "other", third, layouts=layouts)
        bundle = portable.export_portable(self.root, layouts=layouts)["bundle_id"]
        self.configure()
        self.error("INVALID_ARGUMENT", portable.build_restore_brief, self.new, bundle_id=bundle)
        self.assertFalse(self.staging.exists())
        brief = portable.build_restore_brief(self.new, bundle_id=bundle, layouts=layouts)
        stage = Path(brief["staging_dir"]) / "other"
        self.assertFalse((stage / "AGENTS.md").exists())
        self.assertEqual((stage / "MAIN.md").read_text("utf-8"), "自定义规则")
        self.assertEqual((stage / "tools/demo/SKILL.md").read_text("utf-8"), "自定义工具")

    def test_new_machine_explicit_opt_in_paths_conflicts_and_guardrails(self):
        before = snapshot(self.new)
        for fn in (portable.build_restore_brief, portable.list_portable_bundles):
            self.error("NOT_CONFIGURED", fn, self.new)
        self.assertEqual(snapshot(self.new), before)
        self.configure()
        prior = snapshot(self.new)
        bundles = portable.list_portable_bundles(self.new)["bundles"]
        self.assertEqual([b["bundle_id"] for b in bundles], [self.key])
        self.assertEqual(snapshot(self.new), prior)
        brief = portable.build_restore_brief(self.new, bundle_id=self.key)
        stage = self.staging / f"restore_{self.key}"
        self.assertEqual(Path(brief["staging_dir"]), stage)
        self.assertEqual((stage / "antigravity/AGENTS.md").read_bytes(), self.source.encode())
        self.assertEqual((stage / "codex/skills/x/img.bin").read_bytes(), b"\xffE:/no_path")
        self.assertEqual(brief["conflicts"], ["antigravity/AGENTS.md"])
        self.assertEqual({row["original"] for row in brief["path_table"]},
                         {"C:\\Users\\Demo\\doc.md", "D:/notes/demo.txt", "E:\\My Files\\a.txt",
                          "F:\\中文\\目录", "G:/归档/笔记.md"})
        markdown = brief["brief_markdown"]
        self.assertEqual([g["title"] for g in brief["guardrails"]],
                         ["先审后写", "默认保真", "禁静默覆盖", "确认门禁与验真"])
        for text in ("默认全部否决", "逐项批准", "覆盖 / 合并 / 跳过", "明确授权", "先备份", "最终 Diff",
                     "原样写入清单", "D:/notes/demo.txt", "目标同名", "SHA-256"):
            self.assertIn(text, markdown)
        for rule in brief["guardrails"]:
            self.assertIn(rule["title"], markdown)
            self.assertIn(rule["text"], markdown)
        self.assertEqual(len(brief["files"]), 4)
        for entry in brief["files"]:
            self.assertEqual(entry["sha256"], hashlib.sha256((stage / entry["path"]).read_bytes()).hexdigest())
            self.assertIn(entry["sha256"], markdown)
            self.assertIn(entry["path"], markdown)
        self.assertEqual({k: v for k, v in snapshot(self.new).items()
                          if not k.is_relative_to("data/staging")}, prior)
        stage_before = snapshot(stage)
        self.assertEqual(portable.build_restore_brief(self.new)["bundle_id"], self.key)
        self.assertEqual(snapshot(stage), stage_before)
        changed = write(stage / "antigravity/AGENTS.md", "本地核对稿")
        with self.assertRaises(HubError):
            portable.build_restore_brief(self.new)
        self.assertEqual(changed.read_text("utf-8"), "本地核对稿")

    def test_latest_first_device_specific_dedup_and_missing_bundle(self):
        self.configure()
        self.assertTrue(portable.export_portable(self.new)["exported"])
        later = portable.export_portable(self.root, force=True)
        ordered = portable.list_portable_bundles(self.new)["bundles"]
        self.assertEqual(len(ordered), 3)
        self.assertEqual(ordered[0]["bundle_id"], later["bundle_id"])
        self.assertEqual(portable.build_restore_brief(self.new)["bundle_id"], later["bundle_id"])
        self.assertEqual(portable.build_restore_brief(self.new, bundle_id=self.key)["bundle_id"], self.key)
        with self.assertRaises(HubError):
            portable.build_restore_brief(self.new, bundle_id="../other")

    def test_tampered_digest_and_wrong_size_rejected_before_staging(self):
        self.configure()
        raw = self.archive.read_bytes()
        for content in (raw + b"x", b"X" + raw[1:]):
            self.archive.write_bytes(content)
            with self.assertRaises(HubError):
                portable.build_restore_brief(self.new, bundle_id=self.key)
            self.assertFalse(self.staging.exists())

    def forge(self, members):
        # 连内容摘要也匹配，只能由成员策略拒绝。Windows 的 writestr 会规范化反斜杠，
        # 所以直接给 ZipInfo 指定归档内的原名。
        pairs = []
        with zipfile.ZipFile(self.archive, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, raw in members:
                info = name if isinstance(name, zipfile.ZipInfo) else zipfile.ZipInfo(name)
                if isinstance(name, str):
                    info.filename = name
                archive.writestr(info, raw, compress_type=zipfile.ZIP_DEFLATED)
                pairs.append((info.filename, hashlib.sha256(raw).hexdigest()))
        meta = json.loads(self.side.read_bytes())
        meta.update(zip_size=self.archive.stat().st_size,
                    zip_sha256=hashlib.sha256(self.archive.read_bytes()).hexdigest(),
                    content_sha256=hashlib.sha256(compact(sorted(pairs)).encode()).hexdigest(),
                    total_bytes=sum(len(raw) for _, raw in members), file_count=len(members))
        self.side.write_bytes(compact(meta).encode())

    def test_reject_unsafe_zip_names_links_and_duplicate_destinations(self):
        self.configure()
        link = zipfile.ZipInfo("codex/skills/test/link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        bad = ("../exit", "/absolute", "codex/skills/x/../out", "codex/skills/x/..\\out",
               "codex\\skills\\x\\good", "codex/skills/x/D:/file", "codex/skills/x/asset:stream",
               "codex/skills/x/NUL.txt", "codex/skills/x/dir. /out", "codex/skills/x/.env",
               "baseline/meta", "codex/skills/x/baseline/old", "codex/skills/x/LOCAL_STATE.JSON",
               "baseline/AGENTS.md", "com9/AGENTS.md", "2nd_agent/rules/extra.md", "-other/AGENTS.md",
               "other/config.toml", "codex/config.toml", "codex/skills/x/file.key", link, "codex/agents.MD")
        for name in bad:
            with self.subTest(member=name):
                self.forge([("codex/AGENTS.md", b"ok"), (name, b"bad")])
                self.error("INVALID_ARGUMENT", portable.build_restore_brief, self.new, bundle_id=self.key)
                self.assertFalse(self.staging.exists())

    def test_reject_member_and_total_size_before_writing(self):
        self.configure()
        self.forge([("codex/AGENTS.md", b"a" * (p.MAX_FILE_BYTES + 1))])
        self.error("INVALID_ARGUMENT", portable.build_restore_brief, self.new)
        self.forge([("codex/AGENTS.md", b"a" * 512), ("codex/skills/x/file", b"b" * 512)])
        # 外层清单谎报较小体积，成员实际总量必须独立复核。
        data = json.loads(self.side.read_bytes())
        self.side.write_bytes(compact(dict(data, total_bytes=512)).encode())
        with patch.object(portable, "MAX_TOTAL_BYTES", 900), self.assertRaisesRegex(HubError, "解压体积超限"):
            portable.build_restore_brief(self.new)
        self.assertFalse(self.staging.exists())

    def test_staging_and_target_junctions_never_followed(self):
        self.configure()
        before = snapshot(self.new / "甲")
        junction(self, self.staging, self.new / "甲")
        self.error("INVALID_ARGUMENT", portable.build_restore_brief, self.new)
        self.assertEqual(before, snapshot(self.new / "甲"))

    def test_existing_restore_directory_junction_is_rejected(self):
        self.configure()
        stage = self.staging / f"restore_{self.key}"
        junction(self, stage, self.new / "乙")
        self.error("INVALID_ARGUMENT", portable.build_restore_brief, self.new)
        self.assertEqual(snapshot(self.new / "乙"), {})


class PromptCliTests(IsolatedCase):
    def configure_cloud(self):
        folder = self.root / "宿主"
        write(folder / "AGENTS.md", rules("正文"))
        p.set_host_root(self.root, "codex", folder)
        cloud = self.root / "云盘"
        cloud.mkdir()
        self.state.update(cloud_dir=str(cloud))
        return cloud

    def test_bad_manifest_numbers_and_hit_types_cannot_break_listing(self):
        cloud = self.configure_cloud()
        good, bad = [portable.export_portable(self.root, force=True)["bundle_id"] for _ in range(2)]
        side = cloud / "portable" / (bad + ".manifest.json")
        original = json.loads(side.read_bytes())
        for hits in ({"邮箱": 1}, {"密钥": False}, {"密钥": 0}, {"私钥": -1}, {"密钥": 2.0}):
            with self.subTest(hits=hits):
                malformed = dict(original, skipped=[dict(path="codex/s", hits=hits)])
                side.write_bytes(compact(malformed).encode())
                keys = [m["bundle_id"] for m in portable.list_portable_bundles(self.root)["bundles"]]
                self.assertEqual(keys, [good])
        for value in ("NaN", "Infinity", "-Infinity", "1e999"):
            with self.subTest(value=value):
                side.write_bytes((compact(original)[:-1] + ',"unexpected":' + value + '}').encode())
                self.assertEqual(len(portable.list_portable_bundles(self.root)["bundles"]), 1)
        side.write_bytes(compact(dict(original, skipped=[dict(path="codex/s", hits={"密钥": "overflow"})]))
                         .replace('"overflow"', "1e999").encode())
        self.assertEqual([m["bundle_id"] for m in self.cli("restore-brief", "--list")["bundles"]], [good])

    def test_list_markdown_and_json_precedence(self):
        self.configure_cloud()
        args = ("restore-brief", "--list", "--format", "markdown")
        self.assertIn("暂无", self.cli(*args, json_mode=False))
        item = portable.export_portable(self.root)
        before = snapshot(self.root)
        markdown = self.cli(*args, json_mode=False)
        self.assertTrue(markdown.startswith("# "))
        self.assertIn(item["bundle_id"], markdown)
        self.assertIn(item["created_at"], markdown)
        self.assertEqual(self.cli(*args)["bundles"][0]["bundle_id"], item["bundle_id"])
        self.assertEqual(snapshot(self.root), before)

    def cli(self, *args, json_mode=True, error=None):
        cmd = [PYTHON, *FLAGS, ENTRY, "--root", self.root, "prompts", *args]
        if json_mode:
            cmd.append("--json")
        reply = subprocess.run(cmd, cwd=ROOT, env=environment(self.root), capture_output=True,
                               encoding="utf-8", timeout=20)
        self.assertFalse(list((self.root / "data").glob("hub.sqlite3*")))
        self.assertEqual(reply.returncode, 0 if error is None else 2, reply.stderr)
        if error:
            self.assertFalse(reply.stdout)
            self.assertEqual(json.loads(reply.stderr)["error"]["code"], error)
            return
        return json.loads(reply.stdout) if json_mode else reply.stdout

    def test_whole_cli_on_cold_root_never_opens_memory_database(self):
        self.assertEqual(self.cli("roots"), {"host_roots": {}, "host_only_overrides": []})
        self.assertFalse(self.cli("check")["assets"])
        self.cli("restore-brief", "--list", error="NOT_CONFIGURED")
        self.assertEqual(snapshot(self.root), {})
        for host in ("antigravity", "codex"):
            folder = self.root / host
            write(folder / "AGENTS.md", rules("共同", host))
            self.assertEqual(self.cli("set-root", "--host", host, "--path", folder)["host_roots"][host],
                             str(folder))
        self.cli("override", "--add", "global_rules", "--remove", "global_rules", error="INVALID_ARGUMENT")
        self.assertEqual(self.cli("override", "--add", "skills/T")["host_only_overrides"], ["skills/t"])
        self.assertFalse(self.cli("override", "--remove", "skills/t")["host_only_overrides"])
        cloud = self.root / "云盘"
        cloud.mkdir()
        self.state.update(cloud_dir=str(cloud))
        before = snapshot(self.root)
        self.cli("check", "--readonly")
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(self.cli("check", "--no-export")["advanced"], ["global_rules"])
        write(self.root / "codex/AGENTS.md", rules("调整后"))
        self.assertIn("单边修改", self.cli("brief", "--asset", "global_rules", "--format", "markdown",
                                         json_mode=False))
        data = json.loads(self.cli("brief", "--format", "json", json_mode=False))
        self.assertEqual(data["assets"]["global_rules"]["source_host"], "codex")
        self.assertEqual(self.cli("export", "--dry-run")["reason"], "dry_run")
        self.assertEqual(snapshot(cloud), {})
        first = self.cli("check")["export"]
        self.assertTrue(first["exported"])
        self.assertEqual(self.cli("export")["reason"], "unchanged")
        self.assertTrue(self.cli("export", "--force")["exported"])
        bundles = self.cli("restore-brief", "--list")["bundles"]
        self.assertEqual(len(bundles), 2)
        brief = self.cli("restore-brief", "--bundle", first["bundle_id"], "--format", "markdown")
        self.assertEqual(brief["bundle_id"], first["bundle_id"])
        self.assertTrue(Path(brief["staging_dir"]).is_relative_to(self.root / "data/staging"))
        self.assertIn("禁静默覆盖", self.cli("restore-brief", "--format", "markdown", json_mode=False))
        result = self.cli("unshare", "--asset", "global_rules", "--add-override")
        self.assertTrue(result["removed"])
        self.assertEqual(result["host_only_overrides"], ["global_rules"])
        self.assertNotIn("codex", self.cli("remove-root", "--host", "codex")["host_roots"])

    def test_cli_readonly_and_errors_keep_existing_state_untouched(self):
        # 存在同名不可用文件时也能工作，防止意外创建只读 Service。
        db = write(self.root / "data/hub.sqlite3", b"unavailable")
        handle = _winapi.CreateFile(str(db), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            reply = subprocess.run([PYTHON, *FLAGS, ENTRY, "--json", "--root", self.root, "prompts",
                                    "check", "--readonly"], cwd=ROOT, env=environment(self.root),
                                   capture_output=True, encoding="utf-8", timeout=20)
            self.assertEqual(reply.returncode, 0, reply.stderr)
            self.assertEqual(json.loads(reply.stdout)["assets"], {})
        finally:
            _winapi.CloseHandle(handle)
        self.assertEqual(db.read_bytes(), b"unavailable")
        self.assertEqual(list(db.parent.iterdir()), [db])
