"""离线检索微基准。只计内存 recall，不含建库、写入、MCP 或磁盘开销。"""
import argparse
import json
import math
from pathlib import Path
import platform
import random
import sqlite3
import statistics
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import corpus, corpus_v14 as fixtures
from memhub import search
from memhub.budget import estimated_tokens
from memhub.models import compact


def pollution(hits, banned):
    bad = sorted(f"{g}{i:02}" for (g, i), ids in hits.items() if banned.intersection(ids))
    total = sum(map(len, hits.values()))
    count = sum(v in banned for ids in hits.values() for v in ids)
    return dict(cases=bad, queries=len(hits), query_rate=len(bad) / len(hits),
                bad_items=count, items=total, item_rate=count / total if total else 0)


def evaluate(conn, dataset, budget):
    cases, stones, stale, drafts, banned, edges = dataset
    hits, scores, costs, timings = {}, {}, [], []
    reviewed = set()
    scope_checked = 0
    for seed in fixtures.ORDERS:
        for key in random.Random(seed).sample(list(cases), len(cases)):
            query, gold, opts = cases[key]
            start = time.perf_counter_ns()
            result = search.recall(conn, query=query, limit=10, detail="summary", token_budget=budget,
                                   reference_time=fixtures.T, tombstones=stones,
                                   **(dict(scope=fixtures.P) | opts))
            timings.append((time.perf_counter_ns() - start) / 1e6)
            # 所有轮次、所有条目都核对授权范围，不只检查预先枚举的禁用 vuid。
            group, n = key
            label = f"{group}{n:02}"
            scopes = {opts.get("scope", fixtures.P)}
            if opts.get("include_global"):
                scopes.add("global")
            if any(item.get("scope") not in scopes for item in result["items"]):
                raise RuntimeError(f"{label} 返回越域条目")
            scope_checked += 1
            if group == "D" and 13 <= n <= 16:
                marked = {r["vuid"] for r in result["items"]
                          if r.get("review_due") is True and r.get("freshness") == "review_due"}
                if not gold.issubset(marked):
                    raise RuntimeError(f"{label} 缺少到期目标或复查标识")
                reviewed.add(label)
            got = [r["vuid"] for r in result["items"]]
            if key in hits:
                if hits[key] != got:
                    raise RuntimeError(f"召回顺序不稳定 {key}")
                continue
            hits[key] = got
            if gold:
                rr = next((1 / n for n, v in enumerate(got, 1) if v in gold), 0)
                scores[key] = (len(gold.intersection(got[:5])) / len(gold),
                               len(gold.intersection(got)) / len(gold), rr)
                costs.append(estimated_tokens(compact(result)))

    groups = {}
    for group in "ABCDE*":
        selected = [score for (g, _), score in scores.items() if group in ("*", g)]
        r5, r10, mrr = map(statistics.mean, zip(*selected))
        groups[group] = dict(positives=len(selected), recall_at_5=r5, recall_at_10=r10, mrr_at_10=mrr)
    cold = {k: ids for k, ids in hits.items() if cases[k][2].get("mode") == "independent"}
    chains = [k for k in cases if len(cases[k][1]) > 1]
    return dict(budget=budget, groups=groups, pollution=pollution(hits, banned),
                review_due_verified=sorted(reviewed), scope_checks=scope_checked, scope_leaks=0,
                stale_or_rejected=pollution(hits, stale), independent_draft=pollution(cold, drafts),
                negative_hits=sorted(f"{g}{i:02}" for (g, i), ids in hits.items() if (g, i) not in scores and ids),
                entity_misses=sorted(f"B{i:02}" for (g, i), s in scores.items() if g == "B" and not s[1]),
                complete_chains=sum(cases[k][1].issubset(hits[k]) for k in chains),
                chains=len(chains), edges=len(edges), median_tokens=statistics.median(costs),
                samples=len(timings), p95_ms=round(sorted(timings)[math.ceil(.95 * len(timings)) - 1], 3))


def benchmark():
    with fixtures.database() as conn:
        legacy = corpus.evaluate(conn)
        dataset = fixtures.challenge(conn)
        return dict(python=platform.python_version(), sqlite=sqlite3.sqlite_version, seed=fixtures.SEED,
                    background=fixtures.SIZE, reference_time=fixtures.T, orders=fixtures.ORDERS,
                    legacy_queries=len(corpus.QUERIES), legacy=legacy, challenge_queries=len(dataset[0]),
                    challenge=[evaluate(conn, dataset, budget) for budget in fixtures.BUDGETS])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args()
    report = benchmark()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    print("72 题 / 65536 B   Recall@5  MRR@10")
    for name, row in report["legacy"].items():
        print(f"{name:16} {row['recall_at_5']:.4f}    {row['mrr_at_10']:.4f}")
    for run in report["challenge"]:
        print(f"80 题 / {run['budget']} B  P95 {run['p95_ms']} ms")
        print("组 正例  Recall@5  MRR@10")
        for name, row in run["groups"].items():
            print(f"{name}  {row['positives']:2}    {row['recall_at_5']:.4f}    {row['mrr_at_10']:.4f}")
        for name in ("stale_or_rejected", "independent_draft", "pollution"):
            p = run[name]
            print(f"{name}  查询 {len(p['cases'])}/{p['queries']} ({p['query_rate']:.2%})"
                  f"  条目 {p['bad_items']}/{p['items']} ({p['item_rate']:.2%})  {p['cases']}")
        print(f"两跳完整 {run['complete_chains']}/{run['chains']}  负例非空 {run['negative_hits']}")
        print(f"复查标识 {run['review_due_verified']}  越域 {run['scope_leaks']}/{run['scope_checks']}")


if __name__ == "__main__":
    main()
