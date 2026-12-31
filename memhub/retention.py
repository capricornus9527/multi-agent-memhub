"""私人快照分级与延迟回收。生产回收还须本机显式授权并通过换机演练。"""
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime
import hashlib
import json
import re
import uuid

from . import cloud_devices as devices
from .catalog import open_file, plain_file, verified_info
from .config import data_path, runtime
from .coordination import read_state, save_state
from .db import SCHEMA_VERSION, file_lock
from .inbox import _delete_handle
from .local_state import unique_keys
from .models import HubError, fault, invalid, is_uuid4


_DAY = 86400
_GRACE = 30 * _DAY
_REASONS = ("favorite", "migration", "verified", "conflict", "undo")


def _require(ok, reason):
    if not ok:
        raise HubError("RETENTION_BLOCKED", reason)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _binding(hub, directory):
    # 不能仅信任可跨机同步的策略文件。换云盘、换设备或同路径重建目录都须重新验证。
    path = data_path(hub.runtime.external(directory))
    info = path.stat()
    return _hash([SCHEMA_VERSION, hub.device_id, str(path).casefold(), info.st_dev, info.st_ino])


def record_verified_recovery(hub, cloud_dir):
    """仅由加密换机沙箱完整恢复成功后调用，不从云端导入回执。"""
    save_state(data_path(hub.root, "data", "verified_recovery.json"),
               dict(verified_recovery=_binding(hub, cloud_dir)))


def _verified(hub, directory):
    receipt = read_state(data_path(hub.root, "data", "verified_recovery.json"))
    return bool(receipt and receipt.get("verified_recovery") == _binding(hub, directory))


def _unlocked(cloud, directory, state):
    paths = cloud.hub.runtime
    if not state["enabled"] or state["owner"] != cloud.hub.device_id:
        return False
    if paths.isolated:
        return runtime(paths.user_root, isolated=True) == paths and directory.is_relative_to(paths.sandbox)
    consent = read_state(data_path(cloud.db.directory, "retention_consent.json"))
    return bool(consent and state.get("epoch") and consent.get("epoch") == state["epoch"]
                and consent.get("binding") == _binding(cloud.hub, directory) and _verified(cloud.hub, directory))


def _read(directory):
    _require("archive_backup" not in {p.casefold() for p in directory.parts}, "禁止在档案目录整理快照")
    path = data_path(directory, "retention", "state.json")
    if path.parent.exists():
        _require(all(p.name == path.name for p in path.parent.iterdir()), "整理目录存在冲突副本或未完成写入")
    try:
        with open_file(path) as f:
            state = json.load(f, object_pairs_hook=unique_keys)
    except FileNotFoundError:
        return dict(enabled=False, owner=None, protected={}, marks={}, reclaimed={}, batch_id=None, last=0)
    except (ValueError, RecursionError) as exc:
        raise HubError("INVALID_STATE", "快照整理记录不完整，暂停回收") from exc
    _require(isinstance(state, dict) and type(state.get("enabled")) is bool and is_uuid4(state.get("owner"))
             and type(state.get("last")) in (int, float) and 0 <= state["last"] < 10**12
             and all(isinstance(state.get(k), dict) for k in ("protected", "marks", "reclaimed"))
             and all(is_uuid4(sid) and reason in _REASONS for sid, reason in state["protected"].items())
             and all(is_uuid4(sid) and isinstance(mark, dict) and mark.get("reason") == "outside_tiers"
                     and type(mark.get("marked_at")) in (int, float) and 0 <= mark["marked_at"] <= state["last"]
                     and type(mark.get("due")) in (int, float) and isinstance(mark.get("zip_sha256"), str)
                     for sid, mark in state["marks"].items())
             and all(is_uuid4(sid) and isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)
                     for sid, digest in state["reclaimed"].items()), "快照整理记录异常")
    return state


def _save(directory, state):
    from .cloud import _publish_json

    path = data_path(directory, "retention", "state.json")
    path.parent.mkdir(exist_ok=True)
    _publish_json(path, state, replace=path.exists())


