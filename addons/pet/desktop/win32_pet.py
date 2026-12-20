"""Windows 原生桌面浮窗。只有 UI 线程接触窗口、GDI+ 和 WIC 对象。"""
from dataclasses import dataclass, field
import math
from pathlib import Path
from queue import Empty, Queue
import random
import threading
import time

from memhub.config import runtime
from .. import dialogue, protocol
from ..collectors import collect_snapshot, resolve_pack_id
from ..daemon import daemon_status
from ..provider_runner import sampling_revision
from ..workload import RELIEF_SECONDS, WorkloadTracker
from .art import PackArt, ab_pose, choose_pose, mini_frame
from .interface import DesktopRenderer
from .layout import clamp_position, seat_positions, window_size
from .manager import advance_scene, desktop_cast, desktop_is_running
from .physics import Motion
from .win32_api import SCALE_PERCENT, WindowAPI


_STATES = dict(idle="空闲", offline="休息中", working="工作中", waiting_input="等你回应",
               done="已完工", error="遇到问题")
_TOGGLES = {9: "desktop_mini_helper", 10: "desktop_physics", 12: "desktop_stroll"}
_PREFERENCES = ("desktop_scale", "desktop_positions", "summon_mode", "idle_hide_sec", *_TOGGLES.values())


def _run_ids(card):
    return {(source["platform"], run["session_id"], run["run_id"])
            for source in card.get("sources", ()) for run in source.get("runs", ())}


def _pressure_motion(level, elapsed, pose):
    """返回垂直位移、左右摆角和纵向缩放，不向物理引擎施加冲量。"""
    phase = math.tau * elapsed
    if level == 1:
        pen = .35 * math.sin(1.8 * phase) if pose == "writing" else 0.
        return pen, 0., 1 + .015 * math.sin(.34 * phase)
    if level == 2:
        return 1.7 * (math.cos(2.6 * phase) - 1), 0., 1.
    if level == 3:
        return 0., 3 * math.sin(1.9 * phase), 1.
    if level == 4:
        return 0., 5 * math.sin(.32 * phase), 1.
    exhale = (.035 * math.exp(-elapsed * .8) + .009) * math.sin(.45 * phase)
    return 0., 0., 1 - exhale


def _free_seat(area, size, placed):
    """从右下角开始，在工作区边缘和现有角色的边缘寻找一个完整空位。"""
    left, top, right, bottom = area
    width, height = size
    for gap in (8, 0):
        xs, ys = {right-width, left}, {bottom-height, top}
        for x, y, w, h in placed:
            xs.update((math.floor(x)-width-gap, math.ceil(x+w)+gap))
            ys.update((math.floor(y)-height-gap, math.ceil(y+h)+gap))
        for y in sorted(ys, reverse=True):
            for x in sorted(xs, reverse=True):
                if (left <= x <= right-width and top <= y <= bottom-height
                        and all(x+width <= px or px+w <= x or y+height <= py or py+h <= y
                                for px, py, w, h in placed)):
                    return x, y
    return right-width, bottom-height


def _sample(root):
    paths = runtime(root)
    config = protocol.read_config_readonly(root)
    sample = config["enabled"] and config["permissions"]["sample"]
    if sample and (daemon := daemon_status(root))["running"]:
        snapshot = protocol.read_state_readonly(root)
        stamp = snapshot.get("updated_at")
        if (snapshot.get("sampling_revision") and snapshot["sampling_revision"] == sampling_revision(paths)
                and snapshot.get("daemon") == daemon and isinstance(snapshot.get("platforms"), list)
                and isinstance(snapshot.get("packs"), dict) and type(stamp) in (int, float)
                and 0 <= time.time() - stamp < 2 * config["poll_interval_sec"] + 5):
            for card in snapshot["platforms"]:
                card["pack_id"] = resolve_pack_id(card["id"], snapshot["packs"], config)
            return config, snapshot
    # 本次采样不清理事件，不运行额度子进程。冷根预览也不扫描主机活动。
    from .win32_api import process_names
    return config, collect_snapshot(root, process_probe=process_names if sample and not paths.isolated else tuple,
                                    cleanup_expired=False, desktop_fallback=True)


