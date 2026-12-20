"""将具体模型名映射到角色。自定义键支持精确名及末尾的前缀通配符 *。"""

import re
from typing import NamedTuple

from memhub.models import invalid
from memhub.platforms import validate_platform_id


FAMILIES = {
    "deepseek": ("DeepSeek 娘", "deepseek"),
    "gpt": ("GPT 龙娘", "gpt"),
    "claude": ("Claude 娘", "claude"),
    "gemini": ("Gemini 娘", "gemini"),
    "qwen": ("Qwen 娘", "qwen"),
    "glm": ("GLM 娘", "glm"),
    "kimi": ("Kimi 娘", "kimi"),
    "minimax": ("MiniMax 娘", "minimax"),
    "grok": ("Grok 娘", "grok"),
    "doubao": ("豆包娘", "doubao"),
}
_PREFIXES = {
    "deepseek": "deepseek", "gpt-": "gpt", "o1": "gpt", "o3": "gpt", "o4": "gpt",
    "codex": "gpt", "claude-": "claude", "gemini-": "gemini", "qwen": "qwen",
    "glm": "glm", "kimi": "kimi", "moonshot": "kimi", "minimax": "minimax",
    "grok": "grok", "doubao": "doubao",
}
_MODEL_ID = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9._-]*/)*[A-Za-z0-9][A-Za-z0-9._:@+-]*")


class ModelRoute(NamedTuple):
    model_family: str
    name: str
    pack_id: str | None


def clean_model_name(value):
    """保留模型标识的大小写、命名空间和版本；拒绝控制符、多词正文及截断碰撞。"""
    if not isinstance(value, str) or len(value) > 128:
        return ""
    name = value.strip(" ")
    return name if _MODEL_ID.fullmatch(name) else ""


def _placeholder(name):
    return (name in {"", "auto", "automatic", "router", "default", "unknown"}
            or name.startswith(("auto-", "auto_", "router-", "router_")))


def validate_model_mappings(mappings):
    """值为家族 ID，或含 model_family 及可选 pack_id 的对象。"""
    if not isinstance(mappings, dict) or len(mappings) > 128:
        invalid("模型映射须为最多 128 条的对象")
    seen = set()
    for pattern, target in mappings.items():
        if not isinstance(pattern, str):
            invalid("模型映射键须为模型名或以 * 结尾的前缀")
        key = pattern.removesuffix("*")
        if (not key or clean_model_name(key) != key or pattern.lower() in seen
                or _placeholder(key.rsplit("/", 1)[-1].lower())):
            invalid("模型映射键无效、重复或为自动路由占位名")
        seen.add(pattern.lower())
        if isinstance(target, str):
            validate_platform_id(target)
        elif (isinstance(target, dict) and "model_family" in target
              and not target.keys() - {"model_family", "pack_id"}):
            validate_platform_id(target["model_family"])
            if "pack_id" in target:
                validate_platform_id(target["pack_id"])
        else:
            invalid("模型映射值须为家族 ID 或含 model_family 和可选 pack_id 的对象")


def _custom_target(names, mappings):
    # 精确匹配优先；前缀匹配选最长者。命名空间限定规则可覆盖同一模型的通用规则。
    best_rank, best = (), None
    for pattern, target in mappings.items():
        key = pattern.lower()
        if key in names:
            rank = (True, len(key))
        elif key.endswith("*") and any(name.startswith(key[:-1]) for name in names):
            rank = (False, len(key) - 1)
        else:
            continue
        if rank > best_rank:
            best_rank, best = rank, target
    return best


def route_model(model, model_mappings=None, available_packs=None):
    """配置在协议入口校验；未安装指定服装时按家族、内置旧服装、通用服装回退。"""
    full_name = clean_model_name(model).lower()
    name = full_name.rsplit("/", 1)[-1]
    if _placeholder(name):
        return None
    target = _custom_target((full_name, name), model_mappings or {})
    requested = None
    if isinstance(target, dict):
        family, requested = target["model_family"], target.get("pack_id")
    elif target is not None:
        family = target
    elif name in FAMILIES:
        family = name
    else:
        family = next((family for prefix, family in _PREFIXES.items() if name.startswith(prefix)), None)
    if family is None:
        return None
    display, default = FAMILIES.get(family, (family, family))
    pack = requested or default
    if available_packs is not None and pack not in available_packs:
        legacy = {"gpt": "codex", "gemini": "antigravity", "deepseek": "dsh"}.get(family)
        choices = (default, family, legacy, "generic")
        pack = next((item for item in choices if item in available_packs), None)
        if pack is None:
            pack = min(available_packs, default=None)
    return ModelRoute(family, display, pack)
