"""批次 8。五年固定输入、交叉热读、真实档案写锁及加密换机恢复。只使用 tests 的隔离根。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
import json
import math
from pathlib import Path
import random
import secrets
import shutil
import sqlite3
from statistics import median
import sys
from threading import Barrier
import time
from unittest.mock import patch
import uuid

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.common import isolated
from memhub import archive, dream_store
from memhub.archive import RETRACTED_DERIVATION, RETRACTED_VERSION, _hash
from memhub.dreaming import Dreaming
from memhub.search import index_version
from memhub.service import Service

SEED = 42
CLOCK = datetime(2026, 12, 1, tzinfo=UTC)
SCOPES = ("极昼浮标", "河口潮汐", "高原地图", "林地测绘")
PRIMARY = SCOPES[0]
ARMS = {"base": (), "cid": ("cid",), "fp": ("fp",), "both": ("cid", "fp")}
INDEXES = {"cid": "dream_events(cid)", "fp": "tombstones(fingerprint)"}
TOPICS = "校时 检修 温度 盐度 降雨 迁徙 采样 流速 潮位 误差 压力 浊度 雷达 声场 仪表 定位".split()


def require(value, reason):
    if not value:
        raise RuntimeError(reason)


def stamp(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def timed(call):
    start = time.perf_counter_ns()
    result = call()
    return result, round((time.perf_counter_ns() - start) / 1e6, 3)


def stats(ms):
    return dict(n=len(ms), p50=round(median(ms), 3), p95=sorted(ms)[math.ceil(.95 * len(ms)) - 1], max=max(ms))


def sentence(rng, label):
    a, b = rng.sample("北岭 溪口 中洲 西埠 青坡 江峡 平沙 南湾 池边 林海 崖顶 湖畔 山脚".split(), 2)
    x, y, z = rng.sample(TOPICS, 3)
    action = rng.choice("交叉检查 切换标尺 重做记录 标记缺测 延迟复测 对照雨量 清洗探头 逐日回放".split())
    return (f"{label}，{a}站与{b}站的传感器记录相差{rng.randrange(1, 360)}秒。"
            f"在深夜低温检查{x}和{y}，采用{action}，将{z}批次{rng.randrange(1000, 10000)}单独归档。")


def fixture(hub, days):
    """沿用 scale_lab 的日密度、分域、旧版撤回与两条实际抑制对照。"""
    paths = []
    for i, scope in enumerate(SCOPES):
        folder = hub.runtime.sandbox / f"site{i}"
        folder.mkdir()
        paths.append(str(folder))
        hub.create_project(scope, str(folder))
    hub.archive.authorize("codex", True)
    rng = random.Random(SEED)
    stones = []
    with hub.db.write() as db:
        for i in range(days * 3):
            day, k = divmod(i, 3)
            at = CLOCK - timedelta(days=days - day, hours=-k)
            scope = PRIMARY if not k or i == 2 else "global" if i % 11 == 0 else rng.choice(SCOPES)
            mid = f"{i + 1:032x}"
            title = rng.choice(TOPICS) + f"观测点 {i}"
            body = sentence(rng, f"现场单{i}")
            if i == 2:
                title, body = "巡检约束", "每次现场采样前必须确认仪器时钟和测站编号。"
            slot = f"field.{i}" if i % 5 == 1 else None
            db.execute("""INSERT INTO memory(mid,scope,kind,slot,state,constraint_level,created_at,
                          meta_updated_at,meta_device) VALUES(?,?,?,?,?,?,?,?,'fixture')""",
                       (mid, scope, "decision" if slot else "fact", slot,
                        "considering" if i % 13 == 8 else "active", "redline" if i == 2 else "none",
                        stamp(at), stamp(at)))
            vid = vuid = None
            tags = json.dumps([rng.choice(TOPICS)], ensure_ascii=False)
            texts = [f"旧计划{i}，准备合并两地记录。", body] if i % 12 == 11 else [body]
            for rev, text in enumerate(texts, 1):
                new = str(uuid.UUID(int=rng.getrandbits(128), version=4))
                vid = db.execute("""INSERT INTO version(mid,rev,supersedes,title,body,tags_json,importance,
                            actor,reason,created_at,vuid,parent_vuid,origin_device)
                            VALUES(?,?,?,?,?,?,?,'user','合成',?,?,?,'fixture')""",
                                 (mid, rev, vid, title, text, tags, round(rng.random(), 3),
                                  stamp(at + timedelta(minutes=rev)), new, vuid)).lastrowid
                vuid = new
                if text != body:
                    stones.extend([(slot or mid, _hash(text), RETRACTED_DERIVATION),
                                   (new, _hash(text), RETRACTED_VERSION)])
            index_version(db, db.execute("SELECT * FROM version WHERE vid=?", (vid,)).fetchone())
    rows = []
    for i in range(days * 2):
        day, k = divmod(i, 2)
        site = rng.randrange(1, 4) if k else 0
        at = CLOCK - timedelta(days=days - day, hours=-(8 + k))
        turns = []
        for j in range(6):
            text = sentence(rng, f"巡线{i}节点{j}")
            if i % 10 == 0 and j == 0:
                text = "蛙鸣季节需复查，" + text
            if i == (days - 1) * 2 and j == 4:
                text = "赤湾撤站，停止原定采集，" + text
            if j % 2:
                text += sentence(rng, f"复核{i}节点{j}")
            turns.append(dict(role="assistant" if j % 2 else "user", text=text,
                              created_at=stamp(at + timedelta(minutes=j * 3))))
        rows.append(dict(external_id=f"site-{i}", title_raw=f"沿岸记录{i} {rng.choice(TOPICS)}",
                         cwd=paths[site], origin_kind="user", turns=turns))
    require(hub.archive.sync("codex", rows=rows, account_sig="fixture")["inserted"] == len(rows), "会话数")
    dream = Dreaming(hub)
    access = dream._access()
    with hub.archive._write() as db:
        for row in db.execute("SELECT * FROM conversations ORDER BY rowid"):
            cid, i = row["cid"], int(row["external_id"].split("-")[-1])
            t = rows[i]["turns"][4]
            db.execute("INSERT INTO dream_progress VALUES(?,?)", (cid, dream._revision(row, access)))
            db.execute("INSERT INTO dream_events VALUES(?,?,'decision',?,?,'merge',NULL)",
                       (cid, f"route.{i}", t["text"], t["created_at"]))
            if i % 10 == 0:
                t = rows[i]["turns"][0]
                db.execute("INSERT INTO dormant_associations VALUES(?,?,?,?,?,?,'active',?)",
                           (i + 1, cid, row["scope"], '["蛙鸣季节"]', t["text"], "蛙鸣季节", t["created_at"]))
                db.execute("INSERT INTO dream_events VALUES(?,?,'dormant_candidates',?,?,'merge',?)",
                           (cid, f"hint.{i}", t["text"], t["created_at"], i + 1))
            if i % 3 != 1:
                db.execute("UPDATE chapters SET generated_by='dreaming', keywords_json=? WHERE cid=?",
                           (json.dumps(rng.sample(TOPICS, 3), ensure_ascii=False), cid))
            if i in (2, 4):
                stones.append((cid if i == 2 else "other", row["content_hash"] if i == 4 else "other",
                               RETRACTED_DERIVATION))
        for stone in stones:
            hub.archive._stone(db, "retracted_belief", *stone)


def snapshot(hub):
    result = {}
    with hub.db.read_strict() as main, hub.archive._read() as db:
        for con, table, order in [(main, "memory", "mid"), (main, "version", "vid"), (db, "turns", "cid,seq"),
                                  (db, "dream_events", "cid,slot"), (db, "tombstones", "target_key,fingerprint")]:
            rows = [tuple(row) for row in con.execute(f"SELECT * FROM {table} ORDER BY {order}")]
            result[table] = len(rows), digest([r[1:] for r in rows] if table == "tombstones" else rows)
    return result


@contextmanager
def candidate(arm):
    # 在产品写锁和事务内，先走原初始化再装候选，换机目标也执行完全相同的顺序。
    original = dream_store.initialize

    def initialize(db):
        original(db)
        for name in ARMS[arm]:
            db.execute(f"CREATE INDEX IF NOT EXISTS rc_{name} ON {INDEXES[name]}")

    with patch.object(dream_store, "initialize", initialize):
        yield


def query_plan(hub, days):
    sql = []
    read = hub.archive._read

    @contextmanager
    def trace():
        with read() as db:
            db.set_trace_callback(lambda q: sql.append(q) if "FROM dream_events e" in q else None)
            yield db

    with patch.object(hub.archive, "_read", trace):
        visible = Dreaming(hub).current(PRIMARY)
    require(len(visible) == days - 2 and not any(r["slot"] in ("route.2", "route.4") for r in visible),
            f"实际抑制对照 {len(visible)}")
    with read() as db:
        plan = [r[-1] for r in db.execute("EXPLAIN QUERY PLAN " + sql[0])]
    return dict(explain=plan, n=len(visible), sha256=digest(visible))


def writes(hub):
    # 保持一个真实 WAL 读快照。量新写 WAL 字节，单独记录锁请求到获取的时间。
    wait = []
    acquire = archive.file_lock
    barrier = Barrier(2)

    @contextmanager
    def measured(path, *args, **kwargs):
        start = time.perf_counter_ns()
        with acquire(path, *args, **kwargs):
            wait.append(round((time.perf_counter_ns() - start) / 1e6, 3))
            yield

    with hub.archive._read() as reader:
        cids = [r[0] for r in reader.execute("SELECT cid FROM conversations ORDER BY cid")]
        wal = Path(str(hub.archive.path) + "-wal")

        def worker(side):
            elapsed = []
            for j in range(20):
                barrier.wait(timeout=30)
                start = time.perf_counter_ns()
                with hub.archive._write() as db:
                    for k in range(8):
                        i = (2 * j + side) * 8 + k
                        key = f"append.{i}"
                        db.execute("INSERT INTO dream_events VALUES(?,?,'decision',?,?,'merge',NULL)",
                                   (cids[i % len(cids)], key, f"追加观测{i}", stamp(CLOCK)))
                        hub.archive._stone(db, "retracted_belief", key, _hash(key), RETRACTED_DERIVATION)
                elapsed.append(round((time.perf_counter_ns() - start) / 1e6, 3))
            return elapsed

        before = wal.stat().st_size
        with patch.object(archive, "file_lock", measured), ThreadPoolExecutor(2) as pool:
            samples, wall = timed(lambda: list(pool.map(worker, range(2))))
        size = wal.stat().st_size - before
    with hub.archive._read() as db:
        require(db.execute("SELECT count(*) FROM dream_events WHERE slot LIKE 'append.%'").fetchone()[0] == 320
                and db.execute("SELECT count(*) FROM tombstones WHERE target_key LIKE 'append.%'").fetchone()[0] == 320
                and len(wait) == 40 and size > 0, "并发写入不完整")
    return dict(total_ms=wall, tx_ms=stats(sum(samples, [])), lock_ms=stats(wait), wal_bytes=size)


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def clone(hub, target):
    # 空闲只读连接关闭后 Windows 可留下零长度 WAL 与共享内存。
    require(not any(p.stat().st_size for p in hub.root.rglob("*-wal")), "夹具尚未完成检查点")
    return Service(shutil.copytree(hub.root, target, ignore=shutil.ignore_patterns("*-wal", "*-shm")))


def run(root, days, repeats):
    source = Service(root / "source")
    fixture(source, days)
    baseline = snapshot(source)
    log("fixture", {k: v[0] for k, v in baseline.items()})
    hubs, results, expected = {}, {}, {}
    for arm in ARMS:
        target = root / arm
        hub = hubs[arm] = clone(source, target)
        require(hub.archive.grants() == source.archive.grants(), "授权偏移")
        before = hub.archive.path.stat().st_size
        with candidate(arm):
            _, ms = timed(hub.archive.initialize)
        results[arm] = dict(init_ms=ms, added_bytes=hub.archive.path.stat().st_size - before,
                            first={}, hot={"recall": [], "compact": []})
    # 应用首次读不清 Windows 文件缓存。四组轮转、反向交叉，两接口首读先后交替。
    order = list(ARMS)
    random.Random(SEED).shuffle(order)
    for i in range(repeats + 1):
        for pos, arm in enumerate(order if i % 2 == 0 else reversed(order)):
            hub = hubs[arm]
            jobs = [("recall", partial(hub.recall, PRIMARY, "传感器", token_budget=4096, limit=10,
                                        track_usage=False, reference_time=stamp(CLOCK))),
                    ("compact", partial(hub.brief, PRIMARY, tier="compact", query="赤湾撤站"))]
            for name, job in jobs if (i + pos) % 2 else reversed(jobs):
                value, ms = timed(job)
                require(value["items"] and value == expected.setdefault(name, value), f"不等价 {i} {arm} {name}")
                if i:
                    results[arm]["hot"][name].append(ms)
                else:
                    results[arm]["first"][name] = ms
            if not i:
                log(arm, results[arm]["first"])
        order = order[1:] + order[:1]
        if i and i % 5 == 0:
            log("hot", i, {a: [v[-1] for v in r["hot"].values()] for a, r in results.items()})
    for arm, hub in hubs.items():
        r = results[arm]
        r["stats"] = {k: stats(v) for k, v in r["hot"].items()}
        r["plan"] = query_plan(hub, days)
        require(r["plan"]["sha256"] == results["base"]["plan"]["sha256"]
                and baseline == snapshot(hub), "生效范围或原件改变")
        log(arm, r["stats"], r["plan"]["explain"])
    # 同一份真实加密包，四个全新目标。只计恢复，排除制包、样本构造及事后交叉校验。
    cloud, password = root.parent.parent / "drive", secrets.token_urlsafe(30)
    pack, backup_ms = timed(lambda: source.backup_machine(cloud, password))
    require(not pack["skipped"], "备份缺项")
    log("backup", backup_ms)
    for arm in reversed(order):
        target = root / ("restored-" + arm)
        with candidate(arm):
            receipt, restore_ms = timed(lambda: source.restore_machine(cloud, password, target_root=target))
            recovered = Service(target, initialize=False)
            require(receipt["ok"] and not receipt["skipped"] and not recovered.archive.grants()
                    and baseline == snapshot(recovered), "恢复差异")
            with recovered.archive._read() as db:
                indexes = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
                require({k for k in INDEXES if "rc_" + k in indexes} == set(ARMS[arm]), "恢复索引错误")
            results[arm]["restore_ms"] = restore_ms
            log(arm, "restore", restore_ms)
    for arm, hub in hubs.items():
        with candidate(arm):
            results[arm]["writes"] = [writes(clone(hub, root / f"write-{arm}-{i}"))
                                      for i in range(3)]
        log(arm, results[arm]["writes"])
    return dict(seed=SEED, days=days, repeats=repeats, python=sys.version, sqlite=sqlite3.sqlite_version,
                baseline=baseline, backup_ms=backup_ms, sha256={k: digest(v) for k, v in expected.items()},
                arms=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    with isolated() as folder:
        report = run(Path(folder), 30 if args.smoke else 1825, 1 if args.smoke else 30)
        print(json.dumps(report, ensure_ascii=False, indent=2))
