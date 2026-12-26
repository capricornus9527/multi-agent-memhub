import json
import os
from pathlib import Path
import sqlite3
import subprocess
import unittest
from unittest.mock import patch
import uuid

from memhub.models import HubError, compact
from memhub.service import Service
from tests.common import fixture_header, ENTRY, FLAGS, PYTHON, HubCase, confirm_share, environment


class RecallTests(HubCase):
    def test_pins_outside_hits_filter_before_limit_and_budget(self):
        hub = self.hub
        old = hub.record("甲", "fact", "旧版", "needle", tags=["安全"], pinned=True, sync=False)
        pin = hub.supersede(old["mid"], old["vid"], title="红线", body="边界" * 800, sync=False)
        hit = hub.record("甲", "fact", "needle", "正常", tags=["安全"], sync=False)
        for scope, tags, kind, expiry in [
                ("乙", ["安全"], "fact", None), ("甲", [], "fact", None),
                ("甲", ["安全"], "fact", "2000-01-01T00:00:00Z"), ("甲", ["安全"], "pitfall", None)]:
            hub.record(scope, kind, "不应出现", "", tags=tags, expires_at=expiry, pinned=True, sync=False)
        gone = hub.record("甲", "fact", "已归档", "", tags=["安全"], pinned=True, sync=False)
        hub.set_archived(gone["mid"], True)
        opts = dict(kinds=["fact"], tags=["安全"], include_superseded=True)
        for query in ("needle", "", "noSuchWord"):
            result = hub.recall("甲", query, **opts, limit=1, token_budget=1000)
            self.assertEqual([i["vid"] for i in result["items"]], [pin["vid"]])
            self.assertEqual(result["pinned_heading"], "⚠️ 已排除方案与硬红线")
            self.assertTrue(result["truncated"])
            self.assertEqual(result["used_budget"], len(compact(result).encode()))
            self.assertLessEqual(result["used_budget"], 1000)
        items = hub.recall("甲", "needle", **opts, token_budget=20000)["items"]
        self.assertEqual([i["vid"] for i in items], [pin["vid"], hit["vid"], old["vid"]])
        tiny = hub.recall("甲", "needle", **opts, token_budget=256)
        self.assertEqual(tiny["items"], [])
        self.assertNotIn("pinned_heading", tiny)
        self.assertEqual(tiny["utf8_bytes"], len(compact(tiny).encode()))

    def test_scope_shadow_and_unpinned_ranking(self):
        hub = self.hub
        hit = hub.record("甲", "decision", "match", "", slot="policy", sync=False)
        hub.record("global", "decision", "全局", "", slot="policy", pinned=True, sync=False)
        opts = dict(include_global=True, reference_time="2020-01-01T00:00:00Z")
        baseline = hub.recall("甲", "match", **opts)
        self.assertNotIn("pinned_heading", baseline)
        self.assertEqual([i["vid"] for i in baseline["items"]], [hit["vid"]])
        self.assertAlmostEqual(baseline["items"][0]["score"], 1.25 * 1.2 * 1.8 / 61)
        pin = hub.record("global", "decision", "规则", "", slot="extra", pinned=True, sync=False)
        self.assertEqual(hub.recall("甲", "match", **opts)["items"][0]["vid"], pin["vid"])
        hub.set_pinned(pin["mid"], False)
        self.assertEqual(hub.recall("甲", "match", **opts), baseline)


class RedactionTests(unittest.TestCase):
    def test_filter_is_fail_closed(self):
        from memhub.context_pack import filter_outbound_rows
        visible = {"visibility": "shareable", "title": "OK"}
        rows = [visible, {"visibility": "private"}, {}, {"visibility": None}, {"visibility": "public"}]
        self.assertEqual(filter_outbound_rows(rows), ([visible], 4))

    def test_patterns_and_safe_identifiers(self):
        from memhub.context_pack import redact_outbound_text
        patterns = {
            "私钥": [f"{fixture_header('RSA')}\r\nSECRETDATA\n-----END RSA PRIVATE KEY-----",
                   f"{fixture_header()}\nxx\n-----END PRIVATE KEY-----"],
            "密钥": ["Bearer abcdef-/+._==", "Basic dXNlcjpwYXNz", "eyJhbGc.eyJzb21l.c2ln",
                   "aws_secret_access_key=hidden", "db_password=hidden", "my_api_token=hidden",
                   "My-app_DB-PassWord=hidden", '"my-api_Token": "hidden"',
                   "api_key='hidden here'", '"client_secret": "hidden"', "AUTH_TOKEN=key123",
                   "secret: foo", "token = xyz", "password=pass!word", "passwd: 123",
                   "access_key = TOPSECRET", "private_key=RSA123", "apiKey: value",
                   *[prefix + "AB12CD34EF56GH78" for prefix in
                     ("sk-", "sk-proj-", "AIza", "ghp_", "github_pat_", "gho_", "ghu_", "ghs_",
                      "xoxb-", "xoxa-", "xoxp-", "xoxr-", "xoxs-", "AKIA", "ASIA", "glpat-")]],
            "邮箱": ["foo.bar+dev@example.org"],
            "手机号": ["13812345678", "+86 139-2222-3333", "+8618912345678",
                    "+86 (138) 0013-8000", "（138） 0013 8000"],
            "本机路径": [r"C:\Users\me\log.txt", "E:/code/app.py", r"\\host\share\secret.txt",
                       r"D:\Work\case（A）\demo.txt", "D:/材料/示例（草稿）.txt",
                       "/home/user/foo", "/Users/dev/secret", "/root/.profile", "/var/tmp/data"],
        }
        for category, samples in patterns.items():
            for sample in samples:
                with self.subTest(sample=sample):
                    output, hits = redact_outbound_text(sample)
                    self.assertEqual(output, f"[已脱敏:{category}]")
                    self.assertEqual(hits, {category: 1})
        safe = ("mid=ab13812345678cdef012345678901234 vuid=12345678-90ab-4abc-abcd-138123456789 "
                "2026-12-12T00:01:02.123456Z HTTPServer2 foo_bar client_secret_name api_key_id "
                "tokenize() src/module.py https://example.org/docs/v1 C++ foo.bar "
                "my_api_token == db_password get_api_key() task:token-demo123456")
        self.assertEqual(redact_outbound_text(safe), (safe, {}))

    def test_assignments_and_paths_in_prose(self):
        from memhub.context_pack import redact_outbound_text
        samples = [
            f"private_key: {fixture_header('RSA')}\nHIDDEN\n-----END RSA PRIVATE KEY-----",
            f"secret='{fixture_header('OPENSSH')}\nHIDDEN\n-----END OPENSSH PRIVATE KEY-----'",
            "path:/home/account/HIDDEN", r"C:\Program Files\Example\HIDDEN",
            r"C:\Program Files (x86)\HIDDEN", r"C:\\Users\\HIDDEN", "file:///C:/Users/HIDDEN",
            r"C:\Users\A B\My HIDDEN File.txt", r"api_key=C:\Program Files\test\HIDDEN.pem",
            "保存到/home/alice/HIDDEN，请检查",
            r"\\host\shared files\HIDDEN", "/Users/test/Special Folder/HIDDEN", "file:///home/test/HIDDEN",
            "OPENAI_API_KEY=HIDDEN", "AWS_SECRET_ACCESS_KEY=HIDDEN",
            "Basic Zm9vZA== db_password=HIDDEN", "Bearer abc== my_api_token: HIDDEN",
        ]
        for text in samples:
            with self.subTest(text=text):
                self.assertNotIn("HIDDEN", redact_outbound_text(text)[0])
        safe = "if token == current_token: assert a/b and parse_token(value)\nif x!=my_api_token: return"
        self.assertEqual(redact_outbound_text(safe), (safe, {}))


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*")}


