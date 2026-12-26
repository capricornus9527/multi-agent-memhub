"""只读发现角色包、校验素材，保留旧式单片段动作的格式。"""

from functools import lru_cache
import json
import mmap
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import struct

from memhub.models import HubError
from memhub.platforms import validate_platform_id

from .animation_spec import effective_contract
from .crosspet_pack import read_crosspet, reserved_asset


ASSET_TYPES = ("gif", "webp", "apng", "webm", "frames", "spritesheet", "image", "svg")
MOTIONS = ("breathe", "type_bounce", "wave", "jump_cheer", "shake", "squash_pop")
ACTIONS = ("idle", "offline", "working", "waiting_input", "done", "error",
           "move", "touch_head", "raised", "supervise")
_PHASES = ("start", "loop", "end")
_FILES = {".gif": "gif", ".webp": "webp", ".apng": "apng", ".png": "image",
          ".svg": "svg", ".webm": "webm"}
_BUILTIN = Path(__file__).resolve().parent / "packs" / "default"
_STUDIO = Path(__file__).resolve().parent / "assets" / "studio"
STUDIO_PARTS = ("day", "night", "desk")


def custom_bg_dir(root):
    return Path(root).resolve() / "data" / "pet" / "custom_bg"


def prepare_bg_dir(root):
    directory = custom_bg_dir(root)
    if directory.resolve() != directory:
        raise ValueError("背景目录不能重定向")
    directory.mkdir(parents=True, exist_ok=True)
    if directory.resolve(strict=True) != directory:
        raise ValueError("背景目录不能重定向")
    return directory


def custom_studio_asset(root, part):
    """按固定名称发现安全的覆盖图。不可用的候选不影响其他图片。"""
    if part not in STUDIO_PARTS:
        raise ValueError("未知工作室素材")
    directory = custom_bg_dir(root)
    try:
        if directory.resolve(strict=True) != directory or not directory.is_dir():
            return None
    except (OSError, RuntimeError):
        return None
    stems = (part,) if part == "desk" else (part, "bg")
    extensions = ("webp", "png") if part == "desk" else ("webp", "png", "jpg", "jpeg")
    for stem in stems:
        for extension in extensions:
            path = directory / f"{stem}.{extension}"
            try:
                info = path.lstat()
                if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and path.resolve(strict=True) == path):
                    return path
            except (OSError, RuntimeError):
                continue
    return None


def resolve_studio_asset(root, part):
    custom = custom_studio_asset(root, part)
    if custom:
        return custom
    path = _STUDIO / f"studio_{part}.webp"
    if path.resolve(strict=True) != path:
        raise ValueError("内置工作室素材不能重定向")
    return path


def _desk_sources(root):
    for base, parts, prefix, extensions in (
            (Path(root).resolve(), ("data", "pet", "custom_bg"), "desk_", ("webp", "png")),
            (_STUDIO.parent.parent, ("assets", "studio"), "studio_desk_", ("webp",))):
        directory = base
        try:
            for part in parts:
                directory = directory / part
                info = directory.lstat()
                if (not stat.S_ISDIR(info.st_mode) or
                        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    break
            else:
                if directory.resolve(strict=True) == directory:
                    yield directory, prefix, extensions
        except (OSError, RuntimeError):
            continue


def _safe_desk(path):
    try:
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                and path.resolve(strict=True) == path)
    except (OSError, RuntimeError):
        return False


def discover_studio_desks(root):
    roles = set()
    for directory, prefix, extensions in _desk_sources(root):
        try:
            for path in directory.iterdir():
                if not path.name.startswith(prefix) or path.suffix[1:] not in extensions:
                    continue
                try:
                    role = validate_platform_id(path.stem[len(prefix):])
                except HubError:
                    continue
                if _safe_desk(path):
                    roles.add(role)
        except OSError:
            continue
    return sorted(roles)


def resolve_studio_desk(root, role_id):
    try:
        validate_platform_id(role_id)
    except HubError as exc:
        raise ValueError("无效角色 ID") from exc
    for directory, prefix, extensions in _desk_sources(root):
        for extension in extensions:
            path = directory / f"{prefix}{role_id}.{extension}"
            if _safe_desk(path):
                return path
    raise FileNotFoundError(role_id)


