"""同机旧安装迁出。原件始终保留，启用回执是唯一开放业务写入的决定。"""
from dataclasses import replace
import hashlib
import json
import os
import shutil
import uuid

from . import platforms
from .config import checked_path, data_path, overlaps
from .coordination import control, journal, journal_path, key, legacy_locks, read_state, save_state
from .installation import create_layout, partial_main, read_layout
from .migration_db import copy_databases, inspect_databases
from .migration_files import copy_files, inspect_files
from .models import HubError, fault, is_uuid4


def _require(condition, message, code="RECOVERY_REQUIRED"):
    if not condition:
        raise HubError(code, message)


def _digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _snapshot(root, *, generated_for=None):
    db = inspect_databases(root, allow_missing_main=True)
    files = inspect_files(root, generated_for=generated_for)
    if "hub.sqlite3" not in db:
        from .local_state import LocalState
        state = LocalState(root).read_readonly()
        _require(all(state.get(k) is None for k in ("base_snapshot_id", "synced_change_seq", "last_push")),
                 "缺少主库但存在快照同步记录，请先从原机或完整快照恢复", "MIGRATION_FAILED")
        layout = read_layout(root)
        _require(not partial_main(root) and not (layout and layout.get("has_main", True)),
                 "主库缺失但仍留有恢复资料，须先核对", "MIGRATION_FAILED")
        _require(db or any(f in files["files"] for f in ("data/local_state.json", "data/ui_prefs.json",
                        "integrations/platforms.json", "data/governance/baseline.json", "data/pet/config.json")),
                 "未发现可确认归属的旧资料", "MIGRATION_FAILED")
    return db, files, _digest([db, files["files"]])


def _empty(path):
    checked_path(path)
    return not path.exists() or path.is_dir() and not any(path.iterdir())


def _capacity(target, db, files, source):
    size = sum((source / "data" / name).stat().st_size for name in db)
    # 同卷暂存、旧版升级副本和 SQLite 工作空间。不把可能释放的旧文件算作可用空间。
    required = files["bytes"] + size * 3 + 1024 * 1024
    parent = next(p for p in target.parents if p.exists())
    _require(os.access(parent, os.W_OK), "目标父目录不可写", "MIGRATION_FAILED")
    _require(shutil.disk_usage(parent).free >= required, "目标卷可用空间不足", "NO_SPACE")
    return required


def _stage(paths, row):
    batch = row.get("batch")
    _require(is_uuid4(batch), "迁移批次标识无效")
    stage = paths.user_root.with_name(".memhub-stage-" + batch)
    _require(not overlaps(stage, paths.install_root) and not overlaps(stage, paths.user_root),
             "暂存区与活动目录重叠")
    return replace(paths, user_root=checked_path(stage))


def _save(paths, row, phase):
    row["phase"] = phase
    save_state(journal_path(paths), row)
    fault("migration_" + phase)


def _verify(root, row):
    _require(all(p.name in ("data", "views", "integrations") and checked_path(p).is_dir()
                 for p in checked_path(root).iterdir()), "待启用目录出现清单外项目，禁止覆盖或移动")
    layout = read_layout(root)
    _require(layout and layout.get("dataset") == row["dataset"] and layout.get("batch") == row["batch"]
             and layout.get("migrated_from") == row["source"], "待启用数据集身份不符")
    _require(_snapshot(root)[2] == row["verified"], "待启用副本已变化，保留现场，禁止覆盖")


def _activate(paths, row, owner, source):
    from .cloud import Cloud
    from .launcher import shortcut_plan
    from .service import Service

    _verify(paths.user_root, row)
    # 仅生成本程序片段和启动预览。原快捷方式、计划任务和外部宿主配置不自动改写。
    def remember(name, proof):
        row.setdefault("generated", {})[name] = proof
        save_state(journal_path(paths), row)

    outputs = platforms.generate_configs(paths, all_platforms=True, on_create=remember)["files"]
    launcher = shortcut_plan(paths)
    task = Cloud(Service(paths, initialize=False)).schedule(dry_run=True)
    for command in (launcher["arguments"], task["command"][task["command"].index("/TR") + 1]):
        _require(str(paths.user_root) in command, "启动预览指向不同用户目录")
    fault("migration_before_active")
    _verify(paths.user_root, row)
    _require(_snapshot(source, generated_for=paths)[2] == row["original"],
             "旧资料在启用前发生变化", "MIGRATION_CHANGED")
    _require(read_state(owner) == _claim(row), "迁出所有权异常")
    _save(paths, row, "active")
    return dict(state="active", batch=row["batch"], files=outputs, launcher=launcher, schedule=task,
                instructions="核对并重新生成旧快捷方式、宿主片段及自动任务。原资料已保留。")


def _claim(row):
    return {k: row[k] for k in ("source", "target", "batch", "original")}


