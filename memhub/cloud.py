"""不可变云盘快照。云端仅有普通文件，SQLite 的工作副本一律在本地。"""
from base64 import b64decode, b64encode
from contextlib import closing, contextmanager, nullcontext
import ctypes
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
import zipfile

from . import changes, cloud_devices as devices, ideas, lineage, platforms, receipts, retention
from .catalog import plain_file, verified_info
from .config import ENTRY, PYTHON, checked_path, data_path, generate, overlaps, protected_storage
from .coordination import read_state, save_state
from .db import SCHEMA_VERSION, _transaction, file_lock, invalid_parents, restore_local_tables, upgrade_v4, upgrade_v5
from .markdown import digest, relative_path, render
from .models import HubError, compact, fault, invalid, is_uuid4, meta_revision, now
from .scope import is_reserved_scope
from .search import index_differences, index_version, rebuild_dedup
from .sync import Sync

PUSH_POINTS = ("push_pending", "push_zip", "push_manifest", "push_head", "push_state")
MESSAGE = "已写入本地云盘目录，等待网盘客户端同步"
RESOLUTIONS = ("keep_remote", "keep_local", "merged", "archive_both")
_CHECKPOINT_TTL = 600
_LOCAL_TABLES = ("md_intent", "md_outbox", "md_state", "md_conflict", "request_log")
_META = ("scope", "archived_at", "visibility", "pinned", "constraint_level", "state", "meta_updated_at", "meta_device")


def _digest(data):
    return sha256(data).hexdigest() if data is not None else None


@contextmanager
def _open_existing(path, mode="rb"):
    info = plain_file(path)
    with path.open(mode) as stream:
        verified_info(stream, info)
        yield stream


def _hash_file(path):
    digest = sha256()
    with _open_existing(path) as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load(path):
    if path.is_symlink() or path.is_junction():
        return None
    try:
        with _open_existing(path) as stream:
            return json.load(stream)
    except (FileNotFoundError, ValueError):
        return None


def _publish_json(path, value, *, replace=False):
    # 头指针只发布完整新文件，绝不原地截断旧文件。
    checked_path(path)
    staging = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp") if replace else path
    stream = staging.open("xb")
    try:
        with stream as f:
            f.write(compact(value).encode())
            f.flush()
            os.fsync(f.fileno())
        if replace:
            os.replace(staging, checked_path(path))
    finally:
        if replace:
            staging.unlink(missing_ok=True)


def _copy_new(source, destination):
    with source.open("rb") as src, destination.open("xb") as dst:
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())


def _ensure_package(stage, package, manifest):
    """仅修复本机 pending_push 所属包，不能把伴随清单当作 ZIP 存在的证据。"""
    def valid(path):
        return (not path.is_symlink() and path.is_file() and path.stat().st_size == manifest["zip_size"]
                and _hash_file(path) == manifest["zip_sha256"])

    try:
        if valid(package):
            return
        if package.is_symlink() or not valid(stage):
            _syncing()
        if package.exists():
            if not package.is_file() or package.stat().st_nlink > 1:
                _syncing()
            with _open_existing(stage) as src, _open_existing(package, "r+b") as dst:
                for prefix in iter(lambda: dst.read(1024 * 1024), b""):
                    if prefix != src.read(len(prefix)):
                        # 非完整前缀，使用已校验的原包从头恢复。
                        src.seek(0)
                        dst.seek(0)
                        break
                shutil.copyfileobj(src, dst)
                dst.truncate()
                dst.flush()
                os.fsync(dst.fileno())
        else:
            _copy_new(stage, package)
        if not valid(package):
            _syncing()
    except OSError as exc:
        raise HubError("CLOUD_SYNCING", "待传快照暂不可用，请重试") from exc


def _syncing():
    raise HubError("CLOUD_SYNCING", "云盘同步中，快照或校验信息尚未就绪")


def snapshot_compatible(manifest, snapshots=None):
    """包体接收可隔离升级 v4/v5。选择拉取目标时还须排除旧端覆盖新版父链。"""
    version = manifest["schema_version"]
    if version not in (4, 5) or snapshots is None:
        return version in (4, 5, SCHEMA_VERSION)
    try:
        ancestors = validate_graph(snapshots, manifest["snapshot_id"])
    except HubError:
        return False
    return all(snapshots[s]["schema_version"] <= version for s in ancestors)


def _schema(conn):
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        raise HubError("SCHEMA_MISMATCH", "数据库架构已升级，请重启本客户端的忆桥 MCP 进程")


def _seq(conn):
    _schema(conn)
    row = conn.execute("SELECT int_val FROM hub_meta WHERE key='change_seq'").fetchone()
    if not row or type(row[0]) is not int or row[0] < 0:
        raise HubError("INVALID_STATE", "change_seq 无效")
    return row[0]


def _get(conn, key):
    row = conn.execute("SELECT text_val FROM hub_meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _put(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO hub_meta(key,text_val) VALUES(?,?)", (key, compact(value)))


def _blocked(conn):
    return any(conn.execute(f"SELECT 1 FROM {table} WHERE resolved_at IS NULL LIMIT 1").fetchone()
               is not None for table in ("md_conflict", "sync_conflict"))


