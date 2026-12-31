"""双 FTS5 只覆盖最新版本。历史召回显式走单独的版本表路径。"""

from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
from unicodedata import category, normalize

from .budget import HAN, _center, fold_text, pack, select_groups, validate_budget
from .models import KINDS, compact, expiration, invalid, line, meta_revision, now, validate_body, validate_tags

PINNED_HEADING = "⚠️ 已排除方案与硬红线"
# 兼容用户亲自修订并注明理由的否决决定，仅在本机作为负向约束展示。
_GUARD = "(m.pinned=1 OR m.constraint_level IN ('core','redline'))"
_VETO = f"""(m.state='rejected' AND ({_GUARD} OR
    (m.kind='decision' AND v.supersedes IS NOT NULL AND v.actor IN ('user','human') AND trim(v.reason)<>'')))"""
_CURRENT_STATE = "m.state IN ('active','implemented')"
_MACHINE_SLOTS = ("steward.", "draft.", "inference.", "dreaming.")
_PERSONAL_SLOTS = ("user_card", "prompt.", "profile.")

# Unicode 15.0 离线按 NFKC 后 casefold 分组，仅保留能构成上述命名空间的单字符映射。
_SLOT_FORMS = {
    # 句点只在前缀末尾出现，展开为多个点的字符也满足命名空间边界。
    ".": ".․﹒．‥…︙︰",
    "a": "AaªᴬᵃₐⒶⓐＡａ𝐀𝐚𝐴𝑎𝑨𝒂𝒜𝒶𝓐𝓪𝔄𝔞𝔸𝕒𝕬𝖆𝖠𝖺𝗔𝗮𝘈𝘢𝘼𝙖𝙰𝚊🄰",
    "c": "CcᶜℂℭⅭⅽⒸⓒꟲＣｃ𝐂𝐜𝐶𝑐𝑪𝒄𝒞𝒸𝓒𝓬𝔠𝕔𝕮𝖈𝖢𝖼𝗖𝗰𝘊𝘤𝘾𝙘𝙲𝚌🄫🄲",
    "d": "DdᴰᵈⅅⅆⅮⅾⒹⓓＤｄ𝐃𝐝𝐷𝑑𝑫𝒅𝒟𝒹𝓓𝓭𝔇𝔡𝔻𝕕𝕯𝖉𝖣𝖽𝗗𝗱𝘋𝘥𝘿𝙙𝙳𝚍🄳",
    "e": "EeᴱᵉₑℯℰⅇⒺⓔＥｅ𝐄𝐞𝐸𝑒𝑬𝒆𝓔𝓮𝔈𝔢𝔼𝕖𝕰𝖊𝖤𝖾𝗘𝗲𝘌𝘦𝙀𝙚𝙴𝚎🄴",
    "f": "FfᶠℱⒻⓕꟳＦｆ𝐅𝐟𝐹𝑓𝑭𝒇𝒻𝓕𝓯𝔉𝔣𝔽𝕗𝕱𝖋𝖥𝖿𝗙𝗳𝘍𝘧𝙁𝙛𝙵𝚏🄵",
    "g": "GgᴳᵍℊⒼⓖＧｇ𝐆𝐠𝐺𝑔𝑮𝒈𝒢𝓖𝓰𝔊𝔤𝔾𝕘𝕲𝖌𝖦𝗀𝗚𝗴𝘎𝘨𝙂𝙜𝙶𝚐🄶",
    "i": "IiᴵᵢⁱℐℑℹⅈⅠⅰⒾⓘＩｉ𝐈𝐢𝐼𝑖𝑰𝒊𝒾𝓘𝓲𝔦𝕀𝕚𝕴𝖎𝖨𝗂𝗜𝗶𝘐𝘪𝙄𝙞𝙸𝚒🄸",
    "l": "LlˡᴸₗℒℓⅬⅼⓁⓛＬｌ𝐋𝐥𝐿𝑙𝑳𝒍𝓁𝓛𝓵𝔏𝔩𝕃𝕝𝕷𝖑𝖫𝗅𝗟𝗹𝘓𝘭𝙇𝙡𝙻𝚕🄻",
    "m": "MmᴹᵐₘℳⅯⅿⓂⓜＭｍ𝐌𝐦𝑀𝑚𝑴𝒎𝓂𝓜𝓶𝔐𝔪𝕄𝕞𝕸𝖒𝖬𝗆𝗠𝗺𝘔𝘮𝙈𝙢𝙼𝚖🄼",
    "n": "NnᴺⁿₙℕⓃⓝＮｎ𝐍𝐧𝑁𝑛𝑵𝒏𝒩𝓃𝓝𝓷𝔑𝔫𝕟𝕹𝖓𝖭𝗇𝗡𝗻𝘕𝘯𝙉𝙣𝙽𝚗🄽",
    "o": "OoºᴼᵒₒℴⓄⓞＯｏ𝐎𝐨𝑂𝑜𝑶𝒐𝒪𝓞𝓸𝔒𝔬𝕆𝕠𝕺𝖔𝖮𝗈𝗢𝗼𝘖𝘰𝙊𝙤𝙾𝚘🄾",
    "p": "PpᴾᵖₚℙⓅⓟＰｐ𝐏𝐩𝑃𝑝𝑷𝒑𝒫𝓅𝓟𝓹𝔓𝔭𝕡𝕻𝖕𝖯𝗉𝗣𝗽𝘗𝘱𝙋𝙥𝙿𝚙🄿",
    "r": "RrʳᴿᵣℛℜℝⓇⓡＲｒ𝐑𝐫𝑅𝑟𝑹𝒓𝓇𝓡𝓻𝔯𝕣𝕽𝖗𝖱𝗋𝗥𝗿𝘙𝘳𝙍𝙧𝚁𝚛🄬🅁",
    "s": "SsſˢₛⓈⓢＳｓ𝐒𝐬𝑆𝑠𝑺𝒔𝒮𝓈𝓢𝓼𝔖𝔰𝕊𝕤𝕾𝖘𝖲𝗌𝗦𝘀𝘚𝘴𝙎𝙨𝚂𝚜🅂",
    "t": "TtᵀᵗₜⓉⓣＴｔ𝐓𝐭𝑇𝑡𝑻𝒕𝒯𝓉𝓣𝓽𝔗𝔱𝕋𝕥𝕿𝖙𝖳𝗍𝗧𝘁𝘛𝘵𝙏𝙩𝚃𝚝🅃",
    "u": "UuᵁᵘᵤⓊⓤＵｕ𝐔𝐮𝑈𝑢𝑼𝒖𝒰𝓊𝓤𝓾𝔘𝔲𝕌𝕦𝖀𝖚𝖴𝗎𝗨𝘂𝘜𝘶𝙐𝙪𝚄𝚞🅄",
    "w": "WwʷᵂⓌⓦＷｗ𝐖𝐰𝑊𝑤𝑾𝒘𝒲𝓌𝓦𝔀𝔚𝔴𝕎𝕨𝖂𝖜𝖶𝗐𝗪𝘄𝘞𝘸𝙒𝙬𝚆𝚠🅆",
    "_": "_︳︴﹍﹎﹏＿",
    "nf": "㎋",
    "in": "㏌",
    "pr": "㏚",
    "fi": "ﬁ",
    "st": "ﬅﬆ",
}


