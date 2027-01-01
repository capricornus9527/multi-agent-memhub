"""档案 v1 的本机回顾缓存。所有写入均复用 Archive 的写事务。"""
import json

from .models import compact, now

POLICY = 4
UNKNOWN_RESULTS = ("TIMEOUT", "SENT_UNKNOWN")


def retryable(batch):
    """只重试已明确失败的调用，响应未知或输入超限不能原样重发。"""
    return batch["stage"] == "failed" and batch["error_code"] in ("CLI_ERROR", "INVALID_ARGUMENT", "TIMEOUT")


def received(batch):
    """本地完整结果才是回执。L3 发出前暂存的 L2 提取不能代替它。"""
    from .archive import _hash
    if batch["stage"] != "sent_unknown" or not batch["result_ref"] or not batch["raw_extract"]:
        return False
    try:
        raw, = json.loads(batch["raw_extract"])
    except (TypeError, ValueError):
        return False
    return isinstance(raw, dict) and not raw.get("pending_review") and _hash(raw) == batch["result_ref"]


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS dream_events(
        cid TEXT REFERENCES conversations ON DELETE CASCADE, slot TEXT,
        kind TEXT, text TEXT, event_time TEXT, action TEXT, aid INTEGER)""")
    db.execute("""CREATE TABLE IF NOT EXISTS dream_progress(
        cid TEXT PRIMARY KEY REFERENCES conversations ON DELETE CASCADE, revision TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS dream_extract(
        cid TEXT REFERENCES conversations ON DELETE CASCADE, seq INTEGER,
        content_hash TEXT, fingerprints TEXT, raw_extract TEXT, PRIMARY KEY(cid,seq))""")
    db.execute("""CREATE TABLE IF NOT EXISTS dream_batch(
        cid TEXT NOT NULL REFERENCES conversations ON DELETE CASCADE,
        source_revision TEXT, binding TEXT, input_revision TEXT NOT NULL,
        chapter INTEGER NOT NULL, start_seq INTEGER NOT NULL, end_seq INTEGER NOT NULL,
        fingerprint TEXT, policy INTEGER NOT NULL DEFAULT 3,
        stage TEXT NOT NULL CHECK(stage IN
            ('archived','pending','sent_unknown','needs_review','committed','failed')),
        error_code TEXT, attempted_at TEXT, result_ref TEXT, sent_turns INTEGER NOT NULL DEFAULT 0,
        pending_write INTEGER NOT NULL DEFAULT 0, request_key TEXT, write_ref TEXT,
        CHECK(start_seq>0 AND end_seq>=start_seq), PRIMARY KEY(cid,start_seq,end_seq,policy))""")


def restored(db, row):
    db.execute("""INSERT INTO dream_batch(cid,chapter,start_seq,end_seq,input_revision,policy,stage,error_code)
        SELECT cid,seq,start_seq,end_seq,?,?,'needs_review','RESTORED' FROM chapters WHERE cid=?""",
        (row["content_hash"], POLICY, row["cid"]))
    fingerprint_restored(db, row)


def restored_digest(db, cid, start, end):
    """恢复的免调用凭据仅覆盖原话和角色，不依赖新机器的授权代次或时间戳。"""
    from .archive import _hash
    turns = db.execute("""SELECT seq,role,snippet_hash FROM turns
                          WHERE cid=? AND seq BETWEEN ? AND ? ORDER BY seq""", (cid, start, end))
    return "restored:" + _hash([tuple(t) for t in turns])


def fingerprint_restored(db, row):
    # 早期 v1 只有恢复标志。必须在重建 turns 前绑定旧正文，禁止用改写后的正文补证。
    cid = row["cid"]
    pending = db.execute("""SELECT start_seq,end_seq FROM dream_batch WHERE cid=? AND input_revision=?
        AND error_code='RESTORED' AND coalesce(fingerprint,'') NOT LIKE 'restored:%'""",
        (cid, row["content_hash"])).fetchall()
    for start, end in pending:
        db.execute("UPDATE dream_batch SET fingerprint=? WHERE cid=? AND start_seq=? AND end_seq=?",
                   (restored_digest(db, cid, start, end), cid, start, end))


def summary(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='dream_batch'").fetchone():
        return {}
    fields = """b.cid,b.chapter,b.start_seq,b.end_seq,b.stage,
        coalesce(json_extract(c.meta_json,'$.coverage_gap'),b.error_code) AS error_code,b.attempted_at"""
    source = """ FROM dream_batch b JOIN conversations c USING(cid)
        WHERE c.content_hash=b.input_revision AND c.status!='hidden_deleted'"""

    def position(condition, order):
        row = db.execute(f"SELECT {fields} {source} AND {condition} ORDER BY {order} LIMIT 1").fetchone()
        return dict(row) if row else None

    counts = dict(db.execute(f"SELECT stage,count(*) {source} GROUP BY stage"))
    return dict(earliest_gap=position("""stage!='committed' OR pending_write
                    OR json_extract(c.meta_json,'$.coverage_gap') IS NOT NULL""", "c.created_at,b.start_seq"),
                latest_success=position("stage='committed' AND attempted_at IS NOT NULL AND c.status!='source_unavailable'",
                                        "attempted_at DESC,b.end_seq DESC"),
                batch_counts=counts, sent_turns=db.execute(
                    f"SELECT coalesce(sum(sent_turns),0) {source}").fetchone()[0])


def coverage_gap(db, cid):
    """章节给出应有的闭区间，不能用已读到的最后一条代替预期末尾。"""
    return db.execute("""SELECT max(h.end_seq) FROM chapters h WHERE h.cid=? AND
        (SELECT count(*) FROM turns t WHERE t.cid=h.cid AND t.seq BETWEEN h.start_seq AND h.end_seq)
        != h.end_seq-h.start_seq+1""", (cid,)).fetchone()[0]


def install(db, row, batches):
    """重排区间。按起始消息而非章号关联 dream_extract。"""
    cid = row["cid"]
    keep = {b["start_seq"]: b for b in batches}
    unchanged = set()
    for old in db.execute("SELECT * FROM dream_batch WHERE cid=?", (cid,)).fetchall():
        key = old["start_seq"]
        batch = keep.get(key)
        if batch and all(batch[k] == old[k] for k in old.keys()):
            unchanged.add(key)
        else:
            db.execute("DELETE FROM dream_batch WHERE cid=? AND start_seq=?", (cid, key))
    db.execute("""DELETE FROM dream_extract WHERE cid=? AND NOT EXISTS (
               SELECT 1 FROM dream_batch b WHERE b.cid=dream_extract.cid AND b.start_seq=dream_extract.seq
               AND b.fingerprint=dream_extract.content_hash)""", (cid,))
    for batch in batches:
        if batch["start_seq"] in unchanged:
            continue
        db.execute("""INSERT INTO dream_batch(cid,source_revision,binding,input_revision,chapter,
            start_seq,end_seq,fingerprint,policy,stage,error_code,attempted_at,result_ref,sent_turns,
            pending_write,request_key,write_ref) VALUES(
            :cid,:source_revision,:binding,:input_revision,:chapter,:start_seq,:end_seq,:fingerprint,
            :policy,:stage,:error_code,:attempted_at,:result_ref,:sent_turns,:pending_write,:request_key,:write_ref)""",
            batch)
        if batch.get("raw"):
            cache(db, batch)


def cache(db, batch):
    db.execute("INSERT OR REPLACE INTO dream_extract VALUES(?,?,?,?,?)",
               (batch["cid"], batch["start_seq"], batch["fingerprint"],
                compact(batch["hashes"]), compact([batch["raw"]])))


def mark(db, batch, stage, code=None, *, sent=0):
    if sent:
        batch["attempted_at"] = now()
        batch["sent_turns"] += sent
    batch.update(stage=stage, error_code=code)
    db.execute("""UPDATE dream_batch SET stage=:stage,error_code=:error_code,attempted_at=:attempted_at,
        sent_turns=:sent_turns,result_ref=:result_ref WHERE cid=:cid AND start_seq=:start_seq
        AND end_seq=:end_seq AND fingerprint=:fingerprint AND input_revision=:input_revision""", batch)
