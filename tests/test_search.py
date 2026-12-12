from datetime import UTC, datetime, timedelta
import json
import random
import sys
from unittest.mock import patch

from memhub.budget import estimated_tokens
from memhub.models import HubError, compact
from tests.common import HubCase, SEEDS
from tests.corpus import QUERIES, VARIANTS, evaluate, seed_corpus


class SearchTests(HubCase):
    def test_history_unicode_equivalence(self):
        row = self.hub.record("项目", "fact", "ＡＢＣ", "①２３ ß Straße", tags=["ﬂow"], sync=False)
        queries = ("abc", "123", "flow", "STRASSE", "ＳＴＲＡＳＳＥ")
        for query in queries:
            self.assertEqual(self.hub.recall("项目", query)["items"][0]["vid"], row["vid"])
        updated = self.hub.supersede(row["mid"], row["vid"], title="新标题", body="新正文",
                                     tags=[], sync=False)
        for query in queries:
            with self.subTest(query=query):
                self.assertFalse(self.hub.recall("项目", query)["items"])
                old, = self.hub.recall("项目", query, include_superseded=True)["items"]
                self.assertEqual(old["superseded_by_vid"], updated["vid"])
                self.assertTrue(old["is_superseded"])

    def test_deterministic_ablation_clock(self):
        with self.hub.db.write() as conn:
            seed_corpus(conn, 200, SEEDS[0])
        with self.hub.db.read() as conn, patch("memhub.search.now", side_effect=AssertionError("wall clock")):
            from tests.corpus import REFERENCE_TIME
            self.assertEqual(evaluate(conn), evaluate(conn, now=REFERENCE_TIME))
            early = self.hub.recall("评测项目", "HTTPServer2", reference_time=REFERENCE_TIME)
            late = self.hub.recall("评测项目", "HTTPServer2", reference_time="2040-01-01T00:00:00Z")
            self.assertGreater(early["items"][0]["score"], late["items"][0]["score"])

    def test_ablation(self):
        self.assertEqual(len(QUERIES), 72)
        self.assertEqual(len({category for category, *_ in QUERIES}), 6)
        with self.hub.db.write() as conn:
            seed_corpus(conn, 1000, SEEDS[0])
        self.assertTrue(self.hub.verify()["ok"])
        with self.hub.db.read() as conn:
            metrics = evaluate(conn)
        print("1,000 条 / 72 查询消融", compact(metrics), file=sys.stderr)
        self.assertEqual(tuple(metrics), VARIANTS)
        for name, stats in metrics.items():
            with self.subTest(variant=name):
                self.assertEqual(stats["leaked_scope"], 0)
                self.assertEqual(stats["leaked_history"], 0)
                self.assertEqual(stats["false_positives"], 0)
        final = metrics["weighted"]
        self.assertGreaterEqual(final["recall_at_5"], 0.90)
        self.assertGreaterEqual(min(final["per_class"].values()), 0.85)
        self.assertGreaterEqual(final["identifier_top1"], 0.95)
        self.assertGreaterEqual(final["mrr_at_10"], 0.85)

    def test_scope_override_filter_and_history(self):
        def put(scope, kind, title, **kwargs):
            return self.hub.record(scope, kind, title, "隐私", sync=False, **kwargs)

        put("global", "decision", "全局旧规则", slot="policy")
        put("global", "preference", "全局偏好", slot="policy")
        put("global", "fact", "共享事实")
        put("乙", "decision", "越权文档", slot="policy")
        put("甲", "fact", "过期事实", expires_at="2001-01-01T00:00:00Z")
        put("甲", "fact", "项目事实", tags=["甲"])
        old = put("甲", "decision", "legacyPlan", slot="policy", tags=["甲", "乙"])
        new = self.hub.supersede(old["mid"], old["vid"], title="currentPlan", sync=False)

        def lookup(query="", **opts):
            return self.hub.recall("甲", query, **opts)["items"]

        self.assertEqual({x["title"] for x in lookup()}, {"项目事实", "currentPlan"})
        self.assertEqual({x["title"] for x in lookup(include_global=True)},
                         {"项目事实", "currentPlan", "全局偏好", "共享事实"})
        self.assertFalse(lookup("全局旧规则", include_global=True, kinds=["decision"]))
        self.assertFalse(lookup("越权文档"))
        self.assertFalse(lookup(tags=["任意", "甲"]))
        self.assertEqual([x["vid"] for x in lookup(tags=["乙", "甲"])], [new["vid"]])
        self.assertEqual([x["title"] for x in lookup(kinds=["fact"])], ["项目事实"])
        self.assertFalse(lookup("legacy"))
        self.assertFalse(lookup("legacy", include_superseded=True, kinds=["fact"]))
        self.assertFalse(lookup('"', include_superseded=True))
        self.assertEqual(len(lookup("乙", include_superseded=True)), 2)
        history = lookup("legacy", include_superseded=True)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["vid"], old["vid"])
        self.assertTrue(history[0]["is_superseded"])
        self.assertEqual(history[0]["superseded_by_vid"], new["vid"])
        both = lookup("Plan", include_superseded=True)
        self.assertEqual([x["vid"] for x in both], [new["vid"], old["vid"]])
        self.assertGreater(both[0]["score"], 10 * both[1]["score"])
        self.assertFalse(both[0]["is_superseded"])
        self.assertIsNone(both[0]["superseded_by_vid"])

    def test_scoring_half_lives_exact_code_and_scope(self):
        date = datetime(2026, 12, 12, tzinfo=UTC)
        for kind, days in (("decision", 365), ("preference", 365), ("fact", 90),
                           ("pitfall", 180), ("handoff", 7)):
            for scope, base in (("甲", 1.25), ("global", 1.0)):
                with self.subTest(kind=kind, scope=scope):
                    stamp = (date - timedelta(days=days)).isoformat().replace("+00:00", "Z")
                    with patch("memhub.service.now", return_value=stamp):
                        self.hub.record(scope, kind, "HTTPServer2", "", slot="test",
                                        sync=False, importance=0.75)
                    with patch("memhub.search.now", return_value="2026-12-12T00:00:00Z"):
                        for query, rrf, exact in [("HTTPServer2", 1.8 / 61, 1.2),
                                                  ("server", 1.8 / 61, 1.0),
                                                  ("2", 1 / 61, 1.0), ("", 1, 1.0)]:
                            items = self.hub.recall(scope, query, kinds=[kind])["items"]
                            self.assertEqual(len(items), 1)
                            self.assertAlmostEqual(items[0]["score"], rrf * base * 1.1 * exact * 1.05)

    def test_punctuation_and_invalid_inputs(self):
        self.hub.record("甲", "fact", "双引号", 'ab"cd * AND (OR) NOT 中文🌙', sync=False)
        self.assertTrue(self.hub.recall("甲", 'ab"cd')["items"])
        self.assertTrue(self.hub.recall("甲", "中")["items"])
        for seed in SEEDS:
            rng = random.Random(seed)
            alphabet = ['"', "*", "-", ":", "(", ")", "AND", "OR", "NOT", "NEAR", "^",
                        " ", "'", ":", "{", "}", "[", "]", "::", "中文", "🐼", "/", "\n"]
            for _ in range(25):
                query = "".join(rng.choices(alphabet, k=50))
                self.hub.recall("甲", query)
        for kwargs in ({"query": "x" * 513}, {"query": "\0"}, {"budget_mode": "text"},
                       {"limit": 101}, {"limit": True}, {"kinds": ["fake"]},
                       {"tags": ["a,b"]}, {"include_global": "false"},
                       {"token_budget": 255}, {"token_budget": 65537}, {"token_budget": 1.5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(HubError):
                self.hub.recall("甲", **kwargs)


class BudgetTests(HubCase):
    def test_unicode_offset_after_expansions_and_contractions(self):
        prefix = ("ﬃ ß e\u0301 " * 750) + "前置 " * 200
        for token, query in (("ＡＢＣ", "abc"), ("Straße", "STRASSE"), ("ﬂow", "flow"),
                             ("①２３", "123"), ("A\u030aBC", "Åbc")):
            self.hub.record(token, "fact", "长文", prefix + token + " 尾", sync=False)
            for mode, bound in (("utf8_bytes", 650), ("estimated_tokens", 256)):
                with self.subTest(token=token, mode=mode):
                    result = self.hub.recall(token, query, token_budget=bound, budget_mode=mode)
                    self.assert_budget(result, mode, bound)
                    self.assertTrue(result["truncated"])
                    self.assertIn(token, result["items"][0]["body"])

    def assert_budget(self, result, mode, bound):
        payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(result["utf8_bytes"], len(payload.encode("utf-8")))
        # 本测试语料的 CJK 字符仅含基本汉字。独立逐字符核算，避免复用生产估算器。
        units = sum(4 if char.isascii() else 21 if "\u4e00" <= char <= "\u9fff"
                    else 14 * len(char.encode("utf-8")) for char in payload)
        self.assertEqual(result["estimated_tokens"], (units + 13) // 14)
        self.assertEqual(result["token_budget"], bound)
        self.assertEqual(result["budget_mode"], mode)
        self.assertEqual(result["used_budget"], result[mode])
        self.assertLessEqual(result[mode], bound)

    def test_both_modes_long_bodies_and_hit_window(self):
        fragment = '中文🌙🚀é\\"path\\x\n\t' + "ASCII. " * 5
        body = fragment * 1500 + " 检索锚点 " + fragment * 1500
        self.hub.record("甲", "fact", "长文", body, sync=False)
        for mode in ("utf8_bytes", "estimated_tokens"):
            for bound in (256, 257, 511, 999, 4096, 9999, 65536):
                with self.subTest(mode=mode, bound=bound):
                    result = self.hub.recall("甲", "检索锚点", token_budget=bound, budget_mode=mode)
                    self.assert_budget(result, mode, bound)
                    self.assertTrue(result["truncated"])
                    self.assertEqual(result["omitted_count"], 1 - len(result["items"]))
                    if mode == "utf8_bytes" and bound == 256:
                        self.assertFalse(result["items"])
                    if bound >= 999:
                        excerpt = result["items"][0]["body"]
                        self.assertIn("检索锚点", excerpt)
                        self.assertIn(excerpt, body)
        self.assertEqual(estimated_tokens("中文ASCII🐼"), 9)

    def test_mixed_array_repricing(self):
        for seed, text in zip(SEEDS, ["中", "a", '🤖\\"\\\n']):
            rng = random.Random(seed)
            for i in range(4):
                self.hub.record("甲", "fact", f"{seed}/{i}", text * rng.randrange(40, 300),
                                sync=False)
        for mode in ("utf8_bytes", "estimated_tokens"):
            for bound in (256, 500, 999, 1000, 2026, 4096, 9999, 10000, 65536):
                result = self.hub.recall("甲", limit=12, budget_mode=mode, token_budget=bound)
                self.assert_budget(result, mode, bound)
                self.assertEqual(result["omitted_count"], 12 - len(result["items"]))
                if bound == 65536:
                    self.assertEqual(len(result["items"]), 12)
                    self.assertFalse(result["truncated"])
