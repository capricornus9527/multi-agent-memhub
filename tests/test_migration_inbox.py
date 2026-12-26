"""旧安装的收件意图跨迁移恢复。桌面和归位目录不随程序或数据树复制。"""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import unittest

from memhub.catalog import Catalog
from memhub.config import runtime
from memhub.inbox import apply_inbox_moves, inbox_history, undo_inbox_batch
from memhub.prompts import check_prompts, set_host_root
from memhub.roundtable.store import RoundtableStore
from memhub.service import Service
from tests.common import ENTRY, FLAGS, PYTHON, environment, isolated


class MigrationInboxTests(unittest.TestCase):
    def setUp(self):
        self.box = Path(self.enterContext(isolated()))
        self.seed = self.box / "原资料"
        self.target = self.box / "新用户"
        self.old = runtime(self.target).install_root
        self.desktop = self.box / "模拟桌面"
        self.folder = self.box / "归位目录"
        for directory in (self.old, self.desktop, self.folder):
            directory.mkdir()
        self.src = self.desktop / "待办.pdf"
        self.dst = self.folder / self.src.name
        self.src.write_bytes(b"original")
        self.info = self.src.stat()
        self.hub = Service(self.seed)
        self.record = self.hub.record("global", "fact", "迁移测试", "原始内容", request_id="existing")
        self.rt = RoundtableStore(self.seed)
        self.mid = self.rt.create_meeting(title="待回复", topic="模拟任务", seat_ids=["web_chatgpt"],
                                          request_id="meeting")["meeting_id"]
        self.catalog = Catalog(self.seed)

    def cli(self, *args):
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.target, "--json", *args],
                                cwd=self.box, env=environment(self.box), capture_output=True,
                                encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def confirmation(self):
        return dict(confirmed=True, src_path=str(self.src), dst_dir=str(self.folder),
                    expected_size=self.info.st_size, expected_mtime_ns=self.info.st_mtime_ns,
                    expected_sha256=hashlib.sha256(b"original").hexdigest())

    def move(self, **kwargs):
        return apply_inbox_moves(self.seed, [self.confirmation()], desktop_dir=self.desktop, **kwargs)

    def migrate(self):
        log, = inbox_history(self.seed)["items"]
        (self.seed / "data/installation.json").unlink()
        for name in ("data", "views"):
            (self.seed / name).rename(self.old / name)
        activated = self.cli("migrate", "--apply", "--legacy-stopped")
        self.assertEqual(activated["state"], "active")
        self.batch = activated["batch"]
        self.assertEqual(self.cli("inbox", "history")["items"], [log])
        return log["batch_id"]

    def undo(self, batch):
        return self.cli("inbox", "undo", batch, "--desktop-dir", self.desktop)

    def test_three_stores_unsynced_views_and_pending_seat_survive_restart(self):
        conflict = self.hub.record("项目", "decision", "旧方案", "共同基线", slot="方案")
        views = self.seed / "views"
        conflict_file, = views.glob(f"*/*/{conflict['mid']}.md")
        conflict_file.write_bytes(conflict_file.read_bytes().replace("共同基线".encode(), "人工裁决".encode()))
        self.hub.supersede(conflict["mid"], conflict["vid"], body="库内候选", sync=False)
        self.assertEqual(self.hub.sync()["new_conflicts"], 1)
        frozen, = self.hub.conflicts()["items"]
        edited, = views.glob(f"*/*/{self.record['mid']}.md")
        edited.write_bytes(edited.read_bytes().replace("原始内容".encode(), "尚未回读".encode()))
        self.assertIn("尚未回读".encode(), edited.read_bytes())

        for host in ("codex", "antigravity"):
            folder = self.box / host
            folder.mkdir()
            (folder / "AGENTS.md").write_text(f"共享规则\n## 宿主专属\n{host}", encoding="utf-8")
            set_host_root(self.seed, host, folder)
        self.assertIn("global_rules", check_prompts(self.seed, export=False)["advanced"])
        pending, = self.rt.read_detail(self.mid)["active_tasks"]
        self.assertEqual(pending["status"], "waiting_external")
        self.rt.touch_mcp_heartbeat(self.mid)
        heartbeat = f"data/rt_mcp_hb/{self.mid}.json"
        self.assertTrue((self.seed / heartbeat).exists())
        self.assertEqual(self.move()["moved"], 1)
        source = self.catalog.add_source("office_folder", path=str(self.folder))
        self.assertEqual(self.catalog.scan()["indexed"], 1)
        catalog_rows = self.catalog.search(source_id=source["id"])["items"]
        preserved = {p.relative_to(self.seed): p.read_bytes()
                     for folder in (views, self.seed / "data/governance")
                     for p in folder.rglob("*") if p.is_file() and p.suffix != ".lock"}

        self.migrate()
        for name, data in preserved.items():
            self.assertEqual((self.old / name).read_bytes(), data, name)
            self.assertEqual((self.target / name).read_bytes(), data, name)
        self.assertFalse((self.target / heartbeat).exists())
        self.assertEqual(RoundtableStore(self.target).read_detail(self.mid)["active_tasks"], [pending])
        self.assertEqual(Catalog(self.target).search(source_id=source["id"])["items"], catalog_rows)
        self.assertTrue(os.path.samestat(self.info, self.dst.stat()))
        self.assertFalse(self.src.exists())
        self.assertEqual(self.cli("conflicts", "list")["items"], [frozen])
        replay = self.cli("record", "--scope", "global", "--kind", "fact", "--title", "迁移测试",
                          "--body", "原始内容", "--request-id", "existing")
        self.assertEqual(replay, self.record)
        self.assertEqual(self.cli("verify")["versions"], 3)
        self.assertEqual(self.cli("sync", "--apply")["imported"], 1)
        self.cli("conflicts", "resolve", str(frozen["id"]), "--use", "file")
        self.assertEqual(self.cli("migrate", "--apply", "--legacy-stopped")["batch"], self.batch)
        self.assertEqual(self.cli("sync", "--apply")["imported"], 0)
        reopened = Service(self.target)
        self.assertEqual(reopened.verify()["versions"], 5)
        self.assertEqual(reopened.conflicts()["items"], [])
        for item, expected in ((self.record, "尚未回读"), (conflict, "人工裁决")):
            self.assertEqual(reopened.timeline(mid=item["mid"])["items"][0]["body"], expected)
        self.assertEqual(RoundtableStore(self.target).read_detail(self.mid)["active_tasks"], [pending])

    def test_replaced_file_with_same_digest_is_not_undone(self):
        self.assertEqual(self.move()["moved"], 1)
        batch = self.migrate()
        original = self.dst.rename(self.folder / "原件.pdf")
        self.dst.write_bytes(original.read_bytes())
        replacement = self.dst.stat()
        self.assertFalse(os.path.samestat(replacement, self.info))
        self.assertEqual(self.undo(batch)["failed"], 1)
        self.assertFalse(self.src.exists())
        self.assertTrue(os.path.samestat(replacement, self.dst.stat()))

    def test_before_move_keeps_original_and_cannot_claim_a_later_copy(self):
        def stop(src, dst):
            self.assertEqual((src, dst), (self.src, self.dst))
            raise RuntimeError("移动前中断")

        with self.assertRaisesRegex(RuntimeError, "移动前中断"):
            self.move(move_op=stop)
        log, = inbox_history(self.seed)["items"]
        self.assertEqual(log["status"], "pending")
        self.assertTrue(log["intent_id"])
        batch = self.migrate()
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertTrue(os.path.samestat(self.src.stat(), self.info))
        saved = self.src.rename(self.desktop / "我另行改名.pdf")
        self.dst.write_bytes(saved.read_bytes())
        self.assertEqual(self.undo(batch)["failed"], 1)
        self.assertTrue(os.path.samestat(saved.stat(), self.info))
        self.assertEqual(self.dst.read_bytes(), b"original")
        self.assertFalse(self.src.exists())

    def test_interrupted_undo_resumes_once_after_migration(self):
        def stop(src, dst):
            self.assertEqual((src, dst), (self.dst, self.src))
            raise RuntimeError("撤销前中断")

        batch = self.move()["batch_id"]
        with self.assertRaisesRegex(RuntimeError, "撤销前中断"):
            undo_inbox_batch(self.seed, batch, desktop_dir=self.desktop, move_op=stop)
        self.assertEqual(inbox_history(self.seed)["items"][0]["status"], "undoing")
        self.assertEqual(self.migrate(), batch)
        self.assertTrue(os.path.samestat(self.dst.stat(), self.info))
        self.assertFalse(self.src.exists())
        self.assertEqual(self.undo(batch)["undone"], 1)
        self.assertEqual(self.undo(batch)["undone"], 0)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertTrue(os.path.samestat(self.src.stat(), self.info))

    def interrupted_copy(self, *, published=False):
        # 同一物理盘上模拟 EXDEV，实际复制并提交意图。强退保留尚未清理的两个文件。
        batch = self.move()["batch_id"]
        script = """
import errno, os, sys
from memhub import inbox
from memhub.config import worker_root
box = worker_root(sys.argv[1])
root, desktop = box / "原资料", box / "模拟桌面"
old, = inbox.inbox_history(root)["items"]
rename = inbox._rename_handle
def cross_volume(src, dst):
    raise OSError(errno.EXDEV, "模拟跨卷")
def interrupt(stream, dest):
    current, = inbox.inbox_history(root)["items"]
    temp, = desktop.glob(".memhub-*.tmp")
    if (current["status"] != "undoing" or current["intent_id"] == old["intent_id"]
            or not os.path.samestat(temp.stat(), os.fstat(stream.fileno()))):
        os._exit(75)
    if sys.argv[3] == "published":
        rename(stream, dest)
    os._exit(74)
inbox._rename_handle = interrupt
inbox.undo_inbox_batch(root, sys.argv[2], desktop_dir=desktop, move_op=cross_volume)
"""
        child = subprocess.run([PYTHON, *FLAGS, "-c", script, self.box, batch,
                                "published" if published else "prepared"],
                               env=environment(self.box), capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(child.returncode, 74, child.stderr)
        self.assertTrue(os.path.samestat(self.dst.stat(), self.info))
        self.assertEqual(self.src.exists(), published)
        self.assertEqual(self.migrate(), batch)
        return batch

    def test_cross_volume_undo_resumes_prepared_copy_after_process_exit(self):
        batch = self.interrupted_copy()
        temp, = self.desktop.glob(".memhub-*.tmp")
        copy = temp.stat()
        result = self.undo(batch)
        self.assertEqual(result["undone"], 1, result)
        self.assertTrue(os.path.samestat(copy, self.src.stat()))
        self.assertEqual(self.src.read_bytes(), b"original")
        self.assertEqual(list(self.desktop.iterdir()), [self.src])
        self.assertFalse(self.dst.exists())
        self.assertEqual(self.undo(batch)["undone"], 0)

    def test_cross_volume_undo_keeps_both_files_when_identity_or_hash_changes(self):
        batch = self.interrupted_copy()
        temp, = self.desktop.glob(".memhub-*.tmp")
        for path in (self.dst, temp):
            with self.subTest(path=path.name):
                original = path.rename(path.with_suffix(".saved"))
                path.write_bytes(original.read_bytes())
                replaced = path.stat()
                self.assertEqual(self.undo(batch)["failed"], 1)
                self.assertTrue(os.path.samestat(path.stat(), replaced))
                self.assertFalse(self.src.exists())
                path.unlink()
                original.rename(path)
                path.write_bytes(b"modified")
                self.assertEqual(self.undo(batch)["failed"], 1)
                self.assertEqual(path.read_bytes(), b"modified")
                self.assertTrue(self.dst.exists() and temp.exists())
                path.write_bytes(b"original")
        self.assertEqual(self.undo(batch)["undone"], 1)
        self.assertEqual(self.src.read_bytes(), b"original")

    def test_cross_volume_undo_reconciles_published_copy_before_source_delete(self):
        batch = self.interrupted_copy(published=True)
        published = self.src.stat()
        self.assertTrue(self.dst.exists())
        original = self.src.rename(self.desktop / "原恢复件.pdf")
        self.src.write_bytes(original.read_bytes())
        self.assertEqual(self.undo(batch)["failed"], 1)
        self.assertTrue(os.path.samestat(self.dst.stat(), self.info))
        self.assertEqual(self.src.read_bytes(), b"original")
        self.src.unlink()
        original.rename(self.src)
        self.assertEqual(self.undo(batch)["undone"], 1)
        self.assertFalse(self.dst.exists())
        self.assertTrue(os.path.samestat(self.src.stat(), published))
        self.assertEqual(self.undo(batch)["undone"], 0)

    def test_restored_before_receipt_only_reconciles_existing_rename(self):
        batch = self.move()["batch_id"]
        self.src.write_bytes(b"unrelated")
        with self.catalog.write() as conn:
            conn.execute("""CREATE TRIGGER interrupt BEFORE UPDATE ON inbox_move_log
                WHEN new.status='undone' BEGIN SELECT RAISE(ABORT,'interrupt'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupt"):
            undo_inbox_batch(self.seed, batch, desktop_dir=self.desktop, on_conflict="rename")
        with self.catalog.write() as conn:
            conn.execute("DROP TRIGGER interrupt")
        log, = inbox_history(self.seed)["items"]
        restored = self.desktop / "待办 (1).pdf"
        self.assertEqual((log["status"], Path(log["restored_path"])), ("undoing", restored))
        self.assertTrue(os.path.samestat(restored.stat(), self.info))
        self.assertEqual(self.migrate(), batch)
        self.assertEqual(self.undo(batch)["undone"], 1)
        self.assertEqual(self.undo(batch)["undone"], 0)
        self.assertEqual(set(self.desktop.iterdir()), {self.src, restored})
        self.assertEqual(self.src.read_bytes(), b"unrelated")
        self.assertTrue(os.path.samestat(restored.stat(), self.info))
        self.assertFalse(self.dst.exists())

    def test_process_exit_after_move_before_receipt_does_not_block_undo_forever(self):
        # 实际子进程在重命名后的第一次开库前退出，不给 finally 机会改写批次状态。
        script = """
import json, os, sys
from pathlib import Path
from memhub.config import worker_root
from memhub.inbox import apply_inbox_moves
box = worker_root(sys.argv[1])
move = json.loads(sys.argv[2])
src = Path(move["src_path"])
dst = Path(move["dst_dir"]) / src.name
def interrupt(event, args):
    if event == "sqlite3.connect" and not src.exists() and dst.is_file():
        os._exit(73)
sys.addaudithook(interrupt)
apply_inbox_moves(box / "原资料", [move], desktop_dir=box / "模拟桌面")
"""
        child = subprocess.run([PYTHON, *FLAGS, "-c", script, self.box, json.dumps(self.confirmation())],
                               env=environment(self.box), capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(child.returncode, 73, child.stderr)
        self.assertFalse(self.src.exists())
        self.assertTrue(os.path.samestat(self.dst.stat(), self.info))
        batch = self.migrate()
        self.assertEqual(self.undo(batch)["undone"], 1)
        self.assertEqual(self.undo(batch)["undone"], 0)
        self.assertTrue(os.path.samestat(self.src.stat(), self.info))
        self.assertFalse(self.dst.exists())
