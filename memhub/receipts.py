"""本机请求回执。与主库同事务生效，跨库只认能核对的持久身份。"""
from hashlib import sha256
import json

from .models import LEVELS, STATES, HubError, compact, invalid, now


# 老版本摘要保留参数顺序。收尾计划按相同的显式默认值展开，只对写入语义签名。
_FIELDS = {
    "record": dict(scope=None, kind=None, title=None, body=None, slot=None, tags=None, importance=0.5,
                   actor="user", reason="", expires_at=None, visibility="shareable", pinned=0),
    "supersede": dict(mid=None, expected_vid=None, title=None, body=None, tags=None, actor="user",
                      reason="", importance=None, expires_at=None, expected_vuid=None, pinned=None, visibility=None),
    "archive": dict(mid=None, archived=None, expected_vid=None, expected_vuid=None, actor="agent", reason=""),
}


def import_fields(item):
    return {k: v for k, v in item.items() if k not in ("force", "request_id")}


def request_digest(operation, payload, workspace_path=None, *, expected_meta=None):
    if operation == "import":
        payload = {"item": import_fields(payload["item"])}
    extra = {k: payload[k] for k in ("constraint_level", "state", "review_after", "evidence",
                                     "occurred_at", "effective_at", "backfilled")
             if payload.get(k) is not None}
    if operation in _FIELDS:
        payload = {k: payload.get(k, default) for k, default in _FIELDS[operation].items()}
        payload.update(extra)
        if operation == "record":
            payload["pinned"] = int(payload["pinned"])
    omitted = dict(expected_vuid=None, visibility="shareable", pinned=0, must_do=None, optional_suggestions=None)
    omitted.update(constraint_level=None, state=None, review_after=None, evidence=None,
                   occurred_at=None, effective_at=None, backfilled=False)
    if operation == "supersede" or (operation == "handoff" and (
            payload["expected_vid"] is not None or payload["expected_vuid"] is not None)):
        omitted.update(visibility=None, pinned=None)
    params = {k: v for k, v in payload.items() if k not in omitted or v != omitted[k]}
    if operation in ("record", "handoff") and payload["scope"] is None:
        params["workspace_path"] = workspace_path
    if expected_meta is not None:
        params["expected_meta"] = expected_meta
    try:
        raw = json.dumps([operation, params], ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                         sort_keys=operation in ("import", "import_batch", "idea"))
        return sha256(raw.encode()).hexdigest()
    except (TypeError, ValueError, RecursionError):
        invalid("参数必须可编码为 JSON")


def _unverified():
    raise HubError("RECEIPT_UNVERIFIED", "此请求已有本机记录，但无法核实全部结果。请先核对，不能自动重做")


def _decode(raw):
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def reservation(conn, key):
    return conn.execute("SELECT result_json FROM request_log WHERE request_id=? AND payload_hash='reserved'",
                        (key,)).fetchone()


def lookup(conn, key, digest):
    row = conn.execute("SELECT payload_hash,result_json FROM request_log WHERE request_id=?", (key,)).fetchone()
    if row is None:
        return None
    if row[0] != digest:
        raise HubError("IDEMPOTENCY_CONFLICT", "request_id 已用于其他参数")
    data = _decode(row[1])
    if not data or data.get("_unverified"):
        _unverified()
    return data


def save(conn, key, digest, result, *, effects=None):
    data = dict(result)
    if data.pop("scope_alignment", None):
        data["_alignment"] = True  # 只记提示曾出现，交付时再按本次工作区检查。
    if effects is not None:
        data["_effects"] = effects
    conn.execute("INSERT INTO request_log VALUES(?,?,?,?)", (key, digest, compact(data), now()))


def _version(conn, ref):
    if not isinstance(ref, dict) or not isinstance(ref.get("mid"), str):
        return None
    if "vuid" not in ref and type(ref.get("vid")) is int and type(ref.get("rev")) is int:
        # 仅在旧库迁至 v4 时，原版号被保留并带有明确的迁移来源。
        old = conn.execute("""SELECT vuid FROM version WHERE mid=? AND vid=? AND rev=? AND origin_device='legacy'""",
                           (ref["mid"], ref["vid"], ref["rev"])).fetchone()
        if old:
            ref["vuid"] = old[0]
    if not isinstance(ref.get("vuid"), str):
        return None
    row = conn.execute("""SELECT v.vid,v.rev,v.parent_vuid,v.origin_device,v.title,v.body,v.tags_json,
        v.importance,v.actor,v.reason,v.created_at,v.expires_at,v.review_after,v.evidence_json
        FROM version v WHERE v.mid=? AND v.vuid=?""",
                       (ref["mid"], ref["vuid"])).fetchone()
    if row is not None and all(key not in ref or ref[key] == row[key] for key in ("rev", "parent_vuid", "origin_device")):
        return row