class OutboundTests(HubCase):
    def test_five_channels_redact_values_and_normalized_handoff_slots(self):
        safe = ("mid=ab13812345678cdef012345678901234 vuid=12345678-90ab-4abc-abcd-138123456789 "
                "2026-12-12T00:01:02.123456Z api_key_id get_api_token()")
        text = (r"aws_secret_access_key=AWSvalue db_password=DBvalue my_api_token=APIvalue "
                r"Mix-Db_password=MixedValue D:\Work\case（A）\demo.txt +86 (138) 0013-8000 " + safe)
        for scope, slot in (("global", "user_card"), ("甲", "portfolio.metrics")):
            self.hub.record(scope, "fact", "证据", text, slot=slot, sync=False)
        tasks = [self.hub.handoff("甲", key + "=demo123456", "交接", "正文", sync=False)
                 for key in ("token", "password", "secret", "api_key")]
        opts = dict(scope="甲", include_portfolio=True, include_user_card=True)
        context = self.hub.context_pack(**opts)
        distill = self.hub.distill_pack()
        drop = self.hub.airdrop_brief(self.root, **opts)
        for name, pack in (("card", self.hub.user_card()), ("ledger", self.hub.portfolio_ledger()),
                           ("context", context), ("distill", distill), ("drop", drop)):
            with self.subTest(channel=name):
                md = Path(pack["path"]).read_text("utf-8") if name == "drop" else pack["markdown"]
                for secret in ("AWSvalue", "DBvalue", "APIvalue", "MixedValue", "Work", "case（A）",
                               "demo.txt", "0013-8000", "(138)", "demo123456"):
                    self.assertNotIn(secret, compact(pack) + md)
                self.assertIn(safe, md)
                for label in ("密钥", "本机路径", "手机号"):
                    self.assertIn(f"[已脱敏:{label}]", md)
                if name in ("context", "distill", "drop"):
                    for task in tasks:
                        self.assertIn(task["vuid"], md)
                    self.assertEqual(md.count("slot=[已脱敏:密钥]"), len(tasks))
        self.assertEqual(self.hub.timeline(mid=tasks[0]["mid"])["items"][0]["slot"], "task:token-demo123456")

    def test_budget_and_card_never_split_redaction_markers_or_skip_later_rows(self):
        prefix = "文" * 297
        self.hub.record("global", "fact", "说明", prefix + " dev@example.org", slot="user_card", sync=False)
        item = self.hub.record("甲", "fact", "任务", "前缀 token=hidden 后缀", sync=False)
        card = self.hub.user_card()
        self.assertTrue(card["truncated"])
        self.assertEqual(card["body"], prefix + " ")
        pack = self.hub.context_pack(scope="甲")
        self.assertTrue(pack["truncated"])
        self.assertIn(item["vuid"], pack["markdown"])
        self.assertNotIn("[已脱敏:邮箱", pack["markdown"])
        opts = dict(scope="甲", include_user_card=False)
        full = self.hub.context_pack(**opts)["markdown"]
        marker = "[已脱敏:密钥]"
        start = full.index(marker)
        for n in range(1, len(marker) + 1):
            with self.subTest(n=n):
                short = self.hub.context_pack(**opts, max_chars=start + n)
                expected = "前缀 " + (marker if n == len(marker) else "")
                self.assertEqual(short["items"][0]["body"], expected)
                self.assertTrue(short["markdown"].endswith(expected.rstrip()))
                self.assertLessEqual(len(short["markdown"]), start + n)
                self.assertTrue(short["truncated"])

    def test_ledger_groups_by_original_scope_before_masking(self):
        for scope, slot in ((r"D:\projectA", "overview"), (r"D:\projectA", "metrics"),
                            (r"D:\projectB", "metrics")):
            self.hub.record(scope, "fact", slot, "证据", slot="portfolio." + slot, sync=False)
        ledger = self.hub.portfolio_ledger()
        self.assertNotIn("project", compact(ledger))
        first, second, third = ledger["items"]
        self.assertEqual(first["scope_key"], second["scope_key"])
        self.assertNotEqual(first["scope_key"], third["scope_key"])
        self.assertEqual(ledger["markdown"].count("\n## [已脱敏:本机路径]\n"), 2)