def _slot_patterns(name):
    if not name:
        yield ""
        return
    # 兼容字符最多展开为这里的两个字母，例如 ﬁ → fi、㎋ → nf。
    for size in range(1, min(len(name), 2) + 1):
        forms = _SLOT_FORMS.get(name[:size])
        if forms:
            for tail in _slot_patterns(name[size:]):
                yield f"[{forms}]{tail}"


def _exclude_slots(names):
    """共享谓词只使用 SQLite 原生 GLOB，普通连接也能排除兼容拼写。"""
    clauses = []
    for name in names:
        suffix = "*" if name.endswith(".") else ""
        for pattern in _slot_patterns(name):
            clauses.append(f"m.slot NOT GLOB '{pattern}{suffix}'")
    return "(m.slot IS NULL OR (" + " AND ".join(clauses) + "))"


# 管家也会对既有事实做复查、纠错和回滚。普通模式保留此类修订，冷审从严排除。
_SOURCE = f"""{_exclude_slots(_MACHINE_SLOTS)}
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
    AND {_exclude_slots(_PERSONAL_SLOTS)}
    AND (m.constraint_level='redline' OR
         (m.kind='fact' AND m.constraint_level='none' AND m.pinned=0))"""
_CHINESE = re.compile(f"[{HAN}]+")
_WORD = re.compile(r"[a-zA-Z0-9]+(?:[._/-][a-zA-Z0-9]+)*(?:\+\+|#)?")
# 独立于 v5 索引分词，保留命名空间和连续分隔符的种类、顺序及数量。
_ENTITY = re.compile(r"[a-zA-Z0-9]+(?:(?:[._/-]+|:{2,})[a-zA-Z0-9]+)*(?:\+\+|#)?")
_PART = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_MAX_TERMS = 48
_QUESTION = re.compile(r"^(?:(?:请问|请教|如何|怎样|怎么)[\s,:]*)+")
_COMPARISON = re.compile(r"(?<![a-z0-9_.])(?:[a-z0-9_.]+[ \t]*)?(?:[<>!=]=?|[≤≥≠])[ \t]*[+-]?\d+(?:\.\d+)*")
_NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)*")
_NEGATION = re.compile(
    r"禁止|严禁|拒绝|禁用|不可|不能|不得|不|未|无|没|勿|否决"
    r"|(?<![a-z0-9_])(?:not|never|no|without|cannot|deny|disabled)(?![a-z0-9_])|n't(?![a-z])"
)
_ABBREVIATION = re.compile(r"[A-Z]{2,4}")
_FTS_OPERATORS = {"AND", "OR", "NOT", "NEAR"}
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