def _resume(paths, row, owner, db, files, rollback, source):
    target = paths.user_root
    stage = _stage(paths, row)
    folder = stage.user_root
    if rollback:
        if row["phase"] in ("installed", "verified") and target.exists() and not _empty(target):
            _require(not folder.exists(), "存在两份非空数据，禁止回退覆盖")
            _verify(target, row)
            platforms.rollback_generated(paths, row["batch"], row.get("generated", {}))
            target.rename(folder)
        _require(_empty(target), "目标已有其他数据，禁止自动回退")
        _save(paths, row, "rolled_back")
        if read_state(owner) == _claim(row):
            owner.unlink()
        return dict(state="rolled_back", batch=row["batch"], preserved=str(folder))
    if row["phase"] == "copying":
        _require(_empty(target), "目标不为空，不能继续迁出")
        _capacity(target, db, files, source)
        if not _empty(folder):
            # 可能在创建任一库或写文件中途退出。隔离半成品，不把它当作可读用户根。
            retained = folder.with_name(folder.name + ".partial-" + uuid.uuid4().hex)
            folder.rename(retained)
            row.setdefault("partial", []).append(retained.name)
            save_state(journal_path(paths), row)
        folder.mkdir(parents=True, exist_ok=True)
        upgraded = copy_databases(source, stage, db, allow_missing_main=True)
        fault("migration_databases")
        copy_files(source, stage, files, generated_for=paths)
        fault("migration_files")
        layout = create_layout(folder, migration=row, has_main="hub.sqlite3" in upgraded)
        row.update(dataset=layout["dataset"], verified=_digest([upgraded, files["files"]]))
        _verify(folder, row)
        _save(paths, row, "verified")
    if row["phase"] == "verified":
        if folder.exists():
            _verify(folder, row)
            _require(_snapshot(source, generated_for=paths)[2] == row["original"],
                     "停写期间来源变化", "MIGRATION_CHANGED")
            _require(_empty(target), "目标已有其他数据，禁止覆盖")
            if target.exists():
                target.rmdir()  # 只允许仍为空的已核验目录。若有并发创建，系统拒绝。
            folder.rename(target)
            fault("migration_renamed")
        _verify(target, row)
        _save(paths, row, "installed")
    _require(row["phase"] == "installed", "无法判定上次切换状态")
    return _activate(paths, row, owner, source)


def migrate(paths, *, source=None, apply=False, rollback=False, legacy_stopped=False):
    """由 CLI 在协调登记或独占期内调用。目标和来源均来自可信启动信息。"""
    source, target = paths.install_root if source is None else source, paths.user_root
    _require(source.is_relative_to(paths.install_root) and ".." not in source.parts,
             "旧根必须位于当前程序目录内", "INVALID_ARGUMENT")
    checked_path(source)
    checked_path(target)
    _require(not overlaps(source, target), "程序和用户目录不能相互包含")
    row = journal(paths)
    owner = control(paths) / (key(source) + ".source")
    claim = read_state(owner)
    if claim is not None:
        # 回退决定已落盘但释放登记前进程退出。根据同批次回执判定是否仍占用。
        previous = claim.get("target")
        if isinstance(previous, str) and len(previous) == 64 and all(c in "0123456789abcdef" for c in previous):
            state = read_state(control(paths) / (previous + ".json"))
            if state and state.get("phase") == "rolled_back" and all(
                    claim.get(k) == state.get(k) for k in ("source", "target", "batch", "original")):
                claim = None
    if claim is not None:
        _require(claim.get("source") == key(source) and claim.get("target") == key(target)
                 and is_uuid4(claim.get("batch")) and isinstance(claim.get("original"), str),
                 "旧安装已绑定其他迁出目标，或来源登记损坏")
        if row is None or row["phase"] == "rolled_back" and claim["batch"] != row["batch"]:
            # 在登记来源与写入目标日志之间退出。尚未创建暂存区，沿用唯一批次。
            row = dict(claim, phase="copying")
    if row:
        _stage(paths, row)
        _require(row["source"] == key(source), "须从原迁出安装核对批次")
        if row["phase"] == "active":
            _require(not rollback, "已开放写入，必须先保全切换后的增量")
            layout = read_layout(target)
            _require(layout and layout.get("batch") == row["batch"] and layout["dataset"] == row["dataset"]
                     and (not layout.get("has_main", True) or (target / "data/hub.sqlite3").is_file()),
                     "启用的用户数据缺失或不匹配")
            return dict(state="active", batch=row["batch"])
        if row["phase"] == "rolled_back":
            _require(claim is None or claim == _claim(row), "旧安装已有其他迁出批次")
            if rollback:
                return dict(state="rolled_back", batch=row["batch"])
            claim = row = None
    if claim is not None:
        _require(row and claim == _claim(row), "此旧安装已在向另一目录迁出，须先核对原批次")
    if not row:
        _require(not rollback, "没有可回退的批次")
        _require(_empty(target), "目标已存在独立资料，禁止自动合并", "DATA_CONFLICT")
    if not apply and not rollback:
        db, files, _ = _snapshot(source, generated_for=paths)
        required = _capacity(target, db, files, source)
        return dict(state=row["phase"] if row else "blocked" if files["blocking_snippets"] else "ready_to_copy",
                    databases=db, snippets=files["snippets"], blocking_snippets=files["blocking_snippets"],
                    required_bytes=required, preserved=list(files["files"]), unknown=files["unknown"],
                    skipped=files["skipped"], batch=row and row["batch"],
                    old_shortcuts=[p.name for p in source.glob("*.lnk")],
                    instructions="先停旧 CLI、Web、MCP、桌宠和自动任务，确认不会自动重启。")
    _require(legacy_stopped, "请先停止旧版入口及自动重启，确认后使用 --legacy-stopped", "STOP_REQUIRED")
    with legacy_locks(paths, source):
        db, files, digest = _snapshot(source, generated_for=paths)
        if not rollback:
            _require(not files["blocking_snippets"], "旧接入片段存在手改或无法识别的参数，请先预检并核对",
                     "SNIPPET_CONFLICT")
        if not row:
            _capacity(target, db, files, source)
            row = dict(source=key(source), target=key(target), batch=str(uuid.uuid4()),
                       original=digest, phase="copying")
        if not rollback:
            _require(row["original"] == digest, "来源发生变化，不能继续旧批次", "MIGRATION_CHANGED")
        if claim is None:
            save_state(owner, _claim(row))
            fault("migration_claimed")
        if row["phase"] == "copying":
            _save(paths, row, "copying")
        return _resume(paths, row, owner, db, files, rollback, source)
