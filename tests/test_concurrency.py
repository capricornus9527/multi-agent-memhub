"""通过匿名管道同时放行真实解释器，复用 16 个进程完成四种争用。"""
import json
import random
import subprocess
import sys
import time
from contextlib import ExitStack

from memhub.db import file_lock
from memhub.models import HubError, compact
from memhub.service import Service
from tests.common import HubCase, ROOT, PYTHON, FLAGS, SEEDS, environment, worker_root


def perform(hub, index, job, *args):
    if job == "bulk":
        indices = list(range(100))
        random.Random(SEEDS[index % len(SEEDS)] + index).shuffle(indices)
        return [hub.record("并发", "fact", f"{index}/{i}", "WAL 并发快照", sync=False)["vid"]
                for i in indices]
    if job == "read":
        last, samples, partial = 0, 0, 0
        deadline = time.monotonic() + 60
        with hub.db.read() as conn:
            while time.monotonic() < deadline:
                count, terms, tri, outbox = conn.execute("""
                    SELECT (SELECT count(*) FROM current_version),
                           (SELECT count(*) FROM fts_terms), (SELECT count(*) FROM fts_tri),
                           (SELECT count(*) FROM md_outbox)
                """).fetchone()
                conn.execute("ROLLBACK")
                if not last <= count == terms == tri == outbox <= 800:
                    raise AssertionError((last, count, terms, tri, outbox))
                samples += 1
                partial += 0 < count < 800
                if count == 800:
                    return [samples, partial]
                last = count
                time.sleep(0.012)
                conn.execute("BEGIN")
        raise AssertionError("并发读取超时")
    if job == "slot":
        return hub.record("并发", "decision", f"抢占 {index}", "方案", slot="shared", sync=False)
    if job == "replay":
        return [hub.record("重试", "fact", "同一请求", "一次", request_id="once")
                for _ in range(index, 100, 16)]
    if job == "cas":
        mid, vid, seed = args
        return hub.supersede(mid, vid, body=f"{seed}/{index}", sync=False)
    if job == "timeout":
        with hub.db.write(timeout=0.1):
            raise AssertionError("跨进程互斥失效")
    raise ValueError(job)


def worker():
    hub = Service(worker_root(sys.argv[1]))
    index = int(sys.argv[2])
    print("ready")
    for request in sys.stdin:
        try:
            result = perform(hub, index, *json.loads(request))
        except HubError as exc:
            result = exc.as_dict()
        print(compact(result))


def send(group, job, *args):
    for proc in group:
        proc.stdin.write(compact([job, *args]) + "\n")
        proc.stdin.flush()


def receive(group):
    return [json.loads(proc.stdout.readline()) for proc in group]


class ConcurrentTests(HubCase):
    def test_process_races(self):
        with ExitStack() as stack:
            procs = [stack.enter_context(subprocess.Popen(
                [PYTHON, *FLAGS, "-m", "tests.test_concurrency", self.root, str(i)],
                cwd=ROOT, env=environment(self.root), encoding="utf-8",
                stdin=subprocess.PIPE, stdout=subprocess.PIPE)) for i in range(16)]
            for proc in procs:
                self.assertEqual(proc.stdout.readline().strip(), "ready")
            writers, readers = procs[:8], procs[8:12]
            send(readers, "read")
            send(writers, "bulk")
            batches = receive(writers)
            errors = [r for r in batches if isinstance(r, dict)]
            self.assertFalse(errors, errors)
            vids = [vid for batch in batches for vid in batch]
            self.assertEqual(sorted(vids), list(range(1, 801)))
            for samples, partial in receive(readers):
                self.assertGreater(samples, 1)
                self.assertGreater(partial, 0)
            with self.hub.db.read() as conn:
                self.assertEqual({r[0] for r in conn.execute("SELECT title FROM version")},
                                 {f"{i}/{j}" for i in range(8) for j in range(100)})
            send(procs, "slot")
            winner = self.only_success(receive(procs), "SLOT_CONFLICT")
            mid = winner["mid"]
            send(procs, "replay")
            replays = [item for batch in receive(procs) for item in batch]
            self.assertEqual(len(replays), 100)
            self.assertEqual(replays[0]["sync_status"], "synced")
            self.assertEqual(replays, [replays[0]] * 100)
            for seed in SEEDS:
                send(writers, "cas", mid, winner["vid"], seed)
                winner = self.only_success(receive(writers), "VERSION_CONFLICT")
            self.assertEqual(winner["rev"], 4)
            with self.hub.db.read() as conn:
                for table, target in (("version", 4), ("current_version", 1)):
                    self.assertEqual(conn.execute(f"SELECT count(*) FROM {table} WHERE mid=?",
                                                  (mid,)).fetchone()[0], target)
                self.assertEqual(conn.execute("SELECT count(*) FROM request_log").fetchone()[0], 1)
            with file_lock(self.hub.db.lock):
                send(procs[:1], "timeout")
                err = receive(procs[:1])[0]["error"]
                self.assertEqual(err["code"], "LOCK_TIMEOUT")
                self.assertTrue(err["retryable"])
            for proc in procs:
                proc.stdin.close()
            for proc in procs:
                self.assertEqual(proc.wait(timeout=10), 0)
        result = self.hub.verify()
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["memories"], result["versions"], result["current"]), (802, 805, 802))

    def only_success(self, rows, code):
        winners = [r for r in rows if "vid" in r]
        self.assertEqual(len(winners), 1, rows)
        self.assertEqual([r["error"]["code"] for r in rows if "error" in r],
                         [code] * (len(rows) - 1))
        return winners[0]


if __name__ == "__main__":
    worker()
