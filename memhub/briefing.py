"""分层唤醒。会话账本只保存散列和实际下发的版本标识。"""
from collections import defaultdict, deque
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json

from .archive import Archive
from .budget import account
from .config import data_path
from .coordination import read_state, save_state
from .db import file_lock
from .eligibility import Eligibility, checked_sources
from .models import compact, invalid, line, meta_revision, now
from .scope import is_reserved_scope, resolve_scope
from .search import (INDEPENDENT_SQL, LOCAL_RECALL_SQL, REVIEW_NOTICE, _filters,
                     _retrieve, validated_query)

BUDGETS = {"compact": 1200, "standard": 2200, "rich": 3800}


def _digest(value):
    return sha256(compact(value).encode()).hexdigest()


@contextmanager
def delivery(hub, agent, session_id, scope, mode):
    if mode not in ("normal", "resume", "independent"):
        invalid("未知的召回模式")
    if session_id is None:
        yield {}
        return
    key = _digest([agent or "local", line(session_id, "session_id"), scope, mode])
    if hub._writable:
        path = data_path(hub.root, "data", "steward", "sessions.json")
        path.parent.mkdir(exist_ok=True)
        lock = file_lock(path.with_suffix(".lock"))
    else:
        lock = hub._session_lock
    with lock:
        sessions = (read_state(path) or {}) if hub._writable else hub._sessions
        receipt = dict(sessions.get(key, {}))
        yield receipt
        sessions.pop(key, None)
        sessions[key] = receipt
        if len(sessions) > 256:
            del sessions[next(iter(sessions))]
        if hub._writable:
            save_state(path, sessions)


def revisions(db, versions):
    """可见性、归档和约束级别能在正文版本不变时更新。只保存原有修订摘要。"""
    if not versions:
        return {}
    rows = db.execute("""SELECT v.vuid,m.* FROM json_each(?) ids
        JOIN version v ON v.vuid=ids.value JOIN memory m USING(mid)""", (compact(list(versions)),))
    return {row["vuid"]: meta_revision(row) for row in rows}


def revalidate(receipt, current):
    previous = receipt.get("revisions", {})
    changed = {v for v, rev in current.items() if v in previous and previous[v] != rev}
    if changed:
        for key in ("seen", "handoffs", "summary_only", "brief_only"):
            receipt[key] = [v for v in receipt.get(key, ()) if v not in changed]
        receipt["partial_full"] = {v: n for v, n in receipt.get("partial_full", {}).items() if v not in changed}


def delivered(receipt, result, *, detail="full", abbreviated=(), current=None):
    versions = [item["vuid"] for item in result["items"] if "cid" not in item]
    groups = {key: dict.fromkeys(v for v in receipt.get(key, ()) if isinstance(v, str))
              for key in ("seen", "handoffs", "events", "dormant")}
    for item in result["items"]:
        key = "events" if "cid" in item else "handoffs" if item.get("kind") == "handoff" else "seen"
        groups[key].pop(item["vuid"], None)
        groups[key][item["vuid"]] = None
    if hint := result.get("dormant"):
        groups["dormant"][_hint_key(hint)] = None
    for key, values in groups.items():
        receipt[key] = list(values)[-2048:]
    keep = set(receipt["seen"] + receipt["handoffs"])
    brief_only = set(receipt.get("brief_only", ()))
    if "brief_digest" in result:
        brief_only.update(versions)
    elif detail == "full":
        brief_only.difference_update(versions)
    receipt["brief_only"] = sorted(brief_only & keep)
    # 兼容旧账本。摘要、简报省略的内容及按预算截短的全文保留展开机会。
    summaries = set(receipt.get("summary_only", ()))
    if detail == "summary":
        summaries.update(versions)
    else:
        summaries.difference_update(versions)
        summaries.update(abbreviated)
    if current or "revisions" in receipt:
        stamps = receipt.get("revisions", {}) | (current or {})
        receipt["revisions"] = {v: rev for v, rev in stamps.items() if v in keep}
    if "partial_full" in receipt:
        receipt["partial_full"] = {v: n for v, n in receipt["partial_full"].items() if v in keep}
    receipt["summary_only"] = sorted(summaries.intersection(keep))
    if result.get("brief_digest") and versions:
        receipt["brief_digest"] = result["brief_digest"]


