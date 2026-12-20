"""将共享播放规则和角色的显式声明编译为仅引用已发现姿势的播放描述。"""
from functools import lru_cache
import json
from pathlib import Path
import re


def _key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
        raise ValueError("动画姿势键无效")
    return value


def _mapping(value):
    if not isinstance(value, dict):
        raise ValueError("动画契约字段须为对象")
    return value


def _keys(value):
    if not isinstance(value, list):
        raise ValueError("姿势列表无效")
    return [_key(key) for key in value]


def _version(value):
    if type(value) is not int or value != 1:
        raise ValueError("不支持的 CrossPet 动画契约版本")


def _fps(value):
    if type(value) not in (int, float) or not 0 < value <= 240:
        raise ValueError("动画 fps 须在 (0, 240] 内")
    return value


def _descriptor(key, raw):
    _key(key)
    kind = _mapping(raw).get("type")
    if kind not in ("static", "loop", "oneshot") or raw.keys() - {"type", "frames", "fps", "frame_ms"}:
        raise ValueError("动画类型或字段无效")
    frames = _keys(raw.get("frames", [key] if kind == "static" else None))
    result = {"type": kind, "frames": frames}
    if not frames or (kind == "static" and (len(frames) != 1 or "fps" in raw or "frame_ms" in raw)):
        raise ValueError("静态动画须为单帧，序列须含帧")
    if kind != "static":
        if ("fps" in raw) == ("frame_ms" in raw):
            raise ValueError("动画须且仅须指定 fps 或 frame_ms")
        if "fps" in raw:
            result["fps"] = _fps(raw["fps"])
        else:
            times = raw["frame_ms"]
            if (not isinstance(times, list) or len(times) != len(frames)
                    or any(type(t) is not int or not 0 < t <= 2**31 - 1 for t in times)):
                raise ValueError("frame_ms 须为逐帧正整数毫秒")
            result["frame_ms"] = times
    return result


def _validate_business(rules, workload):
    if not isinstance(rules, list) or not rules:
        raise ValueError("工具规则须为非空列表")
    for rule in rules:
        if _mapping(rule).keys() != {"pattern", "pose"}:
            raise ValueError("工具规则字段无效")
        _key(rule["pose"])
        # 仅允许两端都支持的关键词交替，排除空分支及引擎专属语法。
        pattern = rule["pattern"]
        if not isinstance(pattern, str) or not re.fullmatch(r"[\w-]+(?:\|[\w-]+)*", pattern):
            raise ValueError("工具匹配表达式无效")

    numbers = {"relief_duration_ms", "overload_interval_ms", "line_cooldown_ms",
               "relief_min_peak_tasks", "max_level"}
    if _mapping(workload).keys() != numbers | {"level_poses", "overload_poses", "relief_pose"}:
        raise ValueError("压力规则字段无效")
    for field in numbers:
        value = workload[field]
        if type(value) is not int or not 1 <= value <= (4 if field == "max_level" else 2**31 - 1):
            raise ValueError(f"压力参数 {field} 无效")
    levels = _mapping(workload["level_poses"])
    if levels.keys() != {"2", "3"} or len(_keys(workload["overload_poses"])) != 2:
        raise ValueError("压力档位姿势无效")
    for pose in levels.values():
        _key(pose)
    _key(workload["relief_pose"])


@lru_cache(maxsize=1)
def shared_spec():
    spec = json.loads(Path(__file__).with_suffix(".json").read_text("utf-8"))
    _version(spec["version"])
    _fps(spec["legacy_pair_fps"])
    for key, raw in _mapping(spec["animations"]).items():
        if "numbered_prefix" in raw:
            raw = dict(raw)
            raw["frames"] = [_key(raw.pop("numbered_prefix") + "1")]
        _descriptor(key, raw)
    for key, target in _mapping(spec["action_map"]).items():
        _key(key)
        _key(target)
    for key, choices in _mapping(spec["fallbacks"]).items():
        _key(key)
        _keys(choices)
    if not {"mini", "qa_*"}.issubset(spec["reserved_assets"]):
        raise ValueError("专用素材过滤规则缺失")
    if set(spec["tiers"]["L3"]) != _mapping(spec["capabilities"]).keys():
        raise ValueError("L3 能力标签与能力表不符")
    _validate_business(spec.get("tool_rules"), spec.get("workload"))
    return spec


