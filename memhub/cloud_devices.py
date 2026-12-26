"""按设备发布依赖与确认。调用者持本机 cloud.lock，云端不假设有跨机锁。"""
from hashlib import sha256
import json
from pathlib import Path
import re
import time
import uuid
import zipfile

from .catalog import plain_file, verified_info
from .config import data_path
from .coordination import read_state, save_state
from .db import _transaction, file_lock
from .local_state import unique_keys
from .models import HubError, compact, invalid, is_uuid4


def _digest(value):
    return sha256(compact(value).encode()).hexdigest()


def _check(value):
    if not value:
        raise HubError("CLOUD_SYNCING", "设备登记、依赖或回收批次不完整，请等待同步后重新核对")


def _uuid(value):
    return is_uuid4(value) and value in (str(uuid.UUID(value)), uuid.UUID(value).hex)


def _file(directory, device_id, *, retired=False):
    if not _uuid(device_id):
        invalid("无效设备标识")
    return data_path(directory, "devices", device_id + (".retired.json" if retired else ".json"))


def dependencies(state, parents=()):
    parents = parents or ()
    _check(isinstance(parents, (list, tuple, set)) and all(map(_uuid, parents)))
    base = state.get("base_snapshot_id")
    _check(base is None or _uuid(base))
    return sorted(set(parents) | ({base} if base else set()))


def _read(path, device_id):
    try:
        info = plain_file(path)
        _check(info.st_size <= 65536)
        with path.open("rb") as stream:
            verified_info(stream, info)
            value = json.load(stream, object_pairs_hook=unique_keys)
    except (OSError, ValueError, RecursionError) as exc:
        raise HubError("CLOUD_SYNCING", "设备记录损坏或尚未同步完整") from exc
    _check(isinstance(value, dict) and value.get("device_id") == device_id)
    return value


def snapshot(directory):
    """不建文件。退役单独留痕，迟到的旧客户端即使覆盖自己的登记也不能恢复资格。"""
    root = data_path(directory, "devices")
    if not root.exists():
        return {}
    records = {}
    for path in root.iterdir():
        retired = path.name.endswith(".retired.json")
        device = path.name.removesuffix(".retired.json") if retired else path.stem
        _check(_uuid(device) and path == _file(directory, device, retired=retired))
        row = _read(path, device)
        if retired:
            _check(row.get("retired") is True and row.get("format") == 1)
            records[device] = dict(retired=True, compatible=True, revision=None,
                                   dependencies=[], inflight=False, ack=None, ack_at=None)
        elif not records.get(device, {}).get("retired"):
            if row.get("format") != 1:
                records[device] = dict(retired=False, compatible=False, revision=None,
                                       dependencies=[], inflight=True, ack=None, ack_at=None)
                continue
            deps = row.get("dependencies")
            _check(_uuid(row.get("generation")) and type(row.get("inflight")) is bool
                   and isinstance(deps, list) and all(map(_uuid, deps)) and deps == sorted(set(deps)))
            revision = _digest([device, row["generation"], deps, row["inflight"]])
            records[device] = dict(row, retired=False, compatible=True, revision=revision)
    # 新设备加入后又退役，即使现役名单恰好恢复原状，也不能沿用旧批次。
    retired_ids = sorted(d for d, r in records.items() if r["retired"])
    if retired_ids:
        epoch = _digest(retired_ids)
        for row in records.values():
            if row["revision"]:
                row["revision"] = _digest([row["revision"], epoch])
    return records


def ensure_active(directory, device_id):
    if _file(directory, device_id, retired=True).exists():
        raise HubError("DEVICE_RETIRED", "设备已退役，请保全本机变更并核验基线后重新登记")


def register(directory, device_id, dependencies=(), *, inflight=False):
    ensure_active(directory, device_id)
    if type(inflight) is not bool or not isinstance(dependencies, (tuple, list, set)) or not all(map(_uuid, dependencies)):
        invalid("无效设备依赖")
    deps = sorted(set(dependencies))
    previous = snapshot(directory).get(device_id)
    if previous:
        _check(previous["compatible"] and not previous["retired"])
        if previous["dependencies"] == deps and previous["inflight"] == inflight:
            return previous
    path = _file(directory, device_id)
    path.parent.mkdir(exist_ok=True)
    save_state(path, dict(format=1, device_id=device_id, generation=uuid.uuid4().hex,
                          dependencies=deps, inflight=inflight, ack=None, ack_at=None))
    ensure_active(directory, device_id)
    return snapshot(directory)[device_id]


