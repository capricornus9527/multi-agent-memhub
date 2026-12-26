"""双 FTS5 只覆盖最新版本。历史召回显式走单独的版本表路径。"""

from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
from unicodedata import normalize

from .budget import HAN, _center, fold_text, pack, select_groups, validate_budget
from .models import KINDS, compact, expiration, invalid, line, meta_revision, now, validate_body, validate_tags

PINNED_HEADING = "⚠️ 已排除方案与硬红线"
# 兼容用户亲自修订并注明理由的否决决定，仅在本机作为负向约束展示。
_GUARD = "(m.pinned=1 OR m.constraint_level IN ('core','redline'))"
_VETO = f"""(m.state='rejected' AND ({_GUARD} OR
    (m.kind='decision' AND v.supersedes IS NOT NULL AND v.actor IN ('user','human') AND trim(v.reason)<>'')))"""
_CURRENT_STATE = "m.state IN ('active','implemented')"
# 管家也会对既有事实做复查、纠错和回滚。普通模式保留此类修订，冷审从严排除。
_SOURCE = """(m.slot IS NULL OR (m.slot NOT LIKE 'steward.%' AND m.slot NOT LIKE 'draft.%'
    AND m.slot NOT LIKE 'inference.%' AND m.slot NOT LIKE 'dreaming.%'))
    AND v.actor NOT LIKE 'dreaming/%' AND v.actor NOT LIKE 'inference/%' AND v.actor NOT LIKE 'draft/%'
    AND (v.actor NOT LIKE 'steward/%' OR v.supersedes IS NOT NULL)"""
LOCAL_SQL = f"{_SOURCE} AND ({_CURRENT_STATE} OR {_VETO})"
# 只有召回和简报能显式标出待确认提示。到期设想不进入正向事实或外发材料。
REVIEW_NOTICE = "待确认，已到复查期，勿作为结论"
LOCAL_RECALL_SQL = f"""{_SOURCE} AND ({_CURRENT_STATE} OR {_VETO} OR
    (m.state='considering' AND {_GUARD} AND v.review_after<=?))"""
OUTBOUND_SQL = f"{_SOURCE} AND {_CURRENT_STATE}"
# 仅允许管家沿未改变语义的版本链追溯到人工版本。遇到自创、改写或断链即停止。
_MAINTAINED = """EXISTS (
    WITH RECURSIVE origin(vid,actor,supersedes) AS (
        SELECT v.vid,v.actor,v.supersedes
        UNION ALL
        SELECT p.vid,p.actor,p.supersedes FROM origin o JOIN version p ON p.vid=o.supersedes
        WHERE o.actor LIKE 'steward/%' AND p.mid=v.mid AND p.title=v.title AND p.body=v.body
          AND p.tags_json=v.tags_json AND p.evidence_json=v.evidence_json
    )
    SELECT 1 FROM origin WHERE actor IN ('user','human'))"""
INDEPENDENT_SQL = f"""{OUTBOUND_SQL} AND (v.actor NOT LIKE 'steward/%' OR {_MAINTAINED})
    AND m.kind<>'handoff'
    AND m.slot IS NOT 'user_card'
    AND coalesce(m.slot,'') NOT GLOB 'prompt.*'
    AND coalesce(m.slot,'') NOT GLOB 'profile.*'
    AND (m.constraint_level='redline' OR
         (m.kind='fact' AND m.constraint_level='none' AND m.pinned=0))"""
_CHINESE = re.compile(f"[{HAN}]+")
_WORD = re.compile(r"[a-zA-Z0-9]+(?:[._/-][a-zA-Z0-9]+)*(?:\+\+|#)?")
_PART = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_MAX_TERMS = 48
NORM_VER = 1
_HALF_LIFE = {"decision": 365, "preference": 365, "pitfall": 180, "fact": 90, "handoff": 7}
_HALF_SQL = "CASE m.kind " + " ".join(
    f"WHEN '{kind}' THEN {days}" for kind, days in _HALF_LIFE.items()) + " END"
