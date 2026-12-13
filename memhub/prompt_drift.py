"""仅供 MCP 的轻提醒与显式检查时的本机回执清理。"""
import os
from pathlib import Path
import re

from .catalog import open_file, plain_file, verified_info
from .inbox import _delete_handle
from .models import HubError, invalid
from .prompts import (HOST_LAYOUTS, _affected, _local_dir, _overlap, _pinned_dir, evaluate_prompts,
                      get_prompt_roots, validate_host_id)

_RECEIPT = re.compile(r"([0-9a-f]{16})\.[a-z][a-z0-9_-]*\.seen")


def _seen_dir(root, roots, *, create):
    data = _local_dir(root)
    for raw in roots.values():
        path = Path(raw)
        if _overlap(path, data) or _overlap(path.resolve(), data):
            invalid("回执目录不能与宿主目录重叠")
    return _pinned_dir(root, "drift_seen", create=create)


def snapshot_seen(root, *, layouts=HOST_LAYOUTS):
    snapshot = set()
    try:
        if not _local_dir(root, "drift_seen").exists():
            return snapshot
        roots = get_prompt_roots(root, layouts=layouts)["host_roots"]
        with _seen_dir(root, roots, create=False) as directory:
            for path in directory.iterdir():
                if not _RECEIPT.fullmatch(path.name):
                    continue
                try:
                    info = plain_file(path)
                    snapshot.add((path.name, info.st_ino, info.st_mtime_ns))
                except (OSError, HubError):
                    continue
    except (OSError, HubError, ValueError):
        pass
    return snapshot


def cleanup_stale_seen(root, *, active_fp, snapshot=None, layouts=HOST_LAYOUTS):
    if snapshot is None:
        snapshot = snapshot_seen(root, layouts=layouts)
    if not snapshot:
        return 0
    removed = 0
    try:
        roots = get_prompt_roots(root, layouts=layouts)["host_roots"]
        with _seen_dir(root, roots, create=False) as directory:
            for name, inode, stamp in snapshot:
                match = _RECEIPT.fullmatch(name)
                if not match or match[1] == active_fp:
                    continue
                path = directory / name
                try:
                    expected = plain_file(path)
                    with open_file(path, delete=True) as stream:
                        info = verified_info(stream, expected)
                        if (info.st_ino, info.st_mtime_ns) != (inode, stamp):
                            continue
                        _delete_handle(stream)
                    removed += 1
                except (OSError, HubError):
                    continue
    except (OSError, HubError, ValueError):
        pass
    return removed


class PromptDriftWatcher:
    def __init__(self):
        self.cache = {}

    def check_for_meta(self, root, *, agent, layouts=HOST_LAYOUTS):
        try:
            host = agent.strip().lower()
            if host == "user" or host not in layouts:
                return None
            validate_host_id(host, layouts=layouts)
            roots = get_prompt_roots(root, layouts=layouts)["host_roots"]
            if len(roots) < 2 or host not in roots:
                return None
            report = evaluate_prompts(root, layouts=layouts, cache=self.cache)
            fp = report["drift_fp"]
            if not fp or report["host_roots"] != roots:
                return None
            summary = [{key: item[key] for key in ("asset_id", "status", "warnings")}
                       for item in report["assets"].values() if _affected(item)]
            with _seen_dir(root, roots, create=True) as directory:
                fd = os.open(directory / f"{fp}.{host}.seen", os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
            return dict(drift_fp=fp, host=host, assets=summary, command="hub.py prompts brief")
        except FileExistsError:
            return None
        except Exception:
            # 可选提醒不能改变已成功的 memory_meta 结果。
            return None