class PackTests(HubCase):
    def setUp(self):
        super().setUp()
        self.pin = self.put("甲", "红线", kind="pitfall", pinned=True)
        self.put("甲", "选择", kind="decision", slot="rule")
        self.put("甲", "旧坑", kind="pitfall")
        self.put("乙", "外部")
        self.put("global", "全局")
        self.put("domain:playbook", "工作流")
        self.put("domain:其他", "其他流程")
        self.put("甲", "交接1", kind="handoff", slot="task:a")
        self.put("乙", "交接2", kind="handoff", slot="task:b")
        self.put("甲", "到期", kind="handoff", slot="task:c", pinned=True, expires_at="2020-01-01T00:00:00Z")
        self.put("甲", "成果", slot="portfolio.metrics")
        self.put("甲", "私有内容", slot="portfolio.overview", visibility="private", pinned=True)
        self.card = self.put("global", "私有说明", slot="user_card", visibility="private")

    def put(self, scope, title, *, kind="fact", **kw):
        return self.hub.record(scope, kind, title + " dev@example.org", "内容 " + title + " password=pass123",
                               actor="13812345678", force=True, sync=False, **kw)

    def assert_safe(self, result):
        for text in ("私有", "dev@example.org", "pass123", "13812345678", "到期"):
            self.assertNotIn(text, compact(result))
        self.assertGreater(result["excluded_private_count"], 0)
        if result["markdown"]:
            for name in ("mid", "vuid", "created_at", "actor", "scope", "kind", "slot", "rev"):
                self.assertIn(name, result["markdown"])
            self.assertIn("[已脱敏:手机号]", result["markdown"])
            self.assertGreater(result["redactions"]["密钥"], 0)

    def test_wakeup_local_vs_outbound_and_cold_reads(self):
        from memhub.context_pack import PORTFOLIO_SLOTS, PRESETS
        self.assertEqual(PRESETS, ("coding", "cold_review", "quick_handoff"))
        self.assertEqual(PORTFOLIO_SLOTS, ("portfolio.overview", "portfolio.metrics", "portfolio.highlights"))
        self.hub.local_state.path.unlink()
        hub = Service(self.root, initialize=False)
        before = snapshot(self.root)
        self.assertFalse(any(p.name.endswith(("-wal", "-shm")) for p in before))
        wake = hub.wakeup_card(scope="甲")
        self.assertEqual([r["scope"] for r in wake["active_handoffs"]], ["乙", "甲"])
        self.assertEqual([r["scope"] for r in wake["scope_handoffs"]], ["甲"])
        self.assertEqual(wake["pinned_heading"], "⚠️ 已排除方案与硬红线")
        self.assertIn(self.pin["mid"], [r["mid"] for r in wake["pinned_redlines"]])
        self.assertEqual([r["slot"] for r in wake["recent_decisions"]], ["rule"])
        self.assertEqual(len(wake["recent_pitfalls"]), 1)
        self.assertEqual(wake["user_card"]["visibility"], "private")
        self.assertIn("portfolio.metrics", wake["portfolio_summary"]["甲"])
        self.assertCountEqual(wake["available_playbooks"], ["domain:playbook", "domain:其他"])
        card = hub.user_card()
        self.assertTrue(card["excluded_private"])
        self.assertEqual(card["markdown"], "")
        ledger = hub.portfolio_ledger(scope="甲")
        self.assertIn("严禁", ledger["markdown"])
        self.assertIn("成果", ledger["markdown"])
        self.assertNotIn("交接1", ledger["markdown"])
        distill = hub.distill_pack(limit=3)
        self.assertEqual(len(distill["items"]), 3)
        for key in ("mid", "expected_vuid", "record", "supersede", "handoff", "promote"):
            self.assertIn(key, distill["markdown"])
        for result in (card, ledger, distill, hub.context_pack(scope="甲", include_portfolio=True)):
            self.assert_safe(result)
        self.assertEqual(snapshot(self.root), before)

    def test_user_card_shared_and_truncated_after_redaction(self):
        confirm_share(self.hub, self.card["mid"])
        new = self.hub.supersede(self.card["mid"], expected_vuid=self.card["vuid"],
                                 body="password=hidden " + "字" * 400, sync=False)
        card = self.hub.user_card()
        self.assertEqual(card["vuid"], new["vuid"])
        self.assertIn(new["vuid"], card["markdown"])
        self.assertNotIn("hidden", compact(card))
        self.assertNotIn("dev@example.org", compact(card))
        self.assertIn("[已脱敏:密钥]", card["markdown"])
        self.assertLessEqual(len(card["body"]), 300)
        self.assertTrue(card["truncated"])
        self.assertIn(new["vuid"], self.hub.context_pack(scope="甲", include_global=False,
                                                        include_user_card=True)["markdown"])
        self.assertNotIn(new["vuid"], self.hub.context_pack(scope="甲", include_global=True,
                                                           include_user_card=False)["markdown"])

    def test_newer_private_card_shadows_older_public_kind(self):
        confirm_share(self.hub, self.card["mid"])
        latest = self.put("global", "新版", kind="preference", slot="user_card", visibility="private")
        self.assertEqual(self.hub.user_card()["markdown"], "")
        self.assertNotIn(self.card["mid"], self.hub.context_pack(include_user_card=True)["markdown"])
        self.assertNotIn(self.card["mid"], compact(self.hub.distill_pack()))
        confirm_share(self.hub, latest["mid"])
        distill = self.hub.distill_pack(scope="global")
        self.assertIn(latest["mid"], distill["markdown"])
        self.assertNotIn(self.card["mid"], compact(distill))

    def test_independent_cold_review_filters_before_budget_and_source_revision(self):
        safe = self.put("甲", "可核事实", state="implemented")
        rule = self.put("甲", "硬限制", kind="decision", slot="hard", constraint_level="redline")
        opts = dict(scope="甲", preset="cold_review", include_user_card=True, reference_time="2019-01-01T00:00:00Z")
        first = self.hub.context_pack(**opts)
        self.assertEqual([r["mid"] for r in first["items"]], [rule["mid"], safe["mid"]])
        for status in ("considering", "rejected", "deferred"):
            self.put("甲", status, state=status)
        self.put("甲", "已否红线", constraint_level="redline", state="rejected")
        self.put("甲", "旧判断", kind="preference", slot="lean", constraint_level="core")
        self.put("甲", "旧交接", kind="handoff", slot="task:old", constraint_level="redline")
        self.put("甲", "内部", visibility="private")
        self.put("global", "说明书", kind="preference", slot="user_card")
        after = self.hub.context_pack(**opts)
        self.assertEqual(first["markdown"], after["markdown"])
        self.assertEqual(first["source_revision"], after["source_revision"])
        self.assertNotIn("内部", compact(after))
        with self.assertRaises(HubError):
            self.hub.context_pack(**opts, independent=1)

    def test_presets_opt_in_groups_and_traceable_budget(self):
        for preset in ("coding", "cold_review", "quick_handoff"):
            pack = self.hub.context_pack(scope="甲", preset=preset, include_global=True, independent=False,
                                         include_user_card=True, include_portfolio=True,
                                         playbooks=["domain:playbook"])
            self.assert_safe(pack)
            self.assertEqual(pack["excluded_private_count"], 2)
            md = pack["markdown"]
            self.assertLess(md.index("## ⚠️ 已排除方案与硬红线"), md.index(self.pin["mid"]))
            self.assertLess(md.index(self.pin["vuid"]), md.index("旧坑"))
            for name in ("内容 全局", "内容 工作流", "内容 成果"):
                self.assertIn(name, md)
            for name in ("外部", "其他流程", "交接2"):
                self.assertNotIn(name, md)
        plain = self.hub.context_pack(scope="甲", include_global=False)["markdown"]
        for name in ("内容 全局", "内容 工作流", "内容 成果"):
            self.assertNotIn(name, plain)
        short = self.hub.context_pack(scope="甲", max_chars=400)
        self.assertLessEqual(len(short["markdown"]), 400)
        self.assertTrue(short["truncated"])
        self.assertIn(self.pin["vuid"], short["markdown"])
        for kw in (dict(preset="unknown"), dict(playbooks=["乙"]), dict(include_global="false"),
                   dict(playbooks="domain:x"), dict(max_chars=True)):
            with self.subTest(kw=kw), self.assertRaises(HubError):
                self.hub.context_pack(**kw)

    def test_reference_time_archive_and_preset_order(self):
        old = self.put("甲", "旧条目", pinned=True)
        self.hub.set_archived(old["mid"], True)
        earlier = dict(scope="甲", reference_time="2019-01-01T00:00:00Z")
        now = dict(scope="甲", reference_time="2026-12-12T00:00:00Z")
        self.assertIn("到期", compact(self.hub.wakeup_card(**earlier)["pinned_redlines"]))
        self.assertNotIn("到期", compact(self.hub.wakeup_card(**now)["active_handoffs"]))
        for result in (self.hub.context_pack(**now), self.hub.distill_pack(**now), self.hub.wakeup_card(**now)):
            self.assertNotIn(old["mid"], compact(result))
        self.assertIn("到期", self.hub.context_pack(preset="cold_review", independent=False, **earlier)["markdown"])
        self.assertNotIn("交接1", self.hub.context_pack(preset="cold_review", **now)["markdown"])
        quick = self.hub.context_pack(preset="quick_handoff", **now)["markdown"]
        self.assertLess(quick.index("交接1"), quick.index("旧坑"))
        self.assertNotIn("内容 全局", quick)


