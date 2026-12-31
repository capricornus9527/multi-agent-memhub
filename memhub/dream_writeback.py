"""仅供显式保留已核实的用户原话。后台只查回执，不替用户创建条目。"""
import json

from . import dream_reference, dream_store, receipts
from .archive import TombstoneFilter, _hash
from .models import HubError, compact, meta_revision


def source_status(dream, db, cid, binding):
    """核对来源授权和绑定，不把追加修订、共享路由变化或暂时缺页当成撤权。"""
    where, args = dream._eligible()
    row = db.execute(f"""SELECT c.*,({where}) AS available FROM conversations c WHERE cid=?""",
                     [*args, cid]).fetchone()
    current = row and dream._binding(row)
    if (not current or not binding or current.partition(":")[0] != binding.partition(":")[0]
            or row["status"] == "hidden_deleted" or row["origin_kind"] != "user"
            or db.execute("""SELECT 1 FROM tombstones WHERE target_key IN (?,?) OR fingerprint=?""",
                          (cid, row["content_hash"], row["content_hash"])).fetchone()):
        return "SOURCE_REVOKED"
    if not row["available"]:
        return "SOURCE_UNAVAILABLE"


def _source(dream, db, cid, seq):
    row = db.execute("""SELECT c.*,b.binding,b.start_seq,b.request_key,b.pending_write,
        t.text_body,t.role,t.snippet_hash,x.raw_extract FROM conversations c JOIN dream_batch b USING(cid)
        JOIN dream_extract x ON x.cid=b.cid AND x.seq=b.start_seq AND x.content_hash=b.fingerprint
        JOIN turns t ON t.cid=c.cid WHERE c.cid=? AND t.seq=? AND b.policy=? AND t.seq BETWEEN b.start_seq AND b.end_seq
        AND (b.stage='committed' OR b.error_code='WRITE_UNCONFIRMED') AND b.input_revision=c.content_hash AND t.role='user'
        AND EXISTS(SELECT 1 FROM dream_events e WHERE e.cid=c.cid AND e.text=t.text_body
                   AND e.event_time=t.created_at AND e.kind IN ('fact','decision') AND e.action='merge')""",
        (cid, seq, dream_store.POLICY)).fetchone()
    if not row or not dream._valid(db, row):
        return None
    stones = TombstoneFilter(db.execute("SELECT * FROM tombstones"))
    if dream_reference.is_reference(row["text_body"]):
        # 短答只作带上下文的回顾，不能脱离候选列表保存成独立事实。
        return None
    for raw in json.loads(row["raw_extract"]):
        for kind in ("fact", "decision"):
            for item in raw[kind]:
                ref = item["source"]
                if (item["verified"] and item["action"] == "merge" and ref["seq"] == seq
                        and ref["snippet_hash"] == row["snippet_hash"] and item["text"] == row["text_body"]
                        and not stones.blocks_dream(item["text"], item["slot"], row["snippet_hash"], cid)):
                    return dict(row, kind=kind, slot=item["slot"])


def _key(row, seq):
    return "dream-" + _hash([row["binding"], row["cid"], seq, row["role"], row["snippet_hash"]])


def preserve(dream, cid, seq):
    """调用者明确选择的单条。先持久化意图，再走 Service.record 的正常回执链。"""
    with dream.archive._write() as db:
        row = _source(dream, db, cid, seq)
        if not row:
            raise HubError("FORBIDDEN", "当前原话尚未核实或已撤回")
        key = _key(row, seq)
        if row["pending_write"] and row["request_key"] != key:
            raise HubError("VERSION_CONFLICT", "本批还有未核对的写回")
        db.execute("""UPDATE dream_batch SET pending_write=1,request_key=?,write_ref=?
                      WHERE cid=? AND start_seq=?""", (key, compact(dict(seq=seq, slot=row["slot"])),
                                                       cid, row["start_seq"]))
    with dream.archive._read() as db:
        current = _source(dream, db, cid, seq)
        if not current or key != _key(current, seq):
            raise HubError("FORBIDDEN", "写入前来源已变化")
    with dream.hub.db.read_strict() as db:
        existing = db.execute("SELECT 1 FROM request_log WHERE request_id=?", (key,)).fetchone()
    if not any(x["cid"] == cid and x["text"] == row["text_body"] for x in dream.current(row["scope"])):
        return _confirm(dream, cid, seq, key)
    if not existing:
        evidence = dict(kind="session", ref=cid, seq=seq, role="user", revision=row["content_hash"],
                        snippet_hash=row["snippet_hash"])
        dream.hub.record(row["scope"] or "global", row["kind"], "回顾原话", row["text_body"],
                         slot=key, visibility="private", state="considering", evidence=[evidence],
                         request_id=key, sync=False)
    return _confirm(dream, cid, seq, key)


