"""桌宠像素运动与交互。所有时间由 UI 传入（单调秒），不读取时钟或窗口。"""
from collections import deque
import math
import random


_SHAKE = (("", ""), ("dizzy", "呜哇别晃了…头晕…"),
          ("annoyed", "喂！再晃我真的生气了哦！"), ("puffed", "哼！气鼓鼓！"),
          ("redhot", "红温了！！快放我下来！！"))


def _clamp(value, low, high):
    return max(low, min(high, value))


def _body_limits(area, size):
    w, h = size
    return (area[0]-w*40/224, area[1]-h*101/250,
            area[2]-w*184/224, area[3]-h*245/250)


def _body_circle(pet, size):
    w, h = size
    return pet.x+w/2, pet.y+h*173/250, min(w*64/224, h*64/250)


class Motion:
    def __init__(self, x=0., y=0.):
        self.x, self.y = x, y
        self.vx = self.vy = 0.
        self.dragging = self.flying = False
        self.facing_left = False
        self.walk_started = self._stroll_until = None
        self._stroll_speed = 0.
        self._patted_held = False
        self.tilt_deg = self._angular_speed = 0.
        self.scale_x = self.scale_y = 1.
        self._stretch_speed = 0.
        self.dock_side, self.dock_mode = None, ""
        self._sliding = self._working = False
        self._idle_since = None
        self._last_near = -math.inf
        self._samples = deque()
        self.stage = self.energy = 0
        self._sulk_until = self._pose_until = self._impact_until = 0.
        self._bubble_until = self._next_bubble = 0.
        self._pats = 0
        self._feedback = ("", "")
        self._impact_line = ""
        self._now = 0.
        self._area = None

    @property
    def active(self):
        return (self.walking or self.dragging or self.flying or self._sliding or self.tilt_deg != 0.
                or self.scale_y != 1. or self.hearts or self._now < self._impact_until)

    @property
    def walking(self):
        return self.walk_started is not None

    def stop_stroll(self):
        self.walk_started = self._stroll_until = None

    @property
    def pose(self):
        if self.stage:
            return _SHAKE[self.stage][0]
        if self._now < self._impact_until:
            return "oops"
        if self.dragging and not self._patted_held:
            return "surprised"
        if self._now < self._pose_until:
            return self._feedback[0]
        if self._now < self._sulk_until:
            return "sulk"
        if self.dock_side and self.dock_mode in ("peek", "hidden"):
            return f"edge_{self.dock_side}" + ("_peek" if self.dock_mode == "peek" else "")
        return ""

    @property
    def line(self):
        if self.stage:
            return _SHAKE[self.stage][1]
        if self._now < self._bubble_until:
            return self._impact_line
        if self._now < self._pose_until:
            return self._feedback[1]
        if self._now < self._sulk_until:
            return "哼…我还在生气呢。"
        return ""

    @property
    def hearts(self):
        return self._now < self._pose_until and self._feedback[0] in ("pat", "coaxed-2")

    def _say(self, pose, line, until):
        self._feedback, self._pose_until = (pose, line), until
        self._impact_until = self._bubble_until = 0.

    def pat(self, now):
        self._now = now
        self.stop_stroll()
        self._patted_held = self.dragging
        if self.stage >= 3 or now < self._sulk_until:
            self.stage = self.energy = 0
            if not self._pats:
                self._pats = 1
                self._sulk_until = now + 35
                self._say("coaxed", "哼…别以为摸一下就能算了…", now + 3)
            else:
                self._sulk_until = self._pats = 0
                self._say("coaxed-2", "好吧好吧，原谅你这一次啦~", now + 3)
        else:
            self._say("pat", "摸摸头，再陪你一会儿。", now + 2.8)

    def _undock(self):
        self.dock_side, self.dock_mode = None, ""
        self._working = self._sliding = False
        self._idle_since, self._last_near = None, -math.inf

    def begin(self, point, now):
        self._now = now
        self.stop_stroll()
        self.dragging, self.flying = True, False
        self._patted_held = False
        self._grab = (point[0] - self.x, point[1] - self.y)
        self._samples.clear()
        self._samples.append((now, *point))
        self._direction = 0
        self._turn_x, self._turn_time = point[0], now
        self._energy_time = now
        self.stage = self.energy = 0
        self.vx = self.vy = 0.
        self.scale_x, self.scale_y, self._stretch_speed = .94, 1.06, 0.

    def _sample(self, point, now):
        # 将 100ms 窗口的起点插值到相邻的两个采样之间，暂停后松手时速度也会归零。
        samples = self._samples
        if samples[-1][0] == now:
            samples[-1] = (now, *point)
        else:
            samples.append((now, *point))
        cut = now - .1
        while len(samples) > 1 and samples[1][0] <= cut:
            samples.popleft()
        t, x, y = samples[0]
        if t < cut and len(samples) > 1:
            t1, x1, y1 = samples[1]
            f = (cut - t) / (t1 - t)
            t, x, y = cut, x + f * (x1-x), y + f * (y1-y)
        if now > t:
            self.vx, self.vy = (point[0]-x)/(now-t), (point[1]-y)/(now-t)

    def _decay_energy(self, now):
        if now > self._energy_time:
            self.energy *= math.exp(-1.1 * (now-self._energy_time))
            self._energy_time = now

    def move(self, point, now, area, size):
        if not self.dragging:
            return
        self._now = now
        self._sample(point, now)
        left, _, right, _ = area
        w = size[0]
        x = point[0] - self._grab[0]
        if ((self.dock_side == "left" and x-left > 80)
                or (self.dock_side == "right" and right-x-w > 80)):
            self._undock()
        # 已经缩入的半身从实际抓取点开始移动，不在第一帧跳回工作区。
        min_x, top, max_x, bottom = _body_limits(area, size)
        self.x = _clamp(x, left-w/2 if self.dock_side == "left" else min_x,
                        right-w/2 if self.dock_side == "right" else max_x)
        self.y = _clamp(point[1] - self._grab[1], top, bottom)
        self._decay_energy(now)
        delta = point[0] - self._turn_x
        if abs(delta) >= 12:
            direction = 1 if delta > 0 else -1
            if abs(delta) >= 240 * (now - self._turn_time):
                if self._direction == -direction:
                    self.energy += 1
                    self.stage = max(self.stage, sum(self.energy >= threshold
                                     for threshold in (1.75, 3.05, 4.2, 5.1)))
                self._direction = direction
            else:
                self._direction = 0
            self._turn_x, self._turn_time = point[0], now

    def cancel_drag(self, now):
        self._now = now
        if self.stage >= 2:
            self._pats, self._sulk_until = 0, now + 35
            self._say("", "", now)
        elif self.stage == 1:
            self._say(*_SHAKE[1], now + 2.5)
        self.dragging = False
        self.stage = self.energy = 0
        self.vx = self.vy = 0.

    def release(self, point, now, area, size, physics=True, moved=True):
        if not self.dragging:
            return
        if moved:
            self.move(point, now, area, size)
        vx, vy = self.vx, self.vy
        self.cancel_drag(now)
        if moved:
            left_gap, right_gap = self.x-area[0], area[2]-self.x-size[0]
            if min(left_gap, right_gap) <= 28:
                self.dock_side = "left" if left_gap <= right_gap else "right"
                self.dock_mode = "hidden"
            self.flying = physics and not self.dock_side and math.hypot(vx, vy) >= 240
            if self.flying:
                self.vx, self.vy = vx, vy
        if not self.flying:
            self.vx = self.vy = 0.
            if moved:
                self._squash()

    def _squash(self):
        self.scale_x, self.scale_y, self._stretch_speed = 1.14, .86, 0.

    def _impact(self, now, line):
        self._now = now
        self.stop_stroll()
        self._squash()
        self._impact_until = now + .34
        if line and now >= self._next_bubble:
            self._impact_line = line
            self._bubble_until, self._next_bubble = now + .9, now + 1.4

    def _dock(self, dt, now, area, size, state, cursor):
        left, _, right, _ = area
        w, h = size
        on_left = self.dock_side == "left"
        edge = left if on_left else right
        if cursor:
            px, py = cursor
            body_l, body_r = self.x+w*40/224, self.x+w*184/224
            if (self.y+h*101/250-20 <= py <= self.y+h*245/250+20
                    and (abs(px-edge) <= 40 or body_l <= px <= body_r)):
                self._last_near = now
        if state in ("working", "waiting_input"):
            self._working, self._idle_since = True, None
        elif self._working:
            if state in ("idle", "done"):
                if self._idle_since is None:
                    self._idle_since = now
                if now - self._idle_since >= 10:
                    self._working = False
            elif state == "offline":
                self._working = False
            else:
                self._idle_since = None
        if self._working:
            self.dock_mode = "out"
            target = left if on_left else right-w
        else:
            self.dock_mode = "peek" if now-self._last_near < .6 else "hidden"
            # 主体在窗内 40..184。将其中心放在边界，探头时再向内挪 30% 身宽。
            inset = w * 144/224 * .3 if self.dock_mode == "peek" else 0.
            target = edge - w/2 + (inset if on_left else -inset)
        self.x += (target-self.x) * -math.expm1(-12*dt)
        self._sliding = abs(target-self.x) > .2
        if not self._sliding:
            self.x = target

    def _flight(self, dt, now, area, size):
        left, top, right, bottom = _body_limits(area, size)
        drag = math.exp(-.22*dt)
        self.vx *= drag
        self.vy = self.vy * drag + 1650*dt
        self.x, self.y = self.x + self.vx*dt, self.y + self.vy*dt
        impact = 0.
        if (self.x <= left and self.vx < 0) or (self.x >= right and self.vx > 0):
            impact = abs(self.vx)
            self.vx *= -.48
        if (self.y <= top and self.vy < 0) or (self.y >= bottom and self.vy > 0):
            impact = max(impact, abs(self.vy))
            if self.y >= bottom:
                # 小反弹转为地面滑动，让摩擦衰减水平速度后进入静止。
                if self.vy < 55:
                    self.vy = 0.
                    self.vx *= math.exp(-6*dt)
                else:
                    self.vx *= .78
            self.vy *= -.48
        self.x, self.y = _clamp(self.x, left, right), _clamp(self.y, top, bottom)
        if impact > 75:
            self._impact(now, "哎呀好痛！" if impact >= 420 else "")
        if self.y == bottom and self.vy == 0 and abs(self.vx) < 15:
            self.flying = False
            self.vx = self.vy = 0.
            self._squash()
            if min(self.x-left, right-self.x) <= 28:
                self.dock_side = "left" if self.x-left <= right-self.x else "right"
                self.dock_mode = "hidden"

    def _stroll(self, dt, now, area, size, neighbors):
        if self._stroll_until is None or (self.walking and now >= self._stroll_until):
            self.walk_started = None
            self._stroll_until = now + random.uniform(3, 7)
        if not self.walking:
            if now >= self._stroll_until:
                self.walk_started = now
                self._stroll_until = now + random.uniform(2, 5)
                self._stroll_speed = random.uniform(58, 72)
            return

        left, _, right, _ = _body_limits(area, size)
        step = self._stroll_speed * dt * (-1 if self.facing_left else 1)
        target = _clamp(self.x + step, left, right)
        cx, cy, radius = _body_circle(self, size)
        for other, other_size in neighbors:
            ox, oy, other_radius = _body_circle(other, other_size)
            if (ox-cx)*step > 0 and math.hypot(ox-cx-(target-self.x), oy-cy) <= radius+other_radius:
                # 下一步会撞到同伴，原地让路。不要施加抛掷冲量或挪动对方。
                self.facing_left = not self.facing_left
                self.stop_stroll()
                return
        self.x = target
        if target <= left or target >= right:
            self.facing_left = target >= right

    def tick(self, dt, now, area, size, state, cursor=None, physics=True, *,
             stroll=True, hovered=False, neighbors=()):
        self._now, self._area = now, area
        if (stroll and state in ("idle", "done", "offline") and not hovered and not self.dragging
                and not self.flying and not self.dock_side and not self.pose):
            self._stroll(min(.1, max(0., dt)), now, area, size, neighbors)
        else:
            self.stop_stroll()
        if self.dragging:
            self._decay_energy(now)
            # 没有 WM_MOUSEMOVE 的静止拖拽也应消退摆角；不要将未来时间写回采样队列。
            if now-self._samples[-1][0] >= .1:
                self.vx = self.vy = 0.
        elif self.dock_side:
            self._dock(dt, now, area, size, state, cursor)
        if not physics:
            self.flying = False
            if not self.dragging:
                self.vx = self.vy = 0.
        # 消息延迟后的大步长拆分，避免弹簧数值发散。UI 正常以 1/120s 子步调用。
        remaining = min(.25, max(0., dt))
        while remaining > 1e-9:
            step = min(remaining, 1/120)
            remaining -= step
            if self.flying:
                self._flight(step, now, area, size)
            target = _clamp(-self.vx/32, -28, 28) if self.dragging else 0.
            self._angular_speed += (125*(target-self.tilt_deg) - 13*self._angular_speed)*step
            self.tilt_deg = _clamp(self.tilt_deg + self._angular_speed*step, -28, 28)
            self._stretch_speed += (210*(1-self.scale_y) - 18*self._stretch_speed)*step
            self.scale_y += self._stretch_speed*step
            self.scale_x = 2 - self.scale_y
        if abs(self._angular_speed) < .05 and abs(self.tilt_deg) < .01:
            self._angular_speed = self.tilt_deg = 0.
        if abs(self._stretch_speed) < .002 and abs(1-self.scale_y) < .0005:
            self.scale_x = self.scale_y = 1.
            self._stretch_speed = 0.


