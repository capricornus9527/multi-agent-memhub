"""独立脚本与包入口共用的路径和单行 JSON 协议。"""
from pathlib import Path
import sys
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


def output(platform, mode, *, items=None, runs=None, pool="", reason=None, updated_at=None):
    report = dict(ok=reason is None, platform=platform,
                  updated_at=time.time() if updated_at is None else updated_at)
    if mode == "quota":
        report.update(pool=pool, items=items or [])
    else:
        report["runs"] = runs or []
    if reason is not None:
        report["reason"] = reason
    return report


def window_items(windows, labels):
    items = []
    for key in ("primary", "secondary"):
        window = (windows or {}).get(key)
        if window:
            item = dict(window=key, label=labels[key], remaining_percent=100 - window["used_percent"])
            item.update((k, window[k]) for k in ("resets_at", "window_minutes") if k in window)
            items.append(item)
    return items
