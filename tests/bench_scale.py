"""独立重压。默认测试万条当前版与十万条已替代版本，可额外强杀 7×N 次。"""
import argparse
import math
from pathlib import Path
import random
import sqlite3
import statistics
import sys
from time import perf_counter
import unittest
import uuid

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from memhub.models import compact
from memhub.search import index_version
from memhub.service import Service
from tests.common import SEEDS, isolated
from tests.corpus import QUERIES, SCOPE, REFERENCE_TIME, seed_corpus, evaluate
from tests.test_crash import POINTS, exercise


def add_history(conn, target):
    """批量生成夹具，整批仅一次提交。沿用真实父链约束和当前版索引。"""
    ids = random.Random(SEEDS[1])
    conn.create_function("bench_uuid", 0, lambda: str(uuid.UUID(int=ids.getrandbits(128), version=4)))
    remaining = target - conn.execute("SELECT count(supersedes) FROM version").fetchone()[0]
    while remaining > 0:
        added = conn.execute("""
            INSERT INTO version(mid,rev,supersedes,title,body,tags_json,importance,actor,reason,created_at,
                                vuid,parent_vuid,origin_device)
            SELECT mid,rev+1,vid,title,body,tags_json,importance,'bench','续写',created_at,
                   bench_uuid(),vuid,'bench'
            FROM current_version ORDER BY vid LIMIT ?
        """, (remaining,)).rowcount
        if not added:
            raise RuntimeError("未创建历史版本")
        remaining -= added
    conn.execute("DELETE FROM fts_terms")
    conn.execute("DELETE FROM fts_tri")
    conn.execute("DELETE FROM md_outbox")
    for row in conn.execute("SELECT * FROM current_version"):
        index_version(conn, row)
        conn.execute("INSERT INTO md_outbox(mid,vid) VALUES(?,?)", (row["mid"], row["vid"]))


def scale(case):
    with isolated() as directory:
        hub = Service(directory)
        with hub.db.write() as conn:
            seed_corpus(conn, 10_000, SEEDS[0])
        case.assertTrue(hub.verify()["ok"])
        with hub.db.read() as conn:
            metrics = evaluate(conn)
        print("ablation", compact(metrics))
        weighted = metrics["weighted"]
        case.assertGreaterEqual(weighted["recall_at_5"], .90)
        case.assertGreaterEqual(min(weighted["per_class"].values()), .85)
        case.assertGreaterEqual(weighted["identifier_top1"], .95)
        case.assertGreaterEqual(weighted["mrr_at_10"], .85)
        case.assertEqual(sum(weighted[k] for k in
                             ["leaked_scope", "leaked_history", "false_positives"]), 0)

        # 每次调用从独立只读连接开始。加入高频命中、无关键词和混合查询。
        queries = [q for _, q, _ in QUERIES] + [
            "", "batch", "索引", "模块", "缓存策略", "测试", "路径检查", "服务 batch_42"]
        timings = []
        for seed in SEEDS:
            for query in random.Random(seed).sample(queries, len(queries)):
                start = perf_counter()
                hub.recall(SCOPE, query, reference_time=REFERENCE_TIME)
                timings.append(1000 * (perf_counter() - start))
        p95 = sorted(timings)[math.ceil(0.95 * len(timings)) - 1]
        print("recall_ms", compact(dict(current=10_000, samples=len(timings),
                                         p50=statistics.median(timings), p95=p95, max=max(timings))))
        case.assertLessEqual(p95, 150)
        with hub.db.write() as conn:
            add_history(conn, 100_000)
        with hub.db.read() as conn:
            start = perf_counter()
            current = conn.execute("SELECT count(*) FROM current_version").fetchone()[0]
            elapsed = 1000 * (perf_counter() - start)
        report = hub.verify()
        print("history", compact(dict(report, count_ms=elapsed, superseded=report["versions"] - current)))
        case.assertEqual((report["versions"], current), (110_000, 10_000))
        case.assertTrue(report["ok"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--crash-iters", default=0, type=int, help="每个故障点强杀次数")
    options = parser.parse_args()
    if options.crash_iters < 0:
        parser.error("--crash-iters 必须为非负整数")
    case = unittest.TestCase()
    started = perf_counter()
    print("environment", compact(dict(python=sys.version.split()[0], sqlite=sqlite3.sqlite_version,
                                      seeds=SEEDS, reference_time=REFERENCE_TIME,
                                      crash_iters=options.crash_iters)))
    scale(case)
    if options.crash_iters:
        for point in POINTS:
            for _ in range(options.crash_iters):
                exercise(case, point)
            print("recovered", point, options.crash_iters)
    print("PASS", compact(dict(kills=len(POINTS) * options.crash_iters,
                               seconds=perf_counter() - started)))


if __name__ == "__main__":
    main()