def reclaimed(directory):
    """快照标识到已回收包摘要，缺少包体本身不能证明已回收。"""
    return _read(directory)["reclaimed"] if directory else {}


def enabled(cloud):
    state = cloud.state.read_readonly()
    if not state.get("cloud_dir"):
        return False
    policy = _read(cloud._directory(state))
    return policy["enabled"] and policy["owner"] == state.get("device_id")


def _tiers(snapshots, at):
    groups, protected = {}, {}
    for sid, row in snapshots.items():
        try:
            created = datetime.fromisoformat(row["created_at"])
        except ValueError as exc:
            raise HubError("RETENTION_BLOCKED", "快照时间格式无效") from exc
        _require(created.tzinfo is not None and created <= at, "快照时间异常，请先核对设备时钟")
        groups.setdefault(row["device_id"], []).append((created.astimezone(UTC), sid))
        if row["has_open_conflicts"] or len(row["parent_snapshot_ids"]) > 1:
            protected[sid] = "conflict"
            protected.update(dict.fromkeys(row["parent_snapshot_ids"], "before_conflict"))
        if any(snapshots[parent]["has_open_conflicts"] for parent in row["parent_snapshot_ids"]):
            protected[sid] = "after_conflict"
    for entries in groups.values():
        weeks, months = set(), set()
        entries.sort(reverse=True)
        protected[entries[-1][1]] = "initial"
        for i, (created, sid) in enumerate(entries):
            if i < 7:
                protected.setdefault(sid, "recent")
            week = ((at.date() - created.date()).days - at.weekday() + created.weekday()) // 7
            month = (at.year - created.year) * 12 + at.month - created.month
            if week < 4 and week not in weeks:
                weeks.add(week)
                protected.setdefault(sid, "weekly")
            if month < 6 and month not in months:
                months.add(month)
                protected.setdefault(sid, "monthly")
    return protected


def _plan(cloud, directory, state, at):
    from .cloud import _blocked, _catalog, _get, _tips, validate_graph

    snapshots, heads, warnings = _catalog(directory)
    records = devices.snapshot(directory)
    participants = {d: r["revision"] for d, r in records.items() if not r["retired"]}
    tips = [h["snapshot_id"] for h in heads.values()]
    reachable = validate_graph(snapshots, *tips)
    validate_graph(snapshots, *snapshots)
    protected = _tiers(snapshots, at)
    protected.update(dict.fromkeys(tips, "head"))
    protected.update(state["protected"])
    blocked = []
    if warnings or len(list((directory / "heads").glob("*.json"))) != len(heads):
        blocked.append("设备头或同步副本不完整")
    if set(snapshots) != reachable or len(_tips(snapshots, tips)) > 1:
        blocked.append("仍有未纳入设备头的快照或未合并分叉")
    if {r["device_id"] for r in snapshots.values()} - records.keys() or not participants:
        blocked.append("存在未登记或旧版设备")
    if any(not r["compatible"] or r["inflight"] for r in records.values()):
        blocked.append("设备不兼容或存在在途操作")
    dependencies = {sid for r in records.values() for sid in r["dependencies"]}
    with cloud.db.read_strict() as db:
        parents = _get(db, "pending_merge_parents") or []
        if _get(db, "pending_push") or _get(db, "pending_pull") or parents or _blocked(db):
            blocked.append("本机传输、合并或冲突尚未结束")
    dependencies.update(devices.dependencies(cloud.state.read_readonly(), parents))
    protected.update(dict.fromkeys(dependencies, "dependency"))
    if dependencies - snapshots.keys() or dependencies & state["reclaimed"].keys():
        blocked.append("设备依赖的快照不可用")
    expected = {sid + ".manifest.json" for sid in snapshots}
    expected.update(sid + ".zip" for sid in snapshots.keys() - state["reclaimed"].keys())
    if expected != {p.name for p in (directory / "snapshots").iterdir()}:
        blocked.append("快照包体与清单未同步")
    if any(sid not in snapshots or snapshots[sid]["zip_sha256"] != digest
           for sid, digest in state["reclaimed"].items()):
        blocked.append("回收记录与清单不一致")
    if state["last"] > at.timestamp():
        blocked.append("整理时钟回拨")
    candidates = sorted(snapshots.keys() - protected.keys() - state["reclaimed"].keys())
    context = _hash([state.get("epoch"), state["owner"], _GRACE, participants, heads, snapshots, state["protected"]])
    return dict(candidates=candidates, protected=protected, participants=participants,
                context=context, blocked=blocked), snapshots, heads