def verify_version(conn, request_id, vuid):
    """只核验调用方持有的请求与版本组合，不返回历史正文。"""
    row = conn.execute("SELECT result_json FROM request_log WHERE request_id=? AND payload_hash!='reserved'",
                       (request_id,)).fetchone()
    data = _decode(row[0]) if row else {}
    version = _version(conn, data)
    if data.get("_unverified") or data.get("vuid") != vuid or version is None:
        return dict(verified=False)
    current = conn.execute("SELECT vuid FROM current_version WHERE mid=?", (data["mid"],)).fetchone()
    return dict(verified=True, current=bool(current and current[0] == vuid), rev=version["rev"])


def confirmed_mid(conn, key, digest):
    try:
        result = lookup(conn, key, digest)
    except HubError as exc:
        if exc.code != "IDEMPOTENCY_CONFLICT":
            raise
        return None
    if result is None:
        return None
    if _version(conn, result) is None:
        _unverified()
    return result["mid"]


def replay(conn, data):
    # 只回放历史操作状态。不信任旧 JSON 中的标题、正文、附件、路径或未知字段。
    row = _version(conn, data)
    if row is None:
        _unverified()
    result = dict(mid=data["mid"], vuid=data["vuid"], vid=row["vid"], rev=row["rev"],
                  parent_vuid=row["parent_vuid"], origin_device=row["origin_device"])
    if data.get("sync_status") in ("synced", "pending"):
        result["sync_status"] = data["sync_status"]
    if data.get("binding_status") == "pending":
        result["binding_status"] = "pending"
    if data.get("scope_archived") is True:
        result["scope_archived"] = True
    if "archived_at" in data:
        if data.get("constraint_level") in LEVELS and data.get("state") in STATES:
            result.update(constraint_level=data["constraint_level"], state=data["state"])
        for key in ("archived_at", "meta_updated_at", "meta_device"):
            if key in data:
                result[key] = data[key]
    if "scope" in data or "visibility" in data:
        current = conn.execute("SELECT scope,visibility FROM memory WHERE mid=?", (data["mid"],)).fetchone()
        if data.get("scope") == current["scope"] and current["visibility"] == "shareable":
            result["scope"] = current["scope"]
        if "visibility" in data:
            result["visibility"] = current["visibility"]
    return result


def _remap(live, dest, data):
    if data.get("_batch") is True or "_reserved" in data:
        return True
    if data.get("_unverified") or ("visibility" in data and "_effects" not in data):
        # 旧升格和移动只保存了目标，无法确定是否还修改了来源。
        return False
    refs = data.get("_effects", [])
    if not isinstance(refs, list):
        return False
    if "mid" in data:
        refs = [data, *refs]
    elif data.get("imported") != len(refs):
        return False
    for ref in refs:
        before, after = _version(live, ref), _version(dest, ref)
        # 两个本地 vid 可不同，父链以 parent_vuid 核验。
        if before is None or after is None or before[1:] != after[1:]:
            return False
        if "archived_at" in ref:
            # 置顶或范围变化不会改写归档时间；只要归档效果仍可证实就可回放。
            meta = "SELECT archived_at FROM memory WHERE mid=?"
            actual = dest.execute(meta, (ref["mid"],)).fetchone()
            if actual[0] != ref["archived_at"] and actual != live.execute(meta, (ref["mid"],)).fetchone():
                return False
        if ref is data:
            data["vid"] = after["vid"]
    return True


def checkpoint(conn, last):
    # 中断后可新增请求或补写同步状态，核对范围只到本次替换时的最后一条。
    digest = sha256()
    for row in conn.execute("""SELECT rowid,request_id,payload_hash,created_at,
            json_remove(result_json,'$.sync_status','$.binding_status') FROM request_log
            WHERE rowid<=? ORDER BY rowid""", (last,)):
        digest.update(compact(tuple(row)).encode())
    return digest.hexdigest()


def carry_over(live, dest):
    """仅在最终写锁内调用。快进和分叉共用，一并提交替换意图。"""
    last = 0
    for key, digest, raw, stamp in live.execute("SELECT * FROM request_log ORDER BY rowid"):
        data = _decode(raw)
        if not _remap(live, dest, data):
            data["_unverified"] = True
        last = dest.execute("INSERT INTO request_log VALUES(?,?,?,?)",
                            (key, digest, compact(data), stamp)).lastrowid
    return dict(last=last, sha256=checkpoint(dest, last))
