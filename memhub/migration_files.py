"""停写窗口中的本机文件。活库交给 migration_db，既不访问外部资料也不启动组件。"""
from contextlib import contextmanager, ExitStack
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import uuid
import _winapi

from . import platforms
from .catalog import open_file, verified_info
from .config import Runtime, checked_path, data_path, overlaps
from .coordination import LEGACY_LOCKS
from .local_state import LocalState, unique_keys
from .migration_snippets import LEGACY_SNIPPETS, inspect_snippet
from .models import HubError, is_uuid4
from .prompts import parse_baseline, skill_digest
from .scope import project_path_key


_DATABASES = {f"data/{name}.sqlite3{suffix}" for name in ("hub", "roundtable", "catalog")
              for suffix in ("", "-wal", "-shm", "-journal")}
_TRANSIENT = {
    *LEGACY_LOCKS, "data/installation.json",
    "integrations/generated/.generate.lock", "data/session_grants.json", "data/session_token.json",
    "data/pet/enabled", "data/pet/state.json", "data/pet/daemon.pid", "data/pet/desktop.pid",
}
_CONFIGS = {"data/local_state.json", "data/ui_prefs.json", "integrations/platforms.json",
            "data/governance/baseline.json", "data/pet/config.json"}
_MANAGED = ("views/", "data/backups/", "data/governance/ancestors/", "data/drift_seen/",
            "data/pet/custom_packs/", "data/roundtable/", "data/sessions/")


def _fail(message):
    raise HubError("MIGRATION_FAILED", message)


def _skip(name):
    return (name in _DATABASES or name in _TRANSIENT
            or name.startswith(("data/rt_mcp_hb/", "data/pet/events/", "data/session_grants/")))


@contextmanager
def _pin(folder):
    # 与规则治理相同，打开目录本身且不共享删除权限，防止扫描或复制时换成联接。
    checked_path(folder)
    handle = _winapi.CreateFile(str(folder), 1, 0x1 | 0x2, 0, _winapi.OPEN_EXISTING,
                                0x02000000 | 0x00200000, 0)
    try:
        if not checked_path(folder).is_dir():
            _fail("迁移文件的上级路径必须是目录")
        yield
    finally:
        _winapi.CloseHandle(handle)


def _walk(root, folder):
    with _pin(folder):
        for path in sorted(folder.iterdir()):
            name = path.relative_to(root).as_posix()
            if checked_path(path).is_dir():
                if name.casefold() in _CONFIGS | _DATABASES:
                    _fail(f"{name} 应为文件")
                yield from _walk(root, path)
            else:
                yield name, path


def _digest(path):
    info = path.lstat()
    with open_file(path) as f:
        verified_info(f, info)
        return dict(size=info.st_size, sha256=file_digest(f, "sha256").hexdigest())


def _validate_state(root, generated_for):
    state = LocalState(root).read_readonly()
    external = list(state["host_roots"].values()) + state["scan_roots"]
    external += [s["path"] for s in state["catalog_sources"] if s.get("path")]
    if state["cloud_dir"] is not None:
        external.append(state["cloud_dir"])
    # 只做词法核对。离线的外部目录依然可以迁移，不能在此解析链接或探测其内容。
    protected = (root, generated_for.user_root) if generated_for else (root,)
    for raw in external:
        path = Path(project_path_key(raw))
        if (any(path.is_relative_to(p) for p in protected)
                or (raw == state["cloud_dir"] and any(p.is_relative_to(path) for p in protected))):
            _fail("资料来源、宿主或云盘路径需要重新核对，不能指向迁移根内部")
    if state["base_snapshot_id"] is not None and not is_uuid4(state["base_snapshot_id"]):
        _fail("本机快照标识无效")
    seq, digest = state["synced_change_seq"], state["synced_platforms_hash"]
    if (seq is not None and (type(seq) is not int or seq < 0)
            or digest is not None and (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest))):
        _fail("本机同步水位无效")


def _validate_governance(raw, files):
    assets = parse_baseline(raw.decode("utf-8"))["assets"]
    for key, entry in assets.items():
        expected = entry["aligned_sha256"]
        if key.startswith("skills/"):
            # Skill 的对齐摘要覆盖整个文件清单，祖先只存共享的 SKILL.md 正文。
            hashes = entry.get("file_hashes")
            if (not isinstance(hashes, dict) or "skill.md" not in hashes
                    or not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in hashes.values())
                    or skill_digest(hashes) != expected):
                _fail("Skill 基线缺少可验证的文件摘要或清单已损坏，请先核对旧基线")
            expected = hashes["skill.md"]
        ancestor = "data/governance/" + entry["ancestor_file"]
        if files.get(ancestor, {}).get("sha256") != expected:
            _fail("治理基线缺少祖先文件或祖先内容与摘要不符")


