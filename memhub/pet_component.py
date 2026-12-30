"""桌宠 API 1 运行时校验。发行白名单独立保存在 tools/release_check.py。"""
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import threading

from . import config, version
from .local_state import unique_keys


MAX_FILE = 16 * 1024**2
MAX_TOTAL = 256 * 1024**2
MAX_FILES = 4096
MAX_MANIFEST = 2 * 1024**2
PROVIDERS = ("codex_cli", "agy_cli", "workbuddy_cli", "qoder_cn_cli")
STAGE = ("web_player.js", "web_stage.js", "web_stage.css", "web_dialogue.js", "web_crosspet.js")
REQUIRED = {"addons/pet/" + name for name in (
    "__init__.py", "version.py", "cli.py", "web_api.py", "protocol.py", "packs.py", "daemon.py", "desktop/manager.py",
    "animation_spec.json", "animation_spec.py", "provider_runner.py", "providers/_common.py", *STAGE,
    *(f"providers/{name}.py" for name in PROVIDERS))}


def read(path, limit=4096, *, identity=None):
    with config.checked_path(path).open("rb") as stream:
        raw = stream.read(limit + 1)
        if identity is not None:
            info = os.fstat(stream.fileno())
            identity.extend((info.st_dev, info.st_ino, info.st_mtime_ns, sha256(raw).digest()))
    if len(raw) > limit:
        raise ValueError
    value = json.loads(raw, object_pairs_hook=unique_keys)
    if not isinstance(value, dict):
        raise ValueError
    return value


def pointer(path, identity=None):
    from .updates import _version
    try:
        value = read(path, identity=identity)
    except FileNotFoundError:
        return None
    if not _version(value.get("active")):
        raise ValueError
    return value


def verification(source, digest):
    return dict(integrity_sha256=True, package_sha256=digest, source=source, authenticode_signed=False,
                notice="已完成 SHA-256 完整性校验（未进行数字签名）")


def incompatibility(doc, tag):
    from .updates import _version
    current = _version(version.VERSION)
    api, low, high = doc["api_version"], _version(doc["core_min"]), _version(doc["core_max"])
    if not _version(tag) or type(api) is not int or api < 1 or not low or low > high:
        raise ValueError
    if current < low:
        return "core_too_old"
    if current > high:
        return "core_too_new"
    if api != config.PET_API_VERSION:
        return "api_mismatch"
    return None


def compatible(doc, tag, details=None):
    reason = incompatibility(doc, tag)
    if details is not None:
        details.update(component_version=tag, api_version=doc["api_version"], core_compatible=reason is None,
                       incompatibility_reason=reason)
    return reason is None


def builtin_compatible(root, details):
    """按实际源码根读取常量，避免模块缓存掩盖版本文件缺失或变更。"""
    import ast
    path = config.checked_path(root / "addons/pet/version.py")
    with path.open("rb") as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError
    fields = {}
    for node in ast.parse(raw.decode("utf-8-sig")).body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if (not isinstance(node, ast.Assign) or len(node.targets) != 1
                or not isinstance(node.targets[0], ast.Name) or node.targets[0].id in fields):
            raise ValueError
        fields[node.targets[0].id] = ast.literal_eval(node.value)
    if fields["RELEASE_PREFIX"] != "pet-" or fields["CHANNEL"] != "stable":
        raise ValueError
    bounds = dict(api_version=fields["API_VERSION"], core_min=fields["CORE_MIN"], core_max=fields["CORE_MAX"])
    return compatible(bounds, fields["VERSION"], details)


def incompatibility_message(reason):
    return {"core_too_old": "需要更高的核心版本，请先更新核心。",
            "core_too_new": "仅适配更早的核心，请选择支持当前核心的桌宠版本。",
            "api_mismatch": "桌宠接口版本不匹配，请选择支持当前接口的桌宠版本。"}[reason]


