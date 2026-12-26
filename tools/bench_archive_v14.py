"""V1.4-A2 离线基准。使用项目测试宿主，在独立 WAL 档案上计时。"""
import argparse
import json
import math
from pathlib import Path
import platform
import random
import sqlite3
from statistics import median
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.common import isolated
from memhub.archive import _normalize
from memhub.service import Service

SEED = 42
TOPICS = ("ＳＱＬ", "C#", "archiveIndex", "图卷积", "时序分析", "部署", "训练", "恢复",
          "关键词", "数据集", "日志", "GPU", "本机", "回滚", "缓存", "断点", "校验", "特征提取")
QUERIES = ("SQL", "c#", "chiveIn", *TOPICS[3:], "独立线索", "不存在的词条")
SCOPES = ("alpha", "beta", "gamma", "delta")


def populate(archive):
    rng = random.Random(SEED)
    archive.authorize("codex", True)
    with archive._write() as db:
        for i in range(1000):
            stamp = 1700000000 + 1000 * i
            turns = [dict(role="assistant" if j % 2 else "user", created_at=stamp + j,
                          text=f"{rng.choice(TOPICS)} 实验 {i} 样本 {j}") for j in range(100)]
            row = _normalize(dict(external_id=str(i), title_raw=f"记录 {i}", origin_kind="user",
                                  turns=turns), {})
            row["scope"] = SCOPES[i % 4]
            archive._put(db, "codex", "desktop", "synthetic", row)
        db.execute("""UPDATE chapters SET generated_by='dreaming',keywords_json='["独立线索"]'
                      WHERE chid%10=0""")
        counts = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                  for table in ("conversations", "turns", "chapters")}
        if list(counts.values()) != [1000, 100000, 9000]:
            raise RuntimeError(counts)
        return counts


def measure(archive, scope):
    rng = random.Random(SEED)
    elapsed = []
    for repeat in range(4):
        order = list(QUERIES)
        rng.shuffle(order)
        for query in order:
            start = perf_counter()
            items = archive.conversation_search(query, scope=scope, limit=10)["items"]
            ms = (perf_counter() - start) * 1000
            if bool(items) != (query != QUERIES[-1]) or any(
                    (scope and r["scope"] != scope) or
                    r["match_source"] != ("generated" if query == "独立线索" else "raw")
                    for r in items):
                raise RuntimeError((scope, query, items[:1]))
            if repeat:
                elapsed.append(ms)
    return statistics(elapsed)


def statistics(elapsed):
    elapsed = sorted(elapsed)
    p95 = elapsed[math.ceil(.95 * len(elapsed)) - 1]
    return dict(samples=len(elapsed), median_ms=round(median(elapsed), 3),
                p95_ms=round(p95, 3), passed=p95 <= 300.0,
                max_ms=round(elapsed[-1], 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    with isolated() as root:
        hub = Service(Path(root))
        archive = hub.archive
        counts = populate(archive)
        with hub.db.read() as db:
            main_version = db.execute("PRAGMA user_version").fetchone()[0]
        with archive._read() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
        scoped = measure(archive, SCOPES[0])
        all_projects = measure(archive, None)
        ok = (main_version, version) == (5, 1) and scoped["passed"] and all_projects["passed"]
        report = dict(seed=SEED, python=platform.python_version(), sqlite=sqlite3.sqlite_version,
                      os=platform.platform(), machine=platform.machine(), storage="temporary WAL",
                      **counts, projects=len(SCOPES), queries=len(QUERIES), warmup_orders=1, measured_orders=3,
                      limit=10, percentile="nearest rank", main_schema=main_version, archive_schema=version,
                      scoped=scoped, all_projects=all_projects, passed=ok)
        print(json.dumps(report, ensure_ascii=False, indent=None if args.json else 2))
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