_WEIGHT_SQL = f"""
    (CASE WHEN m.scope='global' THEN 1.0 ELSE 1.25 END)
    * (CASE WHEN m.constraint_level='redline' THEN 1.2
       ELSE 1 + 0.2 * pow(2, -max(0, julianday(?) - julianday(v.created_at)) / ({_HALF_SQL})) END)
    * (0.9 + 0.2 * v.importance)
"""


def _tokens(text, *, querying=False):
    """保留大小写直到拆完驼峰，标识符按拼写编码以免符号被 unicode61 丢弃。"""
    words, singles, identifiers = [], [], []
    for match in _CHINESE.finditer(text):
        run = match.group()
        words.extend(run[i:i + 2] for i in range(len(run) - 1))
        if not querying or len(run) == 1:
            singles.extend(run)
    for match in _WORD.finditer(text):
        token = match.group()
        parts = _PART.findall(token)
        if len(token) <= 128 and (len(parts) > 1 or not token.isalnum()):
            identifiers.append("x" + token.encode("ascii").hex())
        # C++ 和 C# 的单字母片段没有区分度。
        if not token.endswith(("++", "#")):
            words.extend(part.lower() for part in parts)
            if len(parts) > 1:
                words.append("".join(parts).lower())
    return words, singles, identifiers


def index_text(row):
    raw = normalize("NFKC", "\n".join([row["title"], row["body"], *json.loads(row["tags_json"])]))
    return tuple(" ".join(tokens) for tokens in _tokens(raw)), raw.casefold()


def index_version(conn, row, old_vid=None):
    if old_vid is not None:
        conn.execute("DELETE FROM fts_terms WHERE rowid=?", (old_vid,))
        conn.execute("DELETE FROM fts_tri WHERE rowid=?", (old_vid,))
    terms, raw = index_text(row)
    conn.execute("INSERT INTO fts_terms(rowid,terms,singles,identifiers) VALUES(?,?,?,?)",
                 (row["vid"], *terms))
    conn.execute("INSERT INTO fts_tri(rowid,raw) VALUES(?,?)", (row["vid"], raw))
    # 旧库夹具也会在迁移前单独生成 FTS。
    if "mid" not in row.keys():
        row = conn.execute("SELECT * FROM version WHERE vid=?", (row["vid"],)).fetchone()
    if "evidence_json" in row.keys():
        conn.execute("""INSERT OR REPLACE INTO dedup_index(mid,scope,kind,title_fp,body_fp,norm_ver)
            SELECT mid,scope,kind,?,?,? FROM memory WHERE mid=?""",
                     (_fingerprint(row["title"]), _fingerprint(row["body"]), NORM_VER, row["mid"]))


def index_differences(conn, current):
    diff = {table: len(current ^ {r[0] for r in conn.execute(f"SELECT rowid FROM {table}")})
            for table in ("fts_terms", "fts_tri")}
    content = dict(fts_terms=0, fts_tri=0)
    for row in conn.execute("""
        SELECT v.title,v.body,v.tags_json,t.rowid AS term_id,t.terms,t.singles,t.identifiers,
               g.rowid AS tri_id,g.raw
        FROM current_version v LEFT JOIN fts_terms t ON t.rowid=v.vid
        LEFT JOIN fts_tri g ON g.rowid=v.vid
    """):
        terms, raw = index_text(row)
        if row["term_id"] is not None and (row["terms"], row["singles"], row["identifiers"]) != terms:
            content["fts_terms"] += 1
        if row["tri_id"] is not None and row["raw"] != raw:
            content["fts_tri"] += 1
    return diff, content


def _quote(term):
    return '"' + term.replace('"', '""') + '"'


def _queries(query):
    words, singles, identifiers = _tokens(query, querying=True)
    entries = [f"{column}:{_quote(term)}"
               for column, values in (("identifiers", identifiers), ("terms", words),
                                      ("singles", singles))
               for term in dict.fromkeys(values)]
    phrases = [query, *query.split()]
    # 词项路已经提供散词召回。trigram 路专门为连续原文保留第二票。
    tri = _quote(query.casefold()) if len(query) >= 3 else ""
    return (" OR ".join(entries[:_MAX_TERMS]), tri,
            set(identifiers), [*phrases, *words, *singles])