def _confirm(dream, cid, seq, key):
    with dream.hub.db.read_strict() as db:
        receipt = db.execute("SELECT result_json FROM request_log WHERE request_id=?", (key,)).fetchone()
        result = json.loads(receipt[0]) if receipt else {}
        vuid = result.get("vuid")
        verified = receipts.verify_version(db, key, vuid) if vuid else {}
        version = db.execute("""SELECT v.body,v.evidence_json,m.*
            FROM current_version v JOIN memory m USING(mid) WHERE v.vuid=?""", (vuid,)).fetchone()
    with dream.archive._write() as db:
        # 只有首次保留需要本轮提取和事件凭据。对账按已落盘的请求键逐字核对原话。
        row = db.execute("""SELECT b.cid,b.binding,b.write_ref,t.role,t.text_body,t.snippet_hash
            FROM dream_batch b LEFT JOIN turns t ON t.cid=b.cid AND t.seq=?
            WHERE b.cid=? AND b.request_key=? AND b.pending_write=1""", (seq, cid, key)).fetchone()
        if not row:
            return dict(seq=seq, error_code="WRITE_UNCONFIRMED")
        reason = source_status(dream, db, cid, row["binding"])
        stones = TombstoneFilter(db.execute("SELECT * FROM tombstones"))
        if not reason and (row["role"] != "user" or key != _key(row, seq)
                or _hash(row["text_body"]) != row["snippet_hash"]
                or stones.blocks_dream(row["text_body"], json.loads(row["write_ref"]).get("slot"),
                                       row["snippet_hash"], cid)):
            reason = "SOURCE_REVOKED"
        current = verified.get("current") and version and version["slot"] == key
        valid = (not reason and current and not version["archived_at"] and version["body"] == row["text_body"]
                 and any(e.get("ref") == cid and e.get("seq") == seq and e.get("role") == "user"
                         and e.get("snippet_hash") == row["snippet_hash"] for e in json.loads(version["evidence_json"])))
        if valid:
            ref = dict(seq=seq, mid=result["mid"], vuid=vuid)
            db.execute("""UPDATE dream_batch SET pending_write=0,write_ref=?,stage='committed',
                          error_code=NULL WHERE request_key=?""", (compact(ref), key))
            return ref
        reason = reason or "WRITE_UNCONFIRMED"
        if verified.get("verified") and not verified.get("current"):
            reason = "WRITE_SUPERSEDED"
        elif current and version["archived_at"]:
            reason = "SOURCE_QUARANTINED"
        pending = reason not in ("WRITE_SUPERSEDED", "SOURCE_QUARANTINED")
        db.execute("""UPDATE dream_batch SET stage='needs_review',error_code=?,pending_write=?
                      WHERE request_key=? AND pending_write=1""", (reason, pending, key))
    # 两库各自提交。若来源已经撤回，仅隔离仍是这次写入且未被用户更改的私有版本。
    if (reason == "SOURCE_REVOKED" and current
            and version["visibility"] == "private" and version["state"] == "considering"):
        dream.hub.archive_memory(result["mid"], True, expected_vuid=vuid,
                                 expected_meta=meta_revision(version), sync=False)
        with dream.archive._write() as db:
            db.execute("""UPDATE dream_batch SET pending_write=0,error_code='SOURCE_QUARANTINED'
                          WHERE request_key=? AND pending_write=1""", (key,))
    return dict(seq=seq, error_code=reason)


def reconcile(dream):
    with dream.archive._read() as db:
        pending = list(db.execute("SELECT cid,write_ref,request_key FROM dream_batch WHERE pending_write=1"))
    for cid, ref, key in pending:
        _confirm(dream, cid, json.loads(ref)["seq"], key)