def _component(value):
    if (not isinstance(value, str) or not value or value in (".", "..")
            or value.endswith((" ", ".")) or PureWindowsPath(value).is_reserved()
            or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in value)):
        raise ValueError("素材路径含无效片段")
    return value


def _pack_base(root, source):
    if source == "builtin":
        base = _BUILTIN
    elif source == "custom":
        base = Path(root).resolve() / "data" / "pet" / "custom_packs"
    else:
        raise ValueError("未知角色包来源")
    if base.resolve() != base:
        raise ValueError("图库不能重定向")
    return base


def _pack_path(root, source, pack_id, rel_path):
    base = _pack_base(root, source) / _component(pack_id)
    if not isinstance(rel_path, str):
        raise ValueError("素材路径须为文本")
    parts = [_component(part) for part in rel_path.replace("\\", "/").split("/")]
    path = base.joinpath(*parts)
    if path.resolve() != path:
        raise ValueError("角色包路径不能重定向")
    return path


def resolve_asset_path(root, source, pack_id, rel_path):
    """仅放行角色播放器支持的图像和视频。"""
    path = _pack_path(root, source, pack_id, rel_path)
    if path.suffix.lower() not in _FILES:
        raise ValueError("不支持此素材类型")
    return path


def _gif_duration(data):
    # 跳过调色板与压缩像素子块，只读取每幅图之前的 Graphic Control Extension。
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        return 0
    packed = data[10]
    pos = 13 + (3 * (2 << (packed & 7)) if packed & 128 else 0)
    total, delay = 0, 100
    while pos < len(data):
        marker = data[pos]
        pos += 1
        if marker == 0x3B:
            return total
        if marker == 0x21:
            label = data[pos]
            pos += 1
            if label == 0xF9 and data[pos] == 4:
                delay = struct.unpack_from("<H", data, pos + 2)[0] * 10
                if delay <= 10:
                    delay = 100
        elif marker == 0x2C:
            packed = data[pos + 8]
            pos += 10 + (3 * (2 << (packed & 7)) if packed & 128 else 0)
            total += delay
            delay = 100
        else:
            return 0
        while data[pos]:
            pos += 1 + data[pos]
        pos += 1
    return 0


@lru_cache(maxsize=256)
def _animation_duration(path, size, mtime_ns):
    """读取一轮的图片时长。缓存键随素材变更，无需解码帧像素。"""
    if not size:
        return 0
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_nlink != 1 or info.st_size != size or info.st_mtime_ns != mtime_ns:
            return 0
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            try:
                if data[:3] == b"GIF":
                    return _gif_duration(data)
                total = 0
                if data[:8] == b"\x89PNG\r\n\x1a\n":
                    pos = 8
                    while pos + 12 <= size:
                        length = struct.unpack_from(">I", data, pos)[0]
                        if pos + 12 + length > size:
                            return 0
                        if data[pos + 4:pos + 8] == b"fcTL" and length == 26:
                            numer, denom = struct.unpack_from(">HH", data, pos + 28)
                            total += 1000 * numer / (denom or 100)
                        pos += length + 12
                elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                    pos = 12
                    while pos + 8 <= size:
                        length = struct.unpack_from("<I", data, pos + 4)[0]
                        if pos + 8 + length > size:
                            return 0
                        if data[pos:pos + 4] == b"ANMF" and length >= 16:
                            total += int.from_bytes(data[pos + 20:pos + 23], "little")
                        pos += 8 + length + (length % 2)
                return round(total)
            except (IndexError, struct.error):
                return 0


def _duration(value):
    if type(value) is not int or not 1 <= value <= 2**31 - 1:
        raise ValueError("播放时长须为正整数毫秒")
    return value


