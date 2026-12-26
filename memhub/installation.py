"""只读识别数据集。首次创建在主库写锁中完成标记。"""
import json
import os
from pathlib import Path
import uuid

from .config import DESKTOP_NAMES, data_path, overlaps
from .coordination import journal, key
from .models import HubError, compact, invalid, is_uuid4

LAYOUT = 1


def layout_path(root):
    return data_path(root, "data", "installation.json")


def read_layout(root):
    try:
        data = json.loads(layout_path(root).read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise HubError("RECOVERY_REQUIRED", "安装状态损坏，请核验恢复点") from exc
    if (not isinstance(data, dict) or type(data.get("layout")) is not int
            or type(data.get("has_main", True)) is not bool
            or data["layout"] != LAYOUT or not is_uuid4(data.get("dataset"))
            or data.get("phase") != "active"):
        raise HubError("RECOVERY_REQUIRED", "安装状态不兼容或迁移未完成")
    return data


def create_layout(root, *, migration=None, has_main=True):
    path = layout_path(root)
    data = dict(layout=LAYOUT, dataset=str(uuid.uuid4()), phase="active", has_main=has_main)
    if migration is not None:
        data.update(batch=migration["batch"], migrated_from=migration["source"])
    temp = path.with_name(f".installation.{data['dataset']}.tmp")
    with temp.open("x", encoding="utf-8") as f:
        f.write(compact(data))
        f.flush()
        os.fsync(f.fileno())
    temp.rename(path)
    return data


def _has_entries(root, name):
    directory = data_path(root, name)
    return directory.exists() and (not directory.is_dir() or any(directory.iterdir()))


def partial_main(root):
    return (_has_entries(root, "views") or _has_entries(root, "data/backups")
            or any(data_path(root, "data").glob("hub.sqlite3.v4.*.bak")) or any(
        data_path(root, "data", "hub.sqlite3" + suffix).exists()
        for suffix in ("-wal", "-shm", "-journal", ".v3.bak")))


def _legacy_roots(install):
    """首次识别旧 --root。只查程序树内数据目录名称，不打开库或跟随链接。"""
    if not install.is_dir():
        return
    packaged = any((install / name).is_file() for name in DESKTOP_NAMES)
    def unreadable(error):
        raise HubError("IO_ERROR", "无法完整检查程序目录中的旧资料，请核对读取权限") from error

    for folder, names, _ in install.walk(on_error=unreadable):
        if (_has_entries(folder, "data") or _has_entries(folder, "views")
                or data_path(folder, "integrations/platforms.json").exists()):
            yield folder.relative_to(install).as_posix()
            names.clear()
            continue
        names[:] = [n for n in names if n not in (".git", ".venv", "data", "views", "__pycache__")
                    and not (folder == install and n == "runtime" and packaged)
                    and not n.startswith(".test-") and not (folder / n).is_junction()]


def preflight(paths):
    from .db import Database, SCHEMA_VERSION
    from .local_state import LocalState

    root = paths.user_root
    record = journal(paths)
    if record and record["phase"] not in ("active", "rolled_back"):
        return dict(state="pending", phase=record["phase"], batch=record["batch"])
    db = Database(paths)
    layout = read_layout(root)
    if record and record["phase"] == "active":
        if not layout or (layout.get("batch"), layout["dataset"], layout.get("migrated_from")) != (
                record["batch"], record["dataset"], record["source"]):
            raise HubError("RECOVERY_REQUIRED", "迁移回执与目标身份不符")
    elif layout and "batch" in layout:
        raise HubError("RECOVERY_REQUIRED", "迁移启用回执缺失")
    state = "empty"
    version = None
    if layout and not layout.get("has_main", True):
        if db.path.exists() or partial_main(root):
            raise HubError("RECOVERY_REQUIRED", "独立模块目录中发现未识别的主库资料")
        state = "modules"
    elif layout:
        if not db.path.is_file() or db.path.stat().st_size == 0:
            raise HubError("RECOVERY_REQUIRED", "数据集缺少主库，禁止重新初始化")
        with db.read_strict() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 4:
                from .migration_db import _main
                _main(conn, version)
                state = "upgrade_required"
            elif version != SCHEMA_VERSION or not conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='memory' AND type='table'").fetchone():
                raise HubError("RECOVERY_REQUIRED", "数据库版本或结构不受支持，请预检升级")
            else:
                state = "ready"
    elif db.path.exists() or partial_main(root):
        state = "unidentified"
    elif _has_entries(root, "data") or data_path(root, "integrations/platforms.json").exists():
        state = "unmarked_modules"
    old = paths.install_root
    # 只有同批次确认迁出的旧根可以留在原址。另一份旧安装仍须独立核验。
    legacy = list(_legacy_roots(old))
    # 仅核对明确的旧安装位置和误建的新名资料目录，不因同名就认领第三方目录。
    if not paths.isolated:
        local = paths.control_root.parent
        alternate = local / "MemoBridge"
        if root == local / "MemHub" and any(data_path(alternate, name).exists() for name in (
                "data/installation.json", "data/hub.sqlite3", "integrations/platforms.json")):
            legacy.append(str(alternate))
        if old.name.casefold() == "memobridge":
            for sibling in dict.fromkeys((old.with_name("MemHub"), local / "Programs/MemHub")):
                if sibling != root and all(data_path(sibling, name).is_file() for name in (
                        "MemHub.exe", "hub.py", "memhub/config.py")):
                    legacy.extend(str(sibling / name) for name in _legacy_roots(sibling))
    if legacy and record and record["phase"] == "active":
        from .migration import _snapshot

        for name in legacy:
            if key(old / name) == record["source"]:
                try:
                    unchanged = _snapshot(old / name, generated_for=paths)[2] == record["original"]
                except (HubError, OSError):
                    unchanged = False
                if unchanged:
                    legacy.remove(name)
                break
    if legacy:
        state = "legacy" if state == "empty" else "conflict"
    local = LocalState(root).read_readonly()
    if local.get("cloud_dir") and not paths.isolated and overlaps(root, Path(local["cloud_dir"]).resolve()):
        invalid("用户目录与已配置的同步目录重叠")
    return dict(state=state, legacy_roots=legacy, install_root=str(paths.install_root), user_root=str(root),
                mode="isolated" if paths.isolated else "normal", database_version=version)


def check_start(paths, *, independent=False, allow_upgrade=False):
    state = preflight(paths)["state"]
    if state == "upgrade_required":
        if allow_upgrade:
            return state
        raise HubError("UPGRADE_REQUIRED", "主库需要升级，请停止其他宿主后运行 init")
    if state == "legacy":
        raise HubError("MIGRATION_REQUIRED", "发现程序内旧资料，请先预检迁出")
    if state not in ("empty", "ready", "modules") and not (independent and state == "unmarked_modules"):
        raise HubError("RECOVERY_REQUIRED", "存在未标识的数据库或多份资料，请核验恢复点")
    return state


def upgrade_installed(paths):
    from .coordination import access
    from .db import Database

    with access(paths, exclusive=True):
        state = check_start(paths, allow_upgrade=True)
        if state == "ready":
            return
        if state != "upgrade_required":
            raise HubError("RECOVERY_REQUIRED", "数据集已变化，请重新预检")
        Database(paths).initialize(backup_v4=True)
        if check_start(paths) != "ready":
            raise HubError("RECOVERY_REQUIRED", "升级后主库未就绪")


def register_module(paths):
    """独立模块首次落盘前登记空安装。旧资料没有身份时仍由迁移入口识别。"""
    from .db import Database, file_lock

    root = paths.user_root
    if read_layout(root) is not None or preflight(paths)["state"] != "empty":
        return
    db = Database(paths)
    db.directory.mkdir(parents=True, exist_ok=True)
    with file_lock(db.lock):
        if (any(p != db.lock for p in db.directory.iterdir()) or _has_entries(root, "views")
                or data_path(root, "integrations/platforms.json").exists()):
            return
        create_layout(root, has_main=False)