def tombstone_sql(conn, tombstones):
    if tombstones is None:
        return "1"
    from .lineage import retracted_descendants
    blocked = retracted_descendants(conn, tombstones)
    if not tombstones and not blocked:
        return "1"

    def blocks_memory(mid, slot, vuid, title, body, evidence):
        return mid in blocked or tombstones.blocks_memory(mid, slot, vuid, title, body, evidence)

    conn.create_function("memhub_tombstoned", 6, blocks_memory if blocked else tombstones.blocks_memory,
                         deterministic=True)
    return "NOT memhub_tombstoned(m.mid,m.slot,v.vuid,v.title,v.body,v.evidence_json)"


def active_sql(conn, tombstones):
    """当前可生效的内容。调用方绑定参考时钟并按入口追加范围与共享权限。"""
    return f"""m.archived_at IS NULL AND (v.expires_at IS NULL OR v.expires_at>?)
               AND {OUTBOUND_SQL} AND {tombstone_sql(conn, tombstones)}"""


def _filters(scope, include_global, kinds, tags, clock, policy="1", allowed="1"):
    where = ["m.archived_at IS NULL", "(v.expires_at IS NULL OR v.expires_at > ?)", policy, allowed]
    params = [clock]
    if policy == LOCAL_RECALL_SQL:
        params.append(clock)
    if scope != "global" and include_global:
        # 仅生效且来源有效的项目条目有覆盖权。提示、否决和历史可见性均不扩大覆盖权。
        override = INDEPENDENT_SQL if policy == INDEPENDENT_SQL else OUTBOUND_SQL
        where.extend(["m.scope IN (?, 'global')", f"""
            (m.scope <> 'global' OR m.slot IS NULL OR NOT EXISTS (
                SELECT 1 FROM (
                    SELECT m.kind,m.slot FROM memory m JOIN current_version v USING(mid)
                    WHERE m.scope=? AND m.archived_at IS NULL
                      AND (v.expires_at IS NULL OR v.expires_at > ?) AND {override} AND {allowed}
                ) p WHERE p.kind=m.kind AND p.slot=m.slot))"""])
        params.extend((scope, scope, clock))
    else:
        where.append("m.scope=?")
        params.append(scope)
    if kinds:
        where.append("m.kind IN (" + ",".join("?" for _ in kinds) + ")")
        params.extend(kinds)
    for tag in tags:
        where.append("EXISTS (SELECT 1 FROM json_each(v.tags_json) WHERE value=?)")
        params.append(tag)
    return " AND ".join(where), params


def _ranked(conn, filters, params, variant, terms, tri, identifiers, limit, clock):
    scores = defaultdict(float)
    # 在获取候选名次之前应用可见性过滤。两路从 1 开始计名次。
    routes = (("unicode61", "fts_terms", terms, 1.0, "bm25(fts_terms, 1.0, 0.5, 3.0)"),
              ("trigram", "fts_tri", tri, 0.8, "bm25(fts_tri)"))
    for name, table, match, weight, bm25 in routes:
        if not match or variant not in (name, "rrf", "weighted"):
            continue
        sql = f"""
            SELECT v.vid FROM {table} JOIN current_version v ON v.vid={table}.rowid
            JOIN memory m ON m.mid=v.mid WHERE {table} MATCH ? AND {filters}
            ORDER BY {bm25}, v.vid DESC LIMIT ?
        """
        # 浏览需要两路完整的并集计数，召回仍只取有限候选。
        hits = conn.execute(sql, (match, *params, -1 if limit is None else max(200, limit * 4)))
        for rank, (vid,) in enumerate(hits, start=1):
            scores[vid] += weight / (60 + rank)
    if variant == "weighted" and scores:
        slots = ",".join("?" for _ in scores)
        sql = f"""
            SELECT v.vid, {_WEIGHT_SQL}, t.identifiers
            FROM version v JOIN memory m ON m.mid=v.mid JOIN fts_terms t ON t.rowid=v.vid
            WHERE v.vid IN ({slots})
        """
        for vid, base, codes in conn.execute(sql, (clock, *scores)):
            exact = 1.20 if identifiers and identifiers.intersection(codes.split()) else 1.0
            scores[vid] *= base * exact
    return scores


