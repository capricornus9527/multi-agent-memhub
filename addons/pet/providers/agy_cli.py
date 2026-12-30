"""按 Gemini 或 Claude 第三方池读取当前 Cockpit 账户的 Antigravity 额度。"""
import argparse
import json
import os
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

from memhub.host_readers import read_antigravity_quota


def probe(mode, pool, *, cockpit_dir=None, now=None, root=None, isolated=False):
    paths = _common.authorized(root, isolated=isolated)
    if paths is None:
        return _common.output("antigravity", mode, pool=pool, reason="未启用采样")
    if mode != "quota":
        return _common.output("antigravity", mode, reason="本机 Cockpit 仅提供额度")
    directory = cockpit_dir or os.environ.get("MEMHUB_PET_COCKPIT_DIR")
    if paths.isolated or cockpit_dir is not None:
        directory = _common.sample_path(paths, directory or paths.user_root / "data/pet/cockpit")
    else:
        directory = directory or Path.home() / ".cockpit_tools"
    windows, stamp = read_antigravity_quota(directory, time.time() if now is None else now, pool)
    name = "Gemini" if pool == "gemini" else "Claude（第三方）"
    labels = {"primary": f"{name} 5 小时", "secondary": f"{name} 本周"}
    items = _common.window_items(windows, labels)
    return _common.output("antigravity", mode, pool=pool, items=items, updated_at=stamp,
                          reason=None if items else "当前账户暂无可用额度窗口")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("quota", "status"), required=True)
    parser.add_argument("--pool", choices=("gemini", "claude"), default="gemini")
    parser.add_argument("--cockpit-dir")
    args = _common.arguments(parser)
    print(json.dumps(probe(args.mode, args.pool, cockpit_dir=args.cockpit_dir,
                           root=args.root, isolated=args.isolated)))


if __name__ == "__main__":
    main()
