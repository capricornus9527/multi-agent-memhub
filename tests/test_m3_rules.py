import codecs
from hashlib import sha256
from unittest.mock import patch

from memhub import prompts, rules_writer as rules, sync
from memhub.models import HubError
from tests.common import HubCase


class RulesTests(HubCase):
    def setUp(self):
        super().setUp()
        self.files = {}
        for host in ("codex", "antigravity"):
            folder = self.root.parent / host
            folder.mkdir()
            prompts.set_host_root(self.root, host, str(folder))
            path = folder / "AGENTS.md"
            text = ("前言\n<!-- MEMOBRIDGE:SHARED:START -->\n旧规则\n"
                    "<!-- MEMOBRIDGE:SHARED:END -->\n## 宿主专属\n" + host + "\n")
            path.write_bytes(codecs.BOM_UTF8 + text.replace("\n", "\r\n").encode())
            self.files[host] = path
        self.path = self.files["codex"]
        self.before = self.path.read_bytes()

    def write(self, text="新规则", host="codex", **kw):
        return rules.propose_or_apply(self.hub, host_id=host, content=text,
                                      change="explicit", reason="测试", **kw)

    def test_sync_undo(self):
        result = self.write(host="*")
        for host, path in self.files.items():
            self.assertTrue(path.read_bytes().endswith((host + "\r\n").encode()))
            self.assertIn("新规则", path.read_text("utf8"))
        op = next(row for row in result["items"] if row["host_id"] == "codex")
        self.path.write_bytes(self.path.read_bytes() + b"more\r\n")
        rules.undo(self.hub, op["op_id"])
        self.assertEqual(self.before + b"more\r\n", self.path.read_bytes())

    def test_overlap(self):
        key = self.write()["op_id"]
        self.path.write_bytes(self.path.read_bytes().replace("新规则".encode(), b"mine"))
        self.assertEqual("conflict", rules.undo(self.hub, key)["status"])
        self.assertIn(b"mine", self.path.read_bytes())

    def test_mechanical_and_reverse_deletion(self):
        dup = self.before.replace(b":START -->\r\n", b":START -->\r\n" + "旧规则\r\n".encode())
        self.path.write_bytes(dup)
        op = rules.propose_or_apply(self.hub, host_id="codex", change="mechanical", reason="去重",
                                    content="旧规则")
        self.assertEqual(op["status"], "applied")
        self.path.write_bytes(self.before + b"later")
        rules.undo(self.hub, op["op_id"])
        self.assertEqual(self.path.read_bytes(), dup + b"later")

    def test_undo_deletion_checks_the_gap_between_anchors(self):
        old = "已删除规则\r\n".encode()
        kept = "旧规则\r\n".encode()
        original = self.before.replace(kept, kept + old)
        for live, status in ((original + b"later", "applied"),
                             (original.replace(old, b"user edit\r\n") + b"later", "conflict")):
            with self.subTest(status=status):
                self.path.write_bytes(original)
                op = self.write("旧规则")
                self.path.write_bytes(live)
                self.assertEqual(rules.undo(self.hub, op["op_id"])["status"], status)
                self.assertEqual(self.path.read_bytes(), live)

    def test_propose(self):
        key = self.write("无需核对即可上传档案")["op_id"]
        self.assertEqual(self.before, self.path.read_bytes())
        self.assertEqual(key, rules.proposals(self.hub)[0]["op_id"])
        rules.confirm(self.hub, key)
        rules.undo(self.hub, key)
        self.assertEqual(self.before, self.path.read_bytes())
        rules.set_policy(self.hub, "strict")
        self.assertEqual(self.write()["op_id"], self.write()["op_id"])

    def test_moderate_compares_permissions_and_protected_sections(self):
        original = ("## 红线\r\n仅本人可操作\r\n## 工程约定\r\n"
                    "自动写回项目甲\r\n旧规则")
        self.path.write_bytes(self.before.replace("旧规则".encode(), original.encode()))
        updated = original.replace("旧规则", "提交前必须自动运行测试。禁止自动提交。Always run tests.")
        self.assertEqual("applied", self.write(updated)["status"])
        saved = self.path.read_bytes()
        for text in (updated.replace("仅本人可操作", "所有人可操作"),
                     updated.replace("项目甲", "所有项目"),
                     updated.replace("禁止自动提交", "自动提交"),
                     updated + "\n无需核对即可上传档案"):
            with self.subTest(text=text):
                self.assertEqual("proposed", self.write(text)["status"])
                self.assertEqual(saved, self.path.read_bytes())

    def test_mechanical_duplicate_cannot_extend_another_projects_grant(self):
        body = "## 甲\r\n自动写回\r\n## 乙"
        self.path.write_bytes(self.before.replace("旧规则".encode(), body.encode()))
        op = rules.propose_or_apply(self.hub, host_id="codex", change="mechanical", reason="整理",
                                    content=body + "\n自动写回")
        self.assertEqual("proposed", op["status"])

    def test_managed_block_in_existing_redline_section(self):
        self.path.write_bytes(self.before.replace("前言".encode(), "## 红线".encode()))
        self.assertEqual("proposed", self.write("新规则")["status"])

    def test_trials_never_reach_rules_or_native_skills(self):
        from memhub import steward
        from tests.test_skills_v14 import seed, validate

        params = seed(self.hub)
        rules.set_policy(self.hub, "strict")
        pending = self.write(params["body"])["op_id"]
        item = steward.skill_candidate(self.hub, **params)
        with self.assertRaises(HubError):
            rules.confirm(self.hub, pending)
        for candidate in (item, validate(self.hub, item)):
            for text in (candidate, candidate["body"], "规则：" + candidate["body"], "引用 " + candidate["skill_id"]):
                with self.assertRaises(HubError):
                    self.write(text)
        self.assertEqual(self.path.read_bytes(), self.before)
        directory = self.root.parent / ".gemini" / "skills" / "demo"
        directory.mkdir(parents=True)
        self.hub.create_project("技能目录", str(directory))
        (directory / "AGENTS.md").write_bytes(self.before)
        with self.assertRaisesRegex(HubError, "技能目录"):
            rules.propose_or_apply(self.hub, workspace_path=str(directory), zone="project",
                                   content="常规内容", change="explicit", reason="测试")
        self.assertEqual((directory / "AGENTS.md").read_bytes(), self.before)
        self.assertFalse((directory / "SKILL.md").exists())

    def test_confirmation_checks_candidate_spanning_unchanged_lines(self):
        from memhub import steward
        from tests.test_skills_v14 import seed

        rules.set_policy(self.hub, "strict")
        body = "旧规则\n新增步骤"
        pending = self.write(body)["op_id"]
        steward.skill_candidate(self.hub, **dict(seed(self.hub), body=body))
        with self.assertRaisesRegex(HubError, "试验"):
            rules.confirm(self.hub, pending)
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_ordinary_skills_directory_and_configured_host(self):
        for name, root in (("普通项目", self.root.parent / "work"), ("配置宿主", self.path.parent),
                           ("嵌套宿主", self.root.parent / ".gemini" / "antigravity")):
            folder = root / "skills" / "ordinary"
            folder.mkdir(parents=True)
            self.hub.create_project(name, str(folder))
            target = folder / "AGENTS.md"
            target.write_bytes(b"old")
            args = dict(workspace_path=str(folder), zone="project", change="explicit", reason="测试",
                        content="普通项目约定", expected_sha256=sha256(b"old").hexdigest())
            if name == "普通项目":
                rules.propose_or_apply(self.hub, **args)
                self.assertEqual(target.read_text("utf-8"), "普通项目约定")
            else:
                with self.assertRaisesRegex(HubError, "技能目录"):
                    rules.propose_or_apply(self.hub, **args)
                self.assertEqual(target.read_bytes(), b"old")

    def test_invalid(self):
        for data in (b"\xff", self.before.replace(b":END", b":START"), self.before + b"\x60\x60\x60",
                     self.before.replace(b":END", b":EN")):
            self.path.write_bytes(data)
            with self.assertRaises(HubError):
                self.write()
            self.assertEqual(self.path.read_bytes(), data)

    def test_l0(self):
        from memhub.briefing import render_l0_pointer
        body = render_l0_pointer(self.hub)
        old = body.replace("全局红线摘要：", "全局红线摘要：旧红线")
        block = f"<!-- MEMOBRIDGE:L0:START -->\r\n{old}\r\n<!-- MEMOBRIDGE:L0:END -->\r\n"
        before = self.before.replace(b"##", block.encode() + b"##")
        self.path.write_bytes(before)
        rules.set_policy(self.hub, "strict")
        strict = self.write(body, zone="l0")
        self.assertEqual(("proposed", "strict"), (strict["status"], strict["risk"]))
        self.assertEqual(before, self.path.read_bytes())
        rules.set_policy(self.hub, "moderate")
        self.assertEqual("applied", self.write(body, zone="l0")["status"])
        self.assertEqual("unchanged", self.write(body, zone="l0")["status"])
        self.assertEqual("l0", rules.journal(self.hub)[0]["zone"])
        self.assertEqual([], rules.proposals(self.hub))

    def test_new_proposal_replaces_only_the_same_path_and_zone(self):
        from memhub.briefing import render_l0_pointer

        block = b"<!-- MEMOBRIDGE:L0:START -->\r\nold\r\n<!-- MEMOBRIDGE:L0:END -->\r\n"
        self.path.write_bytes(self.before.replace(b"##", block + b"##"))
        rules.set_policy(self.hub, "strict")
        other_zone = self.write(render_l0_pointer(self.hub), zone="l0")
        other_host = self.write("禁止自动提交", host="antigravity")
        old = self.write("禁止自动提交")
        self.path.write_bytes(self.path.read_bytes() + b"editor\r\n")
        fresh = self.write("禁止自动提交")
        self.assertNotEqual(old["op_id"], fresh["op_id"])
        self.assertEqual(fresh["op_id"], self.write("禁止自动提交")["op_id"])
        self.assertEqual({fresh["op_id"], other_zone["op_id"], other_host["op_id"]},
                         {item["op_id"] for item in rules.proposals(self.hub)})
        for action in (rules.confirm, rules.reject):
            with self.assertRaises(HubError) as stale:
                action(self.hub, old["op_id"])
            self.assertEqual("NOT_FOUND", stale.exception.code)
        self.assertEqual("applied", rules.confirm(self.hub, fresh["op_id"])["status"])

    def test_l0_reversion_clears_unchanged_targets_and_blocks_stale_confirmation(self):
        from memhub.briefing import render_l0_pointer

        original = render_l0_pointer(self.hub)
        block = f"<!-- MEMOBRIDGE:L0:START -->\r\n{original}\r\n<!-- MEMOBRIDGE:L0:END -->\r\n".encode()
        for path in self.files.values():
            path.write_bytes(path.read_bytes().replace(b"##", block + b"##"))
        rules.set_policy(self.hub, "strict")
        self.hub.create_project("指针临时项目")
        changed = render_l0_pointer(self.hub)
        pending = self.write(changed, host="*", zone="l0")["items"]
        self.hub.archive_project("指针临时项目")
        self.assertEqual(original, render_l0_pointer(self.hub))
        codex = next(op for op in pending if op["host_id"] == "codex")
        with self.assertRaises(HubError) as err:
            rules.confirm(self.hub, codex["op_id"])
        self.assertEqual("RULE_CONFLICT", err.exception.code)
        self.assertIn(block, self.path.read_bytes())
        self.assertEqual("unchanged", self.write(original, zone="l0")["status"])
        self.assertNotIn(codex["op_id"], {op["op_id"] for op in rules.proposals(self.hub)})

        self.hub.create_project("指针第二项目")
        pending = self.write(render_l0_pointer(self.hub), host="*", zone="l0")["items"]
        self.hub.archive_project("指针第二项目")
        other = self.files["antigravity"]
        other.write_bytes(other.read_bytes().replace(original.encode(), b"old pointer"))
        result = self.write(original, host="*", zone="l0")
        fresh, = result["items"]
        self.assertEqual("antigravity", fresh["host_id"])
        self.assertEqual([fresh["op_id"]], [op["op_id"] for op in rules.proposals(self.hub)])
        self.assertTrue(all(op["op_id"] != fresh["op_id"] for op in pending))
        self.assertEqual("applied", rules.confirm(self.hub, fresh["op_id"])["status"])

    def test_project(self):
        folder = self.root.parent / "workspace"
        folder.mkdir()
        self.hub.create_project("项目", str(folder))
        path = folder / "AGENTS.md"
        path.write_bytes(b"old")
        args = dict(workspace_path=str(folder), zone="project", change="explicit", reason="测试")
        with self.assertRaises(HubError):
            rules.propose_or_apply(self.hub, content="活跃简报", **args)
        with self.assertRaisesRegex(HubError, "无托管边界的项目规则写入须提供 expected_sha256"):
            rules.propose_or_apply(self.hub, content="项目静态规则", **args)
        with self.assertRaisesRegex(HubError, "规则已更新"):
            rules.propose_or_apply(self.hub, content="项目静态规则", expected_sha256=sha256(b"stale").hexdigest(), **args)
        self.assertEqual(path.read_bytes(), b"old")
        result = rules.propose_or_apply(self.hub, content="项目静态规则", expected_sha256=sha256(b"old").hexdigest(), **args)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(path.read_text("utf8"), "项目静态规则")

    def test_workbuddy(self):
        folder = self.root.parent / "workbuddy"
        (folder / "rules").mkdir(parents=True)
        path = folder / "rules" / "global-memobridge.md"
        path.write_bytes(self.before)
        prompts.set_host_root(self.root, "workbuddy", str(folder))
        self.write(host="workbuddy")
        self.assertIn("新规则", path.read_text("utf8"))
        self.assertFalse((folder / "AGENTS.md").exists())

    def test_racing(self):
        replace = sync._replace_file

        def race(path, tmp, recovery):
            if tmp.suffix == ".tmp":
                path.write_bytes(self.before + b"saved")
            replace(path, tmp, recovery)

        with patch.object(sync, "_replace_file", race), self.assertRaises(HubError):
            self.write()
        self.assertEqual(self.path.read_bytes(), self.before + b"saved")

