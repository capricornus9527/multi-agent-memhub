"""从 WorkBuddy 项目 JSONL 投影已记录的请求状态和模型窗口用量。"""
import argparse
import json
from pathlib import Path
import sys
import time

if __package__:
    from . import _common
else:
    if sys.flags.isolated:
        from memhub.config import ensure_pet_importable
        ensure_pet_importable()
    import _common

from memhub.workbuddy_records import _records, _runs, _usage as _usage_fields


def _usage(records, now):
    return _common.output("workbuddy", "quota", **_usage_fields(records, now))


def probe(mode, directory, *, root=None, isolated=False):
    paths = _common.authorized(root, source="workbuddy", isolated=isolated)
    if paths is None:
        return _common.output("workbuddy", mode, reason="未启用采样及会话读取")
    if paths.isolated or directory is not None:
        directory = _common.sample_path(paths, directory or paths.user_root / "data/pet/workbuddy")
    else:
        directory = Path.home() / ".workbuddy"
    now = time.time()
    records = _records(directory)
    if mode == "quota":
        return _usage(records, now)
    runs = _runs(records, now)
    return _common.output("workbuddy", mode, runs=runs,
                          reason=None if runs else "未发现请求状态记录")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("status", "quota"), required=True)
    parser.add_argument("--data-dir", type=Path)
    args = _common.arguments(parser)
    try:
        result = probe(args.mode, args.data_dir, root=args.root, isolated=args.isolated)
    except (OSError, ValueError, RuntimeError):
        result = _common.output("workbuddy", args.mode, reason="WorkBuddy 数据不可读")
    print(json.dumps(result, ensure_ascii=True))
