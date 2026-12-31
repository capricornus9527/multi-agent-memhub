"""管家候选只用于定位。先核实档案，再写私有灵感，最后确认进度。"""
import json

from . import dream_reference, dream_writeback, ideas, receipts
from .archive import TombstoneFilter, _hash
from .consolidation import FORMAT, idea_intent
from .models import HubError, compact


def _evidence(row, t):
    return dict(kind="session", ref=row["cid"], revision=row["content_hash"],
                seq=t["seq"], role=t["role"], snippet_hash=t["snippet_hash"])


def _live_saves(db, cid, turns, history, confirmed, decisions, eligible):
    """同一提议的连续确认共享一个生命周期，但保留全部证据位置，不按送模顺序选撤销对象。"""
    live, review, closed = {}, set(), set()
    for n in turns:
        for topic, target in history.actions.get(n, ()):
            matches = [key for key, group in live.items() if any(
                history.matches(target, topic, at, key[1], confirmed.get(at), turns[at]["text"])
                for at in group)]
            if len(matches) > 1 and not target.all:
                review.update(matches)
            else:
                for key in matches:
                    closed.update(live.pop(key))
                    review.discard(key)
        if n in decisions:
            body, evidence = decisions[n]
            key = (evidence[0]["seq"], body)
            if key in review and n in confirmed and n in eligible:
                # 明确重提只关闭该对象的旧待核事件，不替其他对象作决定。
                closed.update(live.pop(key))
                review.remove(key)
            live.setdefault(key, []).append(n)

    db.execute("""UPDATE dream_batch SET stage='committed',error_code=NULL WHERE cid=?
               AND stage='needs_review' AND error_code='REFERENCE_AMBIGUOUS_WITHDRAWAL'""", (cid,))
    saves = []
    for key, group in live.items():
        if key in review:
            closed.update(group)
            db.executemany("""UPDATE dream_batch SET stage='needs_review',error_code='REFERENCE_AMBIGUOUS_WITHDRAWAL'
                           WHERE cid=? AND ? BETWEEN start_seq AND end_seq AND stage='committed'""",
                           [(cid, n) for n in group])
        else:
            first = next((n for n in group if n in eligible), None)
            if first is not None:
                saves.append(decisions[first])
    return saves, {n: decisions[n] for n in closed}


def collect(db, row, turns, batches, confirmed, stones, withheld, unknown, *, gap, history):
    nominated, processed = set(), set()
    isolated = {n for n, offered in history.echoes.items() if offered}
    cid = row["cid"]
    for start, end, raw in batches:
        if raw.get("format_version") != FORMAT:
            continue
        processed.update(range(start, end+1))
        for kind, role in (("tentative_idea", "user"), ("ai_suggestion", "assistant")):
            for item in raw.get(kind, ()):
                ref = item["source"]
                n = ref["seq"]
                if not start <= n <= end or ref["role"] != role or ref["cid"] != cid:
                    continue
                if role == "user":
                    isolated.add(n)
                if (item["action"] != "merge" or not item["verified"] or stones.blocks_dream(
                        item["text"], item["slot"], ref["snippet_hash"])):
                    withheld.add((n, ref["snippet_hash"]))
                    continue
                source = turns.get(n) if role == "user" else db.execute(
                    """SELECT seq,role,text_body AS text,snippet_hash,created_at AS event_time
                       FROM turns WHERE cid=? AND seq=? AND role='assistant'""", (cid, n)).fetchone()
                if (source and source["text"].strip() == item["text"] and item["event_time"] == source["event_time"]
                        and _hash(source["text"]) == source["snippet_hash"] == ref["snippet_hash"]):
                    nominated.add(n)

    decisions, eligible = {}, set()
    for n, t in turns.items():
        text = t["text"].strip()
        if n in history.echoes:
            continue
        card = confirmed.get(n)
        if card or dream_reference.confirmation(text):
            isolated.add(n)
        if card:
            body = dream_reference.confirmed_body(text, card["text"])
            if not body or card["role"] != "assistant" or card["seq"] >= n:
                continue
            evidence = [_evidence(row, card), _evidence(row, t)]
        elif (n in nominated or history.actions) and idea_intent(text):
            body, evidence = text, [_evidence(row, t)]
        else:
            continue
        # 所有确认都参与后文消歧。写入需要至少一端有效提名，任一端明确否决优先。
        decisions[n] = body, evidence
        if (n in processed and (not unknown or n > unknown)
                and any(e["seq"] in nominated for e in evidence)
                and not any((e["seq"], e["snippet_hash"]) in withheld for e in evidence)
                and not stones.blocks_dream(body, text, t["snippet_hash"])):
            eligible.add(n)
    if gap:
        # 缺失的换题或澄清同样会改变撤回对象。仅保留档案缺口，不能改变主库。
        return [], isolated, {}
    saves, cancellations = _live_saves(db, cid, turns, history, confirmed, decisions, eligible)
    return saves, isolated, cancellations