def tombstone_sql(conn, tombstones, *, clock=None):
    if tombstones is None:
        return "1"
    from .lineage import retracted_descendants
    blocked = retracted_descendants(conn, tombstones, clock=clock)
    if not tombstones and not blocked:
        return "1"

    def blocks_memory(mid, slot, vuid, title, body, evidence):
        return mid in blocked or tombstones.blocks_memory(mid, slot, vuid, title, body, evidence)

    conn.create_function("memhub_tombstoned", 6, blocks_memory if blocked else tombstones.blocks_memory,
                         deterministic=True)
    return "NOT memhub_tombstoned(m.mid,m.slot,v.vuid,v.title,v.body,v.evidence_json)"


def active_sql(allowed):
    """当前可生效的内容。调用方绑定参考时钟并按入口追加范围与共享权限。"""
    return f"""m.archived_at IS NULL AND (v.expires_at IS NULL OR v.expires_at>?)
               AND {OUTBOUND_SQL} AND {allowed}"""


def project_override(allowed, override, project="?", clock="?"):
    """只有当前接收方可用的同类项目项才有覆盖权。硬约束例外须由用户明确设置。"""
    return f"""
        (m.scope <> 'global' OR m.slot IS NULL OR NOT EXISTS (
            SELECT 1 FROM (
                SELECT m.kind,m.slot,m.constraint_level,v.actor FROM memory m JOIN current_version v USING(mid)
                WHERE m.scope={project} AND m.archived_at IS NULL
                  AND (v.expires_at IS NULL OR v.expires_at > {clock}) AND {override} AND {allowed}
            ) p WHERE p.kind=m.kind AND p.slot=m.slot
            AND (m.constraint_level<>'redline' OR
                 (p.constraint_level='redline' AND p.actor IN ('user','human')))))"""