def validate(doc, tag, details=None):
    from .updates import _program_name
    allowed = compatible(doc, tag, details)
    files = doc["files"]
    if (doc["component"] != "pet" or doc["version"] != tag or doc.get("channel") != "stable"
            or not isinstance(files, dict) or not REQUIRED <= files.keys() or len(files) > MAX_FILES
            or len({name.casefold() for name in files}) != len(files)):
        raise ValueError
    for name, digest in files.items():
        if (not _program_name(name).startswith("addons/pet/") or len(name) > 200
                or re.search(r'[\x00-\x1f<>"|?*]', name)
                or any(Path(p).is_reserved() or p == "__pycache__" for p in PurePosixPath(name).parts)
                or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError
    return allowed


def tree(folder, stamps=None):
    """只遍历已检查的普通目录。清理和验包共用同一条链接边界。"""
    pending = [config.checked_path(folder)]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                path = Path(entry.path)
                directory = stat.S_ISDIR(info.st_mode)
                if not directory:
                    info = path.lstat()
                    if stamps is not None:
                        stamps[path] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not directory and
                        (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
                    raise ValueError
                if directory:
                    pending.append(path)
                yield path, directory, info.st_size


# 进程只加载一个活动组件。暂存校验、验活和新的指针身份均不能复用旧结果。
_cache_lock = threading.Lock()
_verified = None


def invalidate():
    global _verified
    with _cache_lock:
        _verified = None


def check_resource(folder, path, content):
    """验证最终交给 HTTP 层的字节，包括拼接前的舞台播放器。"""
    if folder == config.ROOT:
        return
    from .models import HubError
    with _cache_lock:
        cached = _verified
    if cached and cached[0][0] == folder and path.is_relative_to(folder):
        expected = cached[1].get(path.relative_to(folder).as_posix())
        if expected and sha256(content).hexdigest() == expected:
            return
    invalidate()
    raise HubError("PET_BROKEN", "桌宠资源校验失败，请修复组件。")


def verify(folder, tag, details=None, manifest_hash=None, *, identity=None, resource=False):
    global _verified
    path = config.data_path(folder, "MANIFEST.json")
    with path.open("rb") as stream:
        raw = stream.read(MAX_MANIFEST + 1)
    if len(raw) > MAX_MANIFEST:
        raise ValueError
    digest = sha256(raw).hexdigest()
    if manifest_hash is not None and digest != manifest_hash:
        raise ValueError
    key = (folder, digest, identity, version.VERSION, config.PET_API_VERSION)
    cached = None
    if identity is not None:
        with _cache_lock:
            if _verified and _verified[0] == key:
                cached = _verified
        if cached and resource:
            if details is not None:
                details.update(cached[3])
            return True
    doc = json.loads(raw, object_pairs_hook=unique_keys)
    metadata = {}
    compatible = validate(doc, tag, metadata)
    metadata["manifest_sha256"] = digest
    if details is not None:
        details.update(metadata)
    files = doc["files"]
    directories = {str(parent) for name in files for parent in PurePosixPath(name).parents}
    seen = set()
    total = 0
    stamps = {}
    for path, directory, size in tree(folder, stamps):
        name = path.relative_to(folder).as_posix()
        if directory:
            if name not in directories:
                raise ValueError
        elif name != "MANIFEST.json":
            total += size
            if name not in files or name in REQUIRED and not size or size > MAX_FILE or total > MAX_TOTAL:
                raise ValueError
            if not cached or cached[2].get(path) != stamps[path]:
                if sha256(path.read_bytes()).hexdigest() != files[name]:
                    raise ValueError
            seen.add(name)
    if seen != files.keys():
        raise ValueError
    if compatible and identity is not None:
        with _cache_lock:
            _verified = key, files, stamps, metadata
    return compatible


def probe(base, details=None, *, checking=False, resource=False):
    slot = config.data_path(base, "components", "pet")
    if not slot.exists():
        return "absent", None
    pending = config.data_path(slot, "pending.json")
    identity = []
    if not checking and pending.exists():
        # 提交之前只向普通读者展示旧指针，独立验活子进程读取候选指针。
        old = read(pending, 16384, identity=identity)["old"]
        if old is None:
            return "absent", None
        from .updates import _version
        if not _version(old["active"]):
            raise ValueError
        active = old
    else:
        active = pointer(slot / "active.json", identity)
        if active is None:
            versions = config.data_path(slot, "versions")
            if versions.exists() and any(versions.iterdir()):
                raise ValueError
            return "absent", None
    tag = active["active"]
    folder = config.data_path(slot, "versions", tag)
    if checking:
        invalidate()
    if not verify(folder, tag, details, active.get("manifest_sha256"),
                  identity=tuple(identity), resource=resource):
        return "incompatible", None
    if details is not None:
        source, digest = active.get("source"), active.get("package_sha256")
        if source in ("local_zip", "official_release") and re.fullmatch("[0-9a-f]{64}", digest or ""):
            details["verification"] = verification(source, digest)
    return "installed", folder