def _link(db, cid, ref):
    batch = db.execute("""SELECT start_seq,write_ref FROM dream_batch WHERE cid=?
                       AND ? BETWEEN start_seq AND end_seq AND pending_write=0 AND request_key IS NULL""",
                       (cid, ref["seq"])).fetchone()
    if batch:
        group = json.loads(batch["write_ref"] or "{}").get("ideas", [])
        refs = [r for r in group if r["mid"] != ref["mid"]] + [ref]
        db.execute("UPDATE dream_batch SET write_ref=? WHERE cid=? AND start_seq=?",
                   (compact(dict(ideas=refs)), cid, batch["start_seq"]))


def _creation(db, key, evidence, *, appended=False):
    receipt = db.execute("SELECT result_json FROM request_log WHERE request_id=?", (key,)).fetchone()
    if not receipt:
        return None
    result = json.loads(receipt[0])
    if result.get("status") != "saved" or not receipts.verify_version(db, key, result.get("vuid")).get("current"):
        return None
    version = db.execute("""SELECT v.body,v.evidence_json FROM version v JOIN memory_change c USING(mid,vuid)
                          WHERE v.vuid=? AND v.rev=1 AND v.actor='steward' AND c.operation='idea_create'""",
                         (result["vuid"],)).fetchone()
    if not version:
        return None
    original = json.loads(version["evidence_json"])
    if appended:
        # 追加消息改变会话修订号，必须逐条保持原位置、角色和原文指纹。
        original = [dict(e, revision=None) for e in original]
        evidence = [dict(e, revision=None) for e in evidence]
    if (original == evidence and any(ideas.steward_key(result["scope"], version["body"], evidence,
                                                       legacy=old) == key for old in (False, True))):
        return result, version["body"]


def _undo(dream, result):
    try:
        dream.hub.idea_manage(result["mid"], "undo", request_id="cancel-" + result["vuid"],
                              expected_vuid=result["vuid"], expected_meta=result["meta_revision"])
    except HubError as exc:
        if exc.code not in ("VERSION_CONFLICT", "NOT_FOUND"):
            raise


def reconcile(dream):
    # 档案元数据不随区间重排而丢失。撤权会话不在回顾队列中，也须核对所有未确认的创建。
    with dream.archive._read() as db:
        pending = list(db.execute("SELECT key,value FROM archive_meta WHERE key GLOB 'dream-idea-*'"))
    for key, raw in pending:
        intent = json.loads(raw)
        evidence = intent["evidence"]
        cid = evidence[0]["ref"]
        with dream.hub.db.read_strict() as db:
            created = _creation(db, key, evidence)
        with dream.archive._write() as db:
            if not created:  # 未提交、同源复用或已由人工接管，不能撤销。
                db.execute("DELETE FROM archive_meta WHERE key=?", (key,))
                continue
            result, body = created
            reason = dream_writeback.source_status(dream, db, cid, intent["binding"])
            if reason == "SOURCE_UNAVAILABLE":
                continue
            stones = TombstoneFilter(db.execute("SELECT * FROM tombstones"))
            for e in evidence:
                turn = db.execute("SELECT * FROM turns WHERE cid=? AND seq=?", (cid, e["seq"])).fetchone()
                if (not turn or turn["role"] != e["role"] or turn["snippet_hash"] != e["snippet_hash"]
                        or _hash(turn["text_body"]) != e["snippet_hash"]
                        or stones.blocks_dream(turn["text_body"], e["snippet_hash"])):
                    reason = "SOURCE_REVOKED"
            if not reason and not stones.blocks_dream(body):
                _link(db, cid, dict(mid=result["mid"], vuid=result["vuid"], seq=evidence[-1]["seq"]))
                db.execute("DELETE FROM archive_meta WHERE key=?", (key,))
                continue
        # 释放档案写锁，再以主库首版回执做 CAS。此处再次中断，下次只会看到已撤销的旧版。
        _undo(dream, result)
        with dream.archive._write() as db:
            db.execute("DELETE FROM archive_meta WHERE key=?", (key,))