def _due(state, stamp):
    return sorted(sid for sid, mark in state["marks"].items()
                  if sid not in state["reclaimed"] and mark["due"] <= stamp)


def _scan(directory, state, plan, snapshots, stamp):
    marks = {}
    for sid in plan["candidates"]:
        digest = snapshots[sid]["zip_sha256"]
        prior = state["marks"].get(sid)
        if prior and prior["zip_sha256"] == digest and prior["due"] == prior["marked_at"] + _GRACE:
            marks[sid] = prior
        else:
            marks[sid] = dict(zip_sha256=digest, marked_at=stamp, due=stamp + _GRACE, reason="outside_tiers")
    state.update(last=stamp, marks=marks, batch_id=_hash([plan["context"], marks]) if marks else None)
    _save(directory, state)
    return dict(plan, status="marked", marks=marks, due=_due(state, stamp), batch_id=state["batch_id"])


def _batch(state, plan, batch_id):
    _require(not plan["blocked"], "；".join(plan["blocked"]))
    _require(batch_id and batch_id == state["batch_id"] == _hash([plan["context"], state["marks"]]),
             "设备、依赖、保护或清单已变化，请重新标记并确认")
    _require(state["marks"].keys() - state["reclaimed"].keys() <= set(plan["candidates"]),
             "原候选已受保护，请重新标记")


def _verify_recovery(cloud, directory, manifest, replacement):
    from .cloud_history import _snapshot

    # 复用历史读取的完整清单、包体、库版本和索引检查。仅有谱系关系不足以证明分叉内容仍在。
    _require(manifest["platforms_sha256"] == replacement["platforms_sha256"], "恢复点缺少原平台配置")
    # vid 和 supersedes 是合并时可重排的本机行号，链路等价性由 vuid、parent_vuid 和 _checked 保证。
    columns = ("mid,vuid,parent_vuid,rev,title,body,tags_json,importance,actor,reason,created_at,"
               "expires_at,origin_device,review_after,evidence_json")
    with (_snapshot(cloud, directory, manifest) as old,
          _snapshot(cloud, directory, replacement) as backup):
        for row in old.execute(f"SELECT {columns} FROM version"):
            saved = backup.execute(f"SELECT {columns} FROM version WHERE vuid=?", (row["vuid"],)).fetchone()
            _require(saved == row, "保留的恢复点未完整覆盖原记忆版本")
        for key, value in old.execute("SELECT key,text_val FROM hub_meta WHERE key GLOB 'derived:*'"):
            _require(backup.execute("SELECT 1 FROM hub_meta WHERE key=? AND text_val=?", (key, value)).fetchone(),
                     "保留的恢复点缺少派生记忆的来源引用")


def _finish(directory, state, sid):
    state["reclaimed"][sid] = state["marks"][sid]["zip_sha256"]
    del state["deleting"]
    _save(directory, state)


def _package(directory, sid):
    _require(is_uuid4(sid), "无效快照标识")
    folder = data_path(directory, "snapshots")
    package = data_path(folder, sid + ".zip")
    _require(package.parent == folder and folder.parent == directory
             and "archive_backup" not in {p.casefold() for p in directory.parts}, "整理仅限快照目录")
    return package


