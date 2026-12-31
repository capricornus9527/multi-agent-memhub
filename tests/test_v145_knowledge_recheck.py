"""发行前复验。仅用隔离档案、真实服务与合成目录。"""
import os

from memhub.catalog import Catalog
from memhub.dreaming import Dreaming
from memhub.models import HubError
from memhub.web import _projects
from tests.common import HubCase
from tests.test_v145_batch5_steward_ideas import extract, session
from tests.test_web_and_platforms import WebCase


CASES = (
    ("请记住“{x}”。", True),
    ("请把“{x}”留作我的待验证想法。", True),
    ("请保存“{x}”，不过先别立项。", True),
    ("就这个，记下来。", True),
    ("不赞成“{x}”，请保存另一个。", False),
    ("要记住“{x}”吗？", False),
    ("不同意，别保存“{x}”。", False),
    ("请勿保存“{x}”。", False),
    ("甲同学的原话是‘请记住“{x}”’，我仅在转录。", False),
    ("“{x}”只讨论过。请保存另一句“再看一轮”。", False),
    ("我刚保存了图片。你说的“{x}”先放一边。", False),
    ("“{x}”只适用于第一轮。", False),
    # 换主题、语序与标点，尤其不能靠包含关系通过。
    ("麻烦把「{x}」存档。", True),
    ("‘{x}’，替我记下吧！", True),
    ("请保存{x}，但暂时不实施。", True),
    ("就这条，帮我保存。", True),
    ("不要记住「{x}」。", False),
    ("对方说：“请保存‘{x}’。”", False),
    ("请保存‘{x}的反例’。", False),
    ("请保存天气图，{x}先搁置。", False),
    ("请记住{x}。算了，撤回。", False),
    ("请保存{x}吗？", False),
    ("{x}，请帮我记录一下。", True),
    ("请保存水质图片，{x}先放一边。", False),
)


