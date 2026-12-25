"""分层唤醒。会话账本只保存散列和实际下发的版本标识。"""
from collections import defaultdict, deque
from contextlib import contextmanager
from hashlib import sha256
import json

from .archive import Archive
from .config import data_path
from .coordination import read_state, save_state
from .db import file_lock
from .models import compact, invalid, line, now
from .scope import is_reserved_scope, resolve_scope
from .search import INDEPENDENT_SQL, _filters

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


def delivered(receipt, result):
    versions = [item["vuid"] for item in result["items"]]
    if hint := result.get("dormant"):
        versions.append(hint["id"])
    receipt["seen"] = (receipt.get("seen", []) + versions)[-2048:]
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
        rules = db.execute(f"""SELECT v.title FROM memory m JOIN current_version v USING(mid)
            WHERE m.scope='global' AND m.archived_at IS NULL AND m.constraint_level='redline'
            AND (v.expires_at IS NULL OR v.expires_at>?) AND {INDEPENDENT_SQL}
            ORDER BY v.importance DESC,v.vid DESC LIMIT 5""", (now(),))
        titles = "、".join(r[0] for r in rules)
    return (f"全局红线摘要：{titles[:140]}。活跃项目：{names[:140]}。"
            '首轮按当前 workspace_path 调用一次 memory_brief 或 memory_meta(detail="compact")，'
            '独立审视须传 mode="independent"。')


def suggestion(hub, scope, query, mode, receipt):
    if mode != "independent" and query and Archive(hub).path.exists():
        from .dreaming import Dreaming
        hint = Dreaming(hub).suggest(scope, query)
        if hint and hint["id"] not in receipt.get("seen", ()):
            return hint


def _candidates(db, scope, mode, query, clock, tombstones):
    where, args = _filters(scope, True, None, (), clock)
    if mode == "independent":
        where += " AND " + INDEPENDENT_SQL
    rows = db.execute(f"""SELECT m.kind,m.scope,m.slot,m.mid,m.constraint_level,v.vuid,
        v.title,v.body,v.evidence_json,v.tags_json,v.created_at
        FROM memory m JOIN current_version v USING(mid) WHERE {where}
        AND m.state IN ('active','implemented')
        ORDER BY instr(lower(v.title||v.tags_json||v.body),lower(?))>0 DESC,
            v.importance DESC,v.created_at DESC,v.vid DESC""", (*args, query))
    groups = defaultdict(deque)
    for row in rows:
        if tombstones and tombstones.blocks_memory(row["mid"], row["slot"], row["vuid"],
                                                  row["title"], row["body"], row["evidence_json"]):
            continue
        if row["constraint_level"] == "redline":
            group = "红线"
        elif row["scope"] == "global" or row["constraint_level"] == "core":
            group = "背景"
        elif row["kind"] in ("decision", "handoff"):
            group = "近况"
        else:
            group = "近期"
        tags = json.loads(row["tags_json"])
        topic = (tags or [row["slot"] or row["kind"]])[0]
        item = dict(section=group, mid=row["mid"], vuid=row["vuid"], title=row["title"][:90],
                    body=row["body"][:600], kind=row["kind"])
        if mode == "resume" and row["kind"] == "handoff":
            group = "交接"
        groups[group].append((topic, item))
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
    order = ("红线", "交接", "背景", "近况", "近期")
    while any(groups.values()):
        for section in order:
            if groups[section]:
                yield groups[section].popleft()[1]


def build_brief(hub, scope=None, *, workspace_path=None, mode="normal", tier="standard",
                session_id=None, query="", actor_instance=None, _agent=None):
    if tier not in BUDGETS or not isinstance(query, str) or len(query) > 512:
        invalid("简报档位或查询无效")
    budget = BUDGETS[tier]
    state = hub.local_state.project_snapshot()
    tombstones = hub.archive.tombstone_filter()
    with hub.db.read_strict() as db:
        resolution = resolve_scope(db, state, explicit_scope=scope, workspace_path=workspace_path,
                                   paths=hub.runtime)
        scope = resolution["scope"] or "global"
        if scope in state["archived_scopes"]:
            scope = "global"
        groups = _candidates(db, scope, mode, query, now(), tombstones)
    with delivery(hub, actor_instance or _agent, session_id, scope, mode) as receipt:
        result = dict(scope=scope, mode=mode, tier=tier, items=[], brief_digest="0"*64)
        if mode != "independent" and Archive(hub).path.exists():
            from .dreaming import Dreaming
            for fact in Dreaming(hub).current(scope):
                groups["近期"].append((fact["slot"] or fact["kind"], dict(
                    section="近期", cid=fact["cid"], vuid=fact["vuid"], kind=fact["kind"],
                    body=fact["text"], event_time=fact["event_time"])))
            hint = suggestion(hub, scope, query, mode, {})
            if hint and len(compact(hint)) <= budget // 3:
                result["dormant"] = hint
        seen = set(receipt.get("seen", ()))
        for item in _select(groups, budget):
            body = item["body"]
            item["body"] = ""
            space = budget - len(compact(result)) - len(compact(item)) - 1
            if space < min(40, len(body)):
                continue
            size = min(space, budget // 7)
            item["body"] = body if len(body) <= size else body[:size-1] + "…"
            if len(compact(dict(result, items=result["items"]+[item]))) <= budget:
                result["items"].append(item)
        result["brief_digest"] = _digest([result["items"], result.get("dormant")])
        # 先确定稳定的预算窗口，再计算差集，避免重复唤醒逐页灌入旧内容。
        result["items"] = [r for r in result["items"] if r["vuid"] not in seen]
        if "dormant" in result and result["dormant"]["id"] in seen:
            del result["dormant"]
        delivered(receipt, result)
        return result