def _filters(conn, scope, include_global, kinds, tags, clock, policy="1", allowed="1"):
    if policy in (LOCAL_RECALL_SQL, INDEPENDENT_SQL):
        # 查询入口额外覆盖 NFKC 可折叠的其他字符（如圈字、连字），与槽位匹配同口径。
        reserved = _MACHINE_SLOTS + (_PERSONAL_SLOTS if policy == INDEPENDENT_SQL else ())

        def slot_allowed(value):
            slot = fold_text(value)
            return not any(slot.startswith(name) if name.endswith(".") else slot == name for name in reserved)

        conn.create_function("memhub_slot_allowed", 1, slot_allowed, deterministic=True)
        allowed += " AND CASE WHEN m.slot GLOB '*[^ -~]*' THEN memhub_slot_allowed(m.slot) ELSE 1 END"
    where = ["m.archived_at IS NULL", "(v.expires_at IS NULL OR v.expires_at > ?)", policy, allowed]
    params = [clock]
    if policy == LOCAL_RECALL_SQL:
        params.append(clock)
    if scope != "global" and include_global:
        # 仅生效且来源有效的项目条目有覆盖权。提示、否决和历史可见性均不扩大覆盖权。
        override = INDEPENDENT_SQL if policy == INDEPENDENT_SQL else OUTBOUND_SQL
        where.extend(["m.scope IN (?, 'global')", project_override(allowed, override)])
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


def _route(conn, filters, params, table, match, limit):
    bm25 = "bm25(fts_terms, 1.0, 0.5, 3.0)" if table == "fts_terms" else "bm25(fts_tri)"
    return conn.execute(f"""
        SELECT v.vid FROM {table} JOIN current_version v ON v.vid={table}.rowid
        JOIN memory m ON m.mid=v.mid WHERE {table} MATCH ? AND {filters}
        ORDER BY {bm25}, v.vuid LIMIT ?
    """, (match, *params, limit))


def _ranked(conn, filters, params, variant, terms, tri, identifiers, limit, clock):
    scores = defaultdict(float)
    # 在获取候选名次之前应用可见性过滤。两路从 1 开始计名次。
    routes = (("unicode61", "fts_terms", terms, 1.0), ("trigram", "fts_tri", tri, 0.8))
    for name, table, match, weight in routes:
        if not match or variant not in (name, "rrf", "weighted"):
            continue
        # 浏览需要两路完整的并集计数，召回仍只取有限候选。
        hits = _route(conn, filters, params, table, match, -1 if limit is None else max(200, limit * 4))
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


def _slot_hits(conn, filters, params, query):
    # 只在符合资格的槽位之间消歧。第九条用于探测溢出，禁止先截断再推断唯一性。
    # 显式给出中间列 kind，使 v5 的 (scope,kind,slot) 部分索引能按完整键查找。
    kinds = ",".join("?" for _ in KINDS)
    exact = [vid for vid, in conn.execute(f"""
        SELECT v.vid FROM memory m JOIN current_version v USING(mid)
        WHERE m.kind IN ({kinds}) AND m.slot=? AND {filters}
        ORDER BY v.vuid LIMIT 8
    """, (*KINDS, query, *params))]
    if exact:
        return exact, 1.5
    if _CHINESE.fullmatch(query):
        return [], 0
    conn.create_function("memhub_fold", 1, fold_text, deterministic=True)
    rows = conn.execute(f"""
        SELECT v.vid,m.slot FROM memory m JOIN current_version v USING(mid)
        WHERE m.slot IS NOT NULL AND (m.slot=? COLLATE NOCASE OR
              (m.slot GLOB '*[^ -~]*' AND memhub_fold(m.slot)=?)) AND {filters}
        ORDER BY v.vuid LIMIT 9
    """, (query.casefold(), query.casefold(), *params)).fetchall()
    if len(rows) > 8 or len({slot for _, slot in rows}) > 1:
        return None, 0
    return [vid for vid, _ in rows], 0.95


def _prefix_hits(conn, filters, params, prefix):
    match = f"terms:{_quote(prefix)}*"
    ids = [vid for vid, in _route(conn, filters, params, "fts_terms", match, 9)]
    if not ids or len(ids) > 8:
        return {}
    # 拆出的片段不算完整补全。一条记录也可能同时包含 GPU 和 GPS。
    completions = defaultdict(set)
    for vid, raw in conn.execute("""SELECT rowid,raw FROM fts_tri
            WHERE rowid IN (SELECT value FROM json_each(?))""", (compact(ids),)):
        for word in _ENTITY.findall(raw):
            if word.startswith(prefix) and len(word) > len(prefix):
                completions[word].add(vid)
    if len(completions) != 1:
        return {}
    matched = next(iter(completions.values()))
    return {vid: 0.45 / (60 + rank) for rank, vid in enumerate(ids, 1) if vid in matched}