class _Background:
    """只读采样与用户操作各有一个串行队列，慢磁盘不阻塞 UI 消息。"""
    def __init__(self, root):
        self.root = root
        self.results, self.jobs = Queue(), Queue()
        self.stop = threading.Event()
        self.reader = threading.Thread(target=self._sample_loop, daemon=True)
        self.writer = threading.Thread(target=self._action_loop, daemon=True)
        self.reader.start()
        self.writer.start()

    def _sample_loop(self):
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                config, snapshot = _sample(self.root)
                self.results.put(("snapshot", (started, config, snapshot)))
            except Exception as error:
                self.results.put(("sample_error", error))
            self.stop.wait(max(.1, 1.2 - (time.monotonic() - started)))

    def _action_loop(self):
        while (job := self.jobs.get()) is not None:
            result, action, args, kwargs = job
            try:
                value = action(*args, **kwargs)
                if result:
                    self.results.put((result, value))
            except Exception as error:
                failure = {"saved": "save_error", "patted": "pat_error"}.get(result, "action_error")
                self.results.put((failure, error))

    def submit(self, result, action, *args, **kwargs):
        self.jobs.put((result, action, args, kwargs))

    def close(self):
        self.stop.set()
        self.jobs.put(None)
        self.writer.join(.25)


@dataclass
class Actor:
    key: str
    hwnd: int
    card: dict = field(default_factory=dict)
    art: PackArt | None = None
    motion: Motion = field(default_factory=Motion)
    anchor: tuple | None = None
    save_on_rest: bool = False
    size: tuple = (224, 250)
    area: tuple = (0, 0, 224, 250)
    shown: bool = False
    line: str = ""
    pose: str = ""
    until: float = 0
    next_blink: float = 0
    next_break: float = 0
    acknowledged: float = 0
    breath: float = field(default_factory=lambda: random.uniform(0, math.tau))
    last_paint: tuple | None = None
    workload: WorkloadTracker = field(default_factory=WorkloadTracker)
    pressure_line: str = ""
    pressure_until: float = 0
    animated: bool = False
    animation_key: tuple | None = None
    animation_started: float = 0

    def say(self, pose, line, seconds):
        self.pose, self.line, self.until = pose, line, time.monotonic() + seconds


