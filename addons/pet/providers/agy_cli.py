"""按 Gemini 或 Claude 第三方池读取当前 Cockpit 账户的 Antigravity 额度。"""
import argparse
import json
import os
from pathlib import Path
import time

if __package__:
    from . import _common
else:
    import _common

from addons.pet.collectors import read_antigravity_quota


def probe(mode, pool, *, cockpit_dir=None, now=None):
    if mode != "quota":
        return _common.output("antigravity", mode, reason="本机 Cockpit 仅提供额度")
    directory = cockpit_dir or os.environ.get("MEMHUB_PET_COCKPIT_DIR") or Path.home() / ".cockpit_tools"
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
    args = parser.parse_args()
    print(json.dumps(probe(args.mode, args.pool, cockpit_dir=args.cockpit_dir)))


if __name__ == "__main__":
    main()