def _cancelled_creations(dream, row, cancellations):
    """批次链接用于定位首版，只有主库真实的原始证据与请求回执可以授权撤销。"""
    if not cancellations:
        return []
    with dream.archive._read() as db:
        links = {(ref["mid"], ref["vuid"]) for raw, in db.execute(
            "SELECT write_ref FROM dream_batch WHERE cid=? AND write_ref IS NOT NULL AND request_key IS NULL",
            (row["cid"],)) for ref in json.loads(raw).get("ideas", ()) if ref["seq"] in cancellations}
    undo = {}
    with dream.hub.db.read_strict() as db:
        # 复用回执时，链接上的 seq 可与首版的确认序号不同。按真实版本找回创建事件。
        linked = {}
        for mid, vuid in links:
            version = db.execute("""SELECT body,evidence_json FROM version WHERE mid=? AND vuid=?
                                    AND rev=1 AND actor='steward'""", (mid, vuid)).fetchone()
            if version:
                original = json.loads(version["evidence_json"])
                at = original[-1]["seq"]
                if at in cancellations and cancellations[at][0] == version["body"]:
                    linked[at] = (mid, vuid)
        # 重分章、重算或中断可能丢失链接，此时仍逐一核对该生命周期的所有确认。
        for at, (body, evidence) in cancellations.items():
            for legacy in (False, True):
                key = ideas.steward_key(row["scope"], body, evidence, legacy=legacy)
                created = _creation(db, key, evidence, appended=True)
                if not created:
                    continue
                result, original_body = created
                identity = (result["mid"], result["vuid"])
                if original_body == body and linked.get(at, identity) == identity:
                    undo[identity] = result
                break
    return list(undo.values())


def commit(dream, row, saves, revision, cancellations):
    undo = _cancelled_creations(dream, row, cancellations)
    # 同源重跑前已有的回执不属于本次写入，不能因本次中断而撤销。
    with dream.hub.db.read_strict() as db:
        intents = {}
        for body, evidence in saves:
            key = ideas.steward_key(row["scope"], body, evidence)
            if not db.execute("SELECT 1 FROM request_log WHERE request_id=?", (key,)).fetchone():
                intents[key] = compact(dict(binding=row["binding"], evidence=evidence))
    with dream.archive._write() as db:
        if not dream._valid(db, row):
            return False
        db.executemany("INSERT INTO archive_meta(key,value) VALUES(?,?)", intents.items())
    refs = []
    for result in undo:
        with dream.archive._read() as db:
            if not dream._valid(db, row):
                return False
        _undo(dream, result)
    for body, evidence in saves:
        with dream.archive._read() as db:
            if not dream._valid(db, row):
                break
        result = ideas.save_steward(dream.hub, row["scope"], body, evidence)
        refs.append(dict(mid=result["mid"], vuid=result["vuid"], seq=evidence[-1]["seq"]))
    with dream.archive._write() as db:
        stones = TombstoneFilter(db.execute("SELECT * FROM tombstones"))
        if (len(refs) == len(saves) and dream._valid(db, row)
                and not any(stones.blocks_dream(body, *(e["snippet_hash"] for e in evidence))
                            for body, evidence in saves)):
            for ref in refs:
                _link(db, row["cid"], ref)
            db.executemany("DELETE FROM archive_meta WHERE key=?", [(key,) for key in intents])
            db.execute("INSERT OR REPLACE INTO dream_progress VALUES(?,?)", (row["cid"], revision))
            return True
    reconcile(dream)
    return False