class Win32LayeredRenderer(DesktopRenderer):
    def __init__(self, root, should_stop):
        from .win32_graphics import Graphics
        self.root = runtime(root).user_root
        self.should_stop = should_stop
        self.actors, self.handles = {}, {}
        self.hidden, self.dismissed_runs, self.seen = set(), {}, {}
        self.cast = []
        self.timeline = []
        self.drag = None
        self.config = protocol.read_config_readonly(self.root)
        self.preview_changes = {}
        self.preferences_after = 0
        self.pending_saves = 0
        self.pending_pats = 0
        self.last_tick = time.monotonic()
        self.sampled = False
        self.frames = self.peak = 0
        self.closing = self.reflow = False
        self.failure = None
        self.native = WindowAPI(self._callback)
        try:
            self.graphics = Graphics()
            try:
                self.io = _Background(self.root)
            except BaseException:
                self.graphics.close()
                raise
        except BaseException:
            self.native.close()
            raise

    def _drop(self, key):
        actor = self.actors.pop(key)
        self.handles.pop(actor.hwnd)
        if self.drag and self.drag["actor"] is actor:
            self.drag = None
            self.native.release()
        self.native.destroy(actor.hwnd)
        if not self.actors:
            self.graphics.release_surface()

    def consume_snapshot(self, snapshot):
        on_demand = self.config["summon_mode"] == "on_demand"
        cards = desktop_cast(self.config, snapshot, () if on_demand else self.hidden)
        if on_demand and self.config["enabled"]:
            # 极短的自动隐藏期限也应让已在场角色完成舒气，手动隐藏仍优先。
            cards.extend(card for card in snapshot.get("characters", ())
                         if card.get("visible") is False and card.get("active_task_count") == 0
                         and card["id"] in self.actors and card["id"] not in self.config["hidden_platforms"]
                         and self.actors[card["id"]].workload.qualifies_for_relief)
        elif self.config["enabled"]:
            # 仅平台窗需要跨模型汇总，家族卡已有自己的任务数。
            counts = {}
            for character in snapshot.get("characters", ()):
                for source in character.get("sources", ()):
                    key = source["platform"]
                    counts[key] = counts.get(key, 0) + source.get("active_tasks", 0)
            cards = [dict(card, active_task_count=counts[card["id"]])
                     if "sources" not in card and counts.get(card["id"]) else card for card in cards]
        if on_demand and self.dismissed_runs:
            # 隐藏仅覆盖当时已经在场的回合。同一租约的心跳不重召。
            current = {card["id"]: _run_ids(card) for card in cards if card["id"] in self.dismissed_runs}
            self.dismissed_runs = {key: runs for key, runs in current.items() if runs <= self.dismissed_runs[key]}
            cards = [card for card in cards if card["id"] not in self.dismissed_runs]
        self.cast = [card["id"] for card in cards]
        for key in self.actors.keys() - set(self.cast):
            self._drop(key)
        packs = snapshot.get("packs", {})
        for card in cards:
            if self.should_stop():
                self.closing = True
                return
            key = card["id"]
            actor = self.actors.get(key)
            if not actor:
                hwnd = self.native.create("忆桥 · " + card["name"])
                actor = self.actors[key] = Actor(key, hwnd)
                self.handles[hwnd] = actor
            actor.card = card
            pack_id = card.get("pack_id") or resolve_pack_id(key, packs, self.config)
            pack = packs.get(pack_id, packs.get("generic", {}))
            if not actor.art or actor.art.pack != pack:
                actor.art = PackArt(self.root, pack)
                actor.last_paint = None
            actor.next_blink = actor.next_blink or time.monotonic() + random.uniform(2, 6)
            actor.next_break = actor.next_break or time.monotonic() + random.uniform(12, 28)
        self.peak = max(self.peak, len(self.actors))
        self._arrange()
        self._interactions(snapshot.get("interactions", ()))
        self.sampled = True

    def _source_actor(self, platform):
        if self.config["summon_mode"] == "always":
            actor = self.actors.get(platform)
            if actor and "sources" not in actor.card:
                return actor
        # 平台级互动没有模型字段，交给这个来源最近活动的可见角色。
        matches = ((source.get("last_active_at", 0), actor) for actor in self.actors.values()
                   for source in actor.card.get("sources", ()) if source["platform"] == platform)
        return max(matches, key=lambda pair: pair[0], default=(0, None))[1]

    def _interactions(self, events):
        now = time.time()
        self.seen = {key: end for key, end in self.seen.items() if end > now}
        for event in events:
            end = event["created_at"] + event["ttl_sec"]
            if event["id"] in self.seen or not event["created_at"] <= now < end:
                continue
            if event["script"] == "petted" and self.pending_pats:
                # 等待本机点击的回执 ID，下次采样只应用来自其他界面的摸头。
                continue
            self.seen[event["id"]] = end
            if not self.config["enabled"]:
                continue
            if event["script"] == "petted":
                actor = self._source_actor(event.get("platform"))
                if actor:
                    actor.motion.pat(time.monotonic())
            else:
                for name, pose in (("from_platform", "delegating"), ("to_platform", "thinking")):
                    actor = self._source_actor(event.get(name))
                    if actor:
                        actor.say(pose, event.get("label", ""), min(end-now, 3))

    def _arrange(self, reset=False):
        self.reflow = False
        if not self.cast:
            return
        area, dpi = self.native.primary()
        scale = self.config["desktop_scale"]
        size = window_size(scale, dpi, area, len(self.cast))
        seats = seat_positions(self.cast, area, size)
        saved_positions = self.config["desktop_positions"]
        # 先为保存位置和已在桌面的角色留座，新角色再选择空位。
        placed = []
        order = sorted(self.cast, key=lambda key: (key not in saved_positions,
                                                   self.actors[key].anchor is None))
        for key in order:
            actor = self.actors[key]
            x, y = seats[key]
            if self.drag and self.drag["actor"] is actor:
                placed.append((actor.motion.x, actor.motion.y, *actor.size))
                continue
            saved = saved_positions.get(key)
            if saved is None:
                work_area, local_size = area, size
                if self.config["summon_mode"] == "on_demand":
                    if not reset and actor.anchor and not actor.anchor[2]:
                        x, y = actor.anchor[:2]
                    else:
                        x, y = _free_seat(area, size, placed)
            else:
                x, y = saved["x"], saved["y"]
                work_area, local_dpi = self.native.display(x, y)
                local_size = window_size(scale, local_dpi, work_area, len(self.cast))
            anchor = (x, y, saved is not None)
            if reset or anchor != actor.anchor:
                actor.motion = Motion(*clamp_position(x, y, work_area, local_size))
                actor.save_on_rest = False
            elif actor.area != work_area or actor.size != local_size:
                actor.motion.x, actor.motion.y = clamp_position(
                    actor.motion.x, actor.motion.y, work_area, local_size)
            actor.anchor, actor.area, actor.size = anchor, work_area, local_size
            placed.append((actor.motion.x, actor.motion.y, *local_size))

    def _save(self, changes):
        updates = dict(changes)
        if updates.get("desktop_positions"):
            updates["desktop_positions"] = dict(self.config["desktop_positions"], **updates["desktop_positions"])
        self.config.update(updates)
        self.preferences_after = time.monotonic()
        if self.config["enabled"] or desktop_is_running(self.root):
            self.pending_saves += 1
            self.io.submit("saved", protocol.update_config, self.root, changes)
        else:
            self.preview_changes.update(updates)

    def _remember_position(self, actor):
        # 保存屏内锚点，缩进动画的屏外坐标不写入配置。
        x, y = clamp_position(actor.motion.x, actor.motion.y, actor.area, actor.size)
        actor.anchor = x, y, True
        actor.save_on_rest = False
        self._save(dict(desktop_positions={actor.key: dict(x=x, y=y)}))

    def _pat(self, actor, now):
        actor.motion.pat(now)
        actor.acknowledged = time.time()
        if self.config["enabled"]:
            self.pending_pats += 1
            platform = actor.card.get("primary_platform") or actor.key
            self.io.submit("patted", protocol.acknowledge_done, self.root, platform, petted=True)

    def _menu(self, actor, command):
        if command == 1:
            cast = [actor.key, *(key for key in self.cast if key != actor.key)][:2]
            self.io.submit("dialogue", dialogue.pick_dialogue, self.root, cast, prefer_llm=False)
        elif command in SCALE_PERCENT:
            self._save(dict(desktop_scale=SCALE_PERCENT[command] / 100))
            self._arrange()
        elif command == 6:
            self._save(dict(desktop_positions={}))
            self._arrange(reset=True)
        elif command == 7:
            if self.config["summon_mode"] == "on_demand":
                self.dismissed_runs[actor.key] = _run_ids(actor.card)
            else:
                self.hidden.add(actor.key)
            self.cast.remove(actor.key)
            self._drop(actor.key)
            self._arrange()
            self.closing = not self.actors and self.config["summon_mode"] == "always"
        elif command == 8:
            self.closing = True
        elif command == 13:
            mode = "always" if self.config["summon_mode"] == "on_demand" else "on_demand"
            self._save(dict(summon_mode=mode))
        elif command == 14:
            self._save(dict(idle_hide_sec=300 if self.config["idle_hide_sec"] == 0 else 0))
        elif command in _TOGGLES:
            key = _TOGGLES[command]
            self._save({key: not self.config[key]})
            if key == "desktop_stroll" and not self.config[key]:
                for pet in self.actors.values():
                    pet.motion.stop_stroll()

    def _advance(self, now, point, *, held=None, origin=None, hovered=None):
        advance_scene(self.actors.values(), now - self.last_tick, now,
                      (point.x, point.y) if point is not None else None,
                      self.config["desktop_physics"], stroll=self.config["desktop_stroll"],
                      hovered=hovered, held=held, origin=origin)
        self.last_tick = now

    def _move(self, point, now):
        drag = self.drag
        actor = drag["actor"]
        dx, dy = point.x - drag["start"][0], point.y - drag["start"][1]
        if not drag["moved"] and max(abs(dx), abs(dy)) < 5:
            return
        drag["moved"] = True
        drag["last"] = point.x, point.y
        old_area = actor.area
        origin = actor.motion.x, actor.motion.y
        actor.area, dpi = self.native.display(point.x, point.y)
        actor.size = window_size(self.config["desktop_scale"], dpi, actor.area, len(self.cast))
        actor.motion.move((point.x, point.y), now, actor.area, actor.size)
        if actor.area == old_area:
            self._advance(now, point, held=actor, origin=origin)
        else:
            self._advance(now, point)

    def _callback(self, hwnd, msg, wp, lp):
        # ctypes 回调不能向 C 栈抛异常；将出错信息交给 Python 消息循环。
        try:
            return self._message(hwnd, msg, wp, lp)
        except Exception as error:
            self.failure, self.closing = error, True
            return 0

    def _message(self, hwnd, msg, wp, lp):
        actor = self.handles.get(hwnd)
        if msg == 0x0113:  # TrackPopupMenu 运行嵌套消息循环时仍能收回角色。
            if self.should_stop():
                self.closing = True
                self.native.end_menu()
            return 0
        if actor:
            if msg in (0x007E, 0x001A, 0x02E0):  # display, settings, DPI changed
                self.reflow = True
                return 0
            if msg == 0x0010:  # WM_CLOSE
                self.closing = True
                return 0
            if msg == 0x0201:
                p = self.native.mouse_point(hwnd, lp)
                if p:
                    self.native.capture(hwnd)
                    now = time.monotonic()
                    self._advance(now, p, hovered=actor)
                    self.drag = dict(actor=actor, start=(p.x, p.y), last=(p.x, p.y), moved=False)
                    actor.motion.begin((p.x, p.y), now)
                    self._paint(actor, now, False)
                return 0
            if self.drag and self.drag["actor"] is actor:
                if msg == 0x0200:
                    if (point := self.native.mouse_point(hwnd, lp)) is not None:
                        self._move(point, time.monotonic())
                    return 0
                if msg == 0x0202:
                    now = time.monotonic()
                    point = self.native.mouse_point(hwnd, lp)
                    if point is not None:
                        self._move(point, now)
                    moved = self.drag["moved"]
                    xy = self.drag["last"]
                    actor.motion.release(xy, now, actor.area, actor.size,
                                         physics=self.config["desktop_physics"], moved=moved)
                    self.drag = None
                    self.native.release()
                    if moved:
                        self._remember_position(actor)
                        actor.save_on_rest = actor.motion.flying
                    else:
                        self._pat(actor, now)
                    return 0
                if msg == 0x0215:  # WM_CAPTURECHANGED
                    actor.motion.cancel_drag(time.monotonic())
                    self.drag = None
            if msg == 0x0205:
                if (point := self.native.mouse_point(hwnd, lp)) is not None:
                    actor.motion.stop_stroll()
                    self._paint(actor, time.monotonic(), True)
                    command = self.native.popup(hwnd, point, self.config["desktop_scale"],
                                                self.config["desktop_mini_helper"],
                                                self.config["desktop_physics"],
                                                self.config["desktop_stroll"],
                                                summon_mode=self.config["summon_mode"],
                                                idle_hide_sec=self.config["idle_hide_sec"])
                    if not self.closing:
                        self._menu(actor, command)
                return 0
        return self.native.default(hwnd, msg, wp, lp)

    def _paint(self, actor, now, hovered):
        state = actor.card["state"]
        sources = actor.card.get("sources", ())
        count = actor.card.get("active_task_count")
        if count is None:
            count = sum(s.get("active_tasks", 0) for s in sources) or int(state == "working")
        labels = [s.get("label") or s["platform"] for s in sources
                  if s.get("active_tasks") and s.get("state", "working") == "working"]
        previous = actor.workload.level
        pressure = actor.workload.update(count, labels, now)
        if pressure.line:
            actor.pressure_line = pressure.line
            actor.pressure_until = now + (RELIEF_SECONDS if pressure.level == 5 else 4.5)
        elif pressure.level != previous or now >= actor.pressure_until:
            actor.pressure_line = ""
        if previous == 5 and not pressure.level:
            # 长时间忙碌后，过期的眨眼和伸懒腰定时器不应抢占刚回归的 idle。
            actor.next_blink = now + random.uniform(2.4, 6.5)
            actor.next_break = now + random.uniform(14, 35)
        if pressure.level:
            actor.motion.stop_stroll()
            if not actor.line and actor.pose in ("idle-blink", "stretch", "yawn", "hum"):
                actor.pose = ""
        if pressure.level == 5 or (actor.workload.settled and state == "done"):
            state = "idle"
        if state == "done" and actor.acknowledged and actor.acknowledged >= (
                actor.card.get("last_active_at")
                or (actor.card.get("last_activity") or {}).get("created_at", 0)):
            state = "idle"
        if now >= actor.until:
            actor.line = actor.pose = ""
            if (not pressure.level and state in ("idle", "offline")
                    and not actor.motion.pose and not actor.motion.walking):
                if now >= actor.next_break:
                    actor.say(random.choice(("stretch", "yawn", "hum")), "", 1.4)
                    actor.next_break = now + random.uniform(14, 35)
                elif now >= actor.next_blink:
                    actor.say("idle-blink", "", .16)
                    actor.next_blink = now + random.uniform(2.4, 6.5)
        motion = actor.motion
        override = "move" if motion.walking else motion.pose or actor.pose
        active = pressure.level and not (override or motion.dragging or motion.flying)
        pressure_pose = pressure.pose if active else ""
        card = dict(actor.card, state=state)
        art = actor.art
        pose = choose_pose(card, override or pressure_pose, art.poses, art.contract,
                           overload=bool(active and pressure.level == 4))
        if motion.walking and not art.poses:
            pose = art.walk_pose(now - motion.walk_started)
        bob = 1.5 * math.sin(now*2 + actor.breath)
        tilt, scale = motion.tilt_deg, motion.scale_y
        if active and not motion.dock_side:
            bob, tilt, scale = _pressure_motion(pressure.level, pressure.elapsed, pose)
        bob = round(bob, 1)
        key = (art, pose, override or pressure_pose or state)
        if key != actor.animation_key:
            actor.animation_key, actor.animation_started = key, now
        clip = art.animations.get(pose)
        elapsed = now - (motion.walk_started if motion.walking else actor.animation_started)
        moving = bool(clip and clip["type"] != "static" and len(clip["frames"]) > 1)
        if moving and clip["type"] == "oneshot":
            last_start = ((len(clip["frames"]) - 1) / clip["fps"] if "fps" in clip
                          else sum(clip["frame_ms"][:-1]) / 1000)
            moving = elapsed < last_start
        actor.animated = bool(active or moving)
        frame = ab_pose(pose, art.animations, elapsed)
        choices = art.layer_choices(frame, state, now, animation=pose)
        layers = next(choices, [])
        line = (motion.line or actor.line or (actor.pressure_line if active else "")
                or ("任务完成，摸摸头就收到啦。" if state == "done" else ""))
        bubble = bool(hovered or line)
        x, y = round(motion.x), round(motion.y)
        mini_path = (actor.art.mini_path if self.config["desktop_mini_helper"] and not pressure.level
                     and motion.dock_mode != "hidden" else None)
        index = mini_frame(state, override or pose, now, startled=motion.dragging or motion.flying)
        effects = dict(tilt_deg=round(tilt, 2), scale_x=round(motion.scale_x, 3),
                       scale_y=round(scale, 3), steam=override == "redhot", pressure_pose=pressure_pose,
                       hearts=motion.hearts, flip_x=motion.walking and motion.facing_left,
                       mini_path=mini_path, mini_index=index if mini_path else 0,
                       mini_left=motion.dock_side == "right" or x + actor.size[0] > actor.area[2])
        fallback = pressure_pose in actor.workload.rules["level_poses"].values() and pressure_pose != pose
        phase = now if effects["steam"] or effects["hearts"] or fallback else 0.
        signature = (x, y, actor.size, actor.area, motion.dock_side, pose, frame, layers, state, line, bubble, bob,
                     card["name"], card.get("quota"), card.get("sources"), effects, phase)
        if signature == actor.last_paint:
            return
        self.graphics.present(actor.hwnd, x, y, *actor.size, layers=layers, alternates=choices, pose=frame,
                              logical_pose=pose,
                              state=_STATES.get(state, state), title=card["name"], line=line,
                              quota=card.get("quota"), quota_platform=actor.key, sources=card.get("sources"),
                              bubble=bubble,
                              platform=actor.art.pack.get("id", "generic"), bob=bob,
                              phase=phase, work_area=actor.area, dock_side=motion.dock_side, **effects)
        self.frames += 1
        actor.last_paint = signature
        if not actor.shown:
            self.native.show(actor.hwnd, 4)  # SW_SHOWNOACTIVATE
            actor.shown = True

    def tick(self, now):
        while True:
            try:
                kind, value = self.io.results.get_nowait()
            except Empty:
                break
            if kind == "snapshot":
                started, config, snapshot = value
                if self.pending_saves or started < self.preferences_after:
                    config.update({key: self.config[key] for key in _PREFERENCES})
                self.config = dict(config, **self.preview_changes)
                self.consume_snapshot(snapshot)
                if self.closing:
                    return
            elif kind in ("saved", "save_error"):
                self.pending_saves -= 1
                self.preferences_after = now
                if kind == "save_error" and self.actors:
                    next(iter(self.actors.values())).say("oops", str(value)[:80], 3)
            elif kind in ("patted", "pat_error"):
                self.pending_pats -= 1
                if kind == "patted" and value:
                    self.seen[value] = time.time() + 12
                elif kind == "pat_error" and self.actors:
                    next(iter(self.actors.values())).say("oops", str(value)[:80], 3)
            elif kind == "dialogue":
                self.timeline = [(now + item["delay_ms"]/1000, item) for item in value["timeline"]]
            elif kind == "sample_error" and not self.sampled:
                raise value
            elif kind == "action_error" and self.actors:
                next(iter(self.actors.values())).say("oops", str(value)[:80], 3)
        while self.timeline and self.timeline[0][0] <= now:
            _, item = self.timeline.pop(0)
            if actor := self.actors.get(item["platform"]):
                actor.say(item["pose"], item["text"], item["duration_ms"]/1000)
        if self.reflow:
            self._arrange()
        if not self.actors:
            self.last_tick = now
            return
        point = self.native.cursor()
        hovered = self.native.point_window(point) if point is not None else None
        body = self.handles.get(hovered)
        if body is not None:
            w, h = body.size
            x, y = point.x - body.motion.x, point.y - body.motion.y
            # 分层窗命中已排除透明像素，另外排除主体 144×144 画布外的气泡和小帮手。
            if not (40*w/224 <= x <= 184*w/224 and 99*h/250 <= y <= 247*h/250):
                body = None
        self._advance(now, point, hovered=body)
        for actor in self.actors.values():
            if self.should_stop():
                self.closing = True
                return
            if actor.motion.flying:
                actor.save_on_rest = True
            elif actor.save_on_rest and not actor.motion.dragging:
                self._remember_position(actor)
            self._paint(actor, now, hovered == actor.hwnd)

    def close(self):
        try:
            self.io.close()
            for key in list(self.actors):
                self._drop(key)
        finally:
            try:
                self.graphics.close()
            finally:
                self.native.close()