def _items(conn, scores, successors):
    top = list(scores)
    if not top:
        return []
    slots = ",".join("?" for _ in top)
    rows = conn.execute(f"""
        SELECT m.scope, m.kind, m.slot, v.mid, v.vid, v.rev, v.title, v.body, v.tags_json,
               v.importance, v.created_at, v.expires_at, v.vuid, v.parent_vuid, v.origin_device,
               m.archived_at, m.visibility, m.pinned, m.constraint_level, m.state, v.review_after, v.evidence_json
        FROM version v JOIN memory m ON m.mid=v.mid WHERE v.vid IN ({slots})
    """, top)
    by_vid = {row["vid"]: dict(row) for row in rows}
    result = []
    for vid in top:
        row = by_vid[vid]
        row["evidence"] = json.loads(row.pop("evidence_json"))
        row.update(tags=json.loads(row.pop("tags_json")), score=scores[vid],
                   is_superseded=vid in successors, superseded_by_vid=successors.get(vid))
        result.append(row)
    return result


def _duplicate_key(text):
    text = fold_text(text)
    normalized = "".join(c for c in text if c.isalnum() or c in "+#")
    return normalized, re.findall(r"\d+", text)


def _fingerprint(text):
    return sha256(compact(_duplicate_key(text)).encode()).hexdigest()


def rebuild_dedup(conn):
    conn.execute("DELETE FROM dedup_index")
    rows = conn.execute("SELECT mid,scope,kind,title,body FROM memory JOIN current_version USING(mid)")
    conn.executemany("INSERT INTO dedup_index VALUES(?,?,?,?,?,?)",
                     ((mid, scope, kind, _fingerprint(title), _fingerprint(body), NORM_VER)
                      for mid, scope, kind, title, body in rows))


def dedup_differences(conn):
    rows = conn.execute("""SELECT m.scope,m.kind,v.title,v.body,d.scope,d.kind,d.title_fp,d.body_fp,d.norm_ver
        FROM memory m JOIN current_version v USING(mid) LEFT JOIN dedup_index d USING(mid)""")
    return sum((scope, kind, _fingerprint(title), _fingerprint(body), NORM_VER) != tuple(index)
               for scope, kind, title, body, *index in rows)


def _features(text):
    normalized, numbers = _duplicate_key(text)
    pairs = {normalized[i:i + 2] for i in range(len(normalized) - 1)}
    return normalized, pairs, numbers


def _similarity(left, right):
    # Dice 系数。编号、版本号等不同的模板文本不能仅凭其他部分相同判重。
    a, x, numbers = left
    b, y, other_numbers = right
    if numbers != other_numbers:
        return 0.0
    if a == b:
        return 1.0 if a else 0.0
    if not x or not y:
        return 0.0
    return 2 * len(x & y) / (len(x) + len(y))