def retire(directory, device_id, *, confirm=False):
    if confirm is not True:
        invalid("退役设备须明确确认")
    path = _file(directory, device_id, retired=True)
    if not path.exists():
        if device_id not in snapshot(directory) and not data_path(directory, "heads", device_id + ".json").is_file():
            raise HubError("NOT_FOUND", "未找到对应设备")
        path.parent.mkdir(exist_ok=True)
        save_state(path, dict(format=1, device_id=device_id, retired=True))
    _check(snapshot(directory)[device_id]["retired"])
    return dict(device_id=device_id, retired=True)


def _members(records):
    return {device: row["revision"] for device, row in records.items() if not row["retired"]}


def participants(directory):
    return _members(snapshot(directory))


def _batch(directory, batch_id, expected):
    _check(isinstance(batch_id, str) and re.fullmatch("[a-f0-9]{64}", batch_id))
    records = snapshot(directory)
    _check(expected and _members(records) == expected)
    _check(all(records[d]["compatible"] and not records[d]["inflight"] for d in expected))
    return records, _digest([batch_id, sorted(expected.items())])


def _stamp(at):
    at = time.time() if at is None else at
    _check(type(at) in (int, float) and 0 <= at < 10**12)
    return at


def acknowledge(directory, device_id, batch_id, participants, *, at=None):
    """确认只对本批次、参与集合、设备实际依赖有效；依赖变更后即使回到原值也须重签。"""
    records, binding = _batch(directory, batch_id, participants)
    _check(device_id in participants)
    path = _file(directory, device_id)
    row = _read(path, device_id)
    _check(row["generation"] == records[device_id]["generation"])
    stamp = _stamp(at)
    if row.get("ack_at") is not None:
        _check(_stamp(row["ack_at"]) <= stamp)
    save_state(path, dict(row, ack=batch_id, ack_at=stamp, binding=binding))
    _batch(directory, batch_id, participants)
    return dict(device_id=device_id, ack=batch_id, ack_at=stamp)


def confirmed(directory, batch_id, participants, *, not_before=None, at=None):
    try:
        records, binding = _batch(directory, batch_id, participants)
        start, end = (0 if not_before is None else _stamp(not_before)), _stamp(at)
        return all(r.get("ack") == batch_id and r.get("binding") == binding
                   and r.get("ack_at") is not None and start <= _stamp(r["ack_at"]) <= end
                   for r in (records[d] for d in participants))
    except (HubError, OSError):
        return False


def _proof(db):
    from .cloud import _get, _seq
    from .receipts import checkpoint

    if _get(db, "pending_pull") is not None:
        raise HubError("CONFLICT_PENDING", "仍有未完成的拉取，请先核对原设备恢复点")
    last = db.execute("SELECT coalesce(max(rowid), 0) FROM request_log").fetchone()[0]
    return _seq(db), checkpoint(db, last), _get(db, "pending_merge_parents") or [], _get(db, "pending_push")


def _preserve_push(cloud, state, folder, proof):
    from .cloud import _ensure_package, _valid

    seq, _, parents, pending = proof
    manifest = pending.get("manifest") if isinstance(pending, dict) else None
    _check(isinstance(manifest, dict) and _valid(manifest, manifest.get("snapshot_id")))
    base = manifest["base_snapshot_id"]
    _check(pending.get("directory") == state["cloud_dir"] and manifest["device_id"] == state["device_id"]
           and manifest["change_seq"] <= seq and state["base_snapshot_id"] in (base, manifest["snapshot_id"])
           and manifest["parent_snapshot_ids"] == (parents or ([base] if base else [])))
    # 只向本机新恢复点复制。旧云盘即使只有半个包，也不续传、不修复、不改设备头。
    package = folder / "pending_push.zip"
    _ensure_package(data_path(cloud.db.directory, "pending_push.zip"), package, manifest)
    try:
        with zipfile.ZipFile(package) as archive:
            _check(json.loads(archive.read("manifest.json"), object_pairs_hook=unique_keys) ==
                   {k: v for k, v in manifest.items() if k not in ("zip_size", "zip_sha256")})
    except (KeyError, ValueError, OSError, zipfile.BadZipFile) as exc:
        raise HubError("INVALID_SNAPSHOT", "待传包与本机推送意图不一致，已保留原件") from exc


