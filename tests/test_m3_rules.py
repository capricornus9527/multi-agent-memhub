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
        key = self.write("禁止自动提交")["op_id"]
        self.assertEqual(self.before, self.path.read_bytes())
        self.assertEqual(key, rules.proposals(self.hub)[0]["op_id"])
        rules.confirm(self.hub, key)
        rules.undo(self.hub, key)
        self.assertEqual(self.before, self.path.read_bytes())
        rules.set_policy(self.hub, "strict")
        self.assertEqual(self.write()["op_id"], self.write()["op_id"])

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
        old = body.replace("活跃项目：", "活跃项目：旧")
        block = f"<!-- MEMOBRIDGE:L0:START -->\r\n{old}\r\n<!-- MEMOBRIDGE:L0:END -->\r\n"
        self.path.write_bytes(self.before.replace(b"##", block.encode() + b"##"))
        self.assertEqual("applied", self.write(body, zone="l0")["status"])
        self.assertEqual("unchanged", self.write(body, zone="l0")["status"])
        self.assertEqual("l0", rules.journal(self.hub)[0]["zone"])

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