def _validate(root, files, generated_for):
    # 登记表已由 platforms._read 核验，保持片段比较和预检使用同一份登记信息。
    for name in files.keys() & _CONFIGS - {"integrations/platforms.json"}:
        path = data_path(root, name)
        try:
            if name == "data/local_state.json":
                _validate_state(root, generated_for)
            elif name == "data/governance/baseline.json":
                _validate_governance(path.read_bytes(), files)
            else:
                data = json.loads(path.read_text("utf-8"), object_pairs_hook=unique_keys)
                if name == "data/ui_prefs.json":
                    from .web import _validate_ui_prefs
                    _validate_ui_prefs(data)
                elif not isinstance(data, dict):
                    _fail("桌宠配置应为对象")
        except (ValueError, TypeError, RecursionError, HubError) as exc:
            if isinstance(exc, HubError) and exc.code == "MIGRATION_FAILED":
                raise
            _fail(f"{name} 格式错误，已保留原文件")


def inspect_files(root: Path, *, generated_for: Runtime | None = None) -> dict:
    """仅枚举三棵本机目录。未知文件呈报并保留，文件清单不含正文。"""
    files, unknown, skipped, snippets = {}, [], [], []
    generated = {}
    try:
        root = checked_path(root)
        if root.exists() and not root.is_dir():
            _fail("迁移根必须是目录")
        items = platforms._read(root)
        if generated_for and root == generated_for.install_root:
            # 只跳过能按本次目标用户、平台登记及实际导出格式逐字节重建的片段。
            for item in items.values():
                filename, content, encoding = platforms.render_snippet(item, root=generated_for)
                generated["integrations/generated/" + filename] = content, encoding
        for top in ("data", "views", "integrations"):
            folder = data_path(root, top)
            if not folder.exists():
                continue
            for name, path in _walk(root, folder):
                key = name.casefold()
                if _skip(key) or name in generated and platforms._matches(path, *generated[name]):
                    skipped.append(name)
                    continue
                files[name] = _digest(path)
                if key in LEGACY_SNIPPETS:
                    item = items[LEGACY_SNIPPETS[key]]
                    snippets.append(inspect_snippet(path, name, item, root, generated_for))
                elif (key not in _CONFIGS and key != "data/pending_push.zip" and not key.startswith(_MANAGED)
                      and not key.endswith(".bak")):
                    unknown.append(name)
        normalized = {name.casefold(): metadata for name, metadata in files.items()}
        if len(normalized) != len(files):
            _fail("用户文件名大小写冲突")
        _validate(root, normalized, generated_for)
        blocked = [s["path"] for s in snippets if s["status"] != "compatible"]
        return dict(files=files, unknown=unknown, skipped=skipped, snippets=snippets, blocking_snippets=blocked,
                    bytes=sum(item["size"] for item in files.values()))
    except (OSError, RecursionError) as exc:
        raise HubError("MIGRATION_FAILED", "无法完整核对本机文件，原目录未改动") from exc


def _copy_one(source, target, name, expected):
    src, dst = data_path(source, name), data_path(target, name)
    with ExitStack() as pins:
        original, folder = source, target
        for part in dst.relative_to(target).parts[:-1]:
            original = data_path(original, part)
            pins.enter_context(_pin(original))
            folder = data_path(folder, part)
            folder.mkdir(exist_ok=True)
            pins.enter_context(_pin(folder))
        temp = folder / f".{uuid.uuid4().hex}.tmp"
        info = src.lstat()
        with open_file(src) as f:
            verified_info(f, info)
            out = temp.open("xb")
            try:
                with out:
                    for block in iter(lambda: f.read(1024 * 1024), b""):
                        out.write(block)
                    out.flush()
                    os.fsync(out.fileno())
                if _digest(temp) != expected:
                    raise HubError("MIGRATION_CHANGED", f"文件 {name} 与预检摘要不符")
                os.utime(temp, ns=(info.st_atime_ns, info.st_mtime_ns))
                temp.rename(dst)  # Windows 上若已出现目标文件，绝不替换。
            finally:
                temp.unlink(missing_ok=True)


def copy_files(source: Path, stage: Runtime, expected: dict, *, generated_for: Runtime | None = None) -> None:
    """调用方持有迁移独占与原有锁。只向未启用的暂存区新增已核对文件。"""
    target = stage.user_root
    if stage.isolated and not (source.is_relative_to(stage.sandbox) and target.is_relative_to(stage.sandbox)):
        _fail("文件迁移不能跨越隔离夹具")
    if overlaps(source, target) or overlaps(stage.install_root, target):
        _fail("迁移暂存区必须独立")
    try:
        current = inspect_files(source, generated_for=generated_for)["files"]
        if current != expected["files"]:
            raise HubError("MIGRATION_CHANGED", "源文件与预检不符，请重新核验")
        seen = inspect_files(target)
        existing = seen["files"]
        if (any(current.get(k) != v for k, v in existing.items())
                or any(k.casefold() not in _DATABASES and not k.endswith(".lock") for k in seen["skipped"])):
            _fail("暂存区已有其他文件，禁止合并或覆盖")
        checked_path(target).mkdir(parents=True, exist_ok=True)
        with _pin(source), _pin(target):
            for name, item in current.items():
                if name not in existing:
                    _copy_one(source, target, name, item)
        if inspect_files(target)["files"] != current:
            _fail("迁移暂存区文件清单与预检不符")
    except OSError as exc:
        raise HubError("MIGRATION_FAILED", "本机文件未能完整复制，请核对暂存区") from exc
