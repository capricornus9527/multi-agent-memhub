"""派生记忆所用的源版本随私人快照保留。合并和收尾可有多个来源。"""
import re

from .models import HubError, compact, invalid, is_uuid4


def edges(db):
    return [tuple(row) for row in db.execute("""
        SELECT substr(key,9,32),json_extract(text_val,'$.mid'),json_extract(text_val,'$.vuid')
        FROM hub_meta WHERE key GLOB 'derived:*' ORDER BY key""")]


def propagate_retractions(edges, mids, versions, beliefs):
    """快照和实时读取共用。直接纠错仅命中源版本，再沿派生链传播，环只处理一次。"""
    children = {}
    for child, parent, vuid in edges:
        children.setdefault(parent, []).append(child)
        if parent in beliefs or vuid in versions or vuid in beliefs:
            mids.add(child)
    todo = list(mids)
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in mids:
                mids.add(child)
                todo.append(child)


def retracted_descendants(conn, stones):
    links = edges(conn)
    if not links:
        return set()
    # 只核验关系指向的具体源版本，避免将纠错前的失效标记套用到新版本。
    versions = set()
    # 档案未初始化或墓碑尚未发布时，主库仍能判定源正文是否已被纠正。
    # 仅改复查期的版本保留原来源资格，不按 mid 一并撤回后来更正的版本。
    for row in conn.execute("""SELECT m.mid,m.slot,v.vuid,v.title,v.body,v.evidence_json,
                (v.title<>head.title OR v.body<>head.body OR m.state IN ('rejected','deferred')) AS obsolete
            FROM json_each(?) ids JOIN version v ON v.vuid=ids.value JOIN memory m USING(mid)
            JOIN current_version head ON head.mid=v.mid""",
            (compact(sorted({vuid for _, _, vuid in links})),)):
        if row["obsolete"] or stones.blocks_memory(*row[:6]):
            versions.add(row["vuid"])
    mids = set()
    propagate_retractions(links, mids, versions, stones.beliefs)
    return mids


def link(conn, child, mid, vuid):
    if child != mid:
        conn.execute("INSERT INTO hub_meta(key,text_val) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
                     (f"derived:{child}:{mid}:{vuid}", compact(dict(mid=mid, vuid=vuid))))


def import_source(conn, item):
    """有源标识时保留关系。另一设备的原件尚未到达时，不提前开放共享。"""
    mid, vuid = item.get("mid"), item.get("vuid")
    if not isinstance(mid, str) or not isinstance(vuid, str):
        mid = mid if isinstance(mid, str) else None
        vuid = vuid if isinstance(vuid, str) else None
    row = conn.execute("""SELECT m.visibility FROM version v JOIN memory m USING(mid)
                           WHERE v.mid=? AND v.vuid=?""", (mid, vuid)).fetchone()
    if row:
        return row[0]
    if conn.execute("SELECT 1 FROM memory WHERE mid=? UNION ALL SELECT 1 FROM version WHERE vuid=?",
                    (mid, vuid)).fetchone():
        invalid("本机来源与原版本不匹配，请核对导出文件")
    if mid and re.fullmatch("[0-9a-f]{32}", mid) and is_uuid4(vuid):
        return "private"


# 历史版本仍受所属记忆的当前限制。父链因分叉暂缺也须先停止共享，不能按正文猜测。
_RESTRICTED = """
    WITH RECURSIVE edges(child,parent,vuid) AS (
        SELECT substr(key,9,32),json_extract(text_val,'$.mid'),json_extract(text_val,'$.vuid')
        FROM hub_meta WHERE key GLOB 'derived:*'
    ), restricted(mid) AS (
        SELECT child FROM edges e LEFT JOIN version v ON v.mid=e.parent AND v.vuid=e.vuid
            LEFT JOIN memory m ON m.mid=v.mid WHERE m.visibility IS NOT 'shareable'
        UNION
        SELECT e.child FROM edges e JOIN restricted r ON e.parent=r.mid
    )
"""


def source_edges(conn, mid):
    """历史取回不能只复制正文。按目标找出所有上游版本关系，环只遍历一次。"""
    rows = conn.execute("""
        WITH RECURSIVE ancestors(mid) AS (
            VALUES(?)
            UNION
            SELECT json_extract(h.text_val,'$.mid') FROM hub_meta h JOIN ancestors a
              ON substr(h.key,9,32)=a.mid WHERE h.key GLOB 'derived:*'
        )
        SELECT key, text_val FROM hub_meta WHERE key GLOB 'derived:*'
          AND substr(key,9,32) IN (SELECT mid FROM ancestors)""", (mid,))
    return frozenset((key, value) for key, value in rows)


def propagate(conn):
    conn.execute(_RESTRICTED + """UPDATE memory SET visibility='private' WHERE visibility='shareable'
                                  AND mid IN (SELECT mid FROM restricted)""")


def check_share(conn, mid):
    if conn.execute(_RESTRICTED + "SELECT 1 FROM restricted WHERE mid=?", (mid,)).fetchone():
        invalid("派生内容的来源仍为私有或无法核验，请先核对来源")


def merge(local, dest):
    added = 0
    for key, value in local.execute("SELECT key,text_val FROM hub_meta WHERE key GLOB 'derived:*'"):
        inserted = dest.execute("INSERT OR IGNORE INTO hub_meta(key,text_val) VALUES(?,?)", (key, value))
        if not inserted.rowcount and dest.execute("SELECT text_val FROM hub_meta WHERE key=?", (key,)).fetchone()[0] != value:
            raise HubError("INVALID_STATE", "同一派生条目的来源不一致，暂停合并")
        added += inserted.rowcount
    if added:
        # 旧客户端可能未携带本机已知的关系。快进补回时仍应标记待推送。
        dest.execute("UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq'")
    propagate(dest)
