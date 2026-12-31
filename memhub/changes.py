"""主库的变更凭据。只存差异与稳定引用，历史值不参与资格判断。"""
from collections import defaultdict
from datetime import datetime
import json
import re
import sqlite3
import uuid

from .models import LEVELS, STATES, HubError, compact, expiration, invalid, is_uuid4, meta_revision, now


_FIELDS = ("scope", "visibility", "pinned", "constraint_level", "state", "archived_at",
           "review_after", "expires_at")
_COLUMNS = ("change_id mid vuid prev_meta_revision next_meta_revision before_json after_json "
            "operation source_ref_json recorded_at occurred_at effective_at origin_device backfilled").split()
_INSERT = f"INSERT INTO memory_change({','.join(_COLUMNS)}) VALUES({','.join(':'+k for k in _COLUMNS)})"


def snapshot(conn, mid):
    return conn.execute("""SELECT m.*,v.vid,v.vuid,v.parent_vuid,v.review_after,v.expires_at
        FROM memory m JOIN current_version v USING(mid) WHERE m.mid=?""", (mid,)).fetchone()


# 应用资格比较正文的生效时刻。单独置顶、归档等记录不能重置这个时钟。
def effective_at_sql(version="v"):
    return f"""coalesce((SELECT c.effective_at FROM memory_change c
        WHERE c.mid={version}.mid AND c.vuid={version}.vuid
          AND json_type(c.source_ref_json,'$.parent_vuid') IS NOT NULL),
        {version}.created_at)"""


def _occurred(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}(-[0-9]{2})?", value):
        try:
            datetime.fromisoformat(value + ("-01" if len(value) == 7 else ""))
            return value
        except ValueError:
            invalid("原话日期无效")
    return expiration(value, "occurred_at")


def save(conn, mid, before, operation, device, *, stamp=None, source=None, version=False,
         occurred_at=None, effective_at=None, backfilled=False):
    if not conn.in_transaction:
        raise HubError("DB_MODE", "变更凭据必须与主记录在同一事务提交")
    if type(backfilled) is not bool:
        invalid("backfilled 必须为布尔值")
    current = snapshot(conn, mid)
    stamp = stamp or now()
    ref = dict(source or {})
    if version:
        # 仅创建正文的事件带此键，None 表示首版。单改权限不能伪装成版本起点。
        ref["parent_vuid"] = current["parent_vuid"]
    changed = [k for k in _FIELDS if before is None or before[k] != current[k]]
    old = {k: before[k] for k in changed} if before else {}
    new = {k: current[k] for k in changed}
    if version and before and not conn.execute("""SELECT 1 FROM memory_change WHERE mid=? AND vuid=?
            AND json_type(source_ref_json,'$.parent_vuid') IS NOT NULL""", (mid, before["vuid"])).fetchone():
        # 跨越旧库时只锚定本次写出的新版本，不给前一版补历史。
        new["state"] = current["state"]
    conn.execute(_INSERT, dict(change_id=uuid.uuid4().hex, mid=mid, vuid=current["vuid"],
                 prev_meta_revision=meta_revision(before) if before else None,
                 next_meta_revision=meta_revision(current), before_json=compact(old), after_json=compact(new),
                 operation=operation, source_ref_json=compact(ref), recorded_at=stamp, occurred_at=_occurred(occurred_at),
                 effective_at=expiration(effective_at, "effective_at") or stamp,
                 origin_device=device, backfilled=int(backfilled)))


def history(conn, mid):
    """以版本父链恢复状态。跨端时钟及 SQLite 行号只影响展示顺序。"""
    events = defaultdict(list)
    for row in conn.execute("SELECT * FROM memory_change WHERE mid=? ORDER BY recorded_at,change_id", (mid,)):
        item = dict(row)
        for key in ("before", "after", "source_ref"):
            item[key] = json.loads(item.pop(key + "_json"))
        item["backfilled"] = bool(item["backfilled"])
        events[item["vuid"]].append(item)
    result = {}
    proven = set()
    for vuid, parent in conn.execute("SELECT vuid,parent_vuid FROM version WHERE mid=? ORDER BY rev", (mid,)):
        rows = events[vuid]
        starts = [r for r in rows if "parent_vuid" in r["source_ref"] and r["source_ref"]["parent_vuid"] == parent]
        state = None
        if len(starts) == 1:
            start = starts[0]
            state = start["after"].get("state")
            if state is None and parent in result and start["prev_meta_revision"] in proven:
                state = result[parent]["historical_state"]
            # 同一版本可有多个设备独立修改权限。仅沿可证实的修订关系继承状态。
            edges = defaultdict(list)
            for event in rows:
                if "parent_vuid" not in event["source_ref"] and "state" not in event["after"]:
                    edges[event["prev_meta_revision"]].append(event["next_meta_revision"])
            pending = [start["next_meta_revision"]]
            proven = set()
            while pending:
                revision = pending.pop()
                if revision not in proven:
                    proven.add(revision)
                    pending.extend(edges.get(revision, ()))
        else:
            proven = set()
        result[vuid] = dict(historical_state=state, state_known=state is not None, changes=rows)
    return result


def merge(conn, rows):
    """变更 ID 不可重用，内容碰撞必须中止整个合并。"""
    added = 0
    for row in rows:
        old = conn.execute("SELECT * FROM memory_change WHERE change_id=?", (row["change_id"],)).fetchone()
        if old is None:
            conn.execute(_INSERT, dict(row))
            added += 1
        elif dict(old) != dict(row):
            raise HubError("INVALID_SNAPSHOT", "同一变更标识对应不同内容，已停止合并")
    return added