def find_near_duplicates(conn, scope, kind, title, body, *, limit=5, reference_time=None):
    if kind not in ("fact", "pitfall"):
        return []
    if type(limit) is not int or not 1 <= limit <= 100:
        invalid("limit 必须是 1..100 的整数")
    title = line(title, "title", 512)
    body = validate_body(body)
    clock = now() if reference_time is None else expiration(reference_time)
    if not clock:
        invalid("评测参考时间不能为空")
    title_key, body_key = _features(title), _features(body)
    # 短正文须有信息量足够的标题，且只接受归一化后相同的正文。
    short = len(body_key[1]) < 4
    if short and (not body_key[0] or len(title_key[1]) < 4):
        return []
    sample = normalize("NFKC", title + "\n" + body[:512])
    terms, _, identifiers, _ = _queries(sample)
    phrases = dict.fromkeys(s[:48] for s in sample.casefold().split() if len(s) >= 3)
    tri = " OR ".join(_quote(s) for s in list(phrases)[:_MAX_TERMS])
    filters, params = _filters(line(scope, "scope"), False, [kind], [], clock)
    scores = _ranked(conn, filters, params, "rrf", terms, tri, identifiers, limit, clock)
    # FTS 候选有上限。另走指纹索引找旧模板，哈希相同仍须核对原文。
    added = 0
    for vid, candidate, candidate_body in conn.execute(f"""
            SELECT v.vid,v.title,v.body FROM dedup_index d INDEXED BY dedup_title
            CROSS JOIN memory m USING(mid) CROSS JOIN current_version v USING(mid)
            WHERE d.scope=? AND d.kind=? AND d.title_fp=? AND d.body_fp=? AND d.norm_ver=?
              AND {filters} ORDER BY v.vid DESC""",
            (scope.strip(), kind, _fingerprint(title), _fingerprint(body), NORM_VER, *params)):
        if vid in scores or _duplicate_key(candidate) != (title_key[0], title_key[2]):
            continue
        if _duplicate_key(candidate_body) == (body_key[0], body_key[2]):
            scores[vid] = 1.0
            added += 1
            if added >= limit:
                break
    matches = []
    for row in _items(conn, scores, {}):
        row_title_key = _features(row["title"])
        title_score = _similarity(title_key, row_title_key)
        if title_score < (0.85 if short else 0.65):
            continue
        row_body_key = _features(row["body"])
        if short and body_key != row_body_key:
            continue
        body_score = 1.0 if short else _similarity(body_key, row_body_key)
        score = 0.35 * title_score + 0.65 * body_score
        if body_score >= 0.80 and score >= 0.86:
            item = {key: row[key] for key in ("mid", "vid", "vuid", "rev", "kind", "title",
                                               "tags", "created_at")}
            # 重复短语可能有相同的二元组集合。完全一致的记录始终排在近似项之前。
            exact = title_key == row_title_key and body_key == row_body_key
            rank = (exact, round(score, 6), row["vid"])
            matches.append((rank, dict(item, snippet=row["body"][:200], score=rank[1])))
    return [item for _, item in sorted(matches, reverse=True)[:limit]]


