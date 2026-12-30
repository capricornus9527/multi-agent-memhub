"""独立脚本与包入口共用的路径和单行 JSON 协议。"""
from pathlib import Path
import os
import sys
import time

if not __package__ and not sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


def arguments(parser, argv=None):
    parser.add_argument("--root", type=Path)
    parser.add_argument("--isolated", action="store_true")
    return parser.parse_args(argv)


def authorized(root, *, source=None, isolated=False):
    from memhub.config import runtime
    from addons.pet.provider_runner import sampling_allowed

    paths = runtime(root if root is not None else os.getenv("MEMHUB_TEST_ROOT"), isolated=isolated)
    return paths if sampling_allowed(paths, source=source) else None


def sample_path(paths, path):
    from memhub.config import checked_path
    from memhub.models import invalid

    if not paths.isolated:
        invalid("仅隔离模式允许显式指定模拟来源")
    return checked_path(paths.external(path))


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
