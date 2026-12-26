"""V1.4-A1：沿服务入口和固定离线语料验证检索边界。"""
from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

from memhub import search
from memhub.archive import Archive
from tests import corpus_v14 as fixtures
from tests.common import HubCase


class RetrievalTests(HubCase):
    def put(self, title, body="说明", *, scope="项目", **options):
        return self.hub.record(scope, "fact", title, body, sync=False, force=True, **options)

    def titles(self, query, **options):
        rows = self.hub.recall("项目", query, track_usage=False, token_budget=65536, **options)
        return [row["title"] for row in rows["items"]]

    def test_symbol_case_and_nfkc(self):
        self.put("绑定", "C#")
        for query in ("c#", " Ｃ＃ ", "c# 绑定"):
            with self.subTest(query=query):
                self.assertEqual(self.titles(query), ["绑定"])

    def test_distinct_languages(self):
        for word in ("C", "C#", "C++"):
            self.put(word, "编译")
        for word in ("C", "C#", "C++"):
            with self.subTest(word=word):
                self.assertEqual(self.titles(word), [word])
                self.assertEqual(self.titles(word + " 编译"), [word])

    def test_history_keeps_entity_boundaries(self):
        old = self.put("旧工具", "C# foo/barista")
        self.hub.supersede(old["mid"], old["vid"], title="新工具", body="迁移完成", sync=False)
        self.assertEqual(self.titles("c#", include_superseded=True), ["旧工具"])
        for query in ("C", "foo/bar"):
            with self.subTest(query=query):
                self.assertFalse(self.titles(query, include_superseded=True))

    def test_history_comparisons_keep_numeric_boundaries(self):
        for expr in ("x<10", "timeout=1", "timeout=-1"):
            for value in (expr, expr + "0"):
                old = self.put(value)
                self.hub.supersede(old["mid"], old["vid"], title="新版", body="完成", sync=False)
            with self.subTest(expr=expr):
                self.assertEqual(self.titles(expr, include_superseded=True), [expr])

    def test_articles_and_pronouns_are_not_technical_variables(self):
        self.put("泄漏", "memory leak")
        self.put("重置", "reset SQL cache")
        self.put("变量", "X<10")
        for query, title in (("A memory leak", "泄漏"), ("如何排查 a memory leak", "泄漏"),
                             ("How do I reset SQL cache", "重置")):
            with self.subTest(query=query):
                self.assertEqual(self.titles(query), [title])
        for query in ("a<10", "I<10", "C memory leak"):
            with self.subTest(query=query):
                self.assertFalse(self.titles(query))

    def test_reserved_namespaces_before_recall_and_brief(self):
        sources = ("ＤＲＡＦＴ.hidden", "StEwArD．note", "ｉｎｆｅｒｅｎｃｅ.test", "Dreaming．task", "ⓓraft.hidden")
        personal = ("PROFILE.secret", "PROMPT.test", "USER_CARD", "ＰＲＯＦＩＬＥ．test",
                    "ＰＲＯＭＰＴ．note", "ＵＳＥＲ＿ＣＡＲＤ")
        for slot in sources + personal:
            self.put(slot, "线索", slot=slot, constraint_level="redline" if slot.endswith("note") else "none")
        self.put("事实", "线索", slot="profiled.test")
        for read in (self.hub.recall, self.hub.brief):
            for query in ("", "线索", "draft.hidden", "profile.secret", "prompt.test", "user_card"):
                with self.subTest(entry=read.__name__, query=query):
                    rows = read("项目", query=query, mode="independent")["items"]
                    self.assertLessEqual({row["title"] for row in rows}, {"事实"})
                    if query in ("", "线索"):
                        self.assertEqual([row["title"] for row in rows], ["事实"])
            normal = read("项目", query="线索")["items"]
            self.assertFalse(set(sources).intersection(row["title"] for row in normal))
        self.assertIn("PROFILE.secret", self.titles("profile.secret"))

    def test_shared_policies_on_plain_sqlite_connection(self):
        for slot in ("ＤＲＡＦＴ.hidden", "PROFILE.secret", "USER_CARD", "ｐｒｏｍｐｔ．test",
                     "ⓓraft.hidden", "ⓟrofile.note", "proﬁle.note", "ﬆeward.test", "profiled.test"):
            self.put(slot, slot=slot)
        self.put("普通")
        with self.hub.db.read_strict() as conn:
            for policy in (search.LOCAL_SQL, search.LOCAL_RECALL_SQL, search.OUTBOUND_SQL, search.INDEPENDENT_SQL):
                params = (fixtures.T,) if policy == search.LOCAL_RECALL_SQL else ()
                titles = {r[0] for r in conn.execute(f"""SELECT v.title FROM memory m
                          JOIN current_version v USING(mid) WHERE {policy}""", params)}
                self.assertNotIn("ＤＲＡＦＴ.hidden", titles)
                self.assertFalse({"ⓓraft.hidden", "ﬆeward.test"} & titles)
                self.assertIn("profiled.test", titles)
                if policy == search.INDEPENDENT_SQL:
                    self.assertEqual(titles, {"普通", "profiled.test"})
                else:
                    self.assertTrue({"ⓟrofile.note", "proﬁle.note"} <= titles)

    def test_slot_fallback_and_ascii_sql_fast_path(self):
        self.put("英文", slot="DB Engine")
        self.put("配置", slot="db.engine")
        with self.hub.db.read_strict() as conn, patch.object(search, "fold_text", wraps=search.fold_text) as fold:
            for query, expected in (("db engine", ["英文"]), ("unrelated", [])):
                rows = search.recall(conn, "项目", query)["items"]
                self.assertEqual([r["title"] for r in rows], expected)
            fold.assert_not_called()
        self.put("混合", slot="数据库Driver")
        self.put("兼容", slot="ⓓＢ.name")
        self.assertEqual(self.titles("数据库driver"), ["混合"])
        self.assertEqual(self.titles("db.name"), ["兼容"])

    def test_three_character_core_and_split_support(self):
        self.put("重置", "请问如何重置")
        self.put("记录", "查看日志")
        for query in ("请问如何查日志", "如何查看错误日志"):
            with self.subTest(query=query):
                self.assertEqual(self.titles(query), ["记录"])
        self.put("归档", "档案归档")
        self.assertFalse(self.titles("银杏归档"))

    def test_mixed_terms_accept_parts_but_not_other_entities(self):
        self.put("协议", "HTTP/2 超时")
        self.put("服务", "HTTPServer 超时")
        self.put("加速", "GPU-based 加速")
        self.put("处理器", "如何修复CPU")
        self.put("分散字母", "G-P-U 加速")
        self.assertCountEqual(self.titles("如何排查HTTP超时"), ["协议", "服务"])
        self.assertEqual(self.titles("如何配置GPU"), ["加速"])
        self.assertEqual(self.titles("如何修复GPU"), ["加速"])
        self.assertFalse(self.titles("如何排查HTTP/3超时"))

    def test_exact_and_sentence_skip_normalized_slot_scan(self):
        self.put("配置", slot="db.engine")
        self.put("排查", "如何避免消息重复消费", slot="other")
        self.put("混合", slot="数据库.driver")
        for query, expected in (("db.engine", "配置"), ("如何避免消息重复消费", "排查")):
            with self.subTest(query=query), self.hub.db.read_strict() as conn:
                statements = []
                conn.set_trace_callback(statements.append)
                result = search.recall(conn, "项目", query)
                self.assertEqual(result["items"][0]["title"], expected)
                self.assertFalse(any("memhub_fold(m.slot)" in sql for sql in statements))
        self.assertEqual(self.titles("DB.Engine"), ["配置"])
        self.assertEqual(self.titles("数据库.DRIVER"), ["混合"])

    def test_slot_over_text_in_recall_and_brief(self):
        self.put("引擎配置", slot="db.engine", importance=0)
        self.put("普通正文", "db.engine", importance=1)
        self.assertEqual(self.titles("db.engine")[0], "引擎配置")
        brief = self.hub.brief("项目", query="db.engine")
        self.assertEqual(brief["items"][0]["title"], "引擎配置")

    def test_slot_eligibility_and_ambiguity(self):
        self.put("引擎", slot="db.engine", tags=["数据库"])
        self.put("邻域配置", slot="db.engine", scope="邻域")
        self.put("已过期", slot="DB.ENGINE", expires_at="2000-01-01T00:00:00Z")
        self.put("草稿", slot="draft.engine")
        self.assertEqual(self.titles("DB.Engine", tags=["数据库"]), ["引擎"])
        self.assertEqual(self.titles("DB.Engine"), ["引擎"])
        self.assertFalse(self.titles("db.engine", kinds=["decision"]))
        self.assertFalse(self.titles("draft.engine"))
        self.put("大写", slot="NETWORK.PROXY")
        self.put("小写", slot="network.proxy")
        self.assertEqual(self.titles("NETWORK.PROXY"), ["大写"])
        self.assertEqual(self.titles("network.proxy"), ["小写"])
        self.assertFalse(self.titles("Network.Proxy"))

    def test_prefix_requires_single_eligible_completion(self):
        self.put("显卡", "GPU", tags=["硬件"])
        self.put("过期", "GPS", expires_at="2000-01-01T00:00:00Z")
        self.put("邻域", "GPT", scope="邻域")
        self.assertEqual(self.titles("GP"), ["显卡"])
        self.assertFalse(self.titles("gp"))
        self.put("定位", "GPS")
        self.assertFalse(self.titles("GP"))
        self.assertEqual(self.titles("GP", tags=["硬件"]), ["显卡"])
        self.put("原词", "GP")
        self.assertEqual(self.titles("GP"), ["原词"])
        self.put("歧义", "ABCD ABCE")
        self.assertFalse(self.titles("ABC"))
        self.put("逻辑", "ORDER NEARBY")
        self.assertFalse(self.titles("OR"))
        self.assertFalse(self.titles("NEAR"))
        for n in range(9):
            self.put(f"设备{n}", "XYZ")
        self.assertFalse(self.titles("XY"))

    def test_separators_and_boundaries(self):
        words = ("foo.bar", "foo/bar", "foo_bar", "foo-bar", "foo/barista", "foo.bar.baz",
                 "foo::bar", "foo//bar", "foo..bar", "foo__bar")
        for word in words:
            self.put(word)
        for word in words:
            with self.subTest(word=word):
                self.assertEqual(self.titles(word.upper()), [word])
        self.assertFalse(self.titles("foo/bar.py"))
        self.put("文件", tags=["path:src/db.py"])
        self.assertEqual(self.titles(r"src\db.py"), ["文件"])
        self.assertFalse(self.titles("xsrc/db.py"))

    def test_heat_cannot_reverse_relevance(self):
        self.put("完整", "worker starvation", importance=0)
        self.put("热门", "starvation in worker pool", importance=1)
        before = self.titles("worker starvation")
        for _ in range(8):
            self.hub.recall("项目", "热门")
        self.assertEqual(self.titles("worker starvation"), before)
        self.assertEqual(before[0], "完整")

    def test_small_rank_gap_is_stable_after_heating_runner_up(self):
        self.put("甲项", "连接池超时")
        self.put("乙项", "连接池超时")
        opts = dict(reference_time=fixtures.T, track_usage=False)
        first, second = self.hub.recall("项目", "连接池超时", **opts)["items"]
        self.assertGreater(first["score"], second["score"])
        self.assertLess(first["score"], second["score"] * 1.05)
        for _ in range(5):
            self.assertEqual(self.hub.recall("项目", second["title"])["items"][0]["mid"], second["mid"])
        with self.hub.db.read_strict() as db:
            count, = db.execute("SELECT recall_count FROM memory_usage WHERE mid=?", (second["mid"],)).fetchone()
            self.assertEqual(count, 5)
        self.assertEqual(self.hub.recall("项目", "连接池超时", **opts)["items"], [first, second])

    def test_refusal_and_question_prefixes(self):
        self.put("归档", "归档和重置")
        self.assertFalse(self.titles("银杏归档"))
        for query in ("请问如何归档", "请问如何重置", "请教怎么归档", "怎样归档"):
            with self.subTest(query=query):
                self.assertEqual(self.titles(query), ["归档"])

    def test_question_core_reordering_and_mixed_entities(self):
        self.put("归档", "档案归档")
        self.put("重置", "请问如何重置")
        self.put("超时", "超时处理")
        self.put("无关", "如何处理其他问题")
        self.put("处理器", "如何修复CPU")
        self.put("显卡", "GPU 修复")
        for query, expected in (("银杏归档？", []), ("「银杏归档！」", []),
                                ("请问如何归档", ["归档"]), ("请问，如何归档？", ["归档"]),
                                ("如何处理超时问题", ["超时"]), ("如何修复GPU", ["显卡"])):
            with self.subTest(query=query):
                self.assertEqual(self.titles(query), expected)

    def test_numeric_and_negative_constraints(self):
        words = ("timeout=-1", "timeout=1", "x<10", "x>10", "1.2.3", "123")
        for word in words:
            self.put(word)
        for word in words:
            with self.subTest(word=word):
                self.assertEqual(self.titles(word), [word])
        self.put("上传资料", "等待30秒")
        self.assertFalse(self.titles("禁止上传资料"))
        self.assertFalse(self.titles("等待20秒"))

    def test_guards_and_scope_override(self):
        self.put("红线", constraint_level="redline")
        self.put("核心", constraint_level="core")
        self.put("全局", "归档", scope="global", slot="run.profile")
        self.put("项目配置", "归档", slot="run.profile")
        self.assertEqual(self.titles("银杏归档", include_global=True), ["红线", "核心"])
        self.assertEqual(self.titles("run.profile", include_global=True), ["红线", "核心", "项目配置"])
        self.assertEqual(self.titles("run.profile", mode="independent"), ["红线", "项目配置"])

    def test_duplicate_signatures(self):
        for n, (left, right) in enumerate((
                ("timeout=-1", "timeout=1"), ("x<10", "x>10"), ("允许上传", "不允许上传"),
                ("v1.2.3", "v1-2-3"), ("重试20次", "重试21次"), ("allow", "do not allow"),
                ("a&b", "a|b"), ("a^b", "ab"), ("别上传", "上传"), ("不要上传", "上传"),
                ("切勿上传", "上传"), ("禁止上传，允许下载", "允许上传，禁止下载"),
                ("禁止上传，允许下载", "禁止下载，允许上传"))):
            with self.subTest(left=left, right=right):
                def record(text):
                    return self.hub.record(f"项目{n}", "fact", "网络参数配置说明",
                                           f"部署时检查默认策略并核对当前配置 {text} 后再启动服务", sync=False)

                first = record(left)
                self.assertIn("mid", record(right))
                self.assertEqual([r["mid"] for r in record(left)["candidates"]], [first["mid"]])
        self.assertTrue(self.hub.verify()["ok"])

    def test_schema_versions(self):
        archive = Archive(self.hub)
        archive.initialize()
        with self.hub.db.read_strict() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
        with closing(sqlite3.connect(archive.path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)


class FixedCorpusTests(unittest.TestCase):
    def test_both_ranking_inversions(self):
        with fixtures.database() as db:
            for query, title in (("如何避免消息重复消费", "消息去重"), ("测试进程怎样隔离", "测试进程隔离")):
                with self.subTest(query=query):
                    result = search.recall(db, fixtures.P, query, reference_time=fixtures.T)
                    self.assertEqual(result["items"][0]["title"], title)

    def test_short_words_and_negatives(self):
        with fixtures.database() as db:
            cases, stones, *_ = fixtures.challenge(db)
            reciprocal = []
            for (group, i), (query, gold, options) in cases.items():
                if group != "A" and (group != "D" or gold):
                    continue
                with self.subTest(group=group, i=i):
                    rows = search.recall(db, fixtures.P, query, reference_time=fixtures.T,
                                         tombstones=stones, detail="summary", **options)["items"]
                    if not gold:
                        self.assertFalse(rows)
                        continue
                    rank = next((n for n, r in enumerate(rows, 1) if r["vuid"] in gold), 0)
                    self.assertIn(rank, range(1, 6))
                    reciprocal.append(1 / rank)
            self.assertGreaterEqual(sum(reciprocal) / 16, 0.96875)