def _required_words(query):
    words = _ENTITY.findall(query)[:_MAX_TERMS]
    mixed = _CHINESE.search(query)
    required, technical = set(), set()
    for word in words:
        # 句中的冠词和代词不要求逐字出现。独立单字母和比较式中的变量仍有边界。
        if word in ("a", "A", "I", "i") and len(words) > 1 and not re.search(
                rf"(?<![a-zA-Z0-9_]){word}\s*[<>=!≤≥≠]", query):
            continue
        if not word.isalnum() or (len(word) == 1 and word.isalpha()) or word in _FTS_OPERATORS:
            required.add(word.casefold())
        elif mixed and (len(words) == 1 or word.isupper()):
            technical.add(word.casefold())
    return required, technical


def _comparisons(text):
    return {re.sub(r"[ \t]", "", s) for s in _COMPARISON.findall(text)}


def _matches_numbers(text, numbers, comparisons):
    return ((not numbers or numbers.issubset(_NUMBER.findall(text)))
            and (not comparisons or comparisons <= _comparisons(text)))


def _chinese_core(query):
    # 仅调整复核窗口，原始 FTS、结构和否定条件不删词。
    start, end = 0, len(query)
    while start < end and (query[start].isspace() or category(query[start]).startswith("P")):
        start += 1
    while end > start and (query[end - 1].isspace() or category(query[end - 1]).startswith("P")):
        end -= 1
    text = query[start:end]
    core = _QUESTION.sub("", text).strip()
    if not _CHINESE.fullmatch(core):
        return ""
    # “如何处理超时问题”保留“处理”和“超时”两段，避免“问题”给无关回答加分。
    if core != text and len(core) >= 6 and core.endswith("问题"):
        core = core[:-2]
    return core


