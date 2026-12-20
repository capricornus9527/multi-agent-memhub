"""从 CrossPet 平铺的 PNG/WebP 文件名发现姿态，清单仅供服务端读取。"""
import re
from fnmatch import fnmatchcase

from .animation_spec import shared_spec


_POSE = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")


def reserved_asset(stem):
    return any(fnmatchcase(stem.casefold(), pattern) for pattern in shared_spec()["reserved_assets"])


def pose_files(directory):
    """同时存在两种格式时优先使用 WebP，保留实际文件名的大小写。"""
    for path in sorted(directory.iterdir(), key=lambda p: (p.suffix.lower() != ".webp", p.name)):
        if path.suffix.lower() in (".webp", ".png") and not reserved_asset(path.stem) and _POSE.fullmatch(path.stem):
            yield path


def read_crosspet(directory, character, asset):
    if not isinstance(character, dict):
        raise ValueError("CrossPet 角色清单须为对象")
    poses = {}
    for path in pose_files(directory):
        if path.stem in poses:
            continue
        try:
            asset(path.name)
        except (OSError, RuntimeError, ValueError):
            continue
        poses[path.stem] = path.name
    if not poses:
        return None
    return {"poses": poses}