def browse(conn, *, scope=None, query="", kinds=None, actor=None, status=None, limit=50,
           include_expired=False, include_archived=False, include_archived_scopes: bool | None = None,
           archived_scopes=(), reference_time=None):
    """在同一读快照中排序和计数，只为当前页读取完整正文。"""
    if type(limit) is not int or not 1 <= limit <= 100:
        invalid("limit 必须是 1..100 的整数")
    if type(include_expired) is not bool:
        invalid("include_expired 必须是布尔值")
    if type(include_archived) is not bool:
        invalid("include_archived 必须是布尔值")
    if include_archived_scopes is not None and type(include_archived_scopes) is not bool:
        invalid("include_archived_scopes 必须是布尔值")
    if kinds is not None and (not isinstance(kinds, list) or len(kinds) > len(KINDS)
                              or any(k not in KINDS for k in kinds)):
        invalid("kinds 必须是有效的类型列表")
    query = validated_query(query)
    clock = now() if reference_time is None else expiration(reference_time)
    if not clock:
        invalid("评测参考时间不能为空")

    if include_archived_scopes is None:
        include_archived_scopes = bool(query) or scope is not None
    # 两路 FTS 和无词分页共用同一个谓词，不按项目数量展开 SQL 参数。
    where = ["m.scope NOT IN (SELECT value FROM json_each(?))"]
    params = ["[]" if include_archived_scopes else json.dumps(list(archived_scopes))]
    if status is not None:
        if status not in ("active", "with_expired", "archived", "recent_7d", "recent_activity"):
            invalid("未知的浏览状态")
        include_archived = status in ("archived", "recent_activity")
        include_expired = status in ("with_expired", "archived", "recent_activity")
    if status == "archived":
        where.append("m.archived_at IS NOT NULL")
    elif not include_archived:
        where.append("m.archived_at IS NULL")
    order = "m.pinned DESC, v.created_at DESC, v.vid DESC"
    if status in ("recent_7d", "recent_activity"):
        cutoff = expiration((datetime.fromisoformat(clock) - timedelta(days=7)).isoformat())
        if status == "recent_activity":
            where.append("(v.created_at >= ? OR coalesce(m.meta_updated_at, '') >= ?)")
            params.extend((cutoff, cutoff))
            order = "max(v.created_at, coalesce(m.meta_updated_at, '')) DESC, v.vid DESC"
        else:
            where.append("v.created_at >= ?")
            params.append(cutoff)
    if actor is not None:
        where.append("v.actor=?")
        params.append(line(actor, "actor"))
    if not include_expired:
        where.append("(v.expires_at IS NULL OR v.expires_at > ?)")
        params.append(clock)
    if scope is not None:
        where.append("m.scope=?")
        params.append(line(scope, "scope"))
    if kinds:
        where.append("m.kind IN (" + ",".join("?" for _ in kinds) + ")")
        params.extend(kinds)
    # 近期整理只用全文检索筛选，分页前统一按活动时间排序。
    if query and status == "recent_activity":
        terms, tri, _, _ = _queries(query)
        routes = []
        for table, match in (("fts_terms", terms), ("fts_tri", tri)):
            if match:
                routes.append(f"SELECT rowid FROM {table} WHERE {table} MATCH ?")
                params.append(match)
        where.append("v.vid IN (" + " UNION ".join(routes) + ")")
    filters = " AND ".join(where)
    if query and status != "recent_activity":
        terms, tri, identifiers, _ = _queries(query)
        scores = _ranked(conn, filters, params, "rrf", terms, tri, identifiers, None, clock)
        total = len(scores)
        top = sorted(scores, key=lambda vid: (scores[vid], vid), reverse=True)[:limit]
    else:
        rows = conn.execute(f"""
            SELECT v.vid, count(*) OVER () FROM current_version v JOIN memory m USING(mid)
            WHERE {filters} ORDER BY {order} LIMIT ?
        """, (*params, limit)).fetchall()
        total = rows[0][1] if rows else 0
        top = [row[0] for row in rows]

    items = []
    for row in conn.execute("""
        SELECT m.mid, v.vid, v.rev, m.scope, m.kind, m.slot, v.title, v.body, v.tags_json,
               v.importance, v.actor, v.reason, v.created_at, v.expires_at,
               v.vuid, v.parent_vuid, v.origin_device, m.archived_at, m.visibility, m.pinned,
               m.meta_updated_at, m.meta_device, m.constraint_level, m.state, v.review_after, v.evidence_json
        FROM json_each(?) page JOIN version v ON v.vid=page.value JOIN memory m ON m.mid=v.mid
        ORDER BY page.key
    """, (json.dumps(top),)):
        item = dict(row)
        item["meta_revision"] = meta_revision(row)
        item["evidence"] = json.loads(item.pop("evidence_json"))
        item["scope_archived"] = item["scope"] in archived_scopes
        item["tags"] = json.loads(item.pop("tags_json"))
        items.append(item)
    return {"items": items, "total_matched": total}


def _path_hit(tags, query):
    target = fold_text(query).replace("\\", "/")
    for tag in tags:
        if tag.lower().startswith("path:"):
            path = fold_text(tag[5:]).replace("\\", "/").strip("/")
            if path and path in target:
                return True
    return False


