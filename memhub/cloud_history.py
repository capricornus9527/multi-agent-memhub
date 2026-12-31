"""私人快照的本机回看。只读隔离副本，取回单条内容仍通过当前记忆的普通续写入口。"""
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re

from . import changes, ideas, lineage
from .cloud import _catalog
from .db import file_lock
from .migration_db import _reader
from .models import HubError, compact, invalid, is_uuid4, meta_revision
from .service import _check_mid


def _summary(manifest):
    return {k: manifest[k] for k in ("snapshot_id", "device_id", "created_at", "zip_sha256",
                                     "memory_count", "version_count", "has_open_conflicts")}


@contextmanager
def _snapshot(cloud, directory, manifest, expected_sha256=None):
    if not manifest:
        raise HubError("NOT_FOUND", "未找到该快照的有效清单，请核对同步进度")
    if expected_sha256 is not None and manifest["zip_sha256"] != expected_sha256:
        raise HubError("VERSION_CONFLICT", "快照与预览不符，请重新核对")
    with cloud._temp(directory) as temp:
        path, _ = cloud._receive(directory, manifest, Path(temp))
        with _reader(path) as conn:
            yield conn


def _selection(cloud, snapshot, mid):
    source = snapshot.execute(f"SELECT * FROM memory m WHERE mid=? AND {ideas.ordinary_sql()}",
                              (_check_mid(mid),)).fetchone()
    if not source:
        raise HubError("NOT_FOUND", "该快照中没有这条记忆")
    with cloud.db.read_strict() as live:
        linked = lineage.source_edges(snapshot, mid) <= lineage.source_edges(live, mid)
        current = live.execute(f"""SELECT m.*,v.vuid,v.title,v.body,{ideas.ordinary_sql()} AS ordinary FROM memory m
                                  JOIN current_version v USING(mid) WHERE m.mid=?""", (mid,)).fetchone()
        if current and not current["ordinary"]:
            raise HubError("NOT_FOUND", "该快照中没有这条记忆")
    # 先核对整条状态，取回时再检查所选版本当时的资格。
    eligible = (linked and current is not None and current["archived_at"] is None
                and all(source[k] == current[k] for k in ("scope", "kind", "slot"))
                and ("state" not in source.keys() or source["state"] == current["state"]))
    return dict(mid=mid, scope=source["scope"], visibility=source["visibility"], state=source["state"],
                can_restore=eligible, current_state=current and current["state"],
                current_vuid=current and current["vuid"], current_meta=current and meta_revision(current),
                current_visibility=current and current["visibility"], current_title=current and current["title"],
                current_body=current and current["body"])


def history(cloud, snapshot_id=None, *, mid=None, limit=50, offset=0):
    """依次查看快照清单、快照内各记忆的标题、所选记忆的版本。清单不代表包体已经验证。"""
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset < 2**63:
        invalid("分页参数 limit 需为 1..100，offset 需为非负整数")
    if (snapshot_id is not None or mid is not None) and not is_uuid4(snapshot_id):
        invalid("请选择有效的快照")
    with file_lock(cloud.lock):
        directory = cloud._directory(cloud.state.read_readonly())
        manifests, _, _ = _catalog(directory)
        if snapshot_id is None:
            from .retention import reclaimed

            retired = reclaimed(directory)
            entries = sorted(manifests.values(), key=lambda m: (m["created_at"], m["snapshot_id"]), reverse=True)
            items = [dict(_summary(m), reclaimed=retired.get(m["snapshot_id"]) == m["zip_sha256"])
                     for m in entries[offset:offset + limit]]
            return dict(items=items, total=len(entries))
        manifest = manifests.get(snapshot_id)
        with _snapshot(cloud, directory, manifest) as conn:
            result = _summary(manifest)
            if mid is None:
                ordinary = ideas.ordinary_sql()
                total = conn.execute(f"SELECT count(*) FROM memory m WHERE {ordinary}").fetchone()[0]
                rows = conn.execute(f"""SELECT m.mid,m.scope,m.kind,m.slot,m.visibility,m.archived_at,m.state,
                        v.vuid,v.rev,v.title,v.created_at FROM memory m JOIN current_version v USING(mid)
                        WHERE {ordinary} ORDER BY v.vid DESC LIMIT ? OFFSET ?""", (limit, offset))
                return dict(result, items=[dict(row) for row in rows], total=total)
            result.update(_selection(cloud, conn, mid))
            total = conn.execute("SELECT count(*) FROM version WHERE mid=?", (mid,)).fetchone()[0]
            rows = conn.execute("""SELECT mid,vuid,rev,title,body,created_at,actor,reason FROM version
                                  WHERE mid=? ORDER BY rev DESC LIMIT ? OFFSET ?""", (mid, limit, offset))
            events = changes.history(conn, mid)
            return dict(result, items=[dict(row, **events[row["vuid"]]) for row in rows], total=total,
                        history_gap=any(not v["state_known"] for v in events.values()))


