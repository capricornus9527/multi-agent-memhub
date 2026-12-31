"""档案 v1 的可再生投影。只在 Archive 管理的连接和事务内操作。"""
from collections import Counter
import json
from unicodedata import normalize

from .search import _queries, _tokens


def _normalized(text):
    return normalize("NFKC", text)


def _fold(text):
    return _normalized(text).casefold()


def _archive_tokens(text, *, querying=False):
    words, singles, identifiers = _tokens(text, querying=querying)
    # C# / C++ 只有保留符号的标识符项。兼存小写拼写，保留驼峰拆词。
    for token in dict.fromkeys(identifiers):
        folded = "x" + bytes.fromhex(token[1:]).lower().hex()
        if folded != token:
            identifiers.append(folded)
    return words, singles, identifiers


def raw_projection(title, turns):
    """标题与原始回合用于召回，归因时仍逐条核对。绝不拼接生成内容。"""
    body = _normalized("\n".join([title, *turns]))
    words, singles, identifiers = _archive_tokens(body)
    return (" ".join(words), " ".join(singles), " ".join(identifiers)), body.casefold()


def generated_projection(keywords, summary):
    return dict(keywords=[_fold(k) for k in keywords], summary=_fold(summary or ""))


def _generated(chapter):
    # local 是旧版从原文提取的词项，可能含已撤回的旧标题。
    words = json.loads(chapter["keywords_json"]) if chapter["generated_by"] != "local" else []
    return generated_projection(words, chapter["summary"])


def local_keywords(projection):
    words = projection[0][0].split()
    return [k for k, _ in Counter(k for k in words if len(k) > 1 and not k.isdigit()).most_common(6)]


def _turns(db, chapter, bounds=()):
    dates = " AND created_at BETWEEN ? AND ?" if bounds else ""
    return db.execute(f"""SELECT seq,role,text_body FROM turns
        WHERE cid=? AND seq BETWEEN ? AND ?{dates} ORDER BY seq""",
        (chapter["cid"], chapter["start_seq"], chapter["end_seq"], *bounds))


def _projection(db, chapter):
    title = (chapter["title_display"] if "title_display" in chapter.keys() else
             db.execute("SELECT title_display FROM conversations WHERE cid=?", (chapter["cid"],)).fetchone()[0])
    return raw_projection(title, (r["text_body"] for r in _turns(db, chapter)))


def rebuild_chapter_indexes(db, chapter, projection=None):
    terms, body = projection if projection is not None else _projection(db, chapter)
    chid = chapter["chid"]
    db.execute("INSERT OR REPLACE INTO archive_fts_terms(rowid,terms,singles,identifiers) VALUES(?,?,?,?)",
               (chid, *terms))
    db.execute("INSERT OR REPLACE INTO archive_fts_tri(rowid,body) VALUES(?,?)", (chid, body))


def rebuild_conversation_indexes(db, cid, seq=None):
    for chapter in db.execute("""SELECT h.*,c.title_display FROM chapters h JOIN conversations c USING(cid)
            WHERE h.cid=? AND (? IS NULL OR h.seq=?)""", (cid, seq, seq)):
        rebuild_chapter_indexes(db, chapter)


def mark_current(db):
    db.execute("INSERT OR REPLACE INTO archive_meta VALUES('raw_index','nfkc-1')")


def is_current(db):
    return db.execute("SELECT 1 FROM archive_meta WHERE key='raw_index' AND value='nfkc-1'").fetchone() is not None