def _read_clip(state, asset):
    if isinstance(state, list):
        state = {"type": "frames", "frames": state}
    if isinstance(state, str):
        state = {"type": _FILES.get(Path(state).suffix.lower()), "path": state}
    if not isinstance(state, dict):
        raise ValueError("未知素材类型")
    kind = state.get("type", "frames" if "frames" in state else None)
    if kind not in ASSET_TYPES:
        raise ValueError("未知素材类型")
    result = {"type": kind}

    def validated(rel):
        if not isinstance(rel, str):
            raise ValueError("素材路径须为文本")
        path, _ = asset(rel)
        file_type = _FILES.get(path.suffix.lower())
        if file_type is None:
            raise ValueError("动作素材须为图像或视频")
        if (kind == "webm") != (file_type == "webm"):
            raise ValueError("视频须单独声明为 webm 片段")
        if kind == "apng" and path.suffix.lower() == ".png":
            return rel
        if kind in ("gif", "webp", "apng", "svg") and file_type != kind:
            raise ValueError("素材类型与扩展名不符")
        return rel

    if kind == "frames":
        frames = state.get("frames")
        if not isinstance(frames, list) or not frames:
            raise ValueError("逐帧素材须提供有序帧列表")
        result["frames"] = []
        for frame in frames:
            if isinstance(frame, dict):
                entry = {"path": validated(frame.get("path"))}
                if "duration_ms" in frame:
                    entry["duration_ms"] = _duration(frame["duration_ms"])
                result["frames"].append(entry)
            else:
                result["frames"].append(validated(frame))
    else:
        result["path"] = validated(state.get("path"))
    if "duration_ms" in state:
        result["duration_ms"] = _duration(state["duration_ms"])
    elif kind in ("gif", "apng", "webp"):
        path, info = asset(result["path"])
        duration = _animation_duration(path, info.st_size, info.st_mtime_ns)
        if duration:
            result["duration_ms"] = duration
    if kind == "spritesheet":
        for field in ("frame_width", "frame_height", "frame_count"):
            value = state.get(field)
            if type(value) is not int or value <= 0:
                raise ValueError("精灵图帧参数须为正整数")
            result[field] = value
        if "frame_offset" in state:
            offset = state["frame_offset"]
            if type(offset) is not int or offset < 0:
                raise ValueError("精灵图起始帧须为非负整数")
            result["frame_offset"] = offset
    if kind in ("frames", "spritesheet"):
        fps = state.get("fps", 10)
        if type(fps) not in (int, float) or not 0 < fps <= 240:
            raise ValueError("帧率须在 (0, 240] 内")
        result["fps"] = fps
    if "motion" in state:
        if state["motion"] not in MOTIONS:
            raise ValueError("未知程序化动作")
        result["motion"] = state["motion"]
    return result


def _read_action(state, asset):
    if isinstance(state, dict) and any(phase in state for phase in _PHASES):
        if "loop" not in state or state.keys() - set(_PHASES):
            raise ValueError("三段动作须包含 loop，可另含 start 和 end")
        return {p: _read_clip(state[p], asset) for p in _PHASES if p in state}
    return _read_clip(state, asset)


def _natural_key(path):
    name = path.name.casefold()
    return [int(part) if i % 2 else part for i, part in enumerate(re.split(r"([0-9]+)", name))], name


def _frame_sequence(directory, pack, asset):
    frames = []
    if directory.resolve() != directory or not directory.is_dir():
        return None
    for path in sorted(directory.iterdir(), key=_natural_key):
        if path.suffix.lower() not in (".png", ".webp") or not path.is_file():
            continue
        # frame_02 只是序号；02_120 和 frame_120ms 才携带时长。
        delay = re.search(r"(?<=[0-9])_([0-9]+)$|_([0-9]+)ms$", path.stem, re.I)
        frames.append({"path": path.relative_to(pack).as_posix(),
                       "duration_ms": int(delay[1] or delay[2]) if delay else 100})
    return _read_clip(frames, asset) if frames else None


def _infer(directory, asset, *, crosspet=False):
    states, singles = {}, {}
    for path in sorted(directory.iterdir(), key=_natural_key):
        if path.name.lower() in ("desk.webp", "desk.png"):
            continue
        if path.resolve() != path:
            continue
        if path.is_dir() and re.fullmatch("[a-z][a-z0-9_]*", path.name, re.I):
            phases = {}
            for phase in _PHASES:
                sequence = _frame_sequence(path / phase, directory, asset)
                if sequence:
                    phases[phase] = sequence
            if "loop" not in phases:
                sequence = _frame_sequence(path, directory, asset)
                if sequence:
                    phases["loop"] = sequence
            if "loop" in phases:
                states[path.name.casefold()] = phases
        elif path.suffix.lower() in _FILES and not (crosspet and reserved_asset(path.stem)):
            try:
                singles.setdefault(path.stem.casefold(), _read_clip(path.name, asset))
            except (OSError, RuntimeError, ValueError):
                continue
    for key in (*ACTIONS, "default"):
        if key in singles:
            states.setdefault(key, singles[key])
    if singles and not ("idle" in states or "default" in states):
        states["idle"] = singles.get("avatar") or next(iter(singles.values()))
    return states