def _checked(conn):
    _schema(conn)
    changes.validate_changes(conn)
    for table, expected in (("memory", {"constraint_level", "state"}), ("version", {"review_after", "evidence_json"})):
        if not expected <= {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            raise HubError("INVALID_SNAPSHOT", "快照缺少 v5 字段")
    if (conn.execute("PRAGMA foreign_key_check").fetchone()
            or [r[0] for r in conn.execute("PRAGMA integrity_check")] != ["ok"]
            or invalid_parents(conn)):
        raise HubError("INVALID_SNAPSHOT", "快照完整性、外键或版本链检查失败")
    try:
        current = {r[0] for r in conn.execute("SELECT vid FROM current_version")}
        diff, content = index_differences(conn, current)
        if (any(diff.values()) or any(content.values())
                or len(current) != conn.execute("SELECT count(*) FROM memory").fetchone()[0]):
            raise HubError("INVALID_SNAPSHOT", "快照索引与当前版本不一致，请先重建索引")
        for table in ("fts_terms", "fts_tri"):
            conn.execute(f"INSERT INTO {table}({table}) VALUES('integrity-check')")
    except sqlite3.DatabaseError as exc:
        raise HubError("INVALID_SNAPSHOT", "快照全文索引校验失败") from exc


@contextmanager
def _working_db(path):
    with closing(sqlite3.connect(path, autocommit=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA recursive_triggers=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        yield conn


def _registry(root):
    try:
        return platforms._path(root, "platforms.json").read_bytes()
    except FileNotFoundError:
        return None


def _counts(conn):
    return dict(memory_count=conn.execute("SELECT count(*) FROM memory").fetchone()[0],
                version_count=conn.execute("SELECT count(*) FROM version").fetchone()[0])


def _head(manifest):
    return {k: manifest[k] for k in ("snapshot_id", "parent_snapshot_ids", "device_id",
                                     "base_snapshot_id", "zip_sha256", "created_at")}


def _valid(m, sid):
    return (isinstance(m, dict) and is_uuid4(sid) and m.get("snapshot_id") == sid
            and is_uuid4(m.get("device_id")) and m.get("format_version") == 1
            and "base_snapshot_id" in m and isinstance(m.get("created_at"), str)
            and isinstance(m.get("parent_snapshot_ids"), list)
            and all(is_uuid4(p) for p in m["parent_snapshot_ids"])
            and type(m.get("has_open_conflicts")) is bool
            and all(type(m.get(k)) is int and m[k] >= 0
                    for k in ("change_seq", "zip_size", "memory_count", "version_count", "schema_version"))
            and all(isinstance(m.get(k), str) and re.fullmatch("[a-f0-9]{64}", m[k])
                    for k in ("db_sha256", "zip_sha256"))
            and "platforms_sha256" in m)


def _catalog(directory):
    snapshots, heads, warnings = {}, {}, []
    if directory:
        copies = set(directory.glob("* (1).*"))
        for name in ("snapshots", "heads"):
            copies.update((directory / name).rglob("* (1).*"))
        warnings = sorted(str(p.relative_to(directory)) for p in copies)
        for path in (directory / "snapshots").glob("*.manifest.json"):
            sid = path.name.removesuffix(".manifest.json")
            if not is_uuid4(sid):
                continue
            manifest = _load(path)
            if _valid(manifest, sid):
                snapshots[sid] = manifest
        for path in (directory / "heads").glob("*.json"):
            if not is_uuid4(path.stem):
                continue
            head = _load(path)
            sid = head.get("snapshot_id") if isinstance(head, dict) else None
            if isinstance(sid, str) and sid in snapshots and head == _head(snapshots[sid]):
                if head["device_id"] == path.stem:
                    heads[path.stem] = head
    return snapshots, heads, warnings


def _package_present(directory, manifest):
    """状态查询仅核对包体存在且大小匹配，不触发云盘下载。"""
    if not manifest:
        return False
    path = directory / "snapshots" / (manifest["snapshot_id"] + ".zip")
    try:
        return not path.is_symlink() and path.is_file() and path.stat().st_size == manifest["zip_size"]
    except OSError:
        return False


def _late_heads(directory, heads):
    """头已同步但对应清单未就绪时，禁止退回较早的本地候选。"""
    pending = set()
    if directory:
        for path in (directory / "heads").glob("*.json"):
            if is_uuid4(path.stem) and path.stem not in heads:
                row = _load(path)
                if isinstance(row, dict) and is_uuid4(row.get("snapshot_id")):
                    pending.add(path.stem)
    return pending


def _remote_heads(directory, heads, device):
    roster = devices.snapshot(directory) if directory else {}
    return {h["snapshot_id"] for key, h in heads.items()
            if key != device and not roster.get(key, {}).get("retired")}


def _age(stamp):
    return (datetime.fromisoformat(now()) - datetime.fromisoformat(stamp)).total_seconds()


def _idle_seconds():
    class LastInput(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("tick", ctypes.c_uint32)]

    info = LastInput()
    info.size = ctypes.sizeof(info)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        raise ctypes.WinError()
    return ((ctypes.windll.kernel32.GetTickCount() - info.tick) & 0xffffffff) / 1000


def archive_stamp(hub):
    """低成本探测副库及 WAL。墓碑另取独立的单调水位，避免依赖文件时间精度。"""
    from .migration_db import _reader

    path = hub.archive.path
    if not path.exists():
        return None
    info = plain_file(path)
    try:
        wal = plain_file(path.with_name(path.name + "-wal"))
    except FileNotFoundError:
        wal = None
    active = bool(wal and wal.st_size)
    with (hub.archive._read() if active else _reader(path)) as db:
        clock = db.execute("SELECT max(tid) FROM tombstones").fetchone()[0]
    return [info.st_ino, info.st_size, info.st_mtime_ns, clock,
            [wal.st_size, wal.st_mtime_ns] if active else None]


def record_archive_sync(hub, cloud_dir, stamp):
    # 明文推送不能推进加密备份的水位。
    save_state(data_path(hub.db.directory, "archive_sync.json"),
               dict(directory=str(cloud_dir), device_id=hub.device_id, stamp=stamp))


def backup_schedule(hub):
    # 加密换机计划和兼容快照分别配置。两条自动入口共享暂停状态与锁。
    return data_path(hub.db.directory, "encrypted_schedule.json")


def _archive_pause(hub, directory):
    schedule = read_state(backup_schedule(hub))
    # 仅从未配置管理台计划的旧设备沿用云盘目录的自动备份。
    if directory and schedule is not None and (
            schedule.get("enabled") is not True or not schedule.get("directory")
            or Path(schedule["directory"]) != directory):
        return "加密换机自动备份已暂停，未加密的兼容快照仍可单独推送"


def _archive_dirty(hub, state):
    saved = read_state(data_path(hub.db.directory, "archive_sync.json"))
    if not saved or saved.get("directory") != state["cloud_dir"] or saved.get("device_id") != state["device_id"]:
        return hub.archive.path.exists()
    try:
        return archive_stamp(hub) != saved.get("stamp")
    except (HubError, OSError, sqlite3.DatabaseError):
        return True


def _private_count(conn):
    # ZIP 中的 SQLite 还包含灵感、已归档条目和裁决后退出主链的分支。
    return conn.execute("""
        SELECT count(*) FROM (
            SELECT mid FROM memory WHERE visibility='private'
            UNION SELECT json_extract(local_json,'$.memory.mid') FROM sync_conflict
                WHERE json_extract(local_json,'$.memory.visibility')='private'
            UNION SELECT json_extract(remote_json,'$.memory.mid') FROM sync_conflict
                WHERE json_extract(remote_json,'$.memory.visibility')='private'
        )""").fetchone()[0]


def _checkpoint_digest(conn, state, registry):
    # 只按共享逻辑行和主键顺序计算，包含完整版本链、冲突分支和来源，排除本机视图与索引。
    digest = sha256(compact([state["cloud_dir"], state["device_id"], state["base_snapshot_id"],
                             _digest(registry)]).encode())
    for table, key in (("memory", "mid"), ("version", "vid"), ("memory_change", "change_id"),
                       ("scope_meta", "scope"), ("sync_conflict", "id"), ("hub_meta", "key")):
        digest.update(table.encode())
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY {key}"):
            digest.update(compact(tuple(row)).encode())
    return digest.hexdigest()


def _checkpoint_time():
    return int(datetime.fromisoformat(now()).timestamp())


def _check_checkpoint_age(issued):
    if issued is not None and not 0 <= _checkpoint_time() - issued < _CHECKPOINT_TTL:
        raise HubError("VERSION_CONFLICT", "检查点确认已失效，请重新拉取并核对")


def _dirty(conn, state, seq, registry, *, archive_dirty=False):
    synced = state.get("synced_change_seq")
    # v3 重建先复制历史再安装触发器，非空库的初始序号也可能为零。
    return bool(archive_dirty or seq != (synced or 0)
                or (synced is None and conn.execute("SELECT 1 FROM memory LIMIT 1").fetchone())
                or _digest(registry) != state["synced_platforms_hash"]
                or conn.execute("""SELECT 1 FROM hub_meta WHERE key IN
                                ('pending_push','pending_merge_parents','pending_pull')""").fetchone()
                or ((state.get("last_push") or {}).get("has_open_conflicts") and not _blocked(conn)))


class Cloud:
    def __init__(self, hub):
        self.hub = hub
        self.db = hub.db
        self.state = hub.local_state
        self.lock = data_path(self.db.directory, "cloud.lock")
        self.backups = data_path(self.db.directory, "backups")
        self.stage = data_path(self.db.directory, "pending_push.zip")

    def _temp(self, directory):
        # 快照可能包含私有正文。暂存与数据库同属本机用户，绝不落入同步区。
        base = data_path(self.hub.root, "data")
        if overlaps(base, directory):
            invalid("本机临时目录不能位于云盘内")
        return tempfile.TemporaryDirectory(dir=base, prefix="memhub-")

    def _directory(self, state, *, create=False):
        if not state.get("cloud_dir"):
            raise HubError("NOT_CONFIGURED", "请先设置云盘目录")
        paths = self.hub.runtime
        directory = checked_path(paths.external(state["cloud_dir"]))
        protected = (paths.install_root, *protected_storage(paths))
        if any(overlaps(directory, path) for path in protected):
            invalid("云盘目录不能与程序、用户资料或恢复区重叠")
        for path in (directory / "heads", directory / "snapshots"):
            if path.is_symlink() or path.is_junction():
                invalid("云盘子目录不能重定向")
            if create:
                path.mkdir(parents=True, exist_ok=True)
        return directory

    def config(self, cloud_dir):
        with file_lock(self.lock):
            state = self.state.read()
            changed = not state["cloud_dir"] or Path(state["cloud_dir"]) != Path(cloud_dir)
            if changed:
                with self.db.read() as conn:
                    if _get(conn, "pending_pull"):
                        raise HubError("PULL_PENDING", "请先在原云盘完成拉取恢复")
                    if _get(conn, "pending_push") or _get(conn, "pending_merge_parents"):
                        raise HubError("PUSH_PENDING", "请先在原云盘推送未发布的快照或合并")
            directory = self._directory({"cloud_dir": str(cloud_dir)}, create=True)
            if changed:
                self.state.update(cloud_dir=str(directory), base_snapshot_id=None, synced_change_seq=None,
                                  synced_platforms_hash=None, last_push=None, last_auto_push_at=None)
            self._repair_head()
            return self.status()

    def status(self, *, connection=None):
        state = self.state.read_readonly()
        if not is_uuid4(state.get("device_id")):
            raise HubError("INVALID_STATE", "请先初始化本机状态")
        directory = self._directory(state) if state.get("cloud_dir") else None
        snapshots, heads, warnings = _catalog(directory)
        device = state["device_id"]
        ordered = sorted(snapshots.values(), key=lambda m: m["created_at"], reverse=True)
        late = _late_heads(directory, heads)
        last = state.get("last_push")
        late.update(owner for owner, head in heads.items()
                    if not _package_present(directory, snapshots.get(head["snapshot_id"])))
        if last and not _package_present(directory, snapshots.get(last["snapshot_id"])):
            late.add(device)
        candidates = []
        if device not in heads and device not in late:
            try:
                candidates = _tips(snapshots, [sid for sid, m in snapshots.items() if m["device_id"] == device])
            except HubError:
                warnings.append("本机快照谱系不完整，暂停头指针修复")
        repair = len(candidates) == 1
        if repair:
            heads[device] = _head(snapshots[candidates[0]])
        with (nullcontext(connection) if connection is not None else self.db.read_strict()) as conn:
            seq = _seq(conn)
            pending = _get(conn, "pending_push")
            merging = _get(conn, "pending_merge_parents")
            blocked = _blocked(conn)
            pending_pull = _get(conn, "pending_pull")
            archive_dirty = _archive_dirty(self.hub, state)
            dirty = _dirty(conn, state, seq, _registry(self.hub.root), archive_dirty=archive_dirty)
        try:
            known = validate_graph(snapshots, state.get("base_snapshot_id"), *(merging or ()))
            remote = _tips(snapshots, _remote_heads(directory, heads, device) - known)
        except HubError:
            late.add(device)
            remote = []
        days = max(0, int(_age(last["time"]) // 86400)) if last else None
        return dict(device_id=device, cloud_dir=state.get("cloud_dir"), heads=heads, snapshots=ordered,
                    needs_head_repair=repair, ambiguous_local_heads=candidates if len(candidates) > 1 else [],
                    incomplete_heads=bool(late), remote_candidates=[] if late else remote,
                    warnings=warnings, has_open_conflicts=blocked,
                    base_snapshot_id=state.get("base_snapshot_id"), pending_push=bool(pending),
                    pending_merge_parents=merging, change_seq=seq, synced_change_seq=state.get("synced_change_seq"),
                    dirty=dirty, archive_dirty=archive_dirty, pending_pull=bool(pending_pull),
                    last_push=last, days_since_last_push=days, message=MESSAGE if last else "尚未推送",
                    archive_reason=_archive_pause(self.hub, directory),
                    last_auto_push_at=state.get("last_auto_push_at"),
                    last_auto_skip_reason=state.get("last_auto_skip_reason"))

    def _active(self, directory, state):
        if self.hub.device_id != state["device_id"]:
            raise HubError("DEVICE_RETIRED", "本机身份已更换，请重启当前客户端")
        devices.ensure_active(directory, state["device_id"])

    def _register(self, directory, state, inflight=False):
        with self.db.read_strict() as db:
            deps = devices.dependencies(state, _get(db, "pending_merge_parents"))
            pending = inflight or bool(_get(db, "pending_push") or _get(db, "pending_pull"))
        return devices.register(directory, state["device_id"], deps, inflight=pending)

    @contextmanager
    def _transfer(self, *, joining=False):
        # 只下载过的设备也持有恢复依赖，必须在第一次拉取前登记。
        state = self.state.read_readonly()
        directory = self._directory(state)
        self._active(directory, state)
        registered = joining or state["device_id"] in devices.snapshot(directory)
        if registered:
            self._register(directory, state, True)
        try:
            yield
        finally:
            if registered:
                self._register(directory, self.state.read_readonly())

    def manage_devices(self, action, *, device_id=None, confirm=False):
        if action == "rejoin":
            return devices.rejoin(self, confirm=confirm)
        with file_lock(self.lock) if action != "list" else nullcontext():
            state = self.state.read_readonly()
            directory = self._directory(state)
            if action == "list":
                return devices.snapshot(directory)
            if not confirm:
                invalid("变更设备登记须明确确认")
            self._active(directory, state)
            if action == "register":
                return self._register(directory, state)
            if action == "retire" and device_id:
                return devices.retire(directory, device_id, confirm=True)
            invalid("请核对设备操作和目标标识")

    def _repair_head(self):
        report = self.status()
        if report["pending_push"] or report["incomplete_heads"]:
            return False
        if report["ambiguous_local_heads"]:
            raise HubError("MULTIPLE_HEADS", "本机存在多个独立快照分支，不能自动修复头指针")
        if report["needs_head_repair"]:
            key = report["device_id"]
            folder = Path(report["cloud_dir"])
            self._active(folder, report)
            path = folder / "heads" / f"{key}.json"
            sid = report["heads"][key]["snapshot_id"]
            manifest = next(m for m in report["snapshots"] if m["snapshot_id"] == sid)
            with self._temp(folder) as temp:
                self._receive(folder, manifest, Path(temp))
            fresh = self.status()
            if (not fresh["needs_head_repair"] or fresh["incomplete_heads"]
                    or fresh["heads"].get(key) != report["heads"][key]
                    or _load(folder / "snapshots" / (sid + ".manifest.json")) != manifest):
                _syncing()
            _publish_json(path, report["heads"][key], replace=True)
        return report["needs_head_repair"]

    def repair_head(self):
        with file_lock(self.lock):
            return {"repaired": self._repair_head()}

    def reconfig(self, cloud_dir):
        report = self.config(cloud_dir)
        files = generate(self.hub.runtime, all_platforms=True)["files"]
        snapshots = {m["snapshot_id"]: m for m in report["snapshots"]}
        remote = [m for m in report["snapshots"] if m["device_id"] != report["device_id"]
                  and snapshot_compatible(m, snapshots) and not m["has_open_conflicts"]]
        return dict(device_id=report["device_id"], cloud_dir=report["cloud_dir"],
                    files=files, available_snapshots=remote, warnings=report["warnings"])

    def schedule(self, action="install", *, dry_run=False, executor=None):
        name = "MemHub-AutoPush-" + _digest(str(self.hub.root).encode())[:12]
        task = subprocess.list2cmdline([str(PYTHON.with_name("pythonw.exe")), "-B", "-u", "-X", "utf8",
                                       str(ENTRY), *self.hub.runtime.arguments(), "cloud", "auto-push"])
        if action == "install":
            args = ["schtasks.exe", "/Create", "/TN", name, "/TR", task, "/SC", "MINUTE", "/MO", "10", "/F"]
        elif action == "remove":
            args = ["schtasks.exe", "/Delete", "/TN", name, "/F"]
        else:
            invalid("未知定时任务操作")
        if not dry_run:
            if executor is not None:
                executor(args)
            elif self.hub.runtime.isolated:
                raise HubError("FORBIDDEN", "隔离模式只允许预览或模拟计划任务")
            else:
                proc = subprocess.run(args, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                if proc.returncode:
                    raise HubError("SCHEDULE_FAILED", f"定时任务操作失败，退出码 {proc.returncode}")
        return dict(dry_run=dry_run, command=args, action=action)

    def _pack(self, temp, state, registry, checkpoint_for=None):
        db_path = temp / "snapshot.sqlite3"
        sid = uuid.uuid4().hex
        with self.db.read() as live, _working_db(db_path) as copy:
            seq = _seq(live)  # 固定读事务，备份、冲突标记和水位来自同一个快照。
            if state["synced_change_seq"] is not None and seq < state["synced_change_seq"]:
                raise HubError("INVALID_STATE", "主库变更水位早于已同步记录，暂停推送，请核对完整备份")
            blocked = _blocked(live)
            base = state["base_snapshot_id"]
            parents = _get(live, "pending_merge_parents") or ([base] if base else [])
            if checkpoint_for is not None:
                expected, issued = checkpoint_for
                if _checkpoint_digest(live, state, registry) != expected:
                    _changed()
                _check_checkpoint_age(issued)
            live.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            copy.executescript("DROP TRIGGER dedup_move; DROP TABLE dedup_index; DROP TABLE memory_usage;")
            for table in _LOCAL_TABLES:
                copy.execute(f"DELETE FROM {table}")
            copy.execute("DELETE FROM hub_meta WHERE key IN ('pending_push','pending_merge_parents','pending_pull')")
            copy.execute("VACUUM")
            _checked(copy)
            manifest = dict(format_version=1, schema_version=SCHEMA_VERSION, snapshot_id=sid,
                            parent_snapshot_ids=parents, base_snapshot_id=base, device_id=state["device_id"],
                            created_at=now(), change_seq=seq, platforms_sha256=_digest(registry),
                            has_open_conflicts=blocked, **_counts(copy))
            with (temp / "memories_latest.jsonl").open("wb") as stream:
                for row in copy.execute(f"""
                        SELECT m.scope,m.kind,m.slot,m.created_at AS memory_created_at,m.archived_at,
                               m.visibility,m.pinned,m.meta_updated_at,m.meta_device,m.constraint_level,m.state,v.*
                        FROM memory m JOIN current_version v USING(mid)
                        WHERE {ideas.ordinary_sql()} ORDER BY v.vid"""):
                    item = dict(row)
                    item["tags"] = json.loads(item.pop("tags_json"))
                    item["evidence"] = json.loads(item.pop("evidence_json"))
                    stream.write((compact(item) + "\n").encode())
        manifest["db_sha256"] = _hash_file(db_path)
        package = temp / (sid + ".zip")
        with zipfile.ZipFile(package, "x", zipfile.ZIP_DEFLATED) as archive:
            archive.write(db_path, db_path.name)
            archive.write(temp / "memories_latest.jsonl", "memories_latest.jsonl")
            if registry is not None:
                archive.writestr("platforms.json", registry)
            archive.writestr("manifest.json", compact(manifest))
        manifest.update(zip_sha256=_hash_file(package), zip_size=package.stat().st_size)
        if checkpoint_for is not None:
            _check_checkpoint_age(checkpoint_for[1])
        # 本机持久化待发布包，进程丢失临时目录后仍能按原始水位续传。
        self.stage.unlink(missing_ok=True)
        _copy_new(package, self.stage)
        return manifest

    def _pending(self):
        with self.db.read() as conn:
            return _get(conn, "pending_push")

    def _finish_push(self, directory, pending):
        m = pending["manifest"]
        sid, device = m["snapshot_id"], m["device_id"]
        if (not _valid(m, sid) or pending["directory"] != str(directory)
                or device != self.hub.device_id):
            raise HubError("INVALID_STATE", "待推送快照与本机或云盘目录不符")
        snapshots = directory / "snapshots"
        package = snapshots / f"{sid}.zip"
        sidecar = snapshots / f"{sid}.manifest.json"
        head = directory / "heads" / f"{device}.json"
        if sidecar.is_symlink() or head.is_symlink():
            _syncing()
        if not sidecar.exists():
            _ensure_package(self.stage, package, m)
            fault(PUSH_POINTS[1])
            _publish_json(sidecar, m)
        elif _load(sidecar) != m:
            # 中断发生在写清单的中途时也只补齐前缀，绝不替换已发布的内容。
            body = compact(m).encode()
            if sidecar.is_symlink():
                _syncing()
            with _open_existing(sidecar, "r+b") as stream:
                prefix = stream.read()
                if not body.startswith(prefix):
                    _syncing()
                _ensure_package(self.stage, package, m)
                stream.write(body[len(prefix):])
                stream.flush()
                os.fsync(stream.fileno())
        if _load(sidecar) != m:
            _syncing()
        fault(PUSH_POINTS[2])
        _ensure_package(self.stage, package, m)
        if _load(head) != _head(m):
            self._active(directory, self.state.read_readonly())
            _publish_json(head, _head(m), replace=True)
        fault(PUSH_POINTS[3])
        if _load(head) != _head(m):
            _syncing()
        _ensure_package(self.stage, package, m)
        last = self.state.read_readonly()["last_push"]
        published_at = last["time"] if last and last["snapshot_id"] == sid else now()
        changes = dict(base_snapshot_id=sid, synced_change_seq=m["change_seq"],
                       synced_platforms_hash=m["platforms_sha256"],
                       last_push=dict(time=published_at, snapshot_id=sid, message=MESSAGE,
                                      has_open_conflicts=m["has_open_conflicts"]))
        if pending["automatic"]:
            changes.update(last_auto_push_at=published_at, last_auto_skip_reason=None)
        self.state.update(**changes)
        fault(PUSH_POINTS[4])
        with self.db.write() as conn:
            conn.execute("DELETE FROM hub_meta WHERE key IN ('pending_push','pending_merge_parents')")
        self.stage.unlink(missing_ok=True)
        return dict(m, message=MESSAGE)

    def _push(self, automatic=False, *, checkpoint_for=None):
        state = self.state.read()
        directory = self._directory(state, create=True)
        pending = self._pending()
        if pending and checkpoint_for is not None:
            _changed()
        if not pending:
            with self._temp(directory) as temp:
                manifest = self._pack(Path(temp), state, _registry(self.hub.root), checkpoint_for)
            pending = dict(directory=str(directory), manifest=manifest, automatic=automatic)
            with self.db.write() as conn:
                _put(conn, "pending_push", pending)
            fault(PUSH_POINTS[0])
        return self._finish_push(directory, pending)

    def push(self):
        with file_lock(self.lock), self._transfer():
            self._recover_pull()
            return self._push()

    def auto_push(self, *, idle_seconds=None):
        result = self._auto_push(idle_seconds)
        if "archive_pushed" not in result:
            directory = self.state.read_readonly().get("cloud_dir")
            if directory and (reason := _archive_pause(self.hub, Path(directory))):
                result.update(archive_pushed=False, archive_reason=reason)
        # 无新增记忆也检查宽限期。整理失败不改变已提交的推送结果。
        try:
            if retention.enabled(self):
                result["retention"] = retention.run(self, "scan", confirm=True)
        except (OSError, HubError, ValueError) as exc:
            result["retention"] = dict(status="blocked", reason=str(exc))
        return result

    def _auto_push(self, idle_seconds):
        def skip(reason):
            self.state.update(last_auto_skip_reason=reason)
            return dict(pushed=False, reason=reason)

        try:
            with file_lock(self.lock, timeout=0):
                self._recover_pull()
                state = self.state.read()
                if not state["cloud_dir"]:
                    return skip("未配置云盘")
                if idle_seconds is None and self.hub.runtime.isolated:
                    return skip("隔离模式未提供空闲时长")
                if (idle_seconds if idle_seconds is not None else _idle_seconds()) < 600:
                    return skip("空闲不足 10 分钟")
                if state["last_auto_push_at"] and _age(state["last_auto_push_at"]) < 3600 and not self._pending():
                    return skip("距上次自动推送不足 1 小时")
                directory = self._directory(state)
                if not directory.is_dir() or not os.access(directory, os.W_OK):
                    return skip("云盘不可写")
                self._repair_head()
                from .archive_backup import _token, backup_machine
                archive_root = data_path(directory, "archive_backup")
                archive_ready = (data_path(archive_root, "key_check.json").is_file()
                                 and _token(self.hub, archive_root).is_file())
                with self.db.read() as conn:
                    main_dirty = _dirty(conn, state, _seq(conn), _registry(self.hub.root))
                    if not main_dirty and not (archive_ready and _archive_dirty(self.hub, state)):
                        last = state.get("last_push")
                        if last and not _package_present(directory, _catalog(directory)[0].get(last["snapshot_id"])):
                            return skip("上次快照未完整到达，请核对云盘并手动重新备份")
                        return skip("无本地变更，包体摘要尚未核验")
                result = dict(pushed=False)
                if main_dirty:
                    with self._transfer():
                        result = dict(pushed=True, **self._push(automatic=True))
            if archive_ready:
                try:
                    with file_lock(backup_schedule(self.hub).with_suffix(".lock")):
                        if reason := _archive_pause(self.hub, directory):
                            return dict(result, archive_pushed=False, archive_reason=reason)
                        backup_machine(self.hub, directory)
                except (OSError, HubError, ValueError, sqlite3.DatabaseError):
                    result.update(archive_pushed=False, reason="加密备份未完成，请核对解锁令牌和云盘")
                else:
                    result.update(archive_pushed=True)
                    if not main_dirty:
                        self.state.update(last_auto_push_at=now(), last_auto_skip_reason=None)
            return result
        except OSError:
            return skip("云盘或本地暂不可写")
        except HubError as exc:
            if exc.code == "LOCK_TIMEOUT":
                return skip("已有任务运行中")
            raise

    def _package(self, directory, m):
        reclaimed = retention.reclaimed(directory)
        if m["snapshot_id"] in reclaimed:
            if reclaimed[m["snapshot_id"]] != m["zip_sha256"]:
                _syncing()
            raise HubError("SNAPSHOT_RECLAIMED", "该快照包体已回收，仍保留谱系")
        source = data_path(directory, "snapshots", m["snapshot_id"] + ".zip")
        if source.is_symlink() or not source.is_file() or source.stat().st_size < m["zip_size"]:
            _syncing()
        return source

    def _receive(self, directory, m, temp):
        if not snapshot_compatible(m):
            raise HubError("SCHEMA_MISMATCH", "快照架构版本不匹配")
        if m["has_open_conflicts"]:
            raise HubError("OPEN_CONFLICTS", "远端快照含未决冲突")
        package = temp / "download.zip"
        db_path = temp / "snapshot.sqlite3"
        try:
            source = self._package(directory, m)
            _copy_new(source, package)
            if package.stat().st_size != m["zip_size"] or _hash_file(package) != m["zip_sha256"]:
                raise HubError("INVALID_SNAPSHOT", "快照包体与清单不符，请从完整副本恢复")
            with zipfile.ZipFile(package) as archive:
                names = {"manifest.json", "memories_latest.jsonl", "snapshot.sqlite3"}
                if m["platforms_sha256"] is not None:
                    names.add("platforms.json")
                if sorted(archive.namelist()) != sorted(names):
                    _syncing()
                internal = {k: v for k, v in m.items() if k not in ("zip_size", "zip_sha256")}
                if json.loads(archive.read("manifest.json")) != internal:
                    _syncing()
                registry = archive.read("platforms.json") if "platforms.json" in names else None
                with archive.open("snapshot.sqlite3") as src, db_path.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
            if _digest(registry) != m["platforms_sha256"] or _hash_file(db_path) != m["db_sha256"]:
                _syncing()
        except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
            raise HubError("CLOUD_SYNCING", "云盘同步中，无法读取完整快照") from exc
        with _working_db(db_path) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != m["schema_version"]:
                raise HubError("SCHEMA_MISMATCH", "快照架构与清单不一致")
            if conn.execute("""SELECT 1 FROM sqlite_schema WHERE lower(name) IN
                    ('memory_usage','dedup_index','dedup_title','dedup_move')""").fetchone():
                raise HubError("INVALID_SNAPSHOT", "快照含本机派生表")
            # 只升级通过包体和清单核对的隔离副本，原包保持不变。
            if m["schema_version"] in (4, 5):
                with _transaction(conn):
                    if m["schema_version"] == 4:
                        upgrade_v4(conn)
                    upgrade_v5(conn)
            _checked(conn)
            if _blocked(conn):
                raise HubError("OPEN_CONFLICTS", "远端库含未决冲突")
            if _seq(conn) != m["change_seq"] or any(m[k] != n for k, n in _counts(conn).items()):
                _syncing()
            if (any(conn.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone() for name in _LOCAL_TABLES)
                    or _get(conn, "pending_push") or _get(conn, "pending_merge_parents")
                    or _get(conn, "pending_pull")):
                raise HubError("INVALID_SNAPSHOT", "快照含本机工作状态")
            if m["schema_version"] >= 5:
                with _transaction(conn):
                    restore_local_tables(conn)
                    rebuild_dedup(conn)
        return db_path, registry

    def pull(self, snapshot_id=None, *, device_id=None, confirm_checkpoint=None):
        sync = Sync(self.hub)
        with file_lock(self.lock), file_lock(sync.lock):
            state = self.state.read_readonly()
            self._active(self._directory(state), state)
            self._recover_pull(sync)
            state = self.state.read()
            directory = self._directory(state)
            if self._pending():
                # 暂存包可能含本机后来删除或改变了可见性的条目，不能用当前库代为确认。
                raise HubError("PUSH_PENDING", "未完成的兼容快照可能包含私有记忆。请先明确推送续传，再拉取")
            local_id = state["base_snapshot_id"]
            with self.db.read() as conn:
                seq = _seq(conn)
                if _blocked(conn):
                    raise HubError("OPEN_CONFLICTS", "请先裁决本机未决冲突")
                parents = _get(conn, "pending_merge_parents") or []
            snapshots, heads, warnings = _catalog(directory)
            if warnings:
                raise HubError("CLOUD_CONFLICT_COPY", "发现云盘冲突副本 " + "、".join(warnings))
            included = validate_graph(snapshots, local_id, *parents)
            if snapshot_id is None and _late_heads(directory, heads):
                _syncing()
            if device_id is not None and snapshot_id is None:
                if device_id not in heads:
                    raise HubError("NOT_FOUND", "未找到指定设备的头指针")
                snapshot_id = heads[device_id]["snapshot_id"]
            if snapshot_id is None:
                others = _remote_heads(directory, heads, state["device_id"])
                if not others:
                    raise HubError("NOT_FOUND", "未找到其他设备的头指针")
                choices = _tips(snapshots, others - included)
                if len(choices) > 1:
                    raise HubError("MULTIPLE_HEADS", "存在多个待合并的独立分支，请指定快照逐一拉取：" + "、".join(choices))
                snapshot_id = choices[0] if choices else min(others)
            if snapshot_id not in snapshots:
                _syncing()
            validate_graph(snapshots, snapshot_id)
            m = snapshots[snapshot_id]
            if device_id is not None and m["device_id"] != device_id:
                invalid("快照不属于指定设备")
            if snapshot_id in included:
                if _hash_file(self._package(directory, m)) != m["zip_sha256"]:
                    raise HubError("INVALID_SNAPSHOT", "已合入的快照包体校验失败")
                return dict(snapshot_id=snapshot_id, merged=False, already_included=True,
                            change_seq=seq, has_open_conflicts=False)
            if m["schema_version"] in (4, 5) and not snapshot_compatible(m, snapshots):
                raise HubError("SCHEMA_MISMATCH", "旧版快照不能覆盖已升级的父链")
            with self.db.read() as conn:
                if _seq(conn) != seq:
                    _changed()
                old = sync.clean_before_replace(conn)
                registry = _registry(self.hub.root)
                dirty = _dirty(conn, state, seq, registry)
                private = _private_count(conn) if dirty else 0
                if dirty:
                    content = _checkpoint_digest(conn, state, registry)
            issued = None
            if private:
                # 保持 Web/CLI 的 64 位十六进制格式，签发时间也参与摘要。
                if confirm_checkpoint is None:
                    issued = _checkpoint_time()
                elif isinstance(confirm_checkpoint, str) and re.fullmatch("[0-9a-f]{64}", confirm_checkpoint):
                    issued = int(confirm_checkpoint[:12], 16)
                else:
                    _changed()
                token = f"{issued:012x}" + _digest(compact([issued, content, snapshot_id, m["zip_sha256"],
                                                           private]).encode())[:52]
                if confirm_checkpoint is None:
                    return dict(confirmation_required=True, snapshot_id=snapshot_id, private_count=private,
                                checkpoint_token=token,
                                message=f"为保留本机分支，合并前将在共享目录 {directory} 写入未加密检查点，"
                                        f"含 {private} 条私有记忆及其历史。云盘可能同步这些内容。取消将停止拉取。")
                if confirm_checkpoint != token:
                    raise HubError("VERSION_CONFLICT", "检查点或所选分支已变化，请重新拉取并核对")
                _check_checkpoint_age(issued)
            elif confirm_checkpoint is not None:
                _changed()
            # 设备登记也会写共享目录，必须在用户确认之后。
            with self._transfer(joining=True), self._temp(directory) as directory_name:
                temp = Path(directory_name)
                remote, incoming = self._receive(directory, m, temp)
                if dirty:
                    checkpoint = self._push(checkpoint_for=(content, issued))
                    local_id = checkpoint["snapshot_id"]
                diverged = bool(local_id and local_id not in _ancestors(snapshots, snapshot_id))
                stamp = now().replace(":", "-")
                self.backups.mkdir(parents=True, exist_ok=True)
                if diverged:
                    target = temp / "merged.sqlite3"
                    shutil.copyfile(remote, target)
                    with self.db.read() as local, _working_db(target) as dest:
                        if _seq(local) != seq:
                            _changed()
                        log = _merge(local, dest, [snapshot_id, local_id], old, legacy=m["schema_version"] == 4,
                                     device=self.hub.device_id)
                    _publish_json(self.backups / f"merge_log.{stamp}.json", log)
                    incoming, conflicts = _merge_registry(registry, incoming)
                    if conflicts:
                        _publish_json(self.backups / f"platforms.conflict.{stamp}.json", conflicts)
                else:
                    target = remote
                # 本机派生数据不参与共享水位。
                if incoming is not None:
                    platforms.parse_registry(incoming)
                fault("pull_before_replace")
                self._active(directory, state)
                result = self._replace(sync, old, target, seq, registry, incoming, snapshot_id, diverged, directory)
                report = sync.refresh_all_after_replace()
                return dict(result, snapshot_id=snapshot_id, merged=diverged, sync=report)

    @contextmanager
    def _replacement_guard(self):
        # 与保存收尾计划共用。查完计划到替换完成之间不得插入新的记忆写入计划。
        from .roundtable.store import RoundtableStore
        with file_lock(self.db.directory / "finalize.lock"):
            rt = RoundtableStore(self.hub.runtime)
            if rt.path.is_file():
                with rt.read() as db:
                    pending = db.execute("""SELECT finalize_plan_json FROM rt_meeting
                        WHERE status IN ('active','paused') AND finalize_plan_json IS NOT NULL""")
                    if any(json.loads(r[0]) for r in pending):
                        raise HubError("CONFLICT_PENDING", "圆桌收尾计划尚未定案，请先核对回执或终止收尾")
            yield

    def _recover_pull(self, sync=None):
        # 已持 cloud.lock。仅存在未完成意图时才需要同步锁，绝不在写锁内等待。
        with self.db.read() as conn:
            if not _get(conn, "pending_pull"):
                return
        held = sync is not None
        sync = sync or Sync(self.hub)
        with nullcontext() if held else file_lock(sync.lock):
            with (self._replacement_guard(), platforms._locked(self.hub.root),
                  file_lock(self.db.lock), self.db._writer() as live):
                _schema(live)
                self._finish_pull(live, _get(live, "pending_pull"))
            sync.refresh_all_after_replace()

    def _finish_pull(self, live, intent, *, backup=None):
        proof = intent.get("local_receipts")
        if (not isinstance(proof, dict) or type(proof.get("last")) is not int
                or receipts.checkpoint(live, proof["last"]) != proof.get("sha256")):
            raise HubError("INVALID_STATE", "替换后的本机请求回执未通过核验，请保留恢复点")
        data = intent["platforms_base64"]
        incoming = b64decode(data, validate=True) if data is not None else None
        if _digest(incoming) != intent["platforms_sha256"]:
            raise HubError("INVALID_STATE", "待恢复的平台注册表校验失败")
        current = _digest(_registry(self.hub.root))
        changed = current not in (intent["old_platforms_sha256"], intent["platforms_sha256"])
        try:
            if changed:
                if incoming is not None:
                    stamp = now().replace(":", "-")
                    with (self.backups / f"platforms.recovery.{stamp}.json").open("xb") as stream:
                        stream.write(incoming)
                        stream.flush()
                        os.fsync(stream.fileno())
            elif current != intent["platforms_sha256"]:
                path = platforms._path(self.hub.root, "platforms.json")
                if incoming is None:
                    path.unlink(missing_ok=True)
                else:
                    staging = path.with_name(f".{uuid.uuid4().hex}.tmp")
                    try:
                        with staging.open("xb") as stream:
                            stream.write(incoming)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(staging, path)
                    finally:
                        staging.unlink(missing_ok=True)
        except OSError:
            # 同步失败且旧注册表尚未被替换时，保留原先的即时回滚行为。
            if backup is not None and _digest(_registry(self.hub.root)) == intent["old_platforms_sha256"]:
                backup.backup(live)
            raise
        fault("pull_platforms")
        if not intent["diverged"]:
            synced_hash = intent["old_platforms_sha256"] if changed else intent["platforms_sha256"]
            self.state.update(base_snapshot_id=intent["snapshot_id"], synced_change_seq=intent["change_seq"],
                              synced_platforms_hash=synced_hash)
        fault("pull_state")
        with _transaction(live):
            live.execute("DELETE FROM hub_meta WHERE key='pending_pull'")

    def _replace(self, sync, old, target, seq, registry, incoming, snapshot_id, diverged, directory):
        from .archive_backup import guard_snapshot

        with _working_db(target) as dest:
            _checked(dest)
            remote_seq = _seq(dest)
            if not diverged:
                # 快进也可能来自不记录授权先后关系的旧客户端。保留本机收紧，并让它进入下次推送。
                with self.db.read() as local, _transaction(dest):
                    if _seq(local) != seq:
                        _changed()
                    # 快进必须包含本机头版本，或由该分支的已决记录说明它为何退出主链。
                    for mid, tip in local.execute("SELECT mid,vuid FROM current_version"):
                        if dest.execute("SELECT 1 FROM version WHERE mid=? AND vuid=?", (mid, tip)).fetchone():
                            continue
                        if not (dest.execute("SELECT 1 FROM memory WHERE mid=?", (mid,)).fetchone()
                                and dest.execute("""SELECT 1 FROM sync_conflict c,
                                    json_each(c.local_json, '$.versions') v
                                    WHERE c.entity_type='version_fork' AND c.entity_key=?
                                    AND c.resolved_at IS NOT NULL AND json_extract(v.value,'$.vuid')=?
                                    LIMIT 1""", (mid, tip)).fetchone()):
                            raise HubError("INVALID_SNAPSHOT", "快进快照缺少本机版本，请保留两端并核对来源")
                    if changes.merge(dest, local.execute("SELECT * FROM memory_change")):
                        dest.execute("UPDATE hub_meta SET int_val=int_val+1 WHERE key='change_seq'")
                    for mid, in local.execute("SELECT mid FROM memory WHERE visibility='private'"):
                        before = changes.snapshot(dest, mid)
                        if before and before["visibility"] != "private":
                            dest.execute("UPDATE memory SET visibility='private' WHERE mid=?", (mid,))
                            changes.save(dest, mid, before, "restrict_sync", self.hub.device_id)
                    lineage.merge(local, dest, self.hub.device_id)
                    changes.validate_changes(dest)
            guard_snapshot(self.hub, directory, dest)
            result = dict(change_seq=_seq(dest), has_open_conflicts=_blocked(dest), **_counts(dest))
            # 先登记全量发布任务，进程在覆写后意外退出也能续刷。
            sync.prepare_after_replace(dest, old)
            intent = dict(snapshot_id=snapshot_id, diverged=diverged, change_seq=remote_seq,
                          platforms_sha256=_digest(incoming), old_platforms_sha256=_digest(registry),
                          platforms_base64=b64encode(incoming).decode("ascii") if incoming is not None else None)
            with (self._replacement_guard(), platforms._locked(self.hub.root),
                  file_lock(self.db.lock), self.db._writer() as live):
                if (_seq(live) != seq or _blocked(live) or _registry(self.hub.root) != registry
                        or sync.clean_before_replace(live) != old):
                    _changed()
                backup = data_path(self.backups, "hub.sqlite3.pre_pull.bak")
                with _working_db(backup) as bak:
                    live.backup(bak)
                    _checked(bak)
                    # 无内容变更的请求也会新增回执，不能仅依据早先的 change_seq。
                    with _transaction(dest):
                        # 与回执同样须在最后的写锁内读取，热度变动不会推进共享水位。
                        dest.executemany("""INSERT INTO memory_usage(mid,last_recalled_at,recall_count)
                            SELECT mid,?,? FROM memory WHERE mid=?""",
                            live.execute("SELECT last_recalled_at,recall_count,mid FROM memory_usage"))
                        intent["local_receipts"] = receipts.carry_over(live, dest)
                        _put(dest, "pending_pull", intent)
                    dest.backup(live)
                    fault("pull_db")
                    self._finish_pull(live, intent, backup=bak)
        return result

    def conflicts(self):
        with self.db.read_strict() as conn:
            items = []
            for row in conn.execute("SELECT * FROM sync_conflict WHERE resolved_at IS NULL ORDER BY id"):
                remote = json.loads(row["remote_json"])
                head = conn.execute("SELECT v.*,m.constraint_level,m.state FROM current_version v "
                                    "JOIN memory m USING(mid) WHERE mid=?",
                                    (remote["memory"]["mid"],)).fetchone()
                if not head:
                    raise HubError("INVALID_STATE", "冲突对应的主链不存在")
                current = dict(head)
                current["tags"] = json.loads(current.pop("tags_json"))
                current["evidence"] = json.loads(current.pop("evidence_json"))
                items.append(dict(row, current=current, current_vuid=head["vuid"],
                                  db_advanced=head["vuid"] != remote["versions"][-1]["vuid"]))
            return {"items": items}

    def resolve(self, conflict_id, resolution, *, body=None, title=None, tags=None,
                primary_mid=None, fingerprint=None, expected_vuid=None):
        if resolution not in RESOLUTIONS or type(conflict_id) is not int or not 0 < conflict_id < 2**63:
            invalid("无效的冲突 ID 或裁决方式")
        if resolution == "merged" and body is None:
            invalid("合并裁决需要提供 body")
        if expected_vuid is not None and not is_uuid4(expected_vuid):
            invalid("expected_vuid 必须是 UUID4")
        with file_lock(self.lock):
            with self.db.write() as conn:
                conflict = conn.execute("SELECT * FROM sync_conflict WHERE id=? AND resolved_at IS NULL",
                                        (conflict_id,)).fetchone()
                if not conflict:
                    raise HubError("NOT_FOUND", "未找到未决同步冲突")
                if fingerprint is not None and fingerprint != conflict["fingerprint"]:
                    raise HubError("VERSION_CONFLICT", "冲突已变化，请刷新后重新核对")
                local = json.loads(conflict["local_json"])
                remote = json.loads(conflict["remote_json"])
                mid = remote["memory"]["mid"]
                mids = {mid, local["memory"]["mid"]}
                previous = {key: changes.snapshot(conn, key) for key in mids}
                for branch in (local, remote):
                    key = branch["memory"]["mid"]
                    if previous[key] is None:
                        previous[key] = dict(branch["memory"], **branch["versions"][-1])
                        previous[key].setdefault("review_after", None)
                        previous[key].setdefault("state", "active")
                        previous[key].setdefault("constraint_level", "core" if previous[key]["pinned"] else "none")
                if primary_mid is not None and (resolution != "merged" or primary_mid not in mids):
                    invalid("合并主记忆必须来自当前冲突")
                current = _payload(conn, mid)
                expected = remote["versions"][-1]["vuid"] if expected_vuid is None else expected_vuid
                if not current or current["versions"][-1]["vuid"] != expected:
                    raise HubError("VERSION_CONFLICT", "主链已更新，请重新核对当前版本")
                slot = conflict["entity_type"] == "slot_collision"
                idea = any(ideas.is_slot(p["memory"]["slot"]) for p in (local, remote, current))
                # 允许关闭分叉并保留现有主链。不能借普通裁决追加版本、恢复或归档灵感。
                if idea and (slot or resolution != "keep_remote"):
                    invalid("灵感分叉只能保留当前主链，请到灵感与想法中补充或修订")
                use_local_slot = slot and (resolution == "keep_local" or
                                           (resolution == "merged" and primary_mid == local["memory"]["mid"]))
                aliases = _aliases(conn)
                # 先释放另一方，再检查并激活主记忆。此时占用目标槽位的只可能是第三方。
                primary = local if use_local_slot else current
                if slot:
                    _adopt_slot(conn, current if use_local_slot else local, self.hub.device_id, aliases,
                                active=False)
                if not idea:
                    _adopt_slot(conn, primary, self.hub.device_id, aliases, active=resolution != "archive_both")
                # 同槽一方可能刚由冲突记录重放，此时才能按来源核对两端的实时限制。
                lineage.propagate(conn, self.hub.device_id)
                private = (any(p["memory"]["visibility"] == "private" for p in (local, remote))
                           or conn.execute("SELECT 1 FROM memory WHERE mid IN (?,?) AND visibility='private'",
                                           (mid, local["memory"]["mid"])).fetchone() is not None)
                if use_local_slot and resolution == "merged":
                    mid = primary_mid
                    current = _payload(conn, mid)  # 重放后须使用目标库重新分配的 vid。
                if resolution == "merged" or (not slot and resolution == "keep_local"):
                    tip = local["versions"][-1]
                    parent = current["versions"][-1]
                    use_local = resolution == "keep_local"
                    source = remote if use_local_slot else local
                    state = source["memory"].get("state")
                    if use_local:
                        limits = dict(state=state, review_after=tip.get("review_after") or "",
                                      expires_at=tip["expires_at"] or "")
                    else:
                        # 合并正文不能顺带确认候选。保留主项的限制，并收紧到两端较早的期限。
                        limits = dict(expires_at=None)
                        if current["memory"]["state"] in ("active", "implemented") and state in (
                                "considering", "deferred", "rejected"):
                            limits["state"] = state
                        for key in ("review_after", "expires_at"):
                            value = source["versions"][-1].get(key)
                            if value and (not parent[key] or value < parent[key]):
                                limits[key] = value
                    self.hub._append(conn, "supersede", mid=mid, expected_vid=parent["vid"],
                                     expected_vuid=parent["vuid"], actor="user", reason="云盘冲突裁决", log_change=False,
                                     visibility="private" if private else None,
                                     title=tip["title"] if use_local else title,
                                     body=tip["body"] if use_local else body,
                                     tags=json.loads(tip["tags_json"]) if use_local else tags,
                                     importance=tip["importance"] if use_local else None,
                                     evidence=json.loads(tip.get("evidence_json", "[]")) if use_local else None,
                                     **limits)
                    if slot:
                        lineage.link(conn, mid, source["memory"]["mid"], source["versions"][-1]["vuid"])
                for key, before in previous.items():
                    current = changes.snapshot(conn, key)
                    ref = dict(resolution=resolution)
                    if not slot:
                        # 换机包不复制冲突正文，裁决时保留已核实的退出主链版本。
                        kept = {r[0] for r in conn.execute("SELECT vuid FROM version WHERE mid=?", (key,))}
                        ref["linked_vuids"] = sorted({v["vuid"] for v in local["versions"]} - kept)
                    changes.save(conn, key, before, "resolve", self.hub.device_id,
                                 version=current["vuid"] != before["vuid"], source=ref)
                conn.execute("UPDATE sync_conflict SET resolution=?,resolved_at=? WHERE id=?",
                             (resolution, now(), conflict_id))
            try:
                report = Sync(self.hub).run(mids=sorted(mids))
                pending = report["pending"] or report["errors"] or report["conflicts"]
            except (HubError, OSError, sqlite3.Error) as exc:
                error = (exc.as_dict()["error"] if isinstance(exc, HubError)
                         else dict(code="IO_ERROR", message=str(exc)))
                report = dict(errors=[error])
                pending = True
            return dict(id=conflict_id, resolution=resolution, sync=report,
                        sync_status="pending" if pending else "synced")


def _changed():
    raise HubError("VERSION_CONFLICT", "拉取期间本机发生变化，已停止替换，请重试")


def validate_graph(snapshots, *tips):
    """遍历可达祖先，缺清单或出现环时，不能作包含、修复和回收决定。"""
    stack = [(sid, False) for sid in tips if sid]
    visiting, seen = set(), set()
    while stack:
        sid, done = stack.pop()
        if done:
            visiting.remove(sid)
            seen.add(sid)
        elif sid not in seen:
            if sid not in snapshots or sid in visiting:
                _syncing()
            visiting.add(sid)
            stack.append((sid, True))
            stack.extend((parent, False) for parent in snapshots[sid]["parent_snapshot_ids"])
    return seen


def _tips(snapshots, candidates):
    reachable = validate_graph(snapshots, *candidates)
    covered = {parent for sid in reachable for parent in snapshots[sid]["parent_snapshot_ids"]}
    return sorted(set(candidates) - covered)


def _ancestors(snapshots, *tips):
    seen, pending = set(), [sid for sid in tips if sid]
    while pending:
        sid = pending.pop()
        if sid in seen:
            continue
        seen.add(sid)
        if sid in snapshots:
            pending.extend(snapshots[sid]["parent_snapshot_ids"])
    return seen


def _merge_registry(local, remote):
    if local is None or local == remote:
        return remote, {}
    if remote is None:
        return local, {}
    a, b = platforms.parse_registry(local), platforms.parse_registry(remote)
    conflicts = {key: dict(local=a[key], remote=b[key])
                 for key in a.keys() & b.keys() if a[key] != b[key]}
    return compact(platforms.registry_data(a | b)).encode(), conflicts


def _payload(conn, mid):
    memory = conn.execute("SELECT * FROM memory WHERE mid=?", (mid,)).fetchone()
    if memory is None:
        return None
    versions = [dict(r) for r in conn.execute("SELECT * FROM version WHERE mid=? ORDER BY rev", (mid,))]
    if not versions:
        raise HubError("INVALID_SNAPSHOT", "记忆缺少版本")
    return dict(memory=dict(memory), versions=versions)


def _signature(payload):
    memory = payload["memory"]
    # 不使用本库 vid、重新打包时间或快照 ID。
    fields = [memory[k] for k in ("mid", "scope", "kind", "slot", "archived_at", "visibility", "pinned")]
    level = memory.get("constraint_level", "core" if memory["pinned"] else "none")
    if level == "redline" or memory.get("state", "active") != "active":
        fields.extend([level, memory.get("state", "active")])
    return [payload["versions"][-1]["vuid"], _digest(compact(fields).encode())]


def _fingerprint(kind, key, local, remote):
    signatures = sorted([_signature(local), _signature(remote)])
    return _digest(compact([kind, key, signatures]).encode())


def _decided(conn, kind, key, fp, branch):
    if conn.execute("SELECT 1 FROM sync_conflict WHERE fingerprint=? AND resolved_at IS NOT NULL",
                    (fp,)).fetchone():
        return True
    # 裁决始终沿当时的远端主链续写，local_json 保存的是退出主链的分支头。
    return kind == "version_fork" and conn.execute("""
            SELECT 1 FROM sync_conflict WHERE entity_type='version_fork' AND entity_key=?
            AND resolved_at IS NOT NULL AND json_extract(local_json,'$.versions[#-1].vuid')=?
            LIMIT 1""", (key, branch["versions"][-1]["vuid"])).fetchone() is not None


def _conflict(conn, kind, key, local, remote, *, reopen=False):
    fp = _fingerprint(kind, key, local, remote)
    if not reopen and _decided(conn, kind, key, fp, local):
        return
    conn.execute("""
        INSERT INTO sync_conflict(fingerprint,entity_type,entity_key,local_json,remote_json,created_at)
        VALUES(?,?,?,?,?,?) ON CONFLICT(fingerprint) WHERE resolved_at IS NULL DO NOTHING
    """, (fp, kind, key, compact(local), compact(remote), now()))


def _insert_memory(conn, m):
    # 旧版未决冲突的 JSON 仍保留在迁移后的库中。
    m.setdefault("constraint_level", "core" if m["pinned"] else "none")
    m.setdefault("state", "active")
    conn.execute("""
        INSERT INTO memory(mid,scope,kind,slot,created_at,archived_at,visibility,pinned,meta_updated_at,meta_device,
                           constraint_level,state)
        VALUES(:mid,:scope,:kind,:slot,:created_at,:archived_at,:visibility,:pinned,:meta_updated_at,:meta_device,
               :constraint_level,:state)
    """, m)


def _update_memory(conn, m):
    conn.execute("""UPDATE memory SET scope=:scope,archived_at=:archived_at,visibility=:visibility,
                    constraint_level=:constraint_level,state=:state,
                    pinned=:pinned,meta_updated_at=:meta_updated_at,meta_device=:meta_device WHERE mid=:mid""", m)


def _replay(conn, versions):
    for row in versions:
        row.setdefault("review_after", None)
        row.setdefault("evidence_json", "[]")
        conn.execute("""
            INSERT INTO version(mid,rev,supersedes,title,body,tags_json,importance,actor,reason,created_at,
                                expires_at,vuid,parent_vuid,origin_device,review_after,evidence_json)
            VALUES(:mid,:rev,(SELECT vid FROM version WHERE vuid=:parent_vuid),:title,:body,:tags_json,
                   :importance,:actor,:reason,:created_at,:expires_at,:vuid,:parent_vuid,:origin_device,
                   :review_after,:evidence_json)
        """, row)


def _adopt_slot(conn, local, device, aliases, *, active):
    stamp = now()
    previous = conn.execute("SELECT * FROM memory WHERE mid=?", (local["memory"]["mid"],)).fetchone()
    m = dict(previous or local["memory"], archived_at=None if active else stamp,
             meta_updated_at=stamp, meta_device=device)
    m["scope"] = aliases.get(m["scope"], m["scope"])
    if _occupied_slot(conn, m):
        raise HubError("SLOT_CONFLICT", "槽位已被其他记忆占用，请先核对")
    if previous:
        if previous["scope"] != m["scope"] or previous["archived_at"] != m["archived_at"]:
            conn.execute("""UPDATE memory SET scope=:scope,archived_at=:archived_at,
                            meta_updated_at=:meta_updated_at,meta_device=:meta_device WHERE mid=:mid""", m)
    else:
        _insert_memory(conn, m)
        _replay(conn, local["versions"])
        row = conn.execute("SELECT * FROM current_version WHERE mid=?", (m["mid"],)).fetchone()
        index_version(conn, row)
        conn.execute("INSERT INTO md_outbox(mid,vid) VALUES(?,?)", (m["mid"], row["vid"]))
        # 槽位裁决时才重放本地链，原 Markdown 仍以旧库的 vid 为基线。
        old = dict(local["memory"], **local["versions"][-1])
        view = local.get("old_view")
        if view is None:  # 兼容未记录文件指纹的旧冲突。
            view = dict(path=str(relative_path(old)), fingerprint=digest(render(old)), vid=old["vid"])
        moved = Path(view["path"]) != relative_path(m)
        previous = (view["path"], view["fingerprint"]) if moved else None
        Sync.queue_replacement(conn, m["mid"], row["vid"], "" if moved else view["fingerprint"],
                               previous, old_vid=None if moved else view["vid"])


def _alias_owners(conn):
    aliases = {}
    for row in conn.execute("""SELECT scope,aliases_json FROM scope_meta
            WHERE aliases_json <> '[]' ORDER BY updated_at,updated_device,scope"""):
        for name in json.loads(row["aliases_json"]):
            if name != row["scope"] and not is_reserved_scope(name):
                aliases[name] = row["scope"]
    return aliases


def _aliases(conn):
    aliases = _alias_owners(conn)
    for name in aliases:
        seen, target = set(), name
        while target in aliases:
            if target in seen:
                raise HubError("INVALID_STATE", "作用域别名存在循环")
            seen.add(target)
            target = aliases[target]
        aliases[name] = target
    return aliases


def _merge_scopes(local, dest, log):
    aliases = _aliases(dest)
    for row in local.execute("SELECT * FROM scope_meta"):
        a = dict(row)
        scope = aliases.get(a["scope"], a["scope"])
        a["scope"] = scope
        existing = dest.execute("SELECT * FROM scope_meta WHERE scope=?", (scope,)).fetchone()
        if existing:
            b = dict(existing)
            winner = max((b, a), key=lambda r: (r["updated_at"], r["updated_device"]))
            names = set(json.loads(a["aliases_json"])) | set(json.loads(b["aliases_json"]))
            if a != b:
                log.append(dict(scope=scope, local=a, remote=b, chosen=winner["updated_device"]))
            a = dict(winner, aliases_json=compact(sorted(names)))
        dest.execute("""INSERT OR REPLACE INTO scope_meta(scope,display_name,aliases_json,updated_at,updated_device)
                        VALUES(:scope,:display_name,:aliases_json,:updated_at,:updated_device)""", a)
    owners = _alias_owners(dest)
    for scope, raw in dest.execute("SELECT scope,aliases_json FROM scope_meta").fetchall():
        names = json.loads(raw)
        kept = sorted({name for name in names if owners.get(name) == scope})
        if kept != names:
            for name in sorted(set(names) - set(kept)):
                log.append(dict(alias=name, removed_from=scope, chosen=owners.get(name)))
            dest.execute("UPDATE scope_meta SET aliases_json=? WHERE scope=?", (compact(kept), scope))
    return _aliases(dest)


def _occupied_slot(conn, m):
    if m["slot"] and m["archived_at"] is None:
        return conn.execute("""SELECT mid FROM memory WHERE scope=:scope AND kind=:kind
                               AND slot=:slot AND mid<>:mid AND archived_at IS NULL""", m).fetchone()


def _reopen_slot_disagreements(local, dest):
    """同一槽位双方均已裁决却保留不同条目时，暂留远端槽位并交回人工选择。"""
    query = """SELECT DISTINCT entity_key,fingerprint FROM sync_conflict
               WHERE entity_type='slot_collision' AND resolved_at IS NOT NULL"""
    shared = {tuple(r) for r in local.execute(query)} & {tuple(r) for r in dest.execute(query)}
    pending = set()
    for key in sorted({key for key, _ in shared}):
        slot = json.loads(key)
        active = "SELECT mid FROM memory WHERE scope=? AND kind=? AND slot=? AND archived_at IS NULL"
        a, b = local.execute(active, slot).fetchone(), dest.execute(active, slot).fetchone()
        if not a or not b or a[0] == b[0]:
            continue
        _conflict(dest, "slot_collision", key, _payload(local, a[0]), _payload(dest, b[0]), reopen=True)
        pending.update((a[0], b[0]))
    return pending


def _restore_forks(local, dest):
    """仅在隔离的合并副本事务内替换败方后缀，保留公共前缀和双方裁决记录。"""
    query = "SELECT DISTINCT entity_key FROM sync_conflict WHERE entity_type='version_fork' AND resolved_at IS NOT NULL"
    winners, opposed = {}, set()
    for mid in sorted({r[0] for db in (local, dest) for r in db.execute(query)}):
        a, b = _payload(local, mid), _payload(dest, mid)
        if not a or not b:
            continue
        fork = next((i for i, (x, y) in enumerate(zip(a["versions"], b["versions"]))
                     if x["vuid"] != y["vuid"]), None)
        if fork is None:
            continue
        fp = _fingerprint("version_fork", mid, a, b)
        local_won = _decided(local, "version_fork", mid, fp, b)
        remote_won = _decided(dest, "version_fork", mid, fp, a)
        if local_won and remote_won:
            # 相同分叉指纹只标明曾经裁决。主链仍分叉时双方结论不能互相替代。
            opposed.add(mid)
        elif local_won:
            guard = dest.execute("SELECT sql FROM sqlite_schema WHERE type='trigger' "
                                 "AND name='version_immutable_delete'").fetchone()[0]
            dest.execute("DROP TRIGGER version_immutable_delete")
            dest.execute("DELETE FROM version WHERE mid=? AND rev>?", (mid, fork))
            dest.execute(guard)
            _replay(dest, a["versions"][fork:])
            winners[mid] = "local"
        elif remote_won:
            winners[mid] = "remote"
    return winners, opposed


def _meta_changes(conn, mid):
    return {r[0] for r in conn.execute("""SELECT change_id FROM memory_change
        WHERE mid=? AND prev_meta_revision IS NOT next_meta_revision""", (mid,))}


def _merge(local, dest, parents, old, *, legacy=False, device="merge"):
    """远端库为底。先释放被归档/移走的槽位，再依次应用共享元数据和新增记忆。"""
    final_seq = max(_seq(local), _seq(dest)) + 1
    log = []
    dest.execute("BEGIN IMMEDIATE")
    aliases = _merge_scopes(local, dest, log)
    # 另一端可能先合并了空项目，本端随后才保存灵感。不能靠别名绕开原件的范围限制。
    if aliases and any(db.execute(f"""SELECT 1 FROM memory m WHERE NOT {ideas.ordinary_sql()}
            AND scope IN (SELECT value FROM json_each(?)) LIMIT 1""", (compact(list(aliases)),)).fetchone()
            for db in (local, dest)):
        raise HubError("FORBIDDEN", "项目别名将改变灵感的归属，已停止合并并保留两端快照")
    pending_slots = _reopen_slot_disagreements(local, dest)
    winners, opposed = _restore_forks(local, dest)
    for row in local.execute("SELECT * FROM sync_conflict WHERE resolved_at IS NOT NULL"):
        dest.execute("""INSERT INTO sync_conflict(fingerprint,entity_type,entity_key,local_json,remote_json,
                            created_at,resolved_at,resolution)
                        SELECT :fingerprint,:entity_type,:entity_key,:local_json,:remote_json,
                               :created_at,:resolved_at,:resolution
                        WHERE NOT EXISTS (SELECT 1 FROM sync_conflict WHERE fingerprint=:fingerprint
                                          AND resolved_at=:resolved_at)""", dict(row))
    shared, added, moving = [], [], {}
    for row in local.execute("SELECT * FROM memory ORDER BY mid"):
        a = dict(row)
        a["scope"] = aliases.get(a["scope"], a["scope"])
        b = dest.execute("SELECT * FROM memory WHERE mid=?", (a["mid"],)).fetchone()
        if not b:
            added.append(a)
            continue
        # 用实际见过的元数据变化判断先后。无包含关系时保留收紧，正文分叉另行裁决。
        mid = a["mid"]
        chosen = dict(b)
        if meta_revision(row) != meta_revision(b) or a["scope"] != b["scope"]:
            left, right = _meta_changes(local, mid), _meta_changes(dest, mid)
            # 旧快照缺变更集合，空集不能当成已证实的祖先。
            side = "both"
            if left and right:
                side = "local" if left > right else "remote" if right > left else "both"
            if mid in pending_slots:
                side = "remote"
            elif mid in winners:
                side = winners[mid]
            if side == "local":
                chosen = dict(a)
            elif side == "both":
                chosen["archived_at"] = b["archived_at"] or a["archived_at"]
                if a["constraint_level"] == "redline" or not b["pinned"] and a["pinned"]:
                    chosen.update(pinned=1, constraint_level=a["constraint_level"])
            log.append(dict(mid=mid, local={k: a[k] for k in _META}, remote={k: b[k] for k in _META},
                            chosen=side))
            if not b["archived_at"] and (chosen["archived_at"] or chosen["scope"] != b["scope"]):
                moving[mid] = dict(b)
                dest.execute("UPDATE memory SET archived_at='moving' WHERE mid=?", (mid,))
        if legacy:
            # 旧端只能表达普通置顶，不能用默认态清除 v5 的明确决定。
            chosen["state"] = a["state"]
            if a["constraint_level"] == "redline":
                chosen.update(constraint_level="redline", pinned=1)
        if "private" in (a["visibility"], b["visibility"]):
            chosen["visibility"] = "private"
        shared.append(chosen)

    for m in shared + added:
        mid = m["mid"]
        a, b = _payload(local, mid), _payload(dest, mid)
        if mid in moving:
            b["memory"] = moving[mid]  # 临时让槽标记不能进入历史或冲突快照。
        original = relative_path(a["memory"])
        before = a["memory"].copy()
        a["memory"]["scope"] = m["scope"]
        occupied = _occupied_slot(dest, m)
        if occupied:
            if original in old:
                _, fingerprint, vid = old[original]
                a["old_view"] = dict(path=str(original), fingerprint=fingerprint, vid=vid)
            key = compact([m["scope"], m["kind"], m["slot"]])
            _conflict(dest, "slot_collision", key, a, _payload(dest, occupied[0]))
            if not b:
                continue
            m = dict(m, archived_at=now())
        if b:
            chain = b["versions"]
            fork = any(x["vuid"] != y["vuid"] for x, y in zip(a["versions"], chain))
            # 状态随正文版本推进。旧端后来置顶或归档只更新元数据时钟，不能覆盖新版本状态。
            if fork or len(a["versions"]) != len(chain):
                head = b if fork or len(chain) > len(a["versions"]) else a
                if not legacy:
                    m["state"] = head["memory"]["state"]
                # 修订边属于正文版本。旧正文上的置顶不能充当新正文的前驱。
                if head is b:
                    before = b["memory"]
            elif winners.get(mid) != "local" and meta_revision(m) != meta_revision(before):
                before = b["memory"]
            _update_memory(dest, m)
            if fork:
                _conflict(dest, "version_fork", mid, a, b, reopen=mid in opposed)
            else:
                _replay(dest, a["versions"][len(chain):])
        else:
            _insert_memory(dest, m)
            _replay(dest, a["versions"])
        if meta_revision(m) != meta_revision(before):
            changes.save(dest, mid, dict(changes.snapshot(dest, mid), **before), "merge", device)

    # 规范槽位已就位。补齐远端独有行和元数据由远端胜出的共享行。
    if aliases:
        remaining = dest.execute("""SELECT * FROM memory WHERE scope IN (SELECT value FROM json_each(?))
                                    ORDER BY mid""", (compact(list(aliases)),)).fetchall()
        for row in remaining:
            m = dict(row, scope=aliases[row["scope"]])
            occupied = _occupied_slot(dest, m)
            if occupied:
                remote = _payload(dest, m["mid"])
                remote["memory"] = m.copy()
                key = compact([m["scope"], m["kind"], m["slot"]])
                _conflict(dest, "slot_collision", key, _payload(dest, occupied[0]), remote)
                before = changes.snapshot(dest, occupied[0])
                dest.execute("UPDATE memory SET archived_at=? WHERE mid=?", (now(), occupied[0]))
                changes.save(dest, occupied[0], before, "merge", device)
            previous = changes.snapshot(dest, m["mid"])
            _update_memory(dest, m)
            changes.save(dest, m["mid"], previous, "merge_scope", device)
            log.append(dict(mid=m["mid"], old_scope=row["scope"], scope=m["scope"],
                            slot_collision=bool(occupied)))
    for name in ("fts_terms", "fts_tri"):
        dest.execute(f"DELETE FROM {name}")
    for row in dest.execute("SELECT * FROM current_version"):
        index_version(dest, row)
    changes.merge(dest, local.execute("SELECT * FROM memory_change"))
    lineage.merge(local, dest, device)
    dest.execute("UPDATE hub_meta SET int_val=? WHERE key='change_seq'", (final_seq,))
    _put(dest, "pending_merge_parents", parents)
    _checked(dest)
    dest.execute("COMMIT")
    return dict(parent_snapshot_ids=parents, metadata=log)