def pending_once(hub, audience, session_id, items, *, persist):
    if session_id is None:
        return items[:10]
    key = _digest([audience, line(session_id, "session_id")])
    if not items:
        return []
    # 提案提醒跨 STDIO 短连接持久化，不随简报缓存淘汰。
    if persist:
        path = data_path(hub.root, "data", "steward", "pending_sessions", key + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = file_lock(path.with_suffix(".lock"))
    else:
        lock = hub._session_lock
    with lock:
        seen = set((read_state(path) or {}).get("seen", [])) if persist else hub._pending_sessions.setdefault(key, set())
        result = []
        for item in items:
            marker = _digest([item.get("source"), item.get("proposal_id") or item.get("vuid")])
            if marker not in seen:
                result.append(item)
                seen.add(marker)
                if len(result) == 10:
                    break
        if persist and result:
            save_state(path, {"seen": sorted(seen)})
    return result


def render_l0_pointer(hub):
    from .service import _project_names
    state = hub.local_state.project_snapshot()
    with hub.db.read_strict() as db:
        projects = _project_names(db, state) - set(state["archived_scopes"])
        names = "、".join(sorted(p for p in projects if not is_reserved_scope(p)))
        allowed = Eligibility(hub, db, "global").sql
        rules = db.execute(f"""SELECT v.title FROM memory m JOIN current_version v USING(mid)
            WHERE m.scope='global' AND m.archived_at IS NULL AND m.constraint_level='redline'
            AND (v.expires_at IS NULL OR v.expires_at>?) AND {INDEPENDENT_SQL} AND {allowed}
            ORDER BY v.importance DESC,v.vid DESC LIMIT 5""", (now(),))
        titles = "、".join(r[0] for r in rules)
    return (f"全局红线摘要：{titles[:140]}。活跃项目：{names[:140]}。"
            '首轮按当前 workspace_path 调用一次 memory_brief 或 memory_meta(detail="compact")，'
            '独立审视须传 mode="independent"。')


def _hint_key(hint):
    return _digest([hint.get("cid"), hint["text"], hint.get("condition")])


def suggestion(hub, scope, query, mode, receipt, *, shared_routes=()):
    if mode != "independent" and query and Archive(hub).path.exists():
        from .dreaming import Dreaming
        hint = Dreaming(hub, shared_routes=shared_routes).suggest(scope, query)
        if hint and _hint_key(hint) not in receipt.get("dormant", ()):
            return hint


def _candidates(db, scope, mode, query, clock, allowed):
    policy = INDEPENDENT_SQL if mode == "independent" else LOCAL_RECALL_SQL
    where, args = _filters(db, scope, True, None, (), clock, policy, allowed)
    # 先为最高优先级红线和最新交接各保留一个不受查询影响的名额。
    stable = "(m.state='considering'),v.importance DESC,v.created_at DESC,v.vid DESC"
    reserved = [("红线", "m.constraint_level='redline'", stable)]
    if mode == "resume":
        reserved.append(("交接", "m.kind='handoff' AND m.state IN ('active','implemented')",
                         "v.created_at DESC,v.vid DESC"))

    # 复用召回的槽位、实体和短语层级。散词仅在同重要度内加分。
    relevance, match_args = "0", ()
    if query:
        hits, levels, _ = _retrieve(db, where, args, query, 10, clock)
        relevance = """coalesce(json_extract(?, '$."' || v.vid || '"'), 0)"""
        match_args = (compact({vid: 1 + levels.get(vid, 0) for vid in hits}),)
    ordinary = "m.constraint_level='none' AND m.pinned=0 AND m.state<>'rejected'"
    pools = [
        ("红线", "m.constraint_level='redline'", 24),
        ("背景", "m.constraint_level<>'redline' AND "
                 "(m.constraint_level='core' OR m.pinned=1 OR m.state='rejected')", 24),
        ("交接" if mode == "resume" else "近况", ordinary + " AND m.kind='handoff'", 24),
        ("背景", ordinary + " AND m.scope='global' AND m.kind<>'handoff'", 32),
        ("近况", ordinary + " AND m.scope<>'global' AND m.kind='decision'", 32),
        ("近期", ordinary + " AND m.scope<>'global' AND m.kind NOT IN ('decision','handoff')", 96),
    ]
    groups = defaultdict(deque)
    seen = set()

    def append(group, rows):
        for row in rows:
            if row["vuid"] in seen:
                continue
            seen.add(row["vuid"])
            item = dict(section=group, mid=row["mid"], vuid=row["vuid"], title=row["title"],
                        body=row["body"], kind=row["kind"], abbreviated=row["abbreviated"])
            if row["state"] == "rejected":
                item.update(section="已否决，禁止采用", state="rejected")
            elif row["state"] == "considering":
                item.update(section=REVIEW_NOTICE, state="considering")
            groups[group].append((row["topic"], item))

    fields = """m.kind,m.mid,m.state,v.vuid,substr(v.title,1,90) AS title,substr(v.body,1,600) AS body,
                (length(v.title)>90 OR length(v.body)>600 OR v.evidence_json<>'[]') AS abbreviated,
                coalesce(json_extract(v.tags_json,'$[0]'),m.slot,m.kind) AS topic"""
    for group, pool, order in reserved:
        append(group, db.execute(f"""SELECT {fields} FROM memory m JOIN current_version v USING(mid)
            WHERE {pool} AND {where} ORDER BY {order} LIMIT 1""", args))

    order = "(state='considering'),max(1,relevance) DESC,importance DESC,relevance DESC,created_at DESC,vuid DESC"
    for group, pool, limit in pools:
        # 先对窄列按主题轮转再 LIMIT，防止同一主题填满候选池。正文只取最终入选项。
        rank = f"row_number() OVER (PARTITION BY topic ORDER BY {order})" if group == "近期" else "1"
        rows = db.execute(f"""WITH candidates AS (
                SELECT v.vid,v.vuid,v.importance,v.created_at,m.state,{relevance} AS relevance,
                       coalesce(json_extract(v.tags_json,'$[0]'),m.slot,m.kind) AS topic
                FROM memory m JOIN current_version v USING(mid) WHERE {pool} AND {where}
            ), ranked AS (
                SELECT *,{rank} AS turn FROM candidates
            ), bounded AS (
                SELECT * FROM ranked ORDER BY turn,{order} LIMIT ?
            ), selected AS (
                SELECT vid,row_number() OVER (ORDER BY turn,{order}) AS position FROM bounded
            )
            SELECT {fields} FROM selected s JOIN version v ON s.vid=v.vid JOIN memory m USING(mid)
            ORDER BY s.position""", (*match_args, *args, limit))
        append(group, rows)
    return groups


def _select(groups, budget):
    # 每档预留 5/10/15 个近期线索名额，每个话题最多占其中 40%。
    quota = 2 * (budget // 1100)
    buckets = defaultdict(deque)
    for topic, item in groups["近期"]:
        buckets[topic].append(item)
    groups["近期"].clear()
    # 各话题先各取一条，再考虑同话题的第二条，避免预算先被连续任务耗尽。
    for _ in range(quota):
        for topic, bucket in buckets.items():
            if len(groups["近期"]) >= quota * 5 // 2:
                break
            if bucket:
                groups["近期"].append((topic, bucket.popleft()))
    order = ("红线", "更正", "交接", "背景", "近况", "近期")
    while any(groups.values()):
        for section in order:
            if groups[section]:
                yield groups[section].popleft()[1]


def _brief_window(result, item, budget):
    """按 JSON 转义后的实际字符数找最长前缀。-1 表示连身份都放不下。"""
    body = item["body"]
    low, high = 0, min(len(body), budget // 7)
    # 先排除连空正文都放不下的候选，避免窗口已满后仍逐项做多轮自计费。
    trial = dict(result, items=[*result["items"], dict(item, body="")], budget=dict(result["budget"]))
    if len(compact(trial)) > budget:
        return -1, None
    best = None
    while low <= high:
        size = (low + high) // 2
        text = body if size == len(body) else body[:size] + ("…" if size else "")
        candidate = dict(item, body=text)
        trial["items"][-1] = candidate
        if account(trial)["budget"]["used"] <= budget:
            best = candidate
            low = size + 1
        else:
            high = size - 1
    return high, best


def build_brief(hub, scope=None, *, workspace_path=None, mode="normal", tier="standard",
                session_id=None, query="", actor_instance=None, _agent=None, shared_routes=()):
    query = validated_query(query)
    if tier not in BUDGETS:
        invalid("简报档位或查询无效")
    budget = BUDGETS[tier]
    with ExitStack() as stack, hub.db.read_strict() as db, checked_sources(hub, db):
        state = hub.local_state.project_snapshot()
        resolution = resolve_scope(db, state, explicit_scope=scope, workspace_path=workspace_path,
                                   paths=hub.runtime)
        scope = resolution["scope"] or "global"
        if scope in state["archived_scopes"]:
            scope = "global"
        gate = Eligibility(hub, db, scope)
        groups = _candidates(db, scope, mode, query, now(), gate.sql)
        current = revisions(db, [item["vuid"] for pool in groups.values() for _, item in pool]) if session_id else {}
        receipt = stack.enter_context(delivery(hub, actor_instance or _agent, session_id, scope, mode))
        # 指纹定长，去重后仍按实际下发的外层 JSON 结算字符数。
        result = dict(scope=scope, mode=mode, tier=tier, items=[], brief_digest="0"*64,
                      budget=dict(unit="characters", limit=budget, used=0))
        if mode != "independent":
            result.update(gate.notice)
        if mode != "independent" and Archive(hub).path.exists():
            from .dreaming import Dreaming
            for fact in Dreaming(hub).current(scope):
                if fact["kind"] not in ("fact", "decision"):
                    continue
                section = "更正" if (fact["cid"], fact["text"]) in gate.priority else "近期"
                groups[section].append((fact["slot"] or fact["kind"], dict(
                    section=section, cid=fact["cid"], vuid=fact["vuid"], kind=fact["kind"],
                    body=fact["text"], event_time=fact["event_time"])))
            hint = suggestion(hub, scope, query, mode, {}, shared_routes=shared_routes)
            if hint and len(compact(hint)) <= budget // 3:
                result["dormant"] = hint
        revalidate(receipt, current)
        seen = set(receipt.get("seen", ())).union(receipt.get("handoffs", ()))
        abbreviated = set()
        for item in _select(groups, budget):
            incomplete = item.pop("abbreviated", False)
            guard = item["section"] in ("红线", "已否决，禁止采用")
            minimum = min(40, len(item["body"]))
            size, candidate = _brief_window(result, item, budget)
            if guard and size < minimum and "dormant" in result:
                del result["dormant"]
                size, candidate = _brief_window(result, item, budget)
            if candidate is None or (not guard and size < minimum):
                continue
            result["items"].append(candidate)
            if incomplete or len(item["body"]) > size:
                abbreviated.add(item["vuid"])
        result["brief_digest"] = _digest([result["items"], result.get("dormant")])
        # 先确定稳定的预算窗口，再计算差集，避免重复唤醒逐页灌入旧内容。
        result["items"] = [r for r in result["items"] if r["vuid"] not in (receipt.get("events", ()) if "cid" in r else seen)]
        if "dormant" in result and _hint_key(result["dormant"]) in receipt.get("dormant", ()):
            del result["dormant"]
        account(result)
        delivered(receipt, result, abbreviated=abbreviated - seen,
                  current={r["vuid"]: current[r["vuid"]] for r in result["items"] if r["vuid"] in current})
        return result