def restore(cloud, snapshot_id, mid, vuid, *, expected_vuid, expected_meta, expected_sha256, request_id=None,
            confirm=False):
    """取回标题、正文及标签。保留当前归档、权重、有效期等属性，只允许收紧可见性。"""
    if confirm is not True or vuid == expected_vuid:
        invalid("请先对照旧版与当前内容，再明确确认取回")
    _check_mid(mid)
    if (not all(is_uuid4(k) for k in (snapshot_id, vuid, expected_vuid))
            or not all(isinstance(k, str) and re.fullmatch("[0-9a-f]{64}", k)
                       for k in (expected_sha256, expected_meta))):
        invalid("须指定快照、来源版本及当前正文和属性的预览凭据")
    with file_lock(cloud.lock):
        directory = cloud._directory(cloud.state.read_readonly())
        manifests, _, _ = _catalog(directory)
        with _snapshot(cloud, directory, manifests.get(snapshot_id), expected_sha256) as conn:
            entry = _selection(cloud, conn, mid)
            edges = lineage.source_edges(conn, mid)
            if not entry["can_restore"]:
                raise HubError("VERSION_CONFLICT", "当前链、派生来源、归属、资格或归档状态不符，请先核对并合并快照")
            row = conn.execute("SELECT title,body,tags_json FROM version WHERE mid=? AND vuid=?",
                               (mid, vuid)).fetchone()
            if not row:
                raise HubError("NOT_FOUND", "所选版本不属于这份快照中的该条记忆")
            evidence = changes.history(conn, mid)[vuid]
            if evidence["state_known"] and evidence["historical_state"] != entry["state"]:
                raise HubError("VERSION_CONFLICT", "所选历史版本的资格与当前不符，请先核对")
            rows = conn.execute("SELECT * FROM memory_change WHERE mid=?", (mid,)).fetchall()
            ref = dict(snapshot_id=snapshot_id, source_vuid=vuid, history_gap=not evidence["state_known"])
            # 保留验证过的远端版本引用，不改写原始变更 ID 或给本地链补造正文。
            with cloud.db.read_strict() as live:
                local = {r[0] for r in live.execute("SELECT vuid FROM version WHERE mid=?", (mid,))}
            linked = {r["vuid"] for r in rows} - local - {vuid}
            if linked:
                ref["linked_vuids"] = sorted(linked)
            from .archive_backup import guard_snapshot
            guard_snapshot(cloud.hub, directory, conn, vuid=vuid)
        if request_id is None:
            intent = [snapshot_id, expected_sha256, mid, vuid, expected_vuid, expected_meta]
            request_id = "history-" + sha256(compact(intent).encode()).hexdigest()
        # 目标正文及元数据由 Service 在同一写事务中复核。重复操作先核对持久回执。
        result = cloud.hub.supersede(
            mid, expected_vuid=expected_vuid, expected_meta=expected_meta, request_id=request_id,
            title=row["title"], body=row["body"], tags=json.loads(row["tags_json"]), _required_edges=edges,
            visibility="private" if entry["visibility"] == "private" else None,
            reason=f"从私人快照 {snapshot_id} 取回版本 {vuid}", _restore=(ref, rows))
        return dict(result, history_gap=ref["history_gap"], state=entry["state"],
                    visibility="private" if "private" in (entry["visibility"], entry["current_visibility"])
                    else "shareable")
