"""只读识别数据集。首次创建在主库写锁中完成标记。"""
import json
import os
from pathlib import Path
import uuid

from .config import DESKTOP_NAMES, data_path, desktop_root, overlaps
from .coordination import check_schema, journal, key, save_state, schema_declaration
from .models import HubError, compact, invalid, is_uuid4

LAYOUT = 1


def semantic_status(paths, *, fault=None):
    """只在显式诊断时读取本地清单。A6 不加载 worker，也不以元数据代替文件校验。"""
    def fallback(reason):
        return dict(route="A", available=False, reason=reason)

    if fault is not None:
        reasons = ("model_checksum", "index_missing", "timeout", "worker_crashed",
                   "dimension_mismatch", "source_changed", "authorization_changed")
        return fallback(fault if fault in reasons else "component_error")

    def read(path):
        from .local_state import unique_keys
        with path.open("rb") as f:
            content = f.read(65537)
        if len(content) > 65536:
            raise ValueError
        return json.loads(content, object_pairs_hook=unique_keys)

    try:
        folder = data_path(paths.user_root, "components", "semantic")
        active = read(data_path(folder, "active.json"))
        from .updates import semantic_manifest, _version
        if not isinstance(active, dict) or not _version(active.get("component_version")):
            raise ValueError
        version = active["component_version"]
        manifest = semantic_manifest(read(data_path(folder, "versions", version, "MANIFEST.json")))
        if manifest["component_version"] != version:
            raise ValueError
        return dict(fallback("metadata_only"), component_version=version)
    except FileNotFoundError:
        return fallback("not_installed")
    except (HubError, OSError, ValueError, RecursionError):
        return fallback("invalid_manifest")


def layout_path(root):
    return data_path(root, "data", "installation.json")


def read_layout(root):
    from .local_state import unique_keys

    try:
        data = json.loads(layout_path(root).read_text("utf-8"), object_pairs_hook=unique_keys)
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise HubError("RECOVERY_REQUIRED", "安装状态损坏，请核验恢复点") from exc
    if isinstance(data, dict):
        check_schema(data, legacy_layout=True)
    if (not isinstance(data, dict) or type(data.get("layout")) is not int
            or type(data.get("has_main", True)) is not bool
            or data["layout"] != LAYOUT or not is_uuid4(data.get("dataset"))
            or data.get("phase") != "active"):
        raise HubError("RECOVERY_REQUIRED", "安装状态不兼容或迁移未完成")
    return data


def create_layout(root, *, migration=None, has_main=True):
    path = layout_path(root)
    data = dict(layout=LAYOUT, dataset=str(uuid.uuid4()), phase="active", has_main=has_main,
                **schema_declaration())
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
            or any(data_path(root, "data").glob("hub.sqlite3.v[45].*.bak")) or any(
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


def _check_install(install):
    """直接启动旧版本也要服从稳定入口及其目标版本的独占声明。"""
    import re
    from .local_state import unique_keys

    def read(path):
        if path.stat().st_size > 8 * 1024**2:
            raise ValueError
        doc = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
        if not isinstance(doc, dict):
            raise ValueError
        check_schema(doc)
        return doc

    try:
        manifest = data_path(install, "MANIFEST.json")
        if not manifest.is_file():
            return
        read(manifest)
        base = desktop_root(install)
        if base is None:
            return
        pointer = data_path(base, "active.json")
        if not pointer.exists():  # 稳定入口可能已核验 previous.json 后临时启动回退版本。
            return
        active = read(pointer).get("active")
        if not isinstance(active, str) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", active):
            raise ValueError
        if active != install.name:
            read(data_path(base, "versions", active, "MANIFEST.json"))
    except (OSError, ValueError, RecursionError) as exc:
        raise HubError("RECOVERY_REQUIRED", "安装清单或版本指针不可读，请用匹配的 Setup 修复程序入口") from exc


def preflight(paths):
    from .db import Database, SCHEMA_VERSION
    from .local_state import LocalState

    root = paths.user_root
    _check_install(paths.install_root)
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
        with db.inspect_schema() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                check_schema({"schema_version": version})
            if version in (4, 5):
                from .migration_db import _main
                _main(conn, version)
                state = "upgrade_required"
            elif version != SCHEMA_VERSION or conn.execute(
                    "SELECT count(*) FROM sqlite_schema WHERE name IN ('memory','memory_change') AND type='table'"
            ).fetchone()[0] != 2:
                raise HubError("RECOVERY_REQUIRED", "数据库版本或结构不受支持，请预检升级")
            elif layout.get("schema_version") != SCHEMA_VERSION:
                # 数据事务可能已提交而布局尚未发布。重试只补布局，不重建恢复点。
                state = "upgrade_required"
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
        report = preflight(paths)
        state = report["state"]
        if state == "ready":
            return
        if state != "upgrade_required":
            raise HubError("RECOVERY_REQUIRED", "数据集已变化，请重新预检")
        version = report["database_version"]
        layout = read_layout(paths.user_root)
        if version in (4, 5):
            Database(paths).initialize(backup_v4=version == 4, backup_v5=version == 5)
        save_state(layout_path(paths.user_root), dict(layout, **schema_declaration()))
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
