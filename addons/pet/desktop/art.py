"""将已发现的包投影为桌面画稿。位图位置使用角色画布内的归一化坐标。"""
from functools import cached_property
from pathlib import Path
import re

from ..animation_spec import effective_contract, shared_spec
from ..packs import resolve_asset_path


_FULL = (0, 0, 1, 1)


def choose_pose(card, override, poses, contract=None, *, overload=False):
    if contract is None:
        contract = effective_contract(poses)
    actions, fallbacks = contract["action_map"], contract["fallbacks"]
    state = card.get("state", "idle")
    candidates = []
    if override:
        target = actions.get(override, override)
        context = "overload_" + override if overload else override
        candidates.extend((target, *fallbacks.get(context, fallbacks.get(target, ()))))
        if override.startswith("edge_"):
            candidates.append("idle")
    if state == "working":
        tool = (card.get("last_activity") or {}).get("tool_name", "")
        if not isinstance(tool, str):
            tool = ""
        rules = contract.get("tool_rules", shared_spec()["tool_rules"])
        candidates.extend(rule["pose"] for rule in rules if re.search(rule["pattern"], tool, re.I))
    target = actions.get(state, state)
    candidates.extend((target, *fallbacks.get(state, fallbacks.get(target, ())),
                       *fallbacks.get("default", ())))
    return next((pose for pose in candidates if pose in contract["animations"] or pose in poses),
                next(iter(poses), candidates[0]))


def ab_pose(pose, animations, elapsed):
    """按逻辑动作的帧序列选图，单次动作停在末帧。"""
    clip = animations.get(pose)
    if not clip:
        return pose
    frames = clip["frames"]
    if clip["type"] == "static":
        return frames[0]
    loop = clip["type"] == "loop"
    elapsed = max(0, elapsed)
    if "fps" in clip:
        index = int(elapsed * clip["fps"])
        return frames[index % len(frames) if loop else min(index, len(frames) - 1)]
    durations = clip["frame_ms"]
    offset = elapsed * 1000
    if loop:
        offset %= sum(durations)
    for frame, duration in zip(frames, durations):
        if offset < duration:
            return frame
        offset -= duration
    return frames[-1]


def mini_frame(state, pose, now, *, startled=False):
    """CrossPet mini.webp 的语义帧；循环只依赖传入的秒数。"""
    if startled or pose in ("surprised", "oops", "dizzy", "annoyed", "puffed", "redhot"):
        return 8
    if pose in ("coaxed", "coaxed-2", "forgiven") or state == "done":
        return 16
    if pose in ("pat", "happy", "proud", "celebrate_solo"):
        return 1
    if state == "waiting_input" or pose == "asking":
        return 15
    if pose in ("wave", "greeting", "edge_left_peek", "edge_right_peek"):
        return 6
    if pose in ("running", "move"):
        return 3 + int(now * 8) % 3
    if pose in ("thinking", "sulk"):
        return 9 + int(now * 2) % 2
    if pose in ("writing", "drawing"):
        return 11
    if pose == "delegating":
        return 12 + int(now * 8) % 3
    if pose in ("searching", "dash"):
        return 17 + int(now * 10) % 3
    if state == "working" or pose == "reading":
        return 7
    if state == "offline" or pose in ("sleep", "yawn"):
        return 2
    return 0


class PackArt:
    def __init__(self, root, pack):
        self.root, self.pack = root, pack
        crosspet = pack.get("crosspet", {})
        self.poses = {key: rel for key, rel in crosspet.get("poses", {}).items() if key != "mini"}
        self.contract = (crosspet if {"animations", "action_map", "fallbacks"} <= crosspet.keys()
                         else effective_contract(self.poses, crosspet))
        self.animations = self.contract["animations"]
        self.walk_poses = tuple(self.animations.get("walk", {}).get("frames", ()))
        self.assets = {}

    def walk_pose(self, elapsed):
        if self.walk_poses:
            return ab_pose("walk", self.animations, elapsed)
        return "running" if "running" in self.poses or "running" in self.pack.get("states", {}) else "idle"

    @cached_property
    def mini_path(self):
        if "crosspet" in self.pack:
            return self.path("mini.webp")
        return None

    def path(self, rel):
        if not isinstance(rel, str) or Path(rel).suffix.lower() not in (".webp", ".png", ".gif", ".jpg", ".jpeg"):
            return None
        if rel not in self.assets:
            try:
                path = resolve_asset_path(self.root, self.pack["source"], self.pack["id"], rel)
                self.assets[rel] = path if path.is_file() and path.stat().st_nlink == 1 else None
            except (OSError, RuntimeError, ValueError, KeyError):
                self.assets[rel] = None
        return self.assets[rel]

    def layer_choices(self, pose, state, now, *, animation=None):
        """每次 yield 一整组图层；仅当前组 WIC 全部失败时读取下一组。"""
        primary = self.poses.get(pose)
        clip = self.animations.get(animation or pose)
        base = self.poses.get(clip["frames"][0]) if clip else None
        idle = self.poses.get("idle") if pose.startswith("edge_") else None
        for image in dict.fromkeys(filter(None, (primary, base, idle))):
            for rel in dict.fromkeys((image, Path(image).with_suffix(".png").as_posix())):
                if path := self.path(rel):
                    yield [(path, _FULL)]
        preview = self.pack.get("preview")
        if (preview not in (primary, idle) and (path := self.path(preview))
                and not ("crosspet" in self.pack and path.stem.lower() == "mini")):
            yield [(path, _FULL)]
        states = self.pack.get("states", {})
        clip = states.get(pose) or states.get(state) or states.get("idle") or {}
        clip = clip.get("loop", clip)
        rel = clip.get("path") if clip.get("type") != "spritesheet" else None
        frames = clip.get("frames")
        if frames:
            delay = 1000 / clip.get("fps", 10)
            durations = [f.get("duration_ms", delay) if isinstance(f, dict) else delay for f in frames]
            offset = now * 1000 % sum(durations)
            for frame, duration in zip(frames, durations):
                if offset < duration:
                    rel = frame.get("path") if isinstance(frame, dict) else frame
                    break
                offset -= duration
        first = frames[0] if frames else None
        first_path = first.get("path") if isinstance(first, dict) else first
        for candidate in dict.fromkeys((rel, first_path)):
            if candidate and candidate not in (primary, preview) and (path := self.path(candidate)):
                yield [(path, _FULL)]
