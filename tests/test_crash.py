"""每次启动新的 Windows 进程，父进程在明确的故障窗口 TerminateProcess。"""
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import threading
import os
from pathlib import Path
import signal
import time
import unittest

from memhub import models
from memhub.config import WAL_LIMIT
from memhub.service import Service
from tests.common import isolated, ROOT, PYTHON, FLAGS, environment, worker_root

POINTS = ("inserted", "indexed", "committed", "temp_written", "replaced", "race", "checkpoint")


def _victim(root, mid, point):
    hub = Service(root)
    operation, _, point = point.rpartition(":")

    def on_fault(stage):
        if point == "checkpoint":
            if stage == "checkpoint_start":
                print(stage, os.getpid())
                input()  # 先让父进程持有主库的只读句柄
            elif stage == "checkpoint_end":
                print("missed", os.getpid())
            return
        if point == "race" and stage == "before_replace":
            path = next((root / "views").glob("*/*/*.md"))
            path.write_bytes(path.read_bytes().replace(b"initial", "人工抢存".encode()))
        if stage == point or (point == "race" and stage == "replaced"):
            print(stage, os.getpid())
            input()

    models.fault_hook = on_fault
    if point == "pull_db":
        from memhub.cloud import Cloud
        Cloud(hub).pull(mid)
    elif operation == "recover":
        hub.sync()
    elif operation.startswith("resolve-"):
        hub.resolve(hub.conflicts()["items"][0]["id"], operation.removeprefix("resolve-"))
    elif point == "checkpoint":
        # 在真实 WAL 超过阈值后，主库第一次增长即证明 PASSIVE 已开始回写。
        with hub.db.write() as conn:
            hub._append(conn, "supersede", mid=mid, expected_vid=1, body="changed",
                        actor="agent", title=None, tags=None, reason="", importance=None, expires_at=None)
            conn.execute("CREATE TABLE payload AS SELECT zeroblob(?) AS data", (WAL_LIMIT + 65536,))
    else:
        hub.supersede(mid, 1, body="changed", request_id="update")
    print("missed", os.getpid())