def _rank_groups(conn, scores, successors, query, clock, limit, variant, mode):
    """分组前只取排序字段，避免把 FTS 全部候选的正文和证据读入内存。"""
    groups = dict(constraint=[], related=[], handoff=[], review=[])
    reasons = {}
    for r in conn.execute(f"""SELECT v.vid,v.tags_json,v.review_after,m.kind,m.constraint_level,m.mid,
                {_VETO} AS veto,m.pinned,m.state,
                v.importance,coalesce(u.recall_count,0) AS hits
            FROM json_each(?) ids JOIN version v ON v.vid=ids.value JOIN memory m USING(mid)
            LEFT JOIN memory_usage u USING(mid)""", (compact(list(scores)),)):
        vid, level = r["vid"], r["constraint_level"]
        due = bool(r["review_after"] and r["review_after"] <= clock)
        path = bool(query and _path_hit(json.loads(r["tags_json"]), query))
        if vid in successors:
            group, reason = "related", "历史命中"
        elif r["veto"]:
            group, reason = "constraint", "已否决，禁止采用"
        elif r["state"] == "considering" and due and (level != "none" or r["pinned"]):
            group, reason = "review", REVIEW_NOTICE
        elif r["state"] not in ("active", "implemented"):
            group, reason = "related", "历史状态"
        elif level != "none" or r["pinned"]:
            group, reason = "constraint", "红线" if level == "redline" else "核心约束"
        elif r["kind"] == "handoff":
            group, reason = "handoff", "续作交接" if mode == "resume" else "交接"
        elif due:
            group, reason = "review", "到期复查"
        else:
            group, reason = "related", "全文命中" if query else "活跃记忆"
        if group == "constraint":
            # 静态前缀与当次查询、热度、各机 vid 无关。
            scores[vid] = r["importance"]
            order = (level == "redline", scores[vid], r["mid"])
        else:
            if variant == "weighted":
                if path and r["state"] != "considering":
                    scores[vid] *= 1.6
                    reason = "路径命中"
                if due and level != "redline":
                    scores[vid] *= 0.85
                if len(scores) > 1 and r["hits"] and vid not in successors:
                    scores[vid] *= 1 + min(20, r["hits"]) / 100
            order = (scores[vid], vid)
        reasons[vid] = (reason, due)
        groups[group].append((order, vid))
    for key, candidates in groups.items():
        groups[key] = [vid for _, vid in sorted(candidates, reverse=True)]
    return select_groups(groups, limit), reasons


def validated_query(query):
    if not isinstance(query, str) or len(query) > 512 or "\0" in query:
        invalid("query 最长 512 字且不能含有 NUL")
    return normalize("NFKC", query).strip()