def rejoin(cloud, *, confirm=False):
    """不替换活库或改写原头。保全未推送内容，核实旧基线后用新身份继续分支。"""
    from .cloud import _catalog, _checked, _registry, _working_db, validate_graph
    from .platforms import _locked

    if confirm is not True:
        invalid("重新登记会更换设备身份，须明确确认")
    with file_lock(cloud.lock):
        state = cloud.state.read_readonly()
        directory = cloud._directory(state)
        old = state["device_id"]
        if not snapshot(directory).get(old, {}).get("retired") or old != cloud.hub.device_id:
            raise HubError("INVALID_STATE", "只有已确认退役的本机可以重新登记")

        folder = data_path(cloud.backups, "rejoin-" + uuid.uuid4().hex)
        folder.mkdir(parents=True)
        backup = folder / "hub.sqlite3.bak"
        with _locked(cloud.hub.root), file_lock(cloud.db.lock), cloud.db._writer() as live:
            with _working_db(backup) as copy:
                live.backup(copy)
                _checked(copy)
                proof = _proof(copy)
            save_state(folder / "local_state.json", state)
            _check(read_state(folder / "local_state.json") == state)
            registry = _registry(cloud.hub.root)
            if registry is not None:
                original = folder / "platforms.json"
                with original.open("xb") as stream:
                    stream.write(registry)
                _check(original.read_bytes() == registry)

        if proof[3] is not None:
            _preserve_push(cloud, state, folder, proof)
        deps = dependencies(state, proof[2])
        snapshots, heads, warnings = _catalog(directory)
        _check(not warnings)
        plan = data_path(cloud.backups, f"rejoin-{old}.json")
        # 首次推送可能已发布头但尚未登记本机水位。核验该头，不把它当作新身份的已同步基线。
        verify = deps
        if not deps and old in heads:
            sid = heads[old]["snapshot_id"]
            if proof[3] is not None:
                _check(snapshots[sid] == proof[3]["manifest"])
            else:
                _check((read_state(plan) or {}).get("verified_head") == sid)
            verify = [sid]
        validate_graph(snapshots, *verify)
        for sid in verify:
            with cloud._temp(directory) as temp:
                cloud._receive(directory, snapshots[sid], Path(temp))

        # 先固定新身份，再发布登记。中断后重试复用相同身份，不会遗留第二个参与者。
        if not plan.exists():
            save_state(plan, dict(previous=old, device_id=str(uuid.uuid4()),
                                  verified_head=verify[0] if verify and not deps else None))
        record = read_state(plan)
        new = record.get("device_id")
        _check(record.get("previous") == old and _uuid(new) and new != old and new not in heads)
        register(directory, new, deps)
        with _locked(cloud.hub.root), file_lock(cloud.db.lock), cloud.db._writer() as live:
            if (_proof(live) != proof or _registry(cloud.hub.root) != registry
                    or cloud.state.read_readonly() != state):
                raise HubError("VERSION_CONFLICT", "保全后本机资料已变化，请重新核验")
            if proof[3] is not None:
                # 先撤下旧发布意图，再换身份。中断时旧身份仍受退役标记约束，重试复用新登记。
                with _transaction(live):
                    live.execute("DELETE FROM hub_meta WHERE key='pending_push'")
                    if state["base_snapshot_id"] == proof[3]["manifest"]["snapshot_id"]:
                        live.execute("DELETE FROM hub_meta WHERE key='pending_merge_parents'")
            cloud.state.rotate_device(old, new)
            cloud.hub._device_id = new
        return dict(rejoined=True, previous_device_id=old, device_id=new,
                    base_snapshot_id=state["base_snapshot_id"], backup=str(backup))