def kill_at(root, hub, mid, point):
    proc = subprocess.Popen([PYTHON, *FLAGS, "-m", "tests.test_crash", root, mid, point],
                            cwd=ROOT, env=environment(root), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, encoding="utf-8")
    timer = threading.Timer(20, proc.stdin.close)
    timer.start()
    try:
        stage, pid_text = proc.stdout.readline().split()
        pid = int(pid_text)  # 虚拟环境启动器 PID 可能与实际解释器 PID 不同
        if stage == "missed":
            raise AssertionError(f"{point} 未命中")
        if point == "checkpoint":
            with hub.db.path.open("rb", buffering=0) as db:
                size = os.fstat(db.fileno()).st_size
                proc.stdin.write("start\n")
                proc.stdin.flush()
                deadline = time.monotonic() + 5
                while os.fstat(db.fileno()).st_size == size:
                    if time.monotonic() > deadline:
                        raise AssertionError("未观测到 checkpoint 回写")
                os.kill(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
        if proc.wait(timeout=10) == 0:
            raise AssertionError("强杀失败")
        if proc.stdout.read():
            raise AssertionError("已离开故障点")
    finally:
        timer.cancel()
        proc.stdin.close()
        proc.stdout.close()
        proc.wait(timeout=10)


def exercise(case, point):
    with isolated() as directory:
        root = Path(directory)
        hub = Service(root)
        first = hub.record("工程", "decision", "崩溃恢复", "initial", slot="storage")
        mid = first["mid"]
        case.assertEqual(first["sync_status"], "synced")
        kill_at(root, hub, mid, point)
        hub = Service(root)
        report = hub.verify()
        case.assertTrue(report["ok"], report)
        before_commit = point in ("inserted", "indexed")
        case.assertEqual(report["versions"], 1 if before_commit else 2)
        expected = "initial" if before_commit else "changed"
        case.assertEqual(hub.recall("工程", expected)["items"][0]["body"], expected)
        with hub.db.read() as conn:
            case.assertEqual(conn.execute("SELECT count(*) FROM md_outbox").fetchone()[0],
                             0 if before_commit else 1)
            case.assertEqual(conn.execute("SELECT count(*) FROM md_intent").fetchone()[0],
                             int(point in ("temp_written", "replaced", "race")))
            if point == "checkpoint":
                case.assertEqual(conn.execute("SELECT length(data) FROM payload").fetchone()[0],
                                 WAL_LIMIT + 65536)
        report = hub.sync()
        case.assertFalse(report["errors"], report)
        case.assertEqual(report["intents"], 0)
        path = next((root / "views").glob("*/*/*.md"))
        case.assertIn(expected, path.read_text(encoding="utf-8"))
        if point == "race":
            case.assertEqual(report["conflicts"], 1)
            conflict, = hub.conflicts()["items"]
            case.assertIn("人工抢存", conflict["file_text"])
            hub.resolve(conflict["id"], "file")
            case.assertIn("人工抢存", path.read_text(encoding="utf-8"))
            case.assertEqual(hub.timeline(mid=mid)["items"][0]["actor"], "human")
        else:
            case.assertEqual(report["conflicts"], 0)
            case.assertEqual(report["pending"], 0)
            if point != "checkpoint":
                result = hub.supersede(mid, 1, body="changed", request_id="update")
                case.assertEqual(result["rev"], 2)
        final = hub.sync()
        case.assertEqual((final["conflicts"], final["intents"], final["pending"], final["errors"]),
                         (0, 0, 0, []))
        case.assertFalse(any(p.suffix in (".tmp", ".recovery") for p in (root / "views").rglob("*")))
        report = hub.verify()
        case.assertTrue(report["ok"])
        case.assertEqual(report["versions"], 3 if point == "race" else 2)


class CrashTests(unittest.TestCase):
    def test_second_kill_during_recovery(self):
        for point, during in (("temp_written", "slots_cleaned"), ("race", "slots_cleaned"),
                              ("race", "conflict_saved")):
            with self.subTest(point=point, during=during), isolated() as directory:
                root = Path(directory)
                hub = Service(root)
                mid = hub.record("工程", "fact", "恢复", "initial")["mid"]
                kill_at(root, hub, mid, point)
                kill_at(root, hub, mid, "recover:" + during)
                with hub.db.read() as conn:
                    self.assertEqual(conn.execute("SELECT count(*) FROM md_intent").fetchone()[0], 1)
                self.assertFalse(list((root / "views").rglob("*.tmp")))
                self.assertEqual(bool(list((root / "views").rglob("*.recovery"))),
                                 during == "conflict_saved")
                for _ in range(2):
                    result = Service(root).sync()
                    self.assertFalse(result["errors"])
                    self.assertEqual((result["intents"], result["new_conflicts"]), (0, 0))
                    frozen = int(point == "race")
                    self.assertEqual((result["pending"], result["conflicts"]), (frozen, frozen))
                    with hub.db.read() as conn:
                        self.assertEqual(conn.execute("SELECT base_vid FROM md_state").fetchone()[0],
                                         1 if frozen else 2)
                        self.assertEqual(conn.execute("SELECT count(*) FROM md_conflict").fetchone()[0],
                                         frozen)
                if frozen:
                    self.assertFalse(list((root / "views").rglob("*.recovery")))
                    entry, = hub.conflicts()["items"]
                    self.assertIn("人工抢存", entry["file_text"])
                    hub.resolve(entry["id"], "file")
                self.assertTrue(hub.verify()["ok"])

    def test_resolution_kill_and_atomic_close(self):
        for use, stage in (("db", "replaced"), ("file", "resolving")):
            with self.subTest(use=use), isolated() as directory:
                root = Path(directory)
                hub = Service(root)
                mid = hub.record("工程", "fact", "裁决", "initial")["mid"]
                path = next((root / "views").glob("*/*/*.md"))
                path.write_bytes(path.read_bytes().replace(b"initial", b"human"))
                hub.supersede(mid, 1, body="machine")
                entry, = hub.conflicts()["items"]
                kill_at(root, hub, mid, f"resolve-{use}:{stage}")
                with hub.db.read() as conn:
                    self.assertEqual(conn.execute("SELECT base_vid FROM md_state").fetchone()[0], 1)
                    self.assertEqual(conn.execute("SELECT count(*) FROM md_outbox").fetchone()[0], 1)
                    self.assertIsNone(conn.execute("SELECT resolved_at FROM md_conflict").fetchone()[0])
                    self.assertEqual(tuple(conn.execute(
                        "SELECT conflict_id,resolution FROM md_intent").fetchone()), (entry["id"], use))
                for _ in range(2):
                    report = Service(root).sync()
                    self.assertEqual((report["intents"], report["conflicts"], report["pending"],
                                      report["errors"]), (0, 0, 0, []))
                with hub.db.read() as conn:
                    closed = conn.execute("SELECT * FROM md_conflict").fetchall()
                    self.assertEqual(len(closed), 1)
                    self.assertTrue(closed[0]["resolved_at"])
                    self.assertEqual(closed[0]["resolution"], use)
                    self.assertEqual(conn.execute("SELECT base_vid FROM md_state").fetchone()[0],
                                     2 if use == "db" else 3)
                chain = hub.timeline(mid=mid)["items"]
                self.assertEqual(len(chain), 2 if use == "db" else 3)
                self.assertEqual(chain[0]["body"], "machine" if use == "db" else "human")
                self.assertIn(chain[0]["body"], path.read_text(encoding="utf-8"))

    def test_35_forced_terminations(self):
        # 不共享临时库。主库增长的检测窗口很短，检查点故障保持串行。
        with ThreadPoolExecutor(max_workers=4) as pool:
            runs = {(point, i): pool.submit(exercise, unittest.TestCase(), point)
                    for point in POINTS if point != "checkpoint" for i in range(5)}
            for (point, i), run in runs.items():
                with self.subTest(point=point, iteration=i):
                    run.result()
        for i in range(5):
            with self.subTest(point="checkpoint", iteration=i):
                exercise(self, "checkpoint")


if __name__ == "__main__":
    _victim(worker_root(sys.argv[1]), sys.argv[2], sys.argv[3])