def effective_contract(poses, declaration=None):
    spec = shared_spec()
    declaration = {} if declaration is None else _mapping(declaration)
    legacy = not ({"version", "animations", "animation_spec_version"} & declaration.keys())
    for field in ("version", "animation_spec_version"):
        if field in declaration:
            _version(declaration[field])
    animations = {}
    for key, raw in spec["animations"].items():
        if "numbered_prefix" in raw:
            prefix = raw["numbered_prefix"]
            frames = [p for p in poses if p.startswith(prefix) and p[len(prefix):].isdigit()]
            frames.sort(key=lambda p: (int(p[len(prefix):]), p))
            if len(frames) >= 2:
                animations[key] = {"type": raw["type"], "frames": frames, "fps": raw["fps"]}
        elif all(frame in poses for frame in raw["frames"]):
            animations[key] = raw
    if legacy:
        for key in poses:
            second = key + "-2"
            # 独立动作别名（如 coaxed-2 → forgiven）不能提前混入前一动作。
            if second in poses and second not in spec["action_map"] and animations.get(key, {}).get("type") != "loop":
                animations[key] = {"type": "loop", "frames": [key, second], "fps": spec["legacy_pair_fps"]}
    for key, raw in _mapping(declaration.get("animations", {})).items():
        animation = _descriptor(key, raw)
        if not all(frame in poses for frame in animation["frames"]):
            raise ValueError(f"动画 {key} 引用了未发现的姿势")
        animations[key] = animation
    actions = {_key(k): _key(v) for k, v in _mapping(declaration.get("action_map", {})).items()}
    fallbacks = {_key(k): _keys(v) for k, v in _mapping(declaration.get("fallbacks", {})).items()}
    return {"version": 1, "compatibility_mode": legacy, "animations": animations,
            "tool_rules": spec["tool_rules"], "workload": spec["workload"],
            "action_map": spec["action_map"] | actions, "fallbacks": spec["fallbacks"] | fallbacks}


def render_appendix_markdown():
    """从已校验的共享契约生成可直接嵌入出版手册的附录。"""
    spec = shared_spec()
    lines = [f"## 附录 A　桌宠动画契约（版本 {spec['version']}）", "",
             "本附录由 `animation_spec.json` 自动生成。", ""]

    def table(title, headers, rows):
        lines.extend([f"### {title}", "", "| " + " | ".join(headers) + " |",
                      "| " + " | ".join(["---"] * len(headers)) + " |"])
        for row in rows:
            cells = [str(value).replace("|", r"\|") for value in row]
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

    def codes(values, separator="、"):
        return separator.join(f"`{value}`" for value in values)

    def describe(value):
        if isinstance(value, list):
            return codes(value)
        if isinstance(value, dict):
            if "asset" in value:
                return f"`{value['asset']}`（{value['width']}×{value['height']} 像素）"
            return "、".join(f"`{k}` → `{v}`" for k, v in value.items())
        return f"`{value}`"

    tiers = spec["tiers"]
    required, base = tiers["L1"]["required"], tiers["L2"]["base"]
    recommended, extra = tiers["L1"]["recommended"], tiers["L2"]["additional"]
    table("出版分级", ("等级", "姿态总数", "本级新增内容"), [
        ("L1 最小", len(required), codes(required)),
        ("L1 推荐", len(required + recommended), codes(recommended)),
        ("L2-base（独立基础集）", len(base), codes(base)),
        ("L2 完整", len(base + extra), codes(extra)),
        ("L3 扩展", "按能力选用", codes(tiers["L3"])),
    ])
    table("扩展能力", ("标签", "资源或限制"),
          ((f"`{key}`", describe(spec["capabilities"][key])) for key in tiers["L3"]))

    lines.extend(["### 动画原语", "", f"支持 {codes(spec['capabilities']['+custom_actions'])}。"
                  "静态姿态仅含一帧。循环和单次播放序列使用等速 `fps` 或逐帧毫秒列表 `frame_ms`，二者互斥。", ""])
    rates = []
    for key, animation in spec["animations"].items():
        frames = (f"`{animation['numbered_prefix']}*`（数字升序）" if "numbered_prefix" in animation
                  else codes(animation["frames"], " → "))
        timing = "—"
        if "fps" in animation:
            timing = f"{animation['fps']} fps"
        elif "frame_ms" in animation:
            timing = codes(animation["frame_ms"], " → ") + " ms"
        rates.append((f"`{key}`", f"`{animation['type']}`", frames, timing))
    rates.append(("旧包隐式双帧", "`loop`", "`<pose>` → `<pose>-2`", f"{spec['legacy_pair_fps']} fps"))
    table("速率基线", ("动画", "原语", "帧顺序", "时序"), rates)
    table("动作映射", ("动作", "目标"),
          ((f"`{key}`", f"`{target}`") for key, target in spec["action_map"].items()))
    table("回退表", ("上下文", "按顺序查找，不递归"),
          ((f"`{key}`", codes(choices, " → ")) for key, choices in spec["fallbacks"].items()))
    table("工具规则", ("匹配顺序", "表达式", "姿态"),
          ((i, f"`{rule['pattern']}`", f"`{rule['pose']}`") for i, rule in enumerate(spec["tool_rules"], 1)))
    table("压力参数", ("字段", "取值（`_ms` 表示毫秒）"),
          ((f"`{key}`", describe(value)) for key, value in spec["workload"].items()))
    lines.extend(["### 保留资源", "", f"{codes(spec['reserved_assets'])} 不参与姿态发现和预览选择。", ""])
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--appendix", action="store_true", required=True, help="输出附录 A Markdown")
    parser.parse_args()
    print(render_appendix_markdown(), end="")