class AirdropTests(HubCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "工作树"
        self.repo.mkdir()
        self.pin = self.hub.record("甲", "fact", "不得外传", "api_key=SECRET", pinned=1, sync=False)
        self.hub.record("甲", "fact", "私有材料", "私有正文", visibility="private", sync=False)
        self.hub.handoff("甲", "交接", "最新", "下一步", sync=False)

    def git(self, repo, *args):
        env = {k: v for k, v in environment(self.root).items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="NUL", GIT_CEILING_DIRECTORIES=str(self.root))
        return subprocess.run(["git", "-c", "user.name=Tester", "-c", "user.email=test@example.org",
                               *args], cwd=repo, env=env, capture_output=True, encoding="utf-8",
                              check=True, timeout=15).stdout

    def check_drop(self, target, exclude, rule):
        before = exclude.read_bytes()
        result = self.hub.airdrop_brief(str(target), scope="甲")
        self.assertTrue(result["git_exclude_updated"])
        self.assertEqual(result["excluded_private_count"], 1)
        path = target / ".memhub/ACTIVE_BRIEF.md"
        text = path.read_text("utf-8")
        self.assertEqual(Path(result["path"]), path)
        self.assertNotIn("私有", compact(result) + text)
        self.assertNotIn("SECRET", compact(result) + text)
        self.assertIn("[已脱敏:密钥]", text)
        self.assertLess(text.index("## ⚠️ 已排除方案与硬红线"), text.index(self.pin["vuid"]))
        self.assertLess(text.index(self.pin["mid"]), text.index("下一步"))
        self.assertEqual(self.git(target, "status", "--porcelain"), "")
        self.assertTrue(exclude.read_bytes().startswith(before))
        self.assertEqual(exclude.read_bytes().splitlines().count(rule.encode()), 1)
        old = exclude.stat().st_mtime_ns, exclude.read_bytes()
        self.assertFalse(self.hub.airdrop_brief(target, scope="甲")["git_exclude_updated"])
        self.assertEqual((exclude.stat().st_mtime_ns, exclude.read_bytes()), old)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_repo_nested_worktree_exact_exclude_and_clean_status(self):
        self.git(self.repo, "init")
        ignore = self.repo / ".gitignore"
        ignore.write_bytes(b"# unchanged\n")
        self.git(self.repo, "add", ".gitignore")
        self.git(self.repo, "commit", "-m", "initial")
        exclude = self.repo / ".git/info/exclude"
        exclude.write_bytes(b"# original\r\n# no newline")
        self.check_drop(self.repo, exclude, ".memhub/ACTIVE_BRIEF.md")
        self.assertIn(b"no newline\r\n.memhub/ACTIVE_BRIEF.md\r\n", exclude.read_bytes())
        child = self.repo / "sub"
        child.mkdir()
        self.check_drop(child, exclude, "sub/.memhub/ACTIVE_BRIEF.md")
        worktree = self.root / "linked"
        self.git(self.repo, "worktree", "add", "--detach", str(worktree))
        nested = worktree / "子目录"
        nested.mkdir()
        self.check_drop(nested, exclude, "子目录/.memhub/ACTIVE_BRIEF.md")
        self.assertEqual(ignore.read_bytes(), b"# unchanged\n")

    def test_relative_git_pointer_and_tracked_file(self):
        self.git(self.repo, "init", "--separate-git-dir", str(self.root / "meta"))
        # Git for Windows 创建隐藏指针文件，使用已有句柄截短。
        with (self.repo / ".git").open("r+b") as stream:
            stream.write(b"gitdir: ../meta\n")
            stream.truncate()
        self.check_drop(self.repo, self.root / "meta/info/exclude", ".memhub/ACTIVE_BRIEF.md")
        path = self.repo / ".memhub/ACTIVE_BRIEF.md"
        path.write_text("tracked", "utf-8")
        self.git(self.repo, "add", "-f", ".memhub/ACTIVE_BRIEF.md")
        self.reject(self.repo)
        self.assertEqual(path.read_text("utf-8"), "tracked")

    def reject(self, target):
        with self.assertRaises(HubError) as cm:
            self.hub.airdrop_brief(target, scope="甲")
        self.assertEqual(cm.exception.code, "INVALID_ARGUMENT")

    def test_non_repo_and_invalid_paths(self):
        for target in ("", ".", "relative", str(self.root / "missing"), self.hub.db.path):
            self.reject(target)
        result = self.hub.airdrop_brief(self.repo, scope="甲")
        self.assertFalse(result["git_exclude_updated"])
        self.assertTrue((self.repo / ".memhub/ACTIVE_BRIEF.md").is_file())

    def test_nested_memhub_repo_owns_brief_and_git_env_is_isolated(self):
        folder = self.repo / ".memhub"
        folder.mkdir()
        brief = folder / "ACTIVE_BRIEF.md"
        with patch.dict(os.environ, GIT_DIR=str(self.root / "wrong.git"),
                        GIT_INDEX_FILE=str(self.root / "wrong.index")):
            self.git(self.repo, "init")
            self.git(folder, "init")
            outer = self.repo / ".git/info/exclude"
            before = outer.read_bytes()
            self.assertTrue(self.hub.airdrop_brief(self.repo)["git_exclude_updated"])
            self.assertEqual(outer.read_bytes(), before)
            self.assertEqual(self.git(folder, "status", "--porcelain"), "")
            brief.write_bytes(b"tracked")
            self.git(folder, "add", "-f", brief.name)
            self.reject(self.repo)
        self.assertEqual(brief.read_bytes(), b"tracked")
        self.assertFalse((self.root / "wrong.git").exists())
        self.assertFalse((self.root / "wrong.index").exists())

    def test_ceiling_cannot_overwrite_existing_file(self):
        path = self.repo / ".memhub/ACTIVE_BRIEF.md"
        path.parent.mkdir()
        path.write_bytes(b"owner unknown")
        before = snapshot(self.repo)
        self.reject(self.repo)
        self.assertEqual(snapshot(self.repo), before)
        self.assertEqual(path.read_bytes(), b"owner unknown")

    def test_rejects_stream_drive_and_cloud_overlap_before_mutation(self):
        self.git(self.repo, "init")
        cloud = self.repo / "cloud"
        child = cloud / "project"
        child.mkdir(parents=True)
        self.hub.local_state.update(cloud_dir=str(cloud))
        before = snapshot(self.repo)
        for target in (cloud, child, self.repo):
            with self.subTest(target=target):
                self.reject(target)
                self.assertEqual(snapshot(self.repo), before)
        # 仅作 Windows 路径解析，不探测真实 G 盘。
        with patch("memhub.context_pack.normalize_workspace_path", return_value="valid"), \
                patch.object(Path, "lstat", side_effect=AssertionError("不应访问目标")):
            for target in (r"g:\workspace", r"\\?\G:\workspace"):
                self.reject(target)
        self.assertEqual(snapshot(self.repo), before)

    def test_recheck_before_temp_and_publish_when_file_becomes_tracked(self):
        from memhub import context_pack
        self.git(self.repo, "init")
        path = self.repo / ".memhub/ACTIVE_BRIEF.md"
        path.parent.mkdir()
        original_git = context_pack._git
        create_temp = context_pack.tempfile.NamedTemporaryFile

        def track():
            path.write_bytes(b"concurrent")
            self.git(self.repo, "add", "-f", ".memhub/ACTIVE_BRIEF.md")

        def after_ignore(repo, *args):
            result = original_git(repo, *args)
            if args[0] == "check-ignore":
                track()
            return result

        def after_create(**options):
            stream = create_temp(**options)
            track()
            return stream

        with self.subTest(phase="before_temp"), patch.object(context_pack, "_git", after_ignore), \
                patch("tempfile.NamedTemporaryFile", wraps=create_temp) as temp:
            self.reject(self.repo)
            temp.assert_not_called()
            self.assertEqual(path.read_bytes(), b"concurrent")
        self.git(self.repo, "rm", "--cached", ".memhub/ACTIVE_BRIEF.md")
        with self.subTest(phase="before_replace"), patch("tempfile.NamedTemporaryFile", after_create):
            self.reject(self.repo)
            self.assertEqual(path.read_bytes(), b"concurrent")
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_links_rejected_before_either_write(self):
        self.git(self.repo, "init")
        exclude = self.repo / ".git/info/exclude"
        folder = self.repo / ".memhub"
        folder.mkdir()
        brief = folder / "ACTIVE_BRIEF.md"
        brief.write_bytes(b"previous")
        original = exclude.read_bytes()
        real = Path.is_symlink
        for link in (self.repo, folder, brief, self.repo / ".git", exclude.parent, exclude):
            with self.subTest(link=link), patch.object(Path, "is_symlink", lambda p: p == link or real(p)):
                self.reject(self.repo)
                self.assertEqual(brief.read_bytes(), b"previous")
                self.assertEqual(exclude.read_bytes(), original)
        import _winapi
        junction = self.root / "junction"
        try:
            _winapi.CreateJunction(str(self.repo), str(junction))
        except PermissionError:
            with patch("os.path.isjunction", side_effect=lambda path: path == self.repo):
                self.reject(self.repo)
        else:
            self.addCleanup(junction.rmdir)
            self.reject(junction)
            self.reject(junction / ".." / self.repo.name)

    def test_negated_ignore_cannot_publish(self):
        self.git(self.repo, "init")
        ignore = self.repo / ".gitignore"
        rule = b"!.memhub/ACTIVE_BRIEF.md\n"
        ignore.write_bytes(rule)
        self.reject(self.repo)
        self.assertEqual(ignore.read_bytes(), rule)
        self.assertFalse((self.repo / ".memhub/ACTIVE_BRIEF.md").exists())

    def test_failed_atomic_publish_preserves_previous_and_removes_temp(self):
        self.git(self.repo, "init")
        self.hub.airdrop_brief(self.repo, scope="甲")
        folder = self.repo / ".memhub"
        brief = folder / "ACTIVE_BRIEF.md"
        brief.write_bytes(b"previous")
        with patch("memhub.context_pack.os.replace", side_effect=PermissionError("busy")):
            with self.assertRaises(PermissionError):
                self.hub.airdrop_brief(self.repo, scope="甲")
        self.assertEqual(brief.read_bytes(), b"previous")
        self.assertEqual(list(folder.iterdir()), [brief])

    def test_git_pointer_and_common_directory_must_be_plain(self):
        marker = self.repo / ".git"
        marker.write_bytes(b"\xffnot-git")
        self.reject(self.repo)
        marker.unlink()
        self.git(self.repo, "init")
        self.git(self.repo, "commit", "--allow-empty", "-m", "initial")
        worktree = self.root / "linked"
        self.git(self.repo, "worktree", "add", "--detach", str(worktree))
        marker = worktree / ".git"
        gitdir = Path(marker.read_text("utf-8").removeprefix("gitdir: ").strip())
        pointer = gitdir / "commondir"
        common = self.repo / ".git"
        exclude = common / "info/exclude"
        original = exclude.read_bytes()
        real = Path.is_symlink
        for link in (marker, gitdir.parent, pointer, common):
            with self.subTest(link=link), patch.object(Path, "is_symlink", lambda p: p == link or real(p)):
                self.reject(worktree)
        self.assertFalse((worktree / ".memhub").exists())
        self.assertEqual(exclude.read_bytes(), original)


class ImportTests(HubCase):
    def setUp(self):
        super().setUp()
        self.src = self.hub.record("甲", "fact", "可靠恢复方案", "恢复前检查所有事务边界",
                                   tags=["实证"], pinned=True, sync=False)
        self.update = dict(action="supersede", mid=self.src["mid"], body="修正后的内容")
        self.promote = dict(action="promote", source_mid=self.src["mid"], target_scope="domain:playbook",
                            expected_vuid=self.src["vuid"])
        self.record = dict(action="record", scope="甲", kind="fact", title="可靠恢复方案",
                           body="恢复前检查所有事务边界")
        self.task = dict(action="handoff", scope="甲", task="运行_A", title="交接", body="先复核")

    def test_json_and_fences_reject_ambiguous_input(self):
        from memhub.importer import parse_import_payload
        actions = [self.record, self.update, self.promote, self.task]
        fence = "[建议]\n```json\n" + compact(actions) + "\n```\n结束"
        for data in (actions, {"items": actions}, compact(actions), compact({"items": actions}), fence):
            self.assertEqual(parse_import_payload(data), actions)
        for data in ("not JSON", "{}", [], [None], [dict(action="delete")], [self.record] * 51,
                     '[{"action":"record","action":"handoff"}]', '[{"action":"record","x":NaN}]'):
            with self.subTest(data=str(data)[:40]), self.assertRaises(HubError):
                parse_import_payload(data)
        for constant in ("NaN", "Infinity", "-Infinity"):
            raw = '{"items":[{"action":"record"}],"extra":' + constant + '}'
            with self.subTest(constant=constant), self.assertRaisesRegex(HubError, "非法 JSON 数值"):
                parse_import_payload(raw)

    def test_private_preview_is_a_lower_bound_even_when_source_is_reopened(self):
        task = self.hub.handoff("甲", "运行-a", "原交接", "继续", sync=False)
        items = [self.update, self.task]
        other = Service(self.root, initialize=False)
        for src in (self.src, task):
            other.set_visibility(src["mid"], "private")
        pending = []
        for row in self.hub.preview_import(items)["items"]:
            confirm_share(other, row["current_mid"])
            pending.append(dict(row["item"], expected_vuid=row["current_vuid"],
                                expected_visibility=row["current_visibility"], visibility="shareable"))
        bad = [dict(item, expected_visibility="public") for item in pending]
        for reports in (self.hub.preview_import(bad)["items"], self.hub.apply_import(bad)["results"]):
            self.assertEqual([r["error"]["code"] for r in reports], ["INVALID_ARGUMENT"] * 2)
        self.assertEqual([r["effective_visibility"] for r in self.hub.preview_import(pending)["items"]],
                         ["private", "private"])
        applied = self.hub.apply_import(pending)
        self.assertEqual(applied["applied"], 2)
        for result in applied["results"]:
            latest = other.timeline(mid=result["mid"])["items"][0]
            self.assertEqual((latest["vuid"], latest["visibility"]), (result["vuid"], "private"))
            self.assertNotIn(result["mid"], compact(other.distill_pack()))

    def test_existing_handoff_validates_and_persists_pin_metadata(self):
        task = self.hub.handoff("甲", "运行-a", "旧", "旧进度", sync=False)
        item = dict(self.task, expected_vuid=task["vuid"])
        bad = [dict(item, pinned=value) for value in ("true", None, 2, 1.0)]
        for reports in (self.hub.preview_import(bad)["items"], self.hub.apply_import(bad)["results"]):
            self.assertEqual([r["error"]["code"] for r in reports], ["INVALID_ARGUMENT"] * len(bad))
        for value, expected in ((True, 1), (0, 0)):
            with self.hub.db.write() as conn:
                conn.execute("UPDATE memory SET meta_device='other',meta_updated_at='old' WHERE mid=?",
                             (task["mid"],))
            item.update(pinned=value)
            self.assertTrue(self.hub.preview_import([item])["items"][0]["ok"])
            result, = self.hub.apply_import([item])["results"]
            latest = self.hub.timeline(mid=task["mid"])["items"][0]
            self.assertEqual((latest["pinned"], latest["meta_device"]), (expected, self.hub.device_id))
            self.assertNotEqual(latest["meta_updated_at"], "old")
            self.assertEqual(latest["vuid"], result["vuid"])
            item.update(expected_vuid=result["vuid"])

        # 让元数据落库失败，正文和可见性也必须随置顶一起回滚。
        with self.hub.db.write() as conn:
            conn.execute("""CREATE TRIGGER pin_failed BEFORE UPDATE OF pinned ON memory
                            BEGIN SELECT RAISE(ABORT,'pin failed'); END""")
        failed, = self.hub.apply_import([dict(item, pinned=True, visibility="private")])["results"]
        self.assertEqual(failed["error"]["code"], "INTERNAL_ERROR")
        self.assertEqual(self.hub.timeline(mid=task["mid"])["items"][0], latest)

    def test_batch_failure_keeps_commits_rolls_back_current_and_skips_tail(self):
        for error in (sqlite3.Error, OSError):
            scope = error.__name__
            items = [dict(self.task, scope=scope, task=str(i)) for i in range(4)]
            writes = 0

            def fail_second(point):
                nonlocal writes
                if point == "inserted":
                    writes += 1
                    if writes == 2:
                        raise error("internal detail")

            with self.subTest(error=scope), patch("memhub.models.fault_hook", fail_second):
                data = self.hub.apply_import(items)
                first, failed, *tail = data["results"]
                self.assertEqual((data["applied"], writes), (1, 2))
                only, = self.hub.browse(scope=scope)["items"]
                self.assertEqual(first["vuid"], only["vuid"])
                self.assertEqual(failed, dict(action="handoff", ok=False, error=dict(
                    code="INTERNAL_ERROR", message="写入失败，已保留之前成功的条目")))
                self.assertEqual(tail, [dict(action="handoff", ok=False, skipped=True, error=dict(
                    code="ABORTED", message="前序写入失败，已中止后续条目"))] * 2)

    def test_readonly_preview_current_candidates_slot_and_visibility(self):
        task = self.hub.handoff("甲", "运行-a", "已存在", "旧", sync=False)
        self.hub.set_visibility(self.src["mid"], "private")
        self.hub.local_state.path.unlink()
        before = snapshot(self.root)
        hub = Service(self.root, initialize=False)
        items = [self.update, self.task, self.record, dict(self.promote, visibility="shareable"),
                 dict(self.record, kind="handoff", slot="task:运行-a")]
        current, handoff, dup, promotion, conflict = hub.preview_import(items)["items"]
        self.assertEqual(current["current_vuid"], self.src["vuid"])
        self.assertEqual(current["current_vid"], self.src["vid"])
        self.assertEqual(current["current_title"], "可靠恢复方案")
        self.assertEqual(current["current_visibility"], "private")
        self.assertTrue(current["warnings"])
        self.assertEqual(handoff["current_vuid"], task["vuid"])
        self.assertTrue(handoff["slot_conflict"])
        self.assertEqual(dup["candidates"][0]["mid"], self.src["mid"])
        self.assertEqual(conflict["error"]["code"], "SLOT_CONFLICT")
        self.assertEqual(promotion["effective_visibility"], "private")
        self.assertIn("private", str(promotion["warnings"]))
        self.assertEqual(snapshot(self.root), before)

    def test_stale_preview_all_versioned_actions(self):
        first = self.hub.handoff("甲", "运行-a", "进展", "旧版", sync=False)
        items = [dict(self.update, expected_vuid=self.src["vuid"]), self.promote,
                 dict(self.task, expected_vuid=first["vuid"])]
        self.assertTrue(all(i["ok"] for i in self.hub.preview_import(items)["items"]))
        self.hub.supersede(self.src["mid"], self.src["vid"], title="新版本", sync=False)
        self.hub.supersede(first["mid"], first["vid"], body="新版本", sync=False)
        for report in (self.hub.preview_import(items)["items"], self.hub.apply_import(items)["results"]):
            self.assertEqual([r["error"]["code"] for r in report], ["VERSION_CONFLICT"] * 3)
        self.assertEqual(self.hub.verify()["versions"], 4)
        self.assertEqual(self.hub.browse(scope="domain:playbook")["items"], [])

    def test_apply_matches_invalid_preview_and_does_not_publish_private_updates(self):
        task = self.hub.handoff("甲", "运行-a", "旧", "可公开", sync=False)
        items = [dict(self.update, expected_vuid=self.src["vuid"], visibility="private", body="内部细节"),
                 dict(self.task, expected_vuid=task["vuid"], visibility="private", body="内部细节")]
        preview = self.hub.preview_import(items)
        self.assertEqual([r["effective_visibility"] for r in preview["items"]], ["private", "private"])
        self.assertEqual([r["visibility"] for r in self.hub.apply_import(items)["results"]], ["private", "private"])
        self.assertNotIn("内部细节", compact(self.hub.distill_pack()))
        bad = [dict(self.promote, expected_vuid=self.hub.timeline(mid=self.src["mid"])["items"][0]["vuid"],
                    expires_at="bad"), dict(self.record, tags="bad"), dict(self.task, scope="\n"),
               dict(self.record, importance=2), dict(self.record, visibility="public")]
        before = self.hub.verify()
        for rows in (self.hub.preview_import(bad)["items"], self.hub.apply_import(bad)["results"]):
            self.assertEqual([r["error"]["code"] for r in rows], ["INVALID_ARGUMENT"] * len(bad))
        self.assertEqual(self.hub.verify(), before)

    def test_private_between_preview_and_apply_and_direct_idempotency(self):
        item = dict(self.promote, visibility="shareable", effective_visibility="shareable",
                    tags=["新增"], archive_source=True)
        self.assertEqual(self.hub.preview_import([item])["items"][0]["effective_visibility"], "shareable")
        Service(self.root).set_visibility(self.src["mid"], "private")
        result, = self.hub.apply_import([item])["results"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["visibility"], "private")
        row, = self.hub.timeline(mid=result["mid"])["items"]
        self.assertEqual(row["visibility"], "private")
        self.assertEqual(row["scope"], "domain:playbook")
        self.assertCountEqual(row["tags"], ["实证", "新增"])
        self.assertTrue(row["pinned"])
        self.assertTrue(self.hub.timeline(mid=self.src["mid"])["items"][0]["archived_at"])
        self.assertNotIn(row["vuid"], compact(self.hub.distill_pack()))
        self.assertFalse(self.hub.apply_import([item])["results"][0]["ok"])
        args = row["mid"], row["vuid"], "global"
        first = self.hub.promote_memory(*args, request_id="promote-1")
        self.assertEqual(first["visibility"], "private")
        self.assertEqual(self.hub.promote_memory(*args, request_id="promote-1"), first)
        self.assertEqual(first["sync_status"], "synced")
        self.assertEqual(self.hub.verify()["memories"], 3)

    def test_promotion_validation_and_archive_rollback(self):
        args = self.src["mid"], self.src["vuid"]
        for scope in ("domain:", "domain:  ", "domain:a\nb", "project", None, []):
            with self.subTest(scope=scope), self.assertRaises(HubError):
                self.hub.promote_memory(*args, scope)
        with self.assertRaises(HubError) as cm:
            self.hub.promote_memory(args[0], str(uuid.uuid4()), "global")
        self.assertEqual(cm.exception.code, "VERSION_CONFLICT")
        self.hub.record("global", "fact", "占槽", "", slot="rule", sync=False)
        with self.assertRaises(HubError) as cm:
            self.hub.promote_memory(*args, "global", slot="rule", archive_source=True)
        self.assertEqual(cm.exception.code, "SLOT_CONFLICT")
        self.assertIsNone(self.hub.timeline(mid=args[0])["items"][0]["archived_at"])
        self.assertEqual(self.hub.verify()["memories"], 2)

    def test_apply_partial_success_recheck_and_missing_versions(self):
        record = dict(self.record, kind="decision", slot="s")
        self.assertTrue(self.hub.preview_import([record, self.task])["items"][0]["ok"])
        self.hub.record("甲", "decision", "抢占", "", slot="s", sync=False)
        result = self.hub.apply_import([self.record, record, self.task, self.task, self.update,
                                       dict(self.promote, expected_vuid="not-uuid")])["results"]
        self.assertEqual([r.get("error", {}).get("code") for r in result],
                         ["NEAR_DUPLICATE", "SLOT_CONFLICT", None, "INVALID_ARGUMENT",
                          "INVALID_ARGUMENT", "INVALID_ARGUMENT"])
        task = result[2]
        applied = self.hub.apply_import([dict(self.task, expected_vuid=task["vuid"], body="完成"),
                                         dict(self.update, expected_vuid=self.src["vuid"]),
                                         dict(self.record, title="资料", body="独立证据", visibility="private")])
        for row in applied["results"]:
            self.assertTrue(row["ok"], row)
            self.assertEqual(row["vuid"], self.hub.timeline(mid=row["mid"])["items"][0]["vuid"])
        self.assertEqual(applied["results"][0]["mid"], task["mid"])
        self.assertEqual(applied["results"][-1]["visibility"], "private")
        self.assertTrue(self.hub.verify()["ok"])


class CliTests(HubCase):
    def cli(self, *args, code=0, as_json=True):
        proc = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, *args, *(["--json"] if as_json else [])],
                              cwd=self.root, env=environment(self.root), capture_output=True, timeout=20,
                              encoding="utf-8")
        self.assertEqual(proc.returncode, code, proc.stderr or proc.stdout)
        output = proc.stderr if code else proc.stdout
        return json.loads(output) if as_json else output

    def test_old_scope_alias_matches_cli_and_exports_without_writes(self):
        entry = self.hub.record("旧名", "fact", "aliascheck", "原始证据", slot="portfolio.metrics")
        self.hub.record("其他", "fact", "aliascheck", "项目外", slot="portfolio.metrics")
        self.hub.merge_scope("旧名", "新名")
        self.hub.local_state.path.unlink()
        before = snapshot(self.root)
        results = (self.cli("search", "aliascheck", "--scope", "旧名"),
                   self.cli("brief", "--scope", "旧名", "--portfolio"),
                   self.hub.context_pack(scope="旧名", include_portfolio=True),
                   self.hub.portfolio_ledger(scope="旧名"), self.hub.distill_pack(scope="旧名"))
        for result in results:
            self.assertEqual([(r["scope"], r["mid"]) for r in result["items"]], [("新名", entry["mid"])])
        self.assertEqual(snapshot(self.root), before)

    def test_note_search_filters_and_brief_readonly_or_write(self):
        work = self.root / "project"
        work.mkdir()
        (work / ".memhub.json").write_text('{"scope":"alpha"}', "utf-8")
        opts = ("--workspace-path", str(work))
        note = self.cli("note", "硬红线", "--body", "禁止绕过检查 dev@example.org", *opts, "--tag", "审核",
                        "--slot", "limit", "--kind", "decision", "--pinned", "--actor", "codex")
        self.cli("note", "自用", "检查清单", "--visibility", "private", "--scope", "alpha")
        self.cli("note", "其他", "检查", "--scope", "beta")
        self.cli("note", "流程", "先检查", "--scope", "domain:playbook")
        self.hub.local_state.path.unlink()
        before = snapshot(self.root)
        search = self.cli("search", "检查", *opts, "--actor", "codex", "--kind", "decision",
                          "--status", "active", "--limit", "1")
        row, = search["items"]
        self.assertEqual((row["mid"], row["tags"], row["pinned"]), (note["mid"], ["审核"], 1))
        self.assertEqual(self.cli("search", "检查", "--scope", "alpha")["total_matched"], 2)
        brief = self.cli("brief", *opts, "--preset", "coding", "--no-global", "--no-user-card",
                         "--playbook", "domain:playbook", "--portfolio")
        self.assertIn("流程", brief["markdown"])
        self.assertNotIn("其他", brief["markdown"])
        self.assertNotIn("自用", compact(brief))
        self.assertNotIn("dev@example.org", compact(brief))
        self.assertTrue(self.cli("brief", "--scope", "alpha", as_json=False).startswith("# "))
        self.assertEqual(snapshot(self.root), before)
        report = self.cli("brief", *opts, "--write", str(work), "--global", "--user-card")
        path = work / ".memhub/ACTIVE_BRIEF.md"
        self.assertEqual(Path(report["path"]), path)
        self.assertIn(note["vuid"], path.read_text("utf-8"))
        self.assertNotIn("自用", path.read_text("utf-8"))
        self.assertFalse(self.hub.local_state.path.exists())

    def test_unresolved_workspace_does_not_expand_or_export_all_scopes(self):
        self.hub.record("甲", "fact", "跨项目", "keyword", sync=False)
        for args in (("brief", "--write", str(self.root)), ("search", "keyword")):
            with self.subTest(args=args):
                error = self.cli(*args, "--workspace-path", str(self.root), code=2)
                self.assertEqual(error["error"]["code"], "INVALID_ARGUMENT")
        self.assertFalse((self.root / ".memhub").exists())

    def test_brief_preview_matches_writing_with_preset_defaults(self):
        self.hub.record("global", "fact", "个人简介", "示例", slot="user_card", sync=False)
        args = ("brief", "--scope", "甲", "--preset", "coding")
        preview = self.cli(*args)
        output = self.cli(*args, "--write", str(self.root))
        self.assertEqual(Path(output["path"]).read_text("utf-8").strip(), preview["markdown"])

    def test_note_body_and_force(self):
        args = ("note", "事务一致性检查", "检查写事务是否完整提交", "--scope", "甲")
        first = self.cli(*args)
        self.assertEqual(self.cli(*args)["status"], "near_duplicate")
        second = self.cli(*args, "--force")
        self.assertNotEqual(first["mid"], second["mid"])
        self.assertEqual(self.cli("note", "短句", "--scope", "甲")["rev"], 1)
        self.assertEqual(self.cli(*args, "--body", "冲突", code=2)["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.cli("brief", "--write", ".", code=2)["error"]["code"], "INVALID_ARGUMENT")