def _collect(cloud, directory, state, plan, snapshots, heads, at):
    from .cloud_history import _snapshot

    _require(_unlocked(cloud, directory, state), "未启用整理或尚未通过恢复演练")
    due = _due(state, at.timestamp())
    # 父清单永久保留。每一份留用包（含非设备头及未到期包）都应能独立恢复。
    # 只读共享句柄一直持有到本批结束，阻止核验后被同步进程改写或移走。
    with ExitStack() as held:
        if due:
            # 父链只依赖保留的清单。证据可直接引用旧 ZIP、快照 ID 或包体摘要。
            references = {value for sid in due for value in
                          (uuid.UUID(sid).hex, str(uuid.UUID(sid)), snapshots[sid]["zip_sha256"])}
            for sid in sorted(snapshots.keys() - state["reclaimed"].keys() - set(due)):
                path = _package(directory, sid)
                stream = held.enter_context(open_file(path))
                verified_info(stream, plain_file(path))
                with _snapshot(cloud, directory, snapshots[sid]) as db:
                    for evidence, in db.execute("SELECT evidence_json FROM version WHERE evidence_json!='[]'"):
                        _require(not any(ref in evidence.casefold() for ref in references),
                                 "保留快照的证据仍引用待回收的包体")
        return _delete_due(cloud, directory, state, plan, snapshots, heads, at, due)


def _delete_due(cloud, directory, state, plan, snapshots, heads, at, due):
    from .cloud import validate_graph

    stamp = at.timestamp()
    done = []
    for sid in due:
        mark = state["marks"][sid]
        manifest = snapshots[sid]
        _require(mark["due"] == mark["marked_at"] + _GRACE and manifest["zip_sha256"] == mark["zip_sha256"],
                 "回收日期或快照摘要异常")
        head = heads.get(manifest["device_id"], {}).get("snapshot_id")
        _require(head and head != sid and sid in validate_graph(snapshots, head), "缺少同设备可验证的后续恢复点")
        since = max(mark["due"], stamp - _DAY)
        _require(devices.confirmed(directory, state["batch_id"], plan["participants"], not_before=since, at=stamp),
                 "等待所有现役设备到期后重新确认")
        package = _package(directory, sid)
        backup = _package(directory, head)
        _verify_recovery(cloud, directory, manifest, snapshots[head])
        _require(_read(directory) == state, "恢复核验期间策略或保护已变化")
        state.update(deleting=sid, last=stamp)
        _save(directory, state)
        fault("retention_prepared")
        _require(_package(directory, sid) == package, "回收路径发生变化")
        with open_file(package, delete=True) as original, open_file(backup) as kept:
            for stream, path, expected in ((original, package, mark), (kept, backup, snapshots[head])):
                verified_info(stream, plain_file(path))
                _require(hashlib.file_digest(stream, "sha256").hexdigest() == expected["zip_sha256"],
                         "核验后快照包体已变化")
            fresh, _, _ = _plan(cloud, directory, state, at)
            _batch(state, fresh, state["batch_id"])
            _require(_read(directory) == state and _unlocked(cloud, directory, state) and devices.confirmed(
                directory, state["batch_id"], fresh["participants"], not_before=since, at=stamp),
                "回收期间设备确认或保护发生变化")
            _delete_handle(original)
        fault("retention_deleted")
        _finish(directory, state, sid)
        done.append(sid)
    return dict(status="collected", reclaimed=done, batch_id=state["batch_id"])