def _json_file(path):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("清单须为包内独立文件")
    with path.open("r", encoding="utf-8-sig") as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_nlink != 1 or not os.path.samestat(opened, before):
            raise ValueError("清单读取期间发生变化")
        return json.load(stream)


def _load(root, source, directory):
    key = directory.name

    @lru_cache(maxsize=None)
    def asset(rel):
        # 一个图集可被多个动作复用。每次发现都重新校验，本轮内复用同一路径的结果。
        path = resolve_asset_path(root, source, key, rel)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("素材须为包内独立文件")
        return path, info

    manifest = _pack_path(root, source, key, "pack.json")
    has_manifest = manifest.is_file()
    if not has_manifest and (source != "custom" or manifest.exists()):
        return None
    data = _json_file(manifest) if has_manifest else {}
    if not isinstance(data, dict) or data.get("id", key) != key:
        raise ValueError("角色包 id 与目录不符")
    name = data.get("name", key)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("角色包名称无效")
    result = dict(id=key, name=name, source=source, mode="vpet")
    for filename in (data.get("desk"), "desk.webp", "desk.png"):
        if not isinstance(filename, str) or not filename.lower().endswith((".webp", ".png")):
            continue
        try:
            _, info = asset(_component(filename))
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        result["desk"] = filename
        break
    character = None
    try:
        character = _json_file(_pack_path(root, source, key, "character.json"))
        crosspet = read_crosspet(directory, character, asset)
    except (OSError, RuntimeError, ValueError):
        crosspet = None
    if crosspet:
        # 平铺图片会被 CrossPet 自动识别为姿态，桌图不能参与动作或预览。
        poses = crosspet["poses"]
        poses.pop("desk", None)
        if "desk" in result:
            poses.pop(Path(result["desk"]).stem.lower(), None)
        if not poses:
            crosspet = None
    if crosspet:
        # 原生导入保留 character.json；MemoBridge 出版包也可在 pack.json 的 crosspet 段覆写。
        declaration = {}
        for manifest_data in (character, data):
            declaration.update({k: manifest_data[k] for k in ("animation_spec_version", "animations",
                                "action_map", "fallbacks") if k in manifest_data})
            nested = manifest_data.get("crosspet", {})
            if not isinstance(nested, dict):
                raise ValueError("crosspet 声明须为对象")
            declaration.update(nested)
        crosspet.update(effective_contract(poses, declaration))
        preview = data.get("preview")
        if preview not in poses.values():
            preview = poses.get("idle") or poses.get("avatar") or next(iter(poses.values()))
        result.update(mode="crosspet", crosspet=crosspet, preview=preview)
        if "name" not in data and isinstance(character.get("name"), str) and character["name"].strip():
            result["name"] = character["name"].strip()[:80]
    if "states" in data:
        try:
            if not isinstance(data["states"], dict):
                raise ValueError("角色包状态定义无效")
            states = {status: _read_action(spec, asset) for status, spec in data["states"].items()
                      if re.fullmatch("[a-z][a-z0-9_]*", status)}
        except (OSError, RuntimeError, ValueError):
            if not crosspet:
                raise
            states = {}
    elif crosspet:
        states = {}  # 旧播放器直接沿用下方的预览回退，无需为每张姿态图推断动画。
    elif not has_manifest:
        states = _infer(directory, asset, crosspet=isinstance(character, dict))
    else:
        return None
    if not states and result.get("preview"):
        states = {"idle": _read_clip(result["preview"], asset)}
    if not states:
        return None
    fallback = states.get("idle") or states.get("default") or next(iter(states.values()))
    for status in ACTIONS:
        states.setdefault(status, fallback)
    result["states"] = states
    return result


def discover_packs(root):
    """按 id 返回可用包。用户包优先；缺失清单时仅在内存中推断。"""
    packs = {}
    for source in ("builtin", "custom"):
        try:
            directories = sorted(_pack_base(root, source).iterdir())
        except (OSError, RuntimeError, ValueError):
            continue
        for directory in directories:
            try:
                if directory.is_dir():
                    pack = _load(root, source, directory)
                    if pack:
                        packs[pack["id"]] = pack
            except (OSError, RuntimeError, ValueError):
                # 单个损坏或正被替换的用户包不影响其余角色。
                continue
    return packs
