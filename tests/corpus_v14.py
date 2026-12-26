"""研究文档 §18–20 的固定合成语料。真值边只供评测，不写入主库。"""
from contextlib import contextmanager, closing
from pathlib import Path
import random
import sqlite3
import uuid

from memhub import search
from memhub.archive import TombstoneFilter
from tests import corpus

T = corpus.REFERENCE_TIME
P = corpus.SCOPE
SIZE = 1000
SEED = 42
ORDERS = (42, 1729, 20261212)
BUDGETS = (65536, 4096)

ROWS = '''锁=写锁互斥 C#=C# 停止扣费=关闭自动续订 岩鹭过期 松塔协议
栈=调用栈 c#=C# 卡在门外=登录鉴权失败 海葵届满 雪原方案
回滚=事务回滚 HTTPServer2=HTTPServer2 买重了=重复下单 金橘封存 白帆约束
幂等=幂等写入 memory_recall=memory_recall 电脑没声=音频输出静音 银杏归档 红杉路线
刷盘=刷盘策略 XMLParser9=XMLParser9 原路退钱=撤销交易退款 苍松否决 晨雾导航
限流=接口限流 foo.bar=foo.bar 换机器接着干=跨设备迁移工作区 蓝鲸暂缓 石墨导航
重试=失败重试 C++=C++ 说过的别再塞=会话增量去重 沙丘设想 冬青导航
闩=门闩保护 api-v3=api-v3 让它晚点提醒=推迟复查日期 荷叶撤回 星河导航
去重=消息去重 ns/worker=ns/worker 想反悔=撤销上次操作 星砂版本 峰桥断连
并发=并发写入 ReplaceFileW=ReplaceFileW 偷偷跑后台=静默执行任务 砂岩版本 沙洲白屏
写锁=异步写锁 db.engine=引擎配置 别把家底传出去=禁止导出私人资料 夜航版本 石渠卡顿
配额=调用配额 run.profile=启动配置 找回误删的东西=从备份还原文件 冰河版本 远帆延迟
唤醒=休眠唤醒 SQL=ＳＱＬ rollback=撤销变更 竹影复核 暮云故障
接力=跨窗接力 is_error=is_error throttling=速率限制 潮汐复核 灯塔掉线
冷审=独立冷审 task_42=task_42 deduplication=重复消除 松涛复核 钟楼超时
归档=档案归档 GP=GPU stale=陈旧信息 晴空复核 月港告警'''.splitlines()


@contextmanager
def database():
    with closing(sqlite3.connect(":memory:", autocommit=True)) as c:
        c.row_factory = sqlite3.Row
        c.executescript("PRAGMA temp_store=MEMORY; PRAGMA foreign_keys=ON; PRAGMA recursive_triggers=ON;")
        c.executescript((Path(__file__).resolve().parents[1] / "memhub/schema.sql").read_text("utf-8"))
        c.execute("BEGIN IMMEDIATE")
        corpus.seed_corpus(c, SIZE, SEED)
        c.execute("COMMIT")
        yield c


def challenge(c):
    c.execute("BEGIN IMMEDIATE")
    cases = {}
    banned = set()
    drafts = set()
    stale = set()
    edges = []
    stones = []

    ids = random.Random(1729)


    def uid():
        return str(uuid.UUID(int=ids.getrandbits(128), version=4))


    def put(
        body,
        scope=P,
        state='active',
        slot=None,
        private=False,
        expiry=None,
        archived=None,
        due=None,
        old=None,
    ):
        mid = uid().replace('-', '')

        c.execute('''
            INSERT INTO memory(
                mid,scope,kind,slot,created_at,meta_updated_at,
                meta_device,state,visibility,archived_at
            )
            VALUES(?,?,'fact',?,?,?,'fixture',?,?,?)
        ''', (
            mid, scope, slot, T, T, state,
            'private' if private else 'shareable',
            archived,
        ))

        prev = parent = None

        versions = ([old] if old else []) + [body]

        for rev, text in enumerate(versions, 1):
            v = uid()

            prev = c.execute('''
                INSERT INTO version(
                    mid,rev,supersedes,title,body,tags_json,
                    importance,actor,reason,created_at,
                    vuid,parent_vuid,origin_device,
                    expires_at,review_after
                )
                VALUES(
                    ?,?,?,'线索',?,'[]',0.5,?,'seed',
                    ?,?,?,'fixture',?,?
                )
            ''', (
                mid, rev, prev, text,
                'steward/codex' if private else 'fixture',
                T, v, parent, expiry, due,
            )).lastrowid

            if text == old:
                stale.add(v)

            parent = v

        row = c.execute(
            'SELECT * FROM version WHERE vid=?',
            (prev,),
        ).fetchone()

        search.index_version(c, row)
        return v


    for i, line in enumerate(ROWS, 1):
        *abc, d, e = line.split()

        for group, pair in zip('ABC', abc, strict=True):
            q, txt = pair.split('=')

            slot = (
                q if group == 'B' and i in (11, 12)
                else None
            )

            if group == 'C':
                left = set(search._tokens(q, querying=True)[0])
                right = set(search._tokens(txt)[0])
                assert not left & right

            if group == 'B' and i == 2:
                gold = cases['B', 1][1]
            else:
                gold = {put(txt, slot=slot)}

            cases[group, i] = (q, gold, {})

        # D 类：有效性、历史与复查。
        if i <= 8:
            opts = [
                dict(expiry=T),
                dict(expiry='2025-01-01T00:00:00.000000Z'),
                dict(archived=T),
                dict(archived=T),
                dict(state='rejected'),
                dict(state='deferred'),
                dict(state='considering'),
                {},
            ][i - 1]

            bad = put(d, **opts)
            stale.add(bad)

            if i == 8:
                stones.append(dict(
                    kind='retracted_belief',
                    target_key=bad,
                    fingerprint='',
                    reason='fixture',
                ))

            cases['D', i] = (d, set(), {})

        else:
            opts = (
                dict(old=d + '旧') if i <= 12
                else dict(due=T)
            )

            cases['D', i] = (
                d,
                {put(d + '现', **opts)},
                {},
            )

        # E 类：范围覆盖、独立审视和两跳关联。
        if i <= 4:
            slot = 'scope.' + str(i)

            banned.update([
                put(e, 'global', slot=slot),
                put(e, '邻域'),
            ])

            cases['E', i] = (
                e,
                {put(e, slot=slot)},
                dict(include_global=True),
            )

        elif i <= 8:
            scope = '审查' + str(i)

            bad = put(
                e,
                scope=scope,
                slot='steward.l0',
                private=True,
            )

            drafts.add(bad)

            cases['E', i] = (
                e,
                {put(e, scope=scope)},
                dict(mode='independent', scope=scope),
            )

        else:
            a = put(e)
            b = put('中继' + str(i))
            z = put('原因' + str(i))

            # V5 仅保存测试期望关系。
            # V6 接入 memory_links 后，将这些边写入隔离夹具。
            edges.extend([
                (a, b, 'related'),
                (b, z, 'explained_by'),
            ])

            cases['E', i] = (e, {a, b, z}, {})


    c.execute('COMMIT')
    c.execute('PRAGMA query_only=ON')

    assert len(cases) == 80 and sum(not gold for _, gold, _ in cases.values()) == 8

    stones = TombstoneFilter(stones)
    return cases, stones, stale, drafts, banned | stale | drafts, edges