def run(cloud, action="preview", *, snapshot_id=None, batch_id=None, reason="favorite", confirm=False, at=None):
    if at is not None and (not cloud.hub.runtime.isolated or not isinstance(at, datetime) or at.tzinfo is None):
        invalid("时钟注入仅适用于带时区的隔离演练")
    at = (at or datetime.now(UTC)).astimezone(UTC)
    preview = action == "preview"
    if action == "collect" and not cloud.hub.runtime.isolated:
        directory = cloud._directory(cloud.state.read_readonly())
        preview = not _unlocked(cloud, directory, _read(directory))
    if not preview and confirm is not True:
        invalid("快照整理需要明确确认")
    with nullcontext() if preview else file_lock(cloud.lock):
        local = cloud.state.read_readonly()
        directory = cloud._directory(local)
        state = _read(directory)
        if preview:
            report, _, _ = _plan(cloud, directory, state, at)
            return dict(report, status="preview", batch_id=state["batch_id"], enabled=state["enabled"],
                        marks=state["marks"], due=_due(state, at.timestamp()), owner=state["owner"],
                        verified_recovery=_verified(cloud.hub, directory),
                        deletion_enabled=action == "preview" and _unlocked(cloud, directory, state))
        device, stamp = local["device_id"], at.timestamp()
        cloud._active(directory, local)
        records = devices.snapshot(directory)
        _require(device in records and records[device]["compatible"] and not records[device]["retired"],
                 "请先登记本设备并核对兼容性")
        if action == "configure":
            if state["enabled"] and not records.get(state["owner"], {}).get("retired"):
                _require(device == state["owner"], "已有指定整理设备，请先停用原策略")
            if not state["enabled"] or state["owner"] != device or not state.get("epoch"):
                state.update(enabled=True, owner=device, epoch=uuid.uuid4().hex, marks={}, batch_id=None, last=stamp)
                _save(directory, state)
            save_state(data_path(cloud.db.directory, "retention_consent.json"),
                       dict(binding=_binding(cloud.hub, directory), epoch=state["epoch"]))
            return dict(status="enabled", owner=device)
        _require(state["enabled"] and (action == "ack" or state["owner"] == device), "策略未启用或并非指定整理设备")
        if action != "ack" and state.get("deleting"):
            from .cloud import _catalog
            sid = state["deleting"]
            _require(sid in state["marks"] and is_uuid4(sid), "回收意图异常")
            if not _package(directory, sid).exists():
                # 只有已持久化删除意图的包才可补回执，未标记的缺包一律暂停。
                manifest = _catalog(directory)[0].get(sid)
                _require(_unlocked(cloud, directory, state) and manifest
                         and manifest["zip_sha256"] == state["marks"][sid]["zip_sha256"], "回收意图与清单不符")
                _finish(directory, state, sid)
            else:
                del state["deleting"]
                _save(directory, state)
        if action == "disable":
            save_state(data_path(cloud.db.directory, "retention_consent.json"), {})
            state.update(enabled=False, marks={}, batch_id=None)
            _save(directory, state)
            return dict(status="disabled")
        if action in ("protect", "undo"):
            from .cloud import _catalog
            snapshots, _, _ = _catalog(directory)
            if not is_uuid4(snapshot_id) or snapshot_id not in snapshots or snapshot_id in state["reclaimed"]:
                invalid("请选择尚未回收的快照")
            if action == "undo":
                _require(snapshot_id in state["marks"], "该快照未被标记")
                reason = "undo"
            if reason not in _REASONS:
                invalid("无效的保护原因")
            if reason == "verified":
                from .cloud_history import _snapshot
                with _snapshot(cloud, directory, snapshots[snapshot_id]):
                    pass
            state["protected"][snapshot_id] = reason
            state["marks"].pop(snapshot_id, None)
            state["batch_id"] = None
            _save(directory, state)
            return dict(status="protected", snapshot_id=snapshot_id, reason=reason)
        if action not in ("ack", "scan", "collect"):
            invalid("未知整理操作")
        cloud._register(directory, local)
        report, snapshots, heads = _plan(cloud, directory, state, at)
        if action == "scan":
            if report["blocked"]:
                return dict(report, status="blocked", marks=state["marks"], batch_id=None)
            return _scan(directory, state, report, snapshots, stamp)
        _batch(state, report, batch_id)
        if action == "ack":
            return devices.acknowledge(directory, device, batch_id, report["participants"], at=stamp)
        return _collect(cloud, directory, state, report, snapshots, heads, at)