def recall(conn, scope, query="", *, include_global=False, kinds=None, tags=None,
           include_superseded=False, limit=10, token_budget=4096, budget_mode="utf8_bytes",
           variant="weighted", reference_time=None, extra_meta=None, archived_scopes=(),
           mode="normal", detail="full", exclude_vuids=(), tombstones=None, partial_full=None):
    scope = line(scope, "scope")
    validate_budget(token_budget, budget_mode)
    if mode not in ("normal", "resume", "independent") or detail not in ("full", "summary"):
        invalid("无效的召回模式或详情级别")
    if type(limit) is not int or not 1 <= limit <= 100:
        invalid("limit 必须是 1..100 的整数")
    if type(include_superseded) is not bool or type(include_global) is not bool:
        invalid("include_global 与 include_superseded 必须是布尔值")
    if kinds is not None and (not isinstance(kinds, list) or len(kinds) > len(KINDS)
                              or any(k not in KINDS for k in kinds)):
        invalid("kinds 必须是有效的类型列表")
    if variant not in ("unicode61", "trigram", "rrf", "weighted"):
        invalid("未知的检索方式")
    query = validated_query(query)
    clock = now() if reference_time is None else expiration(reference_time)
    if not clock:
        invalid("评测参考时间不能为空")
    if mode == "independent":
        include_superseded = False
        policy = INDEPENDENT_SQL
    else:
        policy = "1" if include_superseded else LOCAL_RECALL_SQL
    filters, params = _filters(scope, include_global, kinds, validate_tags(tags), clock, policy,
                               tombstone_sql(conn, tombstones))
    if exclude_vuids:
        filters += " AND v.vuid NOT IN (SELECT value FROM json_each(?))"
        params.append(compact(exclude_vuids))
    successors = {}
    if query:
        terms, tri, identifiers, needles = _queries(query)
        scores = _ranked(conn, filters, params, variant, terms, tri, identifiers, limit, clock)
    else:
        needles = []
        scores = {}
    # 空查询和续作分池取候选，避免大量置顶或交接占满主检索窗口。
    pools = []
    if not query:
        pools.append("m.kind<>'handoff' AND (v.review_after IS NULL OR v.review_after>?)")
    if not query or mode == "resume":
        pools.extend(["m.kind='handoff'", "m.kind<>'handoff' AND v.review_after<=?"])
    for pool in pools:
        bounds = (clock,) if "?" in pool else ()
        for vid, score in conn.execute(f"""
                SELECT v.vid, {_WEIGHT_SQL} AS score FROM memory m JOIN current_version v USING(mid)
                LEFT JOIN memory_usage u USING(mid)
                WHERE m.constraint_level='none' AND m.pinned=0 AND {filters} AND {pool}
                ORDER BY score * (1 + min(20, coalesce(u.recall_count,0)) / 100.0) DESC, v.vid DESC LIMIT ?
                """, (clock, *params, *bounds, limit)):
            scores.setdefault(vid, score / 100 if query else score)
    if include_superseded:
        # SQLite 内置 lower 仅处理 ASCII。与当前版 trigram 统一使用 NFKC 和 casefold。
        conn.create_function("memhub_fold", 1, fold_text, deterministic=True)
        target = query.casefold()
        history = conn.execute(f"""
            SELECT v.vid, n.vid, {_WEIGHT_SQL} * 0.05 / 61.0 AS score
            FROM version n JOIN version v ON v.vid=n.supersedes JOIN memory m ON m.mid=v.mid
            WHERE {filters} AND (instr(memhub_fold(v.title), ?) > 0
                OR instr(memhub_fold(v.body), ?) > 0
                OR EXISTS (SELECT 1 FROM json_each(v.tags_json) WHERE instr(memhub_fold(value),?) > 0))
            ORDER BY score DESC, v.vid DESC LIMIT ?
        """, (clock, *params, target, target, target, limit))
        for vid, successor, score in history:
            successors[vid] = successor
            scores[vid] = score
    # 红线不依赖全文命中，仍须遵守作用域覆盖、标签、类型和过期规则。历史版本不置顶。
    # 先仅凭 memory 列缩小候选，避免每次无关查询都为全项目读取版本和证据。
    # 非置顶的旧否决决定还须通过 LOCAL_SQL 中的修订来源检查。
    if mode == "independent":
        constraint = "m.constraint_level='redline'"
    elif include_superseded:
        constraint = _GUARD
    else:
        constraint = f"({_GUARD} OR (m.kind='decision' AND m.state='rejected'))"
    pinned = {r[0] for r in conn.execute(f"""
        SELECT v.vid FROM memory m JOIN current_version v USING(mid)
        WHERE {constraint} AND {filters}
        ORDER BY (m.state='considering'),m.constraint_level DESC, v.importance DESC, m.mid DESC LIMIT ?
    """, (*params, limit))}
    for vid in pinned:
        scores.setdefault(vid, 0.0)
    selection, reasons = _rank_groups(conn, scores, successors, query, clock, limit, variant, mode)
    chosen = {vid: scores[vid] for _, vid in selection}
    items = {r["vid"]: r for r in _items(conn, chosen, successors)}
    rows = []
    for group, vid in selection:
        row = items[vid]
        row["recall_reason"], row["review_due"] = reasons[vid]
        row["freshness"] = "review_due" if row["review_due"] else "unchecked" if row["evidence"] else "current"
        if detail == "summary":
            start = max(0, _center(row["body"], needles) - 80)
            row["body"] = row["body"][start:start + 160]
            row["evidence_count"] = len(row.pop("evidence"))
            for key in ("origin_device", "parent_vuid", "archived_at", "superseded_by_vid"):
                row.pop(key)
        if row["scope"] in archived_scopes:
            row["scope_archived"] = True
        rows.append(row)
    if any(group == "constraint" for group, _ in selection):
        extra_meta = dict(extra_meta or {}, pinned_heading=PINNED_HEADING)
    return pack(rows, needles, token_budget, budget_mode, extra_meta, groups=[k for k, _ in selection],
                partial_full=partial_full)