def verify_archive_indexes(db, *, repair=False):
    """逐章比较两张 FTS 的持久化内容，仅修复差异。保留隐藏会话的显式查阅能力。"""
    checked = different = orphans = 0
    for chapter in db.execute("""SELECT h.*,c.title_display FROM chapters h JOIN conversations c USING(cid)
            WHERE NOT EXISTS(SELECT 1 FROM tombstones t WHERE t.target_key=h.cid AND t.kind='purged_range')"""):
        checked += 1
        projection = _projection(db, chapter)
        row = db.execute("""SELECT terms,singles,identifiers,body FROM archive_fts_terms a
            JOIN archive_fts_tri b ON a.rowid=b.rowid WHERE a.rowid=?""", (chapter["chid"],)).fetchone()
        if not row or tuple(row) != (*projection[0], projection[1]):
            different += 1
            if repair:
                rebuild_chapter_indexes(db, chapter, projection)
    for table in ("archive_fts_terms", "archive_fts_tri"):
        stale = f"""WHERE NOT EXISTS(SELECT 1 FROM chapters h JOIN conversations c USING(cid)
            WHERE h.chid={table}.rowid AND NOT EXISTS(SELECT 1 FROM tombstones t
                WHERE t.target_key=h.cid AND t.kind='purged_range'))"""
        count = db.execute(f"SELECT count(*) FROM {table} {stale}").fetchone()[0]
        orphans += count
        if repair and count:
            db.execute(f"DELETE FROM {table} {stale}")
    return dict(checked=checked, different=different, orphans=orphans)


def archive_queries(query):
    query = _normalized(query)
    terms, tri, identifiers, _ = _queries(query)
    if identifiers:
        for token in dict.fromkeys(_archive_tokens(query, querying=True)[2]):
            if token not in identifiers:
                terms += f' OR identifiers:"{token}"'
    return query, terms, tri


def extra_hits(db, columns, where, args, query, limit):
    """v1 无生成词表。仅扫描已授权的生成字段，旧混合索引另补规范化字面命中。"""
    needle = query.casefold()
    if not is_current(db):
        db.create_function("archive_contains", 1, lambda text: needle in _fold(text))
        yield from db.execute(f"""SELECT {columns} FROM chapters h JOIN conversations c USING(cid)
            WHERE {where} AND (archive_contains(c.title_display) OR EXISTS(
                SELECT 1 FROM turns t WHERE t.cid=h.cid AND t.seq BETWEEN h.start_seq AND h.end_seq
                AND archive_contains(t.text_body)))
            ORDER BY h.started_at DESC,h.chid LIMIT ?""", [*args, limit])
    elif len(query) < 3:
        # trigram 不能表达短子串。新版投影已规范化，直接在 SQLite 内查找，命中后仍逐字段复核。
        yield from db.execute(f"""SELECT {columns} FROM chapters h JOIN conversations c USING(cid)
            JOIN archive_fts_tri a ON a.rowid=h.chid
            WHERE {where} AND instr(a.body, ?) > 0
            ORDER BY h.started_at DESC,h.chid LIMIT ?""", [*args, needle, limit])
    for chapter in db.execute(f"""SELECT {columns} FROM chapters h JOIN conversations c USING(cid)
            WHERE (h.generated_by!='local' OR h.summary IS NOT NULL) AND {where}
            ORDER BY h.started_at DESC,h.chid""", args):
        generated = _generated(chapter)
        if needle in generated["summary"] or any(needle in word for word in generated["keywords"]):
            yield chapter
            limit -= 1
            if not limit:
                break


def match_basis(db, chapter, query, bounds=()):
    """FTS 是候选生成器，旧库也必须回到同一读快照中的各个字段核对来源。"""
    needle = query.casefold()
    turns = list(_turns(db, chapter, bounds))
    generated = _generated(chapter)

    def locate(matches, kind):
        raw, outlines = [], []
        for turn in turns:
            if matches(turn["text_body"]):
                target = raw if turn["role"] in ("user", "assistant") else outlines
                target.append(dict(seq=turn["seq"], role=turn["role"]))
        if raw:
            return dict(match_source="raw", match_kind=kind, matched_turns=raw)
        if matches(chapter["title"]):
            return dict(match_source="title", match_kind=kind)
        if outlines:
            return dict(match_source="outline", match_kind=kind, matched_turns=outlines)
        if any(matches(word) for word in generated["keywords"]):
            return dict(match_source="generated", match_field="keywords", match_kind=kind)
        if matches(generated["summary"]):
            return dict(match_source="generated", match_field="summary", match_kind=kind)

    exact = locate(lambda text: needle in _fold(text), "literal")
    if exact:
        return exact
    # 散词只代表相关性，不能把跨字段的词项组合解释为原话。
    wanted = [set(group) for group in _archive_tokens(query, querying=True)]
    return locate(lambda text: any(keys.intersection(tokens)
                  for keys, tokens in zip(wanted, _archive_tokens(_normalized(text)))), "terms")