def _retrieve(conn, filters, params, query, limit, clock, variant="weighted"):
    """在 v5 两路原始投影上复核有限候选。消融、浏览和查重仍可单独取词法名次。"""
    terms, tri, identifiers, needles = _queries(query.replace("\\", "/"))
    if variant != "weighted":
        return _ranked(conn, filters, params, variant, terms, tri, identifiers, limit, clock), {}, needles

    slots, slot_weight = _slot_hits(conn, filters, params, query)
    if slots is None:
        return {}, {}, needles
    query = query.replace("\\", "/")
    folded = query.casefold()
    # 保留单个英文词和驼峰标识符的原评分尺度。句子与结构短语不乘通用权重。
    single = query.isascii() and query.isalnum()
    scores = _ranked(conn, filters, params, "weighted" if single else "rrf",
                     terms, tri, identifiers, limit, clock)
    words = _ENTITY.findall(query)[:_MAX_TERMS]
    required, technical = _required_words(query)
    variants = {form for w in words if w.endswith(("#", "++")) and len(w) <= 128
                for form in (w.lower(), w.upper()) if form != w}
    if variants:
        match = " OR ".join('identifiers:"x' + w.encode("ascii").hex() + '"'
                            for w in sorted(variants)[:_MAX_TERMS])
        for rank, (vid,) in enumerate(_route(conn, filters, params, "fts_terms", match, 32), 1):
            scores[vid] = max(scores[vid], 0.9 / (60 + rank))

    levels = {}
    short = _CHINESE.fullmatch(query) and len(query) <= 2
    prefix = _ABBREVIATION.fullmatch(query) and query not in _FTS_OPERATORS
    phrase = _chinese_core(query)
    pairs = set()
    if 3 <= len(phrase) <= 8:
        pairs = {phrase[i:i + 2] for i in range(len(phrase) - 1)}
    comparisons = _comparisons(folded)
    numbers = set(_NUMBER.findall(folded))
    negations = set(_NEGATION.findall(folded))
    if short and scores:
        rows = conn.execute(f"""SELECT v.vid, 1 + 0.045 * pow(2,
                -max(0, julianday(?) - julianday(v.created_at)) / ({_HALF_SQL}))
                + 0.008 * (v.importance - 0.5)
            FROM json_each(?) ids JOIN version v ON v.vid=ids.value JOIN memory m USING(mid)
        """, (clock, compact(list(scores))))
        for vid, factor in rows:
            scores[vid] *= factor
            levels[vid] = 1
    elif scores:
        # trigram 已折叠大小写，terms 还包含拼接词。只对混排候选按原拼写拆驼峰。
        source = """(SELECT title || char(10) || body || char(10) || tags_json
                     FROM version WHERE vid=fts_tri.rowid)""" if technical else "NULL"
        for vid, raw, original in conn.execute(f"""SELECT rowid,raw,{source} FROM fts_tri
                WHERE rowid IN (SELECT value FROM json_each(?))""", (compact(list(scores)),)):
            raw = raw.replace("\\", "/")
            if required or technical or prefix or single:
                tokens = set(_ENTITY.findall(raw))
                missing = technical - tokens
                if (not required <= tokens or (prefix and folded not in tokens)
                        or (missing and not missing.issubset(
                            part.lower() for part in _PART.findall(normalize("NFKC", original))))):
                    del scores[vid]
                    continue
                if folded in tokens:
                    levels[vid] = 2
            if (not _matches_numbers(raw, numbers, comparisons)
                    or (negations and not negations.issubset(_NEGATION.findall(raw)))
                    or (0 < len(phrase) <= 2 and phrase not in raw)
                    or (pairs and sum(pair in raw for pair in pairs) * 2 < len(pairs)
                        and not (phrase[:2] in raw and phrase[-2:] in raw))):
                del scores[vid]
                continue
            if not single and folded in raw:
                levels.setdefault(vid, 1)
    for rank, vid in enumerate(slots, 1):
        scores[vid] += slot_weight / (60 + rank)
        levels[vid] = 3
    if prefix and not scores:
        scores = _prefix_hits(conn, filters, params, folded)
    return scores, levels, needles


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


def _normalized_content(text):
    return "".join(c for c in text if c.isalnum() or c in "+#")


def _fingerprint(text):
    # v5 快照和迁移校验使用已发布的 norm_ver=1 投影。指纹只找候选，不能证明等价。
    text = fold_text(text)
    key = _normalized_content(text), re.findall(r"\d+", text)
    return sha256(compact(key).encode()).hexdigest()


_CRITICAL = re.compile(
    r"(?:v|[+-])?\d+(?:\.\d+)+(?:[-+][a-z0-9.]+)?|[+-]?\d+"
    # 中英文排版分隔符和句末感叹号仍可忽略，保留负号、表达式和英文复合词的差异。
    r"|[<>!=]=|&&|\|\||[<>=≤≥≠+*/%−&|^]|[-!](?=[ \t]*[a-z0-9_(])"
    + r"|(?P<negative>切勿|不要|别|" + _NEGATION.pattern + ")"
)


def _duplicate_key(text):
    folded = fold_text(text)
    signature = []
    for index, clause in enumerate(re.split(r"[,;。\n]", folded)):
        for match in _CRITICAL.finditer(clause):
            if match.lastgroup == "negative":
                # 保留否定所在分句与紧随的对象，防止相同词袋中许可和禁止互换。
                subject = clause[match.end():match.end() + 8].lstrip()[:4]
                signature.append((index, match.start(), match.group(), subject))
            else:
                signature.append(match.group())
    return _normalized_content(folded), signature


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
    normalized, signature = _duplicate_key(text)
    pairs = {normalized[i:i + 2] for i in range(len(normalized) - 1)}
    return normalized, pairs, signature


