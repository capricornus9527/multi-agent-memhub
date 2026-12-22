"""从 WorkBuddy 项目 JSONL 投影已记录的请求状态和模型窗口用量。"""
import argparse
import json
from pathlib import Path
import time

if __package__:
    from . import _common
else:
    import _common

from addons.pet.collectors import _plain_file, _recent_lines
from addons.pet.protocol import clean_metadata


def _number(value):
    return type(value) in (int, float) and 0 <= value < 1e18


def _stamp(value):
    if isinstance(value, str) and len(value) <= 16 and value.isascii() and value.isdigit():
        value = int(value)
    if _number(value) and value > 0:
        return value / 1000 if value > 1e11 else value
    return 0


def _records(directory, *, on_log=None):
    projects = directory / "projects"
    if projects.resolve() != projects.absolute():
        if on_log is not None:
            raise OSError("WorkBuddy 项目目录已重定向")
        return
    candidates = []
    for folder in projects.iterdir() if on_log is not None else projects.glob("*"):
        if folder.is_symlink() or folder.is_junction():
            if on_log is not None:
                on_log()
            continue
        if not folder.is_dir():
            continue
        for path in folder.iterdir() if on_log is not None else folder.glob("*.jsonl"):
            if path.suffix.lower() != ".jsonl":
                continue
            if on_log is not None:
                on_log()
            try:
                if _plain_file(path):
                    candidates.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
    for _, path in sorted(candidates, reverse=True)[:16]:
        try:
            with path.open("rb") as stream:
                for raw in _recent_lines(stream):
                    if b'"providerData"' not in raw and b'"conversationRequestId"' not in raw:
                        continue
                    try:
                        row = json.loads(raw)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(row, dict):
                        data = row.get("providerData")
                        yield row, data if isinstance(data, dict) else {}
        except OSError:
            continue


def _state(row):
    kind = row.get("type")
    if kind == "message" and row.get("role") == "assistant":
        if row.get("status") == "completed":
            return "done"
        if row.get("status") in ("incomplete", "failed", "error"):
            return "error"
    if kind in ("message", "reasoning", "function_call", "function_call_result"):
        return "working"
    return None


def _runs(records, now):
    requests = {}
    models = {}
    for row, data in records:
        session = clean_metadata(row.get("sessionId"))
        run = clean_metadata(data.get("conversationRequestId")) or clean_metadata(row.get("conversationRequestId"))
        stamp = _stamp(row.get("timestamp"))
        state = _state(row)
        if not session or not run or not state or not 0 < stamp <= now:
            continue
        key = session, run
        # providerData.model 能揭示 fast-model 等选择器实际执行的模型。
        model = (clean_metadata(data.get("model"), model=True)
                 or clean_metadata(data.get("requestModelId"), model=True)
                 or clean_metadata(row.get("requestModelId"), model=True)
                 or clean_metadata(data.get("requestModelName"), model=True)
                 or clean_metadata(row.get("requestModelName"), model=True))
        if model and (key not in models or stamp > models[key][0]):
            models[key] = stamp, model
        if key in requests and requests[key]["updated_at"] >= stamp:
            continue
        tool = clean_metadata(row.get("name")) if row.get("type") == "function_call" else ""
        if state == "working" and now - stamp >= 180:
            state = "idle"
        requests[key] = dict(session_id=session, run_id=run, state=state, tool=tool, updated_at=stamp)
    latest = sorted(requests.values(), key=lambda r: r["updated_at"], reverse=True)[:32]
    for item in latest:
        key = item["session_id"], item["run_id"]
        item["model"] = models.get(key, (0, ""))[1]
    return latest


def _usage(records, now):
    windows = {}
    latest_credit = None
    for row, data in records:
        stamp = _stamp(row.get("timestamp"))
        if not 0 < stamp <= now:
            continue
        usage = data.get("rawUsage")
        if not isinstance(usage, dict):
            continue
        credit = usage.get("credit")
        if _number(credit) and (latest_credit is None or stamp > latest_credit[0]):
            latest_credit = stamp, credit
        quota = usage.get("quota")
        if not isinstance(quota, dict):
            continue
        model = clean_metadata(quota.get("model"), model=True)
        used, reset = quota.get("percent"), _stamp(quota.get("reset_at"))
        if model and _number(used) and used <= 100 and reset > now:
            if model not in windows or windows[model][0] < stamp:
                windows[model] = stamp, dict(label=f"{model} 窗口剩余", remaining_percent=100 - used,
                                             resets_at=int(reset))
    entries = sorted(windows.values(), key=lambda pair: pair[0], reverse=True)[:8]
    if latest_credit is not None:
        stamp, credit = latest_credit
        entries.append((stamp, dict(label="最近一次模型调用用量", text=f"{credit:g} 积分")))
    if entries:
        return _common.output("workbuddy", "quota", items=[item for _, item in entries],
                              updated_at=max(stamp for stamp, _ in entries))
    return _common.output("workbuddy", "quota", reason="未发现有效的模型窗口或调用用量")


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
