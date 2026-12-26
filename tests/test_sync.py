"""真实 Windows 文件、恢复槽、跨进程同步与三方比较。"""
import codecs
import json
import stat
import subprocess
import sys
from unittest.mock import patch

from memhub import models
from memhub.models import HubError
from memhub.service import Service
from tests.common import HubCase, PYTHON, FLAGS, environment, worker_root


def _sync_worker():
    hub = Service(worker_root(sys.argv[1]), initialize=False)
    print("ready")
    input()
    print(json.dumps(hub.sync()))


class MarkdownCase(HubCase):
    def setUp(self):
        super().setUp()
        self.scope = "共享记忆/中文 #1"
        first = self.hub.record(self.scope, "decision", "初始标题", "第一行\n第二行 🚀\n",
                                tags=["中文", "SQL"], slot="模式")
        self.assertEqual(first["sync_status"], "synced")
        self.mid, self.vid = first["mid"], first["vid"]
        self.views = self.root / "views"
        self.path, = self.views.glob("*/*/*.md")
        self.index = self.views / "INDEX.md"
        self.original = self.path.read_bytes()

    def edit(self, old, new):
        raw = self.path.read_bytes()
        self.assertIn(old.encode(), raw)
        self.path.write_bytes(raw.replace(old.encode(), new.encode()))

    def current(self):
        return self.hub.timeline(mid=self.mid)["items"][0]

    def apply(self, **kwargs):
        report = self.hub.sync(**kwargs)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["intents"], 0)
        return report

    def test_db_only_then_idempotent(self):
        self.hub.supersede(self.mid, self.vid, title="新版标题", sync=False)
        self.assertEqual(self.apply(check=True)["exported"], 1)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.apply()["exported"], 1)
        self.assertIn("新版标题", self.path.read_text(encoding="utf8"))
        for _ in range(10):
            report = self.apply()
            self.assertEqual((report["imported"], report["exported"], report["pending"]), (0, 0, 0))
        self.assertEqual(self.current()["rev"], 2)

    def test_file_only_bom_crlf_and_tags(self):
        self.edit("中文, SQL", "中文, 绘图, 中文")
        self.edit("第二行", "人工修订")
        self.path.write_bytes(codecs.BOM_UTF8 + self.path.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(self.apply(check=True)["imported"], 1)
        self.assertEqual(self.current()["rev"], 1)
        self.assertEqual(self.apply()["imported"], 1)
        row = self.current()
        self.assertEqual(row["actor"], "human")
        self.assertEqual(row["body"], "第一行\n人工修订 🚀\n")
        self.assertEqual(row["tags"], ["中文", "绘图"])
        self.assertEqual(self.hub.recall(self.scope, "人工修订")["items"][0]["vid"], row["vid"])
        self.assertTrue(self.hub.verify()["ok"])

    def test_equal_and_disjoint_edits(self):
        self.edit("初始标题", "共同新标题")
        saved = codecs.BOM_UTF8 + self.path.read_bytes().replace(b"\n", b"\r\n")
        self.path.write_bytes(saved)
        second = self.hub.supersede(self.mid, self.vid, title="共同新标题", sync=False)
        report = self.apply()
        self.assertEqual((report["imported"], report["exported"]), (0, 0))
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(self.apply()["exported"], 0)
        self.assertEqual(self.current()["rev"], 2)
        self.edit("中文, SQL", "变更")
        self.hub.supersede(self.mid, second["vid"], body="库端新正文", sync=False)
        self.assertEqual(self.apply()["imported"], 1)
        row = self.current()
        self.assertEqual((row["title"], row["tags"], row["body"], row["rev"]),
                         ("共同新标题", ["变更"], "库端新正文", 4))

    def _conflict(self):
        self.edit("第一行", "人工正文")
        self.hub.supersede(self.mid, self.vid, body="数据库正文", sync=False)
        self.assertEqual(self.apply(check=True)["new_conflicts"], 1)
        self.assertFalse(self.hub.conflicts()["items"])
        report = self.apply()
        self.assertEqual((report["conflicts"], report["pending"]), (1, 1))
        conflict, = self.hub.conflicts()["items"]
        self.assertIn("body", conflict["reason"])
        return conflict["id"]

    def test_frozen_conflict_then_file(self):
        cid = self._conflict()
        self.assertEqual(self.apply()["exported"], 0)
        later = self.hub.supersede(self.mid, self.current()["vid"], title="冻结期")
        self.assertEqual(later["sync_status"], "pending")
        self.assertNotIn("冻结期", self.path.read_text(encoding="utf8"))
        self.hub.resolve(cid, "file")
        self.assertIn("人工正文", self.current()["body"])
        self.assertEqual(self.current()["actor"], "human")
        self.assertEqual(self.apply()["conflicts"], 0)

    def test_conflict_changed_then_db(self):
        cid = self._conflict()
        self.edit("人工正文", "再次保存")
        with self.assertRaises(HubError) as exc:
            self.hub.resolve(cid, "db")
        self.assertEqual(exc.exception.code, "MD_CONFLICT")
        self.assertIn("再次保存", self.path.read_text(encoding="utf8"))
        new, = self.hub.conflicts()["items"]
        self.hub.resolve(new["id"], "db")
        self.assertIn("数据库正文", self.path.read_text(encoding="utf8"))
        self.assertEqual(self.current()["rev"], 2)
        self.assertEqual(self.apply()["pending"], 0)

    def test_missing_file_and_one_way_index(self):
        self.path.unlink()
        self.assertFalse(self.index.stat().st_mode & stat.S_IWRITE)
        self.index.chmod(stat.S_IWRITE)
        self.index.write_text("禁止入库", encoding="utf8")
        self.assertEqual(self.apply()["exported"], 1)
        self.assertFalse(self.index.stat().st_mode & stat.S_IWRITE)
        self.assertEqual(self.path.read_bytes(), self.original)
        index = self.index.read_text(encoding="utf8")
        self.assertNotIn("禁止入库", index)
        self.assertIn(self.path.relative_to(self.views).as_posix(), index)
        self.assertEqual(self.current()["rev"], 1)

    def test_damaged_rejected(self):
        for old, new in [(self.mid, "a" * 32), ("MEMHUB:END", "BROKEN"),
                         ("MEMHUB:BEGIN", "BROKEN"), ("- kind: decision", "- kind: fact"),
                         ("SQL", "x" * 65), ("SQL", "x\ny"), ("base=1", "base=2")]:
            with self.subTest(old=old):
                self.path.write_bytes(self.original)
                self.edit(old, new)
                edited = self.path.read_bytes()
                self.assertTrue(self.hub.sync()["errors"])
                self.assertEqual(self.path.read_bytes(), edited)
        self.path.write_bytes(self.original)
        rogue = self.path.with_name("bad-id.md")
        rogue.write_bytes(self.original)
        self.assertTrue(self.hub.sync()["errors"])
        self.assertEqual(self.current()["rev"], 1)
        self.assertTrue(rogue.is_file())

    def test_windows_sharing_retry(self):
        self.hub.supersede(self.mid, self.vid, title="解除占用", sync=False)
        # Windows 普通文件句柄不共享 DELETE。首次替换失败时关闭真实占用句柄。
        with self.path.open("rb") as held, patch("memhub.sync.time.sleep", side_effect=lambda _: held.close()) as wait:
            self.assertEqual(self.apply()["pending"], 0)
            self.assertTrue(wait.called)
        self.assertIn("解除占用", self.path.read_text(encoding="utf8"))

    def test_race_slot_preserved_and_resolved(self):
        def save(point):
            if point == "before_replace":
                self.edit("第一行", "最后保存")
        with patch.object(models, "fault_hook", save):
            second = self.hub.supersede(self.mid, self.vid, body="库端正文")
        self.assertEqual(second["sync_status"], "pending")
        entry, = self.hub.conflicts()["items"]
        self.assertIn("最后保存", entry["file_text"])
        self.assertFalse(list(self.views.rglob("*.recovery")))
        self.hub.resolve(entry["id"], "file")
        self.assertIn("最后保存", self.current()["body"])

    def test_editor_saves_new_base_during_confirmation(self):
        def save(point):
            if point == "replaced":
                self.edit("库端正文", "新版上再次编辑")
        with patch.object(models, "fault_hook", save):
            self.hub.supersede(self.mid, self.vid, body="库端正文")
        entry, = self.hub.conflicts()["items"]
        self.hub.resolve(entry["id"], "file")
        self.assertEqual(self.current()["body"], "新版上再次编辑")

    def test_first_publish_editor_races(self):
        for stage in ("before_replace", "replaced"):
            with self.subTest(stage=stage):
                first = self.hub.record(self.scope, "decision", "新记忆", "原文", slot=stage, sync=False)
                mid = first["mid"]
                path = self.path.with_name(mid + ".md")

                def save(point):
                    if point == stage:
                        source = path if path.exists() else next(path.parent.glob(f".{mid}.*.tmp"))
                        path.write_bytes(source.read_bytes().replace("原文".encode(), "首次人工保存".encode()))

                with patch.object(models, "fault_hook", save):
                    report = self.apply(mid=mid)
                self.assertEqual((report["pending"], report["conflicts"]), (1, 1))
                self.assertEqual(self.apply(mid=mid)["exported"], 0)
                entry, = [c for c in self.hub.conflicts()["items"] if c["mid"] == mid]
                self.assertIn("首次人工保存", entry["file_text"])
                self.assertEqual(path.read_text(encoding="utf8"), entry["file_text"])
                self.assertFalse(list(path.parent.glob(f".{mid}.*.tmp")))
                self.hub.resolve(entry["id"], "file")
                current = self.hub.timeline(mid=mid)["items"][0]
                self.assertEqual((current["rev"], current["actor"], current["body"]),
                                 (2, "human", "首次人工保存"))
                self.assertEqual(self.apply(mid=mid)["pending"], 0)

    def test_failed_publish_then_limited_retry(self):
        with patch("memhub.sync._replace_file", side_effect=PermissionError("denied")):
            second = self.hub.supersede(self.mid, self.vid, body="已入库")
        self.assertEqual(second["sync_status"], "pending")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.current()["body"], "已入库")
        self.hub.record("项目乙", "fact", "其他标题", "", sync=False)
        self.assertEqual(self.apply(limit=1)["pending"], 1)
        self.assertEqual(self.current()["rev"], 2)
        self.assertIn("已入库", self.path.read_text(encoding="utf8"))
        self.assertFalse(list(self.views.rglob("*.tmp")))
        self.edit("已入库", "手工保存")
        self.assertEqual(self.apply(limit=1)["pending"], 0)
        self.assertEqual(self.current()["body"], "已入库")
        self.assertEqual(self.apply()["imported"], 1)

    def test_two_processes_single_append(self):
        self.edit("第一行", "并发导入")
        command = [PYTHON, *FLAGS, "-c", "from tests.test_sync import _sync_worker; _sync_worker()", self.root]
        workers = []
        try:
            for _ in range(2):
                workers.append(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                env=environment(self.root)))
            for proc in workers:
                self.assertEqual(proc.stdout.readline().strip(), b"ready")
            for proc in workers:
                proc.stdin.write(b"\n")
                proc.stdin.flush()
            reports = [json.loads(proc.communicate(timeout=15)[0]) for proc in workers]
            self.assertEqual([proc.returncode for proc in workers], [0, 0])
        finally:
            for proc in workers:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        self.assertEqual(sum(r["imported"] for r in reports), 1)
        self.assertFalse(any(r["errors"] for r in reports))
        self.assertEqual(self.current()["rev"], 2)

    def test_frozen_editor_header_survives_db_advance(self):
        def save(point):
            if point == "replaced":
                self.edit("V2", "第一次人工保存")
        with patch.object(models, "fault_hook", save):
            v2 = self.hub.supersede(self.mid, self.vid, body="V2")
        original, = self.hub.conflicts()["items"]
        self.assertEqual(original["base_vid"], v2["vid"])
        self.hub.supersede(self.mid, v2["vid"], body="V3", title="库中新标题", tags=["库"])
        self.edit("第一次人工保存", "第二次人工保存")
        with self.assertRaises(HubError) as exc:
            self.hub.resolve(original["id"], "file")
        self.assertEqual(exc.exception.code, "MD_CONFLICT")
        refreshed, = self.hub.conflicts()["items"]
        self.assertEqual(refreshed["base_vid"], v2["vid"])
        self.hub.resolve(refreshed["id"], "file")
        current = self.current()
        self.assertEqual((current["body"], current["title"], current["tags"]),
                         ("第二次人工保存", "初始标题", ["中文", "SQL"]))

    def test_limit_shared_by_intents_and_outbox(self):
        def stop(stage):
            if stage == "replaced":
                raise InterruptedError("发布后中断")
        with patch.object(models, "fault_hook", stop):
            self.hub.supersede(self.mid, self.vid, body="已发布")
        other = self.hub.record("项目乙", "fact", "等待", "", sync=False)
        report = self.apply(limit=1)
        self.assertEqual(report["pending"], 1)
        self.assertFalse(list(self.views.rglob(other["mid"] + ".md")))
        self.assertEqual(self.apply(limit=1)["pending"], 0)

    def test_damaged_front_does_not_starve_healthy_item(self):
        self.edit("MEMHUB:END", "坏标记")
        self.hub.supersede(self.mid, self.vid, body="V2", sync=False)
        other = self.hub.record("其他", "fact", "正常待办", "", sync=False)
        first = self.hub.sync(limit=1)
        self.assertEqual((len(first["errors"]), first["pending"]), (1, 2))
        self.assertEqual(self.apply(limit=1)["pending"], 1)
        self.assertTrue(list(self.views.rglob(other["mid"] + ".md")))
        self.path.write_bytes(self.original)
        self.assertEqual(self.apply(limit=1)["pending"], 0)

    def test_report_counts_only_committed_effects(self):
        self.edit("第一行", "人工变化")
        with patch.object(self.hub, "supersede", side_effect=HubError("VERSION_CONFLICT", "冲突")):
            result = self.hub.sync()
        self.assertTrue(result["errors"])
        self.assertEqual(result["imported"], 0)
        self.hub.supersede(self.mid, self.vid, body="库变化", sync=False)
        with patch("memhub.sync.Sync._conflict", side_effect=OSError("冲突登记失败")):
            result = self.hub.sync()
        self.assertTrue(result["errors"])
        self.assertEqual((result["new_conflicts"], result["conflicts"]), (0, 0))
        self.assertEqual(self.apply()["new_conflicts"], 1)
        self.assertEqual(self.apply()["new_conflicts"], 0)

    def test_recovered_unknown_hash_is_frozen(self):
        def stop(stage):
            if stage == "temp_written":
                raise InterruptedError("替换前中断")
        with patch.object(models, "fault_hook", stop):
            self.hub.supersede(self.mid, self.vid, title="新标题")
        self.edit("第一行", "未知来源的保存")
        report = self.apply()
        self.assertEqual((report["new_conflicts"], report["conflicts"], report["pending"]), (1, 1, 1))
        self.assertIn("未知来源的保存", self.hub.conflicts()["items"][0]["file_text"])
        self.assertEqual(self.current()["rev"], 2)