class KnowledgeConsent(HubCase):
    def setUp(self):
        super().setUp()
        self.archive = self.hub.archive
        self.archive.authorize("codex", True)

    def sync(self, rows):
        self.assertEqual(self.archive.sync("codex", rows=rows, account_sig="sim")["inserted"], len(rows))
        return {r["external_id"]: r["cid"] for r in self.archive.recent_chats(limit=60)["items"]}

    def save(self, cid, body):
        page = self.archive.conversation_chapter(cid, 1)
        refs = [dict(kind="session", ref=cid, revision=page["conversation"]["revision"],
                     role=t["role"], seq=t["seq"], snippet_hash=t["snippet_hash"]) for t in page["turns"][-2:]]
        return self.hub.idea_save(body, evidence=refs, request_id="save-" + cid)

    def cases(self):
        rows, expected = [], {}
        for i, (phrase, keep) in enumerate(CASES):
            body = f"先筛候选再排序的设想{i:02d}" if i < 12 else f"逐层测量叶温{i}"
            card = body + ("，再定阈值。" if i < 12 else "。")
            rows.append(session(str(i), ("assistant", card), ("user", phrase.format(x=body))))
            expected[str(i)] = body, keep
        return rows, expected

    def test_manual(self):
        rows, expected = self.cases()
        for key, cid in self.sync(rows).items():
            body, keep = expected[key]
            with self.subTest(phrase=CASES[int(key)][0]):
                if keep:
                    info = self.hub.idea_detail(self.save(cid, body)["mid"])
                    self.assertEqual((info["proposer"], info["confirmed_by"]), ("ai", "user"))
                else:
                    with self.assertRaises(HubError) as error:
                        self.save(cid, body)
                    self.assertEqual(error.exception.code, "INVALID_ARGUMENT")

    def collect(self, rows):
        ids = self.sync(rows)
        dream = Dreaming(self.hub, extract)
        for _ in range((len(rows)+5)//6 + 1):
            dream.backfill(limit=6)
        found = {cid: [] for cid in ids.values()}
        for item in self.hub.idea_search(limit=100)["items"]:
            info = self.hub.idea_detail(item["mid"])
            refs = info["evidence"]
            found[refs[0]["ref"]].append((info["body"], info["proposer"], [e["role"] for e in refs]))
        return {key: found[cid] for key, cid in ids.items()}

    def test_steward(self):
        rows, expected = self.cases()
        for i, card in enumerate(("我建议先查原文。", "先查原文。", "“先查原文”。", "我建议：“先查原文”。")):
            key = f"prefix{i}"
            rows.append(session(key, ("assistant", card), ("user", "请保存“先查原文”。" if i else "请保存先查原文。")))
            expected[key] = "先查原文", True
        for key, actual in self.collect(rows).items():
            body, keep = expected[key]
            with self.subTest(key=key):
                self.assertEqual(actual, [(body, "ai", ["assistant", "user"])] if keep else [])

    def test_ambiguous_short_answer(self):
        reply = ("user", "就这个，记下来。")
        rows = [session("list", ("assistant", "建议：1. 测量叶温；2. 测量根温"), reply),
                session("two", ("assistant", "测量根温。"), ("assistant", "测量叶温。"), reply),
                session("either", ("assistant", "我建议测量叶温或测量根温。"), reply),
                session("empty", ("assistant", "我可以给你三个建议。"), reply)]
        for key, cid in self.sync(rows).items():
            with self.assertRaises(HubError):
                self.save(cid, "我可以给你三个建议" if key == "empty" else "测量叶温")
        Dreaming(self.hub, extract).backfill()
        self.assertFalse(self.hub.idea_search()["items"])

    def test_queries(self):
        casual = ["教程里能否用中文搜索？我只想查使用说明。", "能否用快捷键导出表格？具体操作步骤是什么？",
                  "能否用手机登录这个软件？", "能否把界面切换为中文？"]
        keep = ["能否用双语检索提高召回率？", "我想试试按叶龄分层，能否降低方差？",
                "请记住这个问题：能否用快捷键导出表格？", "帮我记住，能用手机登录这个软件吗？"]
        rows = [session(str(i), ("user", text)) for i, text in enumerate(casual + keep)]
        for key, actual in self.collect(rows).items():
            text = (casual + keep)[int(key)]
            with self.subTest(text=text):
                self.assertEqual(actual, [(text, "user", ["user"])] if text in keep else [])


class KnowledgeCatalog(WebCase):
    def setUp(self):
        super().setUp()
        self.cat = Catalog(self.root)

    def folder(self, name, text):
        folder = self.root / name
        folder.mkdir()
        (folder / "README.md").write_text(text, "utf-8")
        return folder

    def register(self, folder, **options):
        sid = self.cat.add_source("project_docs", path=folder, **options)["id"]
        self.assertEqual(self.cat.scan(source_id=sid)["indexed"], 1)
        return self.cat.search(source_id=sid)["items"][0]

    def rebind(self, **options):
        old = self.folder("原址", "最初的资料")
        self.hub.create_project("甲", str(old))
        row = self.register(old, **options)
        self.assertEqual(self.cat.scan(source_id=row["source_id"])["skipped"], 1)
        new = old.rename(self.root / "新址")
        report = _projects(self.hub, "project_organize", dict(action="rebind_only", items=[
            dict(scope="甲", old_path=str(old), new_path=str(new))]))
        self.assertEqual(report["summary"]["ok"], 1)
        self.folder("原址", "旧址复用孤标属于乙")
        self.hub.create_project("乙", str(old))
        return row

    def paused(self, row):
        sid = row["source_id"]
        report = self.cat.scan(source_id=sid)
        self.assertEqual(report["indexed"], 0, report)
        self.assertIn("paused_rebound", str(report["warnings"]))
        self.assertFalse(self.cat.search("旧址复用孤标", source_id=sid)["items"])
        self.assertEqual(self.cat.list_sources()["sources"][0]["status"], "paused_rebound")
        with self.assertRaises(HubError):
            self.cat.resolve_open_target(row["id"])

    def test_rebound(self):
        row = self.rebind()
        self.paused(row)
        self.cat.remove_source(row["source_id"])
        self.assertIn("旧址复用孤标", self.register(self.root / "原址")["summary"])

    def test_path_only(self):
        row = self.rebind(mode="path_only")
        self.assertEqual(self.cat.list_sources()["sources"][0]["mode"], "path_only")
        self.assertEqual(self.cat.scan(source_id=row["source_id"])["indexed"], 1)
        self.assertEqual(len(self.cat.search("旧址复用孤标")["items"]), 1)

    def test_directory_only_replaced(self):
        folder = self.folder("资料", "最初的资料")
        row = self.register(folder)
        folder.rename(self.root / "原件")
        self.folder("资料", "旧址复用孤标属于乙")
        with self.assertRaises(HubError):
            self.cat.resolve_open_target(row["id"])
        self.paused(row)

    def test_binding_changes_without_replacing_directory(self):
        folder = self.folder("原址", "对照原文")
        self.hub.create_project("甲", str(folder))
        row = self.register(folder)
        archived = self.hub.archive_project("甲")
        self.hub.restore_project("甲", expected_archived_at=archived["archived_at"])
        self.assertEqual(self.cat.scan()["skipped"], 1)
        self.hub.rebind_project("甲", str(folder), str(self.folder("新址", "不能追随")))
        self.assertFalse(self.cat.search()["items"])
        self.paused(row)
        self.hub.create_project("乙", str(folder))
        (folder / "README.md").write_text("旧址复用孤标属于乙", "utf-8")
        self.paused(row)

    def test_unowned_source_stays_paused_after_project_leaves(self):
        folder = self.folder("资料", "原始记录")
        row = self.register(folder)
        self.hub.create_project("甲", str(folder))
        self.paused(row)
        (folder / "README.md").write_text("旧址复用孤标属于甲", "utf-8")
        self.hub.unbind_project("甲")
        self.cat = Catalog(self.root)
        with self.subTest("查询"):
            self.assertFalse(self.cat.search()["items"])
        with self.subTest("旧编号"):
            with self.assertRaises(HubError):
                self.cat.resolve_open_target(row["id"])
        with self.subTest("重扫"):
            self.paused(row)
        self.cat.remove_source(row["source_id"])
        self.assertIn("旧址复用孤标", self.register(folder)["summary"])

    def test_transient_project_ancestor_without_intermediate_scan(self):
        parent = self.root / "上级"
        parent.mkdir()
        folder = self.folder("上级/资料", "旧址复用孤标")
        row = self.register(folder)
        self.hub.create_project("甲", str(parent))
        self.hub.unbind_project("甲")
        self.paused(row)

    def test_unbind_and_rebind_same_scope_is_a_new_grant(self):
        folder = self.folder("资料", "旧址复用孤标")
        self.hub.create_project("甲", str(folder))
        row = self.register(folder)
        self.hub.unbind_project("甲")
        self.hub.rebind_project("甲", None, str(folder))
        self.paused(row)

    def test_legacy_v1(self):
        folder = self.folder("资料", "最初的资料")
        self.hub.create_project("甲", str(folder))
        row = self.register(folder)
        source, = self.cat.list_sources()["sources"]
        legacy = {k: source[k] for k in ("id", "source_type", "path", "label", "api_url")}
        self.cat.state.update(catalog_sources=[legacy])
        self.assertEqual(self.cat.scan()["skipped"], 1)
        saved, = self.cat.state.read_readonly()["catalog_sources"]
        self.assertEqual((saved["mode"], saved["scope"]), ("bound", "甲"))
        self.assertTrue(saved["binding_revision"])
        self.cat.state.update(catalog_sources=[legacy])
        _projects(self.hub, "project_organize", dict(action="rebind_only", items=[
            dict(scope="甲", old_path=str(folder), new_path=str(self.folder("新址", "迁移")))]))
        self.hub.create_project("乙", str(folder))
        self.paused(row)

    def test_highest_id_never_recycled(self):
        self.register(self.folder("保留", "对照"))
        old = self.register(self.folder("待删除", "废弃"))
        self.cat.remove_source(old["source_id"])
        self.cat = Catalog(self.root)
        fresh = self.register(self.folder("新来源", "新增"))
        with self.assertRaises(HubError) as error:
            self.cat.resolve_open_target(old["id"])
        self.assertEqual(error.exception.code, "NOT_FOUND")
        self.assertGreater(fresh["id"], old["id"])
        self.cat.scan(rebuild=True)
        self.assertGreater(min(r["id"] for r in self.cat.search()["items"]), fresh["id"])

    def test_v1_first_write_removes_last_source(self):
        old = self.register(self.folder("原件", "第一份资料"))
        with self.cat.write() as db:
            db.execute("DROP TABLE catalog_sequence")
        self.cat.remove_source(old["source_id"])
        fresh = self.register(self.folder("第二份", "新资料"))
        self.assertGreater(fresh["id"], old["id"])
        with self.cat.read_strict() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_numeric_open_checks_file_identity_and_stamp(self):
        opened = []
        self.start(md_opener=opened.append)
        for change in ("size", "mtime", "replacement", "same_stamp_replacement"):
            with self.subTest(change=change):
                folder = self.folder(change, "资料甲")
                row = self.register(folder)
                target = folder / "README.md"
                original = target.stat()
                if change == "size":
                    target.write_text("资料乙加长", "utf-8")
                    os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
                elif change == "mtime":
                    os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns - 10**9))
                else:
                    new = folder / "new"
                    new.write_text("资料乙" if change == "same_stamp_replacement" else "资料更新", "utf-8")
                    new.replace(target)
                    self.assertFalse(os.path.samestat(original, target.stat()))
                    if change == "same_stamp_replacement":
                        os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
                        self.assertEqual(target.stat().st_mtime_ns, original.st_mtime_ns)
                        self.assertEqual(target.stat().st_size, original.st_size)
                self.cat = Catalog(self.root)
                with self.subTest("仅编号"):
                    reply = self.api("/api/catalog/open", dict(id=row["id"]), status=409)
                    self.assertEqual(reply["code"], "VERSION_CONFLICT")
                with self.subTest("带版本"):
                    with self.assertRaises(HubError) as error:
                        self.cat.resolve_open_target(row["id"], expected_version=row["version"])
                    self.assertEqual(error.exception.code, "VERSION_CONFLICT")
                with self.subTest("重扫"):
                    sid = row["source_id"]
                    self.assertEqual(self.cat.scan(source_id=sid)["indexed"], 1)
                    updated, = self.cat.search(source_id=sid)["items"]
                    self.assertGreater(updated["id"], row["id"])
                    self.assertEqual(self.cat.resolve_open_target(updated["id"]), target)
        self.assertFalse(opened)

    def test_v1_missing_file_identity_requires_reindex(self):
        folder = self.folder("旧索引", "初版资料")
        row = self.register(folder)
        with self.cat.write() as db:
            db.execute("DROP TABLE catalog_file")
        with self.assertRaises(HubError) as error:
            self.cat.resolve_open_target(row["id"])
        self.assertEqual(error.exception.code, "VERSION_CONFLICT")
        self.assertEqual(self.cat.scan()["indexed"], 1)
        updated, = self.cat.search()["items"]
        self.assertGreater(updated["id"], row["id"])
        self.assertEqual(self.cat.resolve_open_target(updated["id"]), folder / "README.md")

    def test_open_identity_and_web(self):
        opened = []
        self.start(md_opener=opened.append)
        folder = self.folder("资料", "测试打开")
        source = self.api("/api/catalog/sources", dict(source_type="project_docs", path=str(folder)))
        self.assertEqual(source["mode"], "bound")
        self.api("/api/catalog/scan", {})
        row, = self.api("/api/catalog/search")["items"]
        proof = dict(expected_source_id=row["source_id"], expected_version=row["version"])
        target = folder / "README.md"
        self.assertEqual(self.cat.resolve_open_target(row["id"]), target)
        self.assertEqual(self.cat.resolve_open_target(row["id"], **proof), target)
        for key in proof:
            wrong = dict(proof, **{key: "stale"})
            with self.assertRaises(HubError) as error:
                self.cat.resolve_open_target(row["id"], **wrong)
            self.assertEqual(error.exception.code, "VERSION_CONFLICT")
            response = self.api("/api/catalog/open", dict(id=row["id"], **wrong), status=409)
            self.assertEqual(response["code"], "VERSION_CONFLICT")
        self.assertFalse(opened)
        self.api("/api/catalog/open", dict(id=row["id"], **proof))
        self.assertEqual(opened, [target])
        target.write_text("变更后的资料", "utf-8")
        with self.assertRaises(HubError) as error:
            self.cat.resolve_open_target(row["id"], **proof)
        self.assertEqual(error.exception.code, "VERSION_CONFLICT")
        self.api("/api/catalog/sources/" + source["id"], {}, method="DELETE")
        self.api("/api/catalog/sources", dict(source_type="project_docs", path=str(folder), mode="path_only"))
        self.api("/api/catalog/scan", {})
        listed, = self.api("/api/catalog/sources")["sources"]
        self.assertEqual(listed["mode"], "path_only")
        self.assertEqual(self.api("/api/catalog/open", dict(id=row["id"]), status=404)["code"], "NOT_FOUND")
        self.assertEqual(opened, [target])
