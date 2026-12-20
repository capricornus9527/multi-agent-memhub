"""把用户本地 CrossPet 角色、姿态与原许可发布到忽略跟踪的数据目录。"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory

from memhub.platforms import validate_platform_id
from memhub.config import runtime

from .crosspet_pack import pose_files
from .protocol import _switch_lock, custom_packs_dir, pet_dir


CHARACTERS = ("gpt", "claude", "gemini", "deepseek", "glm", "qwen", "kimi", "grok", "doubao", "minimax")
DEFAULT_MAP = {"gpt": "gpt", "gemini": "gemini", "deepseek": "deepseek"}


def _direct(path):
    if path.resolve() != path:
        raise ValueError(f"导入路径不能重定向：{path}")
    return path


def _regular(path):
    info = _direct(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"须使用独立的普通文件：{path}")
    return info


def _copy(source, target):
    before = _regular(source)
    with source.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_nlink != 1 or not os.path.samestat(before, opened):
            raise ValueError(f"源文件在导入期间发生变化：{source}")
        with target.open("xb") as output:
            shutil.copyfileobj(stream, output)


def parse_mapping(values):
    mapping = {}
    for group in values:
        for pair in group.split(","):
            source, equal, target = pair.strip().partition("=")
            if not equal or source in mapping:
                raise ValueError("--map 须为不重复的 源ID=目标ID")
            mapping[validate_platform_id(source)] = validate_platform_id(target)
    return mapping


def _stage(source, notice, target, target_id):
    target.mkdir()
    _copy(source / "character.json", target / "character.json")
    _copy(notice, target / "LICENSE.md")
    character = json.loads((target / "character.json").read_text("utf-8-sig"))
    if not isinstance(character, dict):
        raise ValueError(f"{source.name} 的 character.json 须为对象")
    poses = []
    for image in pose_files(source):
        _copy(image, target / image.name)
        poses.append(image.name)
    if not poses:
        raise ValueError(f"{source.name} 缺少可导入的姿态图")
    mini = source / "mini.webp"
    if mini.is_file():
        _copy(mini, target / "mini.webp")
    name = character.get("name")
    preview = next((p for p in poses if Path(p).stem == "idle"), poses[0])
    manifest = dict(id=target_id, name=name.strip()[:80] if isinstance(name, str) and name.strip() else target_id,
                    mode="crosspet", preview=preview)
    (target / "pack.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", "utf-8")


def import_crosspet(root, source_dir, *, characters=None, mapping=None):
    """默认取源目录中存在的十个标准角色，显式选择时要求所有源角色存在。"""
    paths = runtime(root)
    source = _direct(paths.external(Path(source_dir).absolute()))
    library = _direct(source / "characters")
    if source.name == "characters" and not library.is_dir():
        library = source
    notice = library / "LICENSE.md"
    _regular(notice)

    if characters is None:
        characters = [key for key in CHARACTERS if (library / key).is_dir()]
    elif isinstance(characters, str):
        characters = [key.strip() for key in characters.split(",")]
    selected = [validate_platform_id(key) for key in characters]
    if not selected or len(selected) != len(set(selected)):
        raise ValueError("请选择至少一个源角色，角色 ID 不能重复")
    overrides = {validate_platform_id(key): validate_platform_id(value) for key, value in (mapping or {}).items()}
    if overrides.keys() - set(selected):
        raise ValueError("--map 只能映射本次选中的角色")
    targets = {key: overrides.get(key, DEFAULT_MAP.get(key, key)) for key in selected}
    if len(set(targets.values())) != len(targets):
        raise ValueError("多个源角色映射到了同一个目标 ID")

    root = paths.user_root
    directory = pet_dir(root)
    packs = custom_packs_dir(root)
    pending, skipped = {}, []
    for key, target_id in targets.items():
        character = _direct(library / key)
        if not character.is_dir():
            raise ValueError(f"源角色目录不存在：{key}")
        if _direct(packs / target_id).exists():
            skipped.append(target_id)
        else:
            pending[target_id] = character
    if not pending:
        return dict(imported=[], skipped=skipped)

    directory.mkdir(parents=True, exist_ok=True)
    imported = []
    with TemporaryDirectory(prefix=".import-crosspet-", dir=directory) as staging:
        staging = Path(staging)
        for target_id, character in pending.items():
            _stage(character, notice, staging / target_id, target_id)
        with _switch_lock(directory, timeout=2), ExitStack() as rollback:
            _direct(packs).mkdir(exist_ok=True)
            for target_id in pending:
                target = _direct(packs / target_id)
                if target.exists():
                    skipped.append(target_id)
                    continue
                staged = staging / target_id
                staged.rename(target)
                rollback.callback(target.rename, staged)
                imported.append(target_id)
            rollback.pop_all()
    return dict(imported=imported, skipped=skipped)