def _similarity(left, right):
    # 先保护关键差异，再计算 Dice 系数。标题和正文分别复核。
    a, x, signature = left
    b, y, other_signature = right
    if signature != other_signature:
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
    filters, params = _filters(conn, line(scope, "scope"), False, [kind], [], clock)
    from .ideas import ordinary_sql
    filters += " AND " + ordinary_sql()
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
           archived_scopes=(), reference_time=None, allowed="1"):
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
    where = [allowed, "m.scope NOT IN (SELECT value FROM json_each(?))"]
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


def _path_factor(tags, query):
    targets = _ENTITY.findall(query.casefold().replace("\\", "/"))
    factor = 1.0
    for tag in tags:
        if tag.lower().startswith("path:"):
            path = fold_text(tag[5:]).replace("\\", "/").strip("/")
            if path in targets:
                return 1.08
            if path and any(target.startswith(path + "/") for target in targets):
                factor = 1.03
    return factor


def _rank_groups(conn, scores, successors, query, clock, limit, variant, mode, levels):
    """分组前只取排序字段，避免把 FTS 全部候选的正文和证据读入内存。"""
    groups = dict(constraint=[], related=[], handoff=[], review=[])
    reasons = {}
    for r in conn.execute(f"""SELECT v.vid,v.tags_json,v.review_after,m.kind,m.constraint_level,m.mid,
                {_VETO} AS veto,m.pinned,m.state,
                v.importance,v.vuid
            FROM json_each(?) ids JOIN version v ON v.vid=ids.value JOIN memory m USING(mid)
            """, (compact(list(scores)),)):
        vid, level = r["vid"], r["constraint_level"]
        due = bool(r["review_after"] and r["review_after"] <= clock)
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
                factor = _path_factor(json.loads(r["tags_json"]), query) if query else 1
                if factor > 1 and r["state"] != "considering":
                    scores[vid] *= factor
                    reason = "路径命中"
                if due and level != "redline":
                    scores[vid] *= 0.85
            order = (levels.get(vid, 0), scores[vid], r["vuid"])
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
           mode="normal", detail="full", exclude_vuids=(), tombstones=None, partial_full=None, allowed=None):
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
    filters, params = _filters(conn, scope, include_global, kinds, validate_tags(tags), clock, policy,
                               allowed or tombstone_sql(conn, tombstones))
    if exclude_vuids:
        filters += " AND v.vuid NOT IN (SELECT value FROM json_each(?))"
        params.append(compact(exclude_vuids))
    successors = {}
    levels = {}
    if query:
        scores, levels, needles = _retrieve(conn, filters, params, query, limit, clock, variant)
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
                WHERE m.constraint_level='none' AND m.pinned=0 AND {filters} AND {pool}
                ORDER BY score DESC, v.vuid DESC LIMIT ?
                """, (clock, *params, *bounds, limit)):
            scores.setdefault(vid, score / 100 if query else score)
    if include_superseded:
        # 历史版没有 FTS 投影，连续原文也要复核结构，避免 C 命中 C#。
        target = query.casefold().replace("\\", "/")
        required, _ = _required_words(query.replace("\\", "/"))
        numbers = set(_NUMBER.findall(target))
        comparisons = _comparisons(target)

        def contains(value):
            text = fold_text(value).replace("\\", "/")
            return (target in text and (not required or required.issubset(_ENTITY.findall(text)))
                    and _matches_numbers(text, numbers, comparisons))

        conn.create_function("memhub_contains", 1, contains, deterministic=True)
        history = conn.execute(f"""
            SELECT v.vid, n.vid, {_WEIGHT_SQL} * 0.05 / 61.0 AS score
            FROM version n JOIN version v ON v.vid=n.supersedes JOIN memory m ON m.mid=v.mid
            WHERE {filters} AND (memhub_contains(v.title) OR memhub_contains(v.body)
                OR EXISTS (SELECT 1 FROM json_each(v.tags_json) WHERE memhub_contains(value)))
            ORDER BY score DESC, v.vuid DESC LIMIT ?
        """, (clock, *params, limit))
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
    selection, reasons = _rank_groups(conn, scores, successors, query, clock, limit, variant, mode, levels)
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
