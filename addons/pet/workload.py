"""每个角色独立追踪一波并发任务。时间由渲染器的单调时钟提供。"""
from dataclasses import dataclass

from .animation_spec import shared_spec
from .dialogue import workload_line


_DEFAULTS = shared_spec()["workload"]
RELIEF_SECONDS = _DEFAULTS["relief_duration_ms"] / 1000
LINE_COOLDOWN = _DEFAULTS["line_cooldown_ms"] / 1000
OVERLOAD_INTERVAL = _DEFAULTS["overload_interval_ms"] / 1000


@dataclass(frozen=True, slots=True)
class WorkloadFrame:
    level: int
    pose: str
    line: str
    peak_tasks: int
    elapsed: float


class WorkloadTracker:
    """0 空闲，1 沿用工具姿势，2–4 并发，5 收工。line 仅在触发帧返回。"""

    def __init__(self):
        self.rules = shared_spec()["workload"]
        self.level = self.peak_tasks = 0
        self.settled = False
        self._since = 0.
        self._labels = ()
        self._next_line = 0.

    @property
    def qualifies_for_relief(self):
        return self.peak_tasks >= self.rules["relief_min_peak_tasks"]

    def update(self, active_task_count, working_platform_labels, now):
        count = active_task_count if type(active_task_count) is int and active_task_count > 0 else 0
        rules = self.rules
        previous = self.level
        line = ""
        if count:
            if previous == 5:
                self.peak_tasks = previous = 0
            self.settled = False
            self.peak_tasks = max(self.peak_tasks, count)
            level = min(count, rules["max_level"])
            labels = tuple(dict.fromkeys(label.strip() for label in working_platform_labels
                                         if isinstance(label, str) and label.strip()))
            joined = len(labels) >= 2 and any(label not in self._labels for label in labels)
            if level < previous:
                self._next_line = now + rules["line_cooldown_ms"] / 1000
            if level >= 2 and (level > previous or joined or now >= self._next_line):
                line = workload_line(level, count, labels, self.peak_tasks)
                self._next_line = now + rules["line_cooldown_ms"] / 1000
            self._labels = labels
        elif self.qualifies_for_relief and (
                previous != 5 or now < self._since + rules["relief_duration_ms"] / 1000):
            level = 5
            if previous != 5:
                line = workload_line(level, 0, (), self.peak_tasks)
        else:
            if previous == 5:
                self.settled = True
            level = self.peak_tasks = 0
        if not count:
            self._labels = ()

        if level != self.level:
            self.level = level
            self._since = now
        elapsed = max(0., now - self._since)
        pose = rules["level_poses"].get(str(level), "")
        if level == 4:
            index = int(elapsed * 1000 / rules["overload_interval_ms"]) % 2
            pose = rules["overload_poses"][index]
        elif level == 5:
            pose = rules["relief_pose"]
        return WorkloadFrame(level, pose, line, self.peak_tasks, elapsed)
