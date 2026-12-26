"""V1.4-A2。所有读写都在 HubCase 的独立宿主内。"""
from tests.common import HubCase
from tests.test_archive_m1 import chat


class RetrievalTests(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)

    def load(self, turns, title="项目标题"):
        self.archive.sync("codex", account_sig="a", rows=[chat(
            "one", title, turns=[dict(role=r, text=t) for r, t in turns])])
        return self.archive.recent_chats()["items"][0]["cid"]

    def search(self, query):
        return self.archive.conversation_search(query)["items"]

    def test_normalization(self):
        self.load([("user", "ＳＱＬ 新手"), ("assistant", "C# 日志")])
        for query, role in [("SQL", "user"), ("ＳＱＬ", "user"), ("c#", "assistant"), ("Ｃ＃", "assistant")]:
            with self.subTest(query=query):
                hits = self.search(query)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["match_source"], "raw")
                self.assertEqual(hits[0]["matched_turns"], [dict(seq=1 if role == "user" else 2, role=role)])
        self.assertEqual(self.search("标题")[0]["match_source"], "title")
        self.assertFalse(self.search("量子桥"))
        self.load([("user", "ｃ＃")])
        self.assertEqual(self.search("C#")[0]["match_source"], "raw")

    def test_sync_upgrades_unchanged_legacy_chapters(self):
        self.load([("user", "ＳＱＬ 新手")])
        with self.archive._write() as db:
            db.execute("DELETE FROM archive_meta WHERE key='raw_index'")
            # 模拟旧库可读原文与 FTS 倒排项不一致，逐行比对内容也无法发现。
            body = db.execute("SELECT body FROM archive_fts_tri").fetchone()[0]
            db.execute("UPDATE archive_fts_tri SET body='stale index'")
            db.execute("UPDATE archive_fts_tri_content SET c0=?", (body,))
            self.assertIn("malformed inverted index", db.execute("PRAGMA integrity_check").fetchone()[0])
        self.load([("user", "ＳＱＬ 新手")])
        self.assertEqual(self.archive.verify_indexes()["different"], 0)
        with self.archive._read() as db:
            self.assertTrue(db.execute("SELECT 1 FROM archive_meta WHERE key='raw_index'").fetchone())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self.search("SQL")[0]["match_source"], "raw")

    def test_legacy_mixed_index_rebuild_is_idempotent(self):
        from memhub.search import _tokens
        cid = self.load([("user", "ＳＱＬ 新手"), ("assistant", "C# 日志")])
        with self.archive._write() as db:
            db.execute("DELETE FROM archive_meta WHERE key='raw_index'")
            db.execute("""UPDATE chapters SET generated_by='dreaming',
                keywords_json='["量子桥","ＡＢＣ"]',summary='模拟摘要'""")
            old = "项目标题\nＳＱＬ 新手\nC# 日志\n量子桥\nＡＢＣ"
            db.execute("UPDATE archive_fts_tri SET body=?", (old.casefold(),))
            db.execute("UPDATE archive_fts_terms SET terms=?,singles=?,identifiers=?",
                       tuple(" ".join(v) for v in _tokens(old)))
            db.execute("INSERT INTO archive_fts_tri(rowid,body) VALUES(999,'游离行')")
        before = self.archive.conversation_chapter(cid, 1)
        self.assertEqual(before["chapters"][0]["summary_source"], "generated")
        self.assertEqual(self.archive.verify_indexes(), dict(checked=1, different=1, orphans=1))
        for rebuilt in (False, True):
            if rebuilt:
                self.assertEqual(self.archive.rebuild_indexes(), dict(checked=1, different=1, orphans=1))
            for q, source, field in [("SQL", "raw", None), ("量子桥", "generated", "keywords"),
                                     ("abc", "generated", "keywords"), ("模拟摘要", "generated", "summary")]:
                with self.subTest(rebuilt=rebuilt, q=q):
                    hit, = self.search(q)
                    self.assertEqual((hit["match_source"], hit.get("match_field")), (source, field))
                    if field:
                        self.assertNotIn("matched_turns", hit)
        self.assertEqual(self.archive.rebuild_indexes(), dict(checked=1, different=0, orphans=0))
        self.assertEqual(before, self.archive.conversation_chapter(cid, 1))
        with self.archive._read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            for table, query in (("archive_fts_tri", "量子桥"), ("archive_fts_terms", "量子")):
                self.assertFalse(db.execute(f"SELECT rowid FROM {table} WHERE {table} MATCH ?", (query,)).fetchall())
            self.assertNotIn("量子桥", db.execute("SELECT body FROM archive_fts_tri").fetchone()[0])
        with self.hub.db.read() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_generated_matches_obey_filters_and_partial_overlap(self):
        cid = self.load([("user", "量子实验"), ("assistant", "桥梁")])
        with self.archive._write() as db:
            db.execute("""UPDATE chapters SET generated_by='dreaming',keywords_json='["量子桥"]'""")
        hit, = self.search("量子桥")
        self.assertEqual((hit["match_source"], hit["match_field"]), ("generated", "keywords"))
        self.assertNotIn("matched_turns", hit)
        for filters in (dict(scope="unrelated"), dict(platform="dsh"), dict(date_from="2024-01-01")):
            self.assertFalse(self.archive.conversation_search("量子桥", **filters)["items"])
        self.archive.record_tombstone("hidden_session", cid)
        self.assertFalse(self.search("量子桥"))
        self.archive.authorize("codex", False)
        self.assertFalse(self.archive.conversation_search("量子桥", include_deleted=True)["items"])

    def test_failed_rebuild_rolls_back_both_indexes(self):
        import sqlite3
        self.load([("user", "ＳＱＬ")])
        with self.archive._write() as db:
            db.execute("DELETE FROM archive_meta WHERE key='raw_index'")
            db.execute("UPDATE archive_fts_tri SET body='旧索引'")
            db.execute("DELETE FROM archive_fts_terms")
            db.execute("""CREATE TRIGGER stop_publish BEFORE INSERT ON archive_meta
                WHEN new.key='raw_index' BEGIN SELECT RAISE(ABORT,'fault'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fault"):
            self.archive.rebuild_indexes()
        with self.archive._read() as db:
            self.assertEqual(db.execute("SELECT body FROM archive_fts_tri").fetchone()[0], "旧索引")
            self.assertEqual(db.execute("SELECT count(*) FROM archive_fts_terms").fetchone()[0], 0)

    def test_rebuild_missing_rows_and_suppression(self):
        cid = self.load([("user", "失效内容")])
        with self.archive._write() as db:
            db.execute("DELETE FROM archive_fts_terms")
            db.execute("DELETE FROM archive_fts_tri")
        self.assertEqual(self.archive.rebuild_indexes()["different"], 1)
        self.assertTrue(self.search("失效内容"))
        self.archive.record_tombstone("hidden_session", cid)
        self.archive.rebuild_indexes()
        self.assertFalse(self.search("失效内容"))
        self.assertTrue(self.archive.conversation_search("失效内容", include_deleted=True)["items"])
        self.archive.purge_conversations(cid)
        self.assertEqual(self.archive.rebuild_indexes()["checked"], 0)
        self.assertFalse(self.archive.conversation_search("失效内容", include_deleted=True)["items"])
        result = self.archive.sync("codex", rows=[chat("one")], account_sig="a")
        self.assertEqual(result["suppressed"], 1)

    def test_paging_revision_and_utf8(self):
        from memhub.models import HubError, compact
        text = '中😀"\\\n' * 950
        cid = self.load([("user", text)] + [("assistant", str(i)) for i in range(25)])
        directory = self.archive.conversation_chapter(cid, limit=1)
        self.assertEqual([c["seq"] for c in directory["chapters"]], [1])
        rest = self.archive.conversation_chapter(cid, **directory["next_page"])
        self.assertEqual([c["seq"] for c in rest["chapters"]], [2, 3])
        cursor, restored = {}, {}
        for _ in range(100):
            page = self.archive.conversation_chapter(cid, around_turn=1, limit=2, max_bytes=1536, **cursor)
            self.assertLessEqual(len(compact(page).encode()), 1536)
            self.assertLessEqual(len(page["turns"]), 2)
            for turn in page["turns"]:
                restored.setdefault(turn["seq"], "")
                self.assertEqual(turn.get("text_offset", 0), len(restored[turn["seq"]].encode()))
                restored[turn["seq"]] += turn["text"]
            cursor = page["next_page"]
            if not cursor:
                break
        self.assertIsNone(cursor)
        self.assertEqual(list(restored.values()), [text, *map(str, range(11))])
        for invalid in (dict(limit=True), dict(offset=-1), dict(text_offset=1), dict(max_bytes=10)):
            with self.assertRaises(HubError):
                self.archive.conversation_chapter(cid, 1, **invalid)
        self.load([("user", "已修订")])
        with self.assertRaises(HubError) as exc:
            self.archive.conversation_chapter(cid, **directory["next_page"])
        self.assertEqual(exc.exception.code, "VERSION_CONFLICT")

    def test_small_pages_always_advance_across_metadata_boundary(self):
        from memhub.models import compact
        cid = self.load([("user", "😀中" * 2000)])
        for budget in range(1024, 1350, 3):
            result = self.archive.conversation_chapter(cid, 1, max_bytes=budget)
            self.assertLessEqual(len(compact(result).encode()), budget)
            self.assertTrue(result["turns"][0]["text"].startswith("😀"))
            self.assertGreater(result["next_page"]["text_offset"], 0)

        cid = self.load([("user", "😀" * 100)])
        with self.archive._write() as db:
            db.execute("UPDATE conversations SET scope=?", ("项" * 33,))
        self.assertEqual(self.read_pages(cid, 1024), "😀" * 100)

    def read_pages(self, cid, budget):
        from memhub.models import compact
        parts, cursor = [], {}
        for _ in range(200):
            page = self.archive.conversation_chapter(cid, 1, max_bytes=budget, **cursor)
            self.assertLessEqual(len(compact(page).encode()), budget)
            self.assertEqual(page["conversation"]["cid"], cid)
            parts.append(page["turns"][0]["text"])
            self.assertTrue(parts[-1])
            cursor = page["next_page"]
            if cursor is None:
                return "".join(parts)
            self.assertEqual(cursor["text_offset"], len("".join(parts).encode()))
        self.fail("未读到末页")

    def test_legacy_complete_and_explicit_paging(self):
        text = "正文" * 11000
        cid = self.load([("user", text)] + [("assistant", "短")] * 600)
        with self.archive._write() as db:
            db.execute("UPDATE chapters SET summary=? WHERE seq=1", ("摘" * 800,))
        for options in ({}, dict(chapter_seq=1), dict(around_turn=1)):
            page = self.archive.conversation_chapter(cid, **options)
            self.assertIsNone(page["next_page"])
            self.assertEqual(len(page["chapters"]), 51)
            self.assertEqual(page["chapters"][0]["summary"], "摘" * 800)
            self.assertEqual(page["chapters"][0]["summary_source"], "generated")
            if options:
                self.assertEqual(len(page["turns"][0]["text"]), len(text))
        self.assertTrue(self.archive.conversation_chapter(cid, 1, limit=1)["next_page"])
        cid = self.load([("user", text)])
        self.assertEqual(self.read_pages(cid, 16384), text)

    def test_short_queries_across_rebuild(self):
        cid = self.load([("user", "XYXY 😀")])
        with self.archive._write() as db:
            db.execute("DELETE FROM archive_meta WHERE key='raw_index'")
            db.execute("DELETE FROM archive_fts_tri")
        for rebuild in (False, True):
            if rebuild:
                self.archive.rebuild_indexes()
            for q in ("XY", "😀"):
                with self.subTest(rebuild=rebuild, query=q):
                    self.assertEqual([(r["cid"], r["match_source"]) for r in self.search(q)], [(cid, "raw")])
                    self.assertFalse(self.archive.conversation_search(q, scope="other")["items"])

    def test_identifier_terms(self):
        self.load([("user", "C#")])
        for q in ("c# foo", "ｃ＃ foo"):
            with self.subTest(query=q):
                self.assertEqual([r["match_kind"] for r in self.search(q)], ["terms"])

    def test_source_page_identity(self):
        from memhub.evidence import verify_evidence
        cid = self.load([("user", "原文")])
        page = self.archive.conversation_chapter(cid, 1)
        ref = dict(kind="session", ref=cid, revision=page["conversation"]["revision"], seq=1, role="user")
        self.assertEqual(verify_evidence(ref, session_revisions={cid: page}), "MATCH")
        for seq in (True, 1.0, 1):
            with self.subTest(seq=seq):
                page["turns"][0]["seq"] = seq
                if type(seq) is int:
                    del page["conversation"]["cid"]
                self.assertNotEqual(verify_evidence(ref, session_revisions={cid: page}), "MATCH")

    def test_benchmark_uses_unrounded_p95(self):
        from tools.bench_archive_v14 import statistics
        result = statistics([300.0001] * 60)
        self.assertEqual(result["p95_ms"], 300.0)
        self.assertFalse(result["passed"])
        self.assertTrue(statistics([300.0] * 60)["passed"])

    def test_session_evidence_needs_revision_and_original_speaker(self):
        from memhub.evidence import verify_evidence
        cid = self.load([("user", "请比较"), ("assistant", "采用方案"), ("outline", "大纲")])
        page = self.archive.conversation_chapter(cid, 1)
        revision = page["conversation"]["revision"]
        ref = dict(kind="session", ref=cid, revision=revision, role="assistant", seq=2,
                   snippet_hash=page["turns"][1]["snippet_hash"])
        for change, expected in [({}, "MATCH"), (dict(role="user"), "MISMATCH"),
                                 (dict(seq=1, role="user"), "MISMATCH"),
                                 (dict(revision="old"), "MISMATCH"), (dict(seq=True), "INVALID_REFERENCE"),
                                 (dict(role="outline"), "INVALID_REFERENCE"),
                                 (dict(match_source="generated"), "UNVERIFIABLE"),
                                 (dict(match_source="title"), "UNVERIFIABLE")]:
            with self.subTest(change=change):
                self.assertEqual(verify_evidence(dict(ref, **change), session_revisions={cid: page}), expected)
        self.assertEqual(verify_evidence(ref, session_revisions={cid: revision}), "UNVERIFIABLE")
        self.assertEqual(self.search("大纲")[0]["match_source"], "outline")
        page["turns"][1]["text"] = "被替换"
        self.assertEqual(verify_evidence(ref, session_revisions={cid: page}), "MISMATCH")
        page["turns"][1]["partial"] = True
        self.assertEqual(verify_evidence(ref, session_revisions={cid: page}), "UNVERIFIABLE")