def _valid_delta(delta):
    return (isinstance(delta, dict) and delta.keys() <= set(_FIELDS)
            and delta.get("state", "active") in STATES and delta.get("constraint_level", "none") in LEVELS
            and delta.get("visibility", "private") in ("shareable", "private")
            and type(delta.get("pinned", 0)) is int and delta.get("pinned", 0) in (0, 1)
            and all(isinstance(v, str) and len(v) <= 256 or v is None and k in (
                "archived_at", "review_after", "expires_at") for k, v in delta.items() if k != "pinned"))


def _check_detached(conn, error):
    """链外事件必须能追溯到确切的冲突版本，或有主链依据的取回、裁决回执。"""
    missing = set()
    for mid, vuid, owner in conn.execute("""SELECT DISTINCT c.mid,c.vuid,v.mid
            FROM memory_change c LEFT JOIN version v ON v.vuid=c.vuid WHERE c.mid IS NOT v.mid"""):
        if owner is not None:
            raise error
        missing.add((mid, vuid))
    if not missing:
        return
    for column in ("local_json", "remote_json"):
        for mid, vuid in conn.execute(f"""SELECT json_extract(v.value,'$.mid'),json_extract(v.value,'$.vuid')
                FROM sync_conflict s,json_each(s.{column},'$.versions') v
                WHERE json_extract(v.value,'$.mid')=json_extract(s.{column},'$.memory.mid')"""):
            missing.discard((mid, vuid))
    # 回执本身也可能在后来退出主链。只沿已经证实的版本展开，孤立回执不能自证。
    edges = defaultdict(list)
    for mid, vuid, operation, raw in conn.execute("""SELECT mid,vuid,operation,source_ref_json
            FROM memory_change WHERE operation IN ('restore','resolve')"""):
        ref = json.loads(raw)
        if operation == "restore":
            edges[mid, vuid].append((mid, ref["source_vuid"]))
        edges[mid, vuid].extend((mid, other) for other in ref.get("linked_vuids", ()))
    pending = [key for key in edges if key not in missing]
    while pending:
        for target in edges.pop(pending.pop(), ()):
            if target in missing:
                missing.remove(target)
                pending.append(target)
    if missing:
        raise error


def validate_changes(conn):
    """快照、迁移和逻辑恢复共用的校验。允许单条取回携带主链之外的原版本引用。"""
    from . import ideas
    error = HubError("INVALID_SNAPSHOT", "变更历史结构、字段或引用无效")
    if ({r[1] for r in conn.execute("PRAGMA table_info(memory_change)")} != set(_COLUMNS)
            or [r[1] for r in conn.execute("PRAGMA table_info(memory_change)") if r[5]] != ["change_id"]
            or [r[2] for r in conn.execute("PRAGMA index_info(memory_change_mid_time)")] != ["mid", "recorded_at"]):
        raise error
    try:
        for r in conn.execute("SELECT * FROM memory_change"):
            ref = json.loads(r["source_ref_json"])
            if (not is_uuid4(r["change_id"]) or not is_uuid4(r["vuid"])
                    or not re.fullmatch("[a-f0-9]{32}", r["mid"])
                    or not re.fullmatch("[a-f0-9]{64}", r["next_meta_revision"])
                    or r["prev_meta_revision"] is not None and not re.fullmatch("[a-f0-9]{64}", r["prev_meta_revision"])
                    or not _valid_delta(json.loads(r["before_json"])) or not _valid_delta(json.loads(r["after_json"]))
                    or not isinstance(ref, dict) or ref.keys() - {
                        "parent_vuid", "source_mid", "source_vuid", "snapshot_id", "resolution", "history_gap",
                        "linked_vuids", "idea"}
                    or ("idea" in ref) != (r["operation"] in ideas.OPERATIONS)
                    or "idea" in ref and (not ideas.valid_ref(ref["idea"]) or set(ref) != {"parent_vuid", "idea"})
                    or "source_mid" in ref and not re.fullmatch("[a-f0-9]{32}", ref["source_mid"])
                    or any(not is_uuid4(v) for k, v in ref.items()
                           if k not in ("source_mid", "resolution", "history_gap", "linked_vuids", "idea")
                           and not (k == "parent_vuid" and v is None))
                    or ref.get("resolution") not in (None, "db", "file", "keep_local", "keep_remote", "merged", "archive_both")
                    or type(ref.get("history_gap", False)) is not bool
                    or not re.fullmatch("[a-z_]{1,48}", r["operation"]) or not r["origin_device"]
                    or not expiration(r["recorded_at"]) or not expiration(r["effective_at"])
                    or _occurred(r["occurred_at"]) != r["occurred_at"] or r["backfilled"] not in (0, 1)):
                raise error
            if r["operation"] == "restore" and not {"snapshot_id", "source_vuid", "history_gap", "parent_vuid"} <= ref.keys():
                raise error
            if "linked_vuids" in ref:
                linked = ref["linked_vuids"]
                if (not isinstance(linked, list) or not all(map(is_uuid4, linked))
                        or not (r["operation"] == "restore" or r["operation"] == "resolve"
                                and ref.get("resolution") in ("keep_local", "keep_remote", "merged", "archive_both"))):
                    raise error
        if conn.execute("""SELECT 1 FROM memory_change c JOIN version v ON v.vuid=c.vuid
                WHERE json_type(c.source_ref_json,'$.parent_vuid') IS NOT NULL
                GROUP BY c.vuid HAVING count(*)<>1
                    OR json_extract(c.source_ref_json,'$.parent_vuid') IS NOT v.parent_vuid LIMIT 1""").fetchone():
            raise error
        _check_detached(conn, error)
        ideas.validate_snapshot(conn, error)
    except (ValueError, TypeError, RecursionError, sqlite3.Error, HubError) as exc:
        if exc is error:
            raise
        raise error from exc