def run_windows(root, *, should_stop, on_ready, once=False, duration_sec=None, on_visibility=None):
    ready = None
    deadline = None

    def finished():
        return should_stop() or (deadline is not None and time.monotonic() >= deadline)

    renderer = Win32LayeredRenderer(root, finished)
    next_frame = 0
    visible = None
    try:
        while not renderer.closing and not finished():
            now = time.monotonic()
            if now >= next_frame:
                renderer.tick(now)
                if renderer.closing:
                    break
                active = any(a.motion.active for a in renderer.actors.values())
                animated = any(a.animated for a in renderer.actors.values())
                next_frame = now + (1 / 60 if active else 1 / 30 if animated else .10)
                if renderer.sampled and on_visibility is not None:
                    current = [(key, actor.card["name"]) for key, actor in renderer.actors.items() if actor.shown]
                    if current != visible:
                        on_visibility([dict(id=key, name=name) for key, name in current])
                        visible = current
                if ready is None and renderer.sampled:
                    on_ready()
                    ready = time.monotonic()
                    if duration_sec is not None:
                        deadline = ready + duration_sec
                    if once:
                        break
            wait = max(0, min(100, math.ceil((next_frame-time.monotonic()) * 1000)))
            if not renderer.native.pump(wait):
                break
            if renderer.drag:
                next_frame = min(next_frame, renderer.last_tick + 1 / 60)
        if renderer.failure:
            raise renderer.failure
        return dict(windows=renderer.peak, frames=renderer.frames)
    finally:
        renderer.close()