def collide(a, b, size_a, size_b, now):
    """等质量圆形碰撞体；手持角色是由鼠标约束的运动学物体。"""
    if any(p.dock_mode == "hidden" and not p.dragging for p in (a, b)):
        return False
    ax, ay, ra = _body_circle(a, size_a)
    bx, by, rb = _body_circle(b, size_b)
    dx, dy = bx-ax, by-ay
    distance = math.hypot(dx, dy)
    radius = ra+rb
    overlap = radius-distance
    if overlap <= 0 or (a.dragging and b.dragging):
        return False
    if (a.dock_side and a.dock_side == b.dock_side and not (a.dragging or b.dragging)):
        # 同侧探头的横坐标由贴边动画控制，两只角色沿边缘上下错开。
        nx, ny = 0., 1. if dy >= 0 else -1.
        overlap = math.sqrt(max(0., radius*radius-dx*dx)) - abs(dy)
    elif distance:
        nx, ny = dx/distance, dy/distance
    else:
        dx, dy = a.vx-b.vx, a.vy-b.vy
        speed = math.hypot(dx, dy)
        nx, ny = (dx/speed, dy/speed) if speed else (1., 0.)
    ia, ib = int(not a.dragging), int(not b.dragging)
    correction = overlap/(ia+ib)
    a.x, a.y = a.x-correction*ia*nx, a.y-correction*ia*ny
    b.x, b.y = b.x+correction*ib*nx, b.y+correction*ib*ny
    for p, size in ((a, size_a), (b, size_b)):
        if p._area and not p.dragging:
            left, top, right, bottom = _body_limits(p._area, size)
            if not p.dock_side:
                p.x = _clamp(p.x, left, right)
            p.y = _clamp(p.y, top, bottom)
    approach = (a.vx-b.vx)*nx + (a.vy-b.vy)*ny
    if approach <= 0:
        return False
    impulse = 1.65*approach/(ia+ib)
    for p, sign, free, line in ((a, -1, ia, "不好意思没刹住！"), (b, 1, ib, "哎呀撞到我啦！")):
        if free:
            p._undock()
            p.vx += sign*impulse*nx
            p.vy += sign*impulse*ny
            p.flying = True
        p._impact(now, line)
    return True
