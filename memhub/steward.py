"""单台设备的手动增量整理。检查不写盘，确认仅覆盖本次看到的版本。"""
from hashlib import sha256
import json
import uuid

from . import platforms, receipts
from .config import data_path
from .context_pack import redact_outbound_text
from .coordination import save_state
from .db import file_lock
from .local_state import unique_keys
from .models import HubError, compact, invalid, line, meta_revision, now, validate_body


def _hash(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _load(path):
    try:
        state = json.loads(path.read_text("utf-8"), object_pairs_hook=unique_keys)
        if (not isinstance(state, dict) or type(state.get("enabled")) is not bool
                or not isinstance(state.get("seen"), dict) or not isinstance(state.get("scopes"), list)
                or not all(isinstance(state.get(k), str) for k in ("host", "owner", "nonce"))):
            raise ValueError
        return state
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise HubError("INVALID_STATE", "整理记录损坏，已保留原文件") from exc


def _owner(hub, host):
    device = hub.local_state.read_readonly().get("device_id")
    platform = platforms._read(hub.root).get(host)
    if not device or not platform:
        raise HubError("NOT_CONFIGURED", "需先初始化本机并登记管家平台")
    return _hash([device, platform, platforms.registration_revision(hub.root)])


def _authorize(hub, state, host):
    if state["host"] != host or state["owner"] != _owner(hub, host):
        raise HubError("FORBIDDEN", "管家平台、登记或设备已变化，请先停用原设置")


def _snapshot(hub, db, scopes):
    # vid 与云盘水位均可能重新分配。按范围重比指纹，不因水位倒退漏掉旧版恢复。
    prefs = hub.local_state.project_snapshot()["project_prefs"]
    stamp, result = now(), {}
    for row in db.execute("""SELECT m.*,v.vuid,v.expires_at,s.updated_at,s.updated_device
            FROM memory m JOIN current_version v USING(mid) LEFT JOIN scope_meta s USING(scope)
            WHERE m.scope IN (SELECT value FROM json_each(?))""", (compact(scopes),)):
        project = prefs.get(row["scope"], {})
        result[row["mid"]] = dict(scope=row["scope"], kind=row["kind"], vuid=row["vuid"],
            meta=meta_revision(row), pinned=row["pinned"], visibility=row["visibility"],
            archived=row["archived_at"] is not None, expired=bool(row["expires_at"] and row["expires_at"] <= stamp),
            project=_hash([row["updated_at"], row["updated_device"], project.get("archived_at"), project.get("pinned")]),
            project_archived=bool(project.get("archived_at")))
    return result


def _page(state, current, limit):
    seen = state["seen"]
    changed = sorted(mid for mid in seen.keys() | current.keys() if seen.get(mid) != current.get(mid))
    page = {mid: current.get(mid) for mid in changed[:limit]}
    token = _hash([state["nonce"], state.get("batch", {}).get("id"), page]) if page else None
    return token, page, len(changed) - len(page)


def _preview(db, mid, old, new):
    if new is None:
        return dict(mid=mid, scope=old["scope"], changes=["removed"])
    changes = []
    if old is None:
        changes.append("new")
    else:
        for key, label in (("vuid", "version"), ("meta", "metadata"), ("scope", "scope"),
                           ("project", "project"), ("expired", "expiry")):
            if new[key] != old[key]:
                changes.append(label)
        if new["archived"] != old["archived"]:
            changes.append("archived" if new["archived"] else "restored")
    item = dict(mid=mid, changes=changes, **new)
    del item["project"]
    if new["visibility"] == "shareable" and not (new["archived"] or new["expired"] or new["project_archived"]):
        row = db.execute("SELECT title,body,reason FROM current_version WHERE mid=?", (mid,)).fetchone()
        for key, value, size in zip(("title", "excerpt", "reason"), row, (100, 240, 120)):
            item[key] = redact_outbound_text(value)[0][:size]
    return item


def _accept(state, mid, result=None):
    # 只记本次已证实的输出。提交后第三方追加的版本和元数据留给下一轮。
    batch = state["batch"]
    previous = batch["pending"].pop(mid)
    batch.pop("flight", None)
    if previous is None:
        state["seen"].pop(mid, None)
        return
    if result:
        previous["vuid"] = result["vuid"]
        if result.get("archived_at"):
            previous.update(archived=True, meta=meta_revision(previous | result))
    state["seen"][mid] = previous


def _recover(db, state):
    flight = state.get("batch", {}).get("flight")
    if flight:
        mid, key, digest = flight
        saved = receipts.lookup(db, key, digest)
        if saved is not None:
            result = receipts.replay(db, saved)
            if result["mid"] != mid:
                raise HubError("RECEIPT_UNVERIFIED", "整理回执与待核条目不符")
            _accept(state, mid, result)
            return True
    return False


def _decisions(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 50:
        invalid("请逐条提交本页的 1..50 项决定")
    choices = {}
    for item in items:
        if not isinstance(item, dict) or item.get("action") not in ("keep", "correct", "archive"):
            invalid("每项需指定 keep、correct 或 archive")
        mid, action = line(item.get("mid"), "mid"), item["action"]
        choice = dict(action=action)
        if action != "keep":
            choice["reason"] = line(item.get("reason"), "reason", 512)
        if action == "correct":
            choice["body"] = validate_body(item.get("body"))
            if not choice["body"].strip():
                invalid("纠偏需要完整正文")
        if item.keys() != choice.keys() | {"mid"} or mid in choices:
            invalid("决定字段不符或包含重复条目")
        choices[mid] = choice
    return choices


def run(hub, action, *, host, scopes=None, review_id=None, items=None, confirm=False, limit=20):
    host = platforms.validate_platform_id(host)
    path = data_path(hub.root, "data", "steward.json")
    if action == "check":
        if type(limit) is not int or not 1 <= limit <= 50:
            invalid("limit 须为 1..50")
        state = _load(path)
        if not state or not state.get("enabled"):
            return dict(status="disabled", items=[], remaining=0, review_id=None)
        _authorize(hub, state, host)
        with hub.db.read_strict() as db:
            _recover(db, state)
            token, page, remaining = _page(state, _snapshot(hub, db, state["scopes"]), limit)
            rows = [_preview(db, mid, state["seen"].get(mid), entry) for mid, entry in page.items()]
        pending = state.get("batch", {}).get("pending")
        status = ("pending" if pending else "review") if page else "unchanged"
        return dict(status=status, review_id=token, items=rows, remaining=remaining)

    if action not in ("configure", "disable", "apply") or confirm is not True:
        invalid("配置、停用和提交整理决定均需明确确认")
    if not hub.db.path.is_file():
        raise HubError("NOT_CONFIGURED", "请先初始化本机记忆库")
    with file_lock(path.with_suffix(".lock")):
        state = _load(path)
        if action == "disable":
            if state and state.get("enabled"):
                if state["host"] != host:
                    raise HubError("FORBIDDEN", "请选择已启用的管家平台")
                state["enabled"] = False
                save_state(path, state)
            return dict(status="disabled")
        if action == "configure":
            if not isinstance(scopes, list) or not scopes:
                invalid("首次整理需要明确选择范围")
            scopes = sorted({line(scope, "scope") for scope in scopes})
            if state and state.get("enabled"):
                _authorize(hub, state, host)
                if scopes != state["scopes"]:
                    invalid("调整范围前请先停用原设置")
            else:
                state = dict(enabled=True, host=host, owner=_owner(hub, host), scopes=scopes,
                             nonce=uuid.uuid4().hex, seen={})
                save_state(path, state)
            return dict(status="configured", host=host, scopes=scopes)
        if not state or not state.get("enabled"):
            raise HubError("NOT_CONFIGURED", "本机未启用管家")
        _authorize(hub, state, host)
        choices = _decisions(items)
        with hub.db.read_strict() as db:
            recovered = _recover(db, state)
            current = _snapshot(hub, db, state["scopes"])
        if recovered:
            save_state(path, state)
        batch = state.get("batch")
        if batch and batch["id"] == review_id:
            if batch["signature"] != _hash(choices):
                raise HubError("IDEMPOTENCY_CONFLICT", "同一批整理不能换参重试")
            if any(current.get(mid) != mark for mid, mark in batch["pending"].items()):
                raise HubError("VERSION_CONFLICT", "未完成项已变化，请重新检查")
        else:
            token, page, _ = _page(state, current, len(choices))
            if not token or token != review_id or page.keys() != choices.keys():
                raise HubError("VERSION_CONFLICT", "请重新检查并确认本页全部变更")
            for mid, mark in page.items():
                if (not mark or mark["archived"] or mark["project_archived"]) and choices[mid]["action"] != "keep":
                    invalid("已移出、已归档的记忆或项目只能确认保留")
            state["batch"] = batch = dict(id=token, signature=_hash(choices), pending=page)

        for mid in list(batch["pending"]):
            _authorize(hub, state, host)
            choice, mark = choices[mid], batch["pending"][mid]
            result = None
            if choice["action"] != "keep":
                if mark["scope"] in hub.local_state.project_snapshot()["archived_scopes"]:
                    raise HubError("VERSION_CONFLICT", "整理期间项目已归档，剩余变更未应用")
                archive = choice["action"] == "archive"
                operation = "archive" if archive else "supersede"
                params = dict(mid=mid, expected_vuid=mark["vuid"], actor="steward/" + host, reason=choice["reason"])
                params.update(dict(archived=True) if archive else dict(body=choice["body"]))
                key = "steward-" + _hash([review_id, mid])
                digest = receipts.request_digest(operation, params, expected_meta=mark["meta"])
                batch["flight"] = [mid, key, digest]
                save_state(path, state)
                method = hub.archive_memory if archive else hub.supersede
                result = method(**params, expected_meta=mark["meta"], request_id=key)
            _accept(state, mid, result)
            save_state(path, state)
        return dict(status="applied", review_id=review_id, processed=len(choices))
