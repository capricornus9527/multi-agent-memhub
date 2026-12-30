"""查询 Codex 当前额度或最近回合，可作为独立 CLI 或模块运行。"""
import argparse
import hashlib
import json
import sys
import time

if __package__:
    from . import _common
else:
    if sys.flags.isolated:
        from memhub.config import ensure_pet_importable
        ensure_pet_importable()
    import _common

from addons.pet.collectors import _system_quota, read_codex_sessions
from addons.pet.providers._codex_metadata import read_codex_runs


def _status_runs(events, history, turn_models):
    """合并同一线程和回合的两份记录，保留真实活动时间与明确的模型选择。"""
    runs, ended = {}, {}
    for event in sorted(events, key=lambda item: (item["created_at"], item["id"])):
        if event.get("inferred_time"):
            continue
        session, turn, model = event["session_id"], event["run_id"], event["model"]
        key = (session, turn, None if turn else model)
        previous = runs.get(key)
        if model is None and previous and not previous.get("model_unobserved"):
            model = previous["model"]
        state = event["state"]
        if not turn and state in ("idle", "done", "error"):
            ended[session, model or ""] = event["created_at"]
        run = dict(session_id=session, run_id=turn, model=model or "",
                   state="working" if state == "waiting_input" else state,
                   tool=event["tool"], updated_at=event["created_at"])
        if state == "waiting_input":
            run["awaiting_input"] = True
        if turn and model is None:
            run["model_unobserved"] = True
        runs[key] = run

    for stored in history:
        session, turn = stored["session_id"], stored["run_id"]
        if (session, turn) in turn_models:
            stored = dict(stored, model=turn_models[session, turn])
            stored.pop("model_unobserved", None)
        key = (session, turn, None)
        logged = runs.get(key)
        if logged is None:
            runs[key] = stored
            continue
        # 两个存储的刷新时机不同。已结束的相同 UUID 不因迟到的在途样本重新开始。
        newest = max((logged, stored), key=lambda r: (r["state"] != "working", r["updated_at"]))
        observed = stored if logged.get("model_unobserved") else logged
        merged = dict(newest, model=observed["model"])
        if not observed.get("model_unobserved"):
            merged.pop("model_unobserved", None)
        else:
            merged["model_unobserved"] = True
        if newest is stored and stored["state"] == "working" and not stored["tool"]:
            merged["tool"] = logged["tool"]
        runs[key] = merged

    ordered = sorted(runs.values(), key=lambda run: run["updated_at"])
    # 未携带回合 ID 的结束事件释放同一会话、同一模型的旧任务。
    return [r for r in ordered if not r["run_id"] or
            r["updated_at"] > ended.get((r["session_id"], r["model"]), -1)][-512:]


def probe(mode, *, sessions_dir=None, live=False, now=None, root=None, isolated=False):
    paths = _common.authorized(root, source="codex", isolated=isolated)
    if paths is None:
        return _common.output("codex", mode, reason="未启用采样及会话读取")
    now = time.time() if now is None else now
    if mode == "quota":
        # 指定日志目录时只使用该目录的数据，防止混入其他账号的实时窗口。
        windows = _system_quota() if live and not paths.isolated and sessions_dir is None else {}
        windows = {key: item for key, item in windows.items() if item.get("resets_at", now + 1) > now}
        updated_at = now
        if not windows:
            sample, _ = read_codex_sessions(paths, sessions_dir, now)
            windows, updated_at = sample.quota, sample.quota_at
        labels = {"primary": "Codex 主窗口", "secondary": "Codex 次窗口"}
        items = _common.window_items(windows, labels)
        return _common.output("codex", mode, items=items, updated_at=updated_at,
                              reason=None if items else "暂无有效 Codex 额度窗口")

    # 输出最近一天的回合。每条保留原事件时间，后续采样不会给已经静默的任务续租。
    sample, events = read_codex_sessions(paths, sessions_dir, now, now - 86400)
    owner = sample.owner
    history = []
    if sessions_dir is None:
        history, db_owner = read_codex_runs(sample.folder.parent, now, owner=owner)
        sample.recover_turn_models(history, db_owner)
        if owner is None:
            owner = db_owner
    runs = _status_runs(events, history, sample.turn_models)
    report = _common.output("codex", mode, runs=runs, updated_at=now,
                            reason=None if owner is not None or runs else "无可读 Codex 会话")
    if owner and any(owner):
        # 采样器据此隔离账户切换前的租约；不向调用方暴露会话里的账户字段。
        report["scope_id"] = hashlib.sha256(json.dumps(owner).encode("utf-8")).hexdigest()
    activity = sample.task
    if runs and (not activity or runs[-1]["updated_at"] >= activity[0]):
        run = runs[-1]
        activity = run["updated_at"], "waiting_input" if run.get("awaiting_input") else run["state"]
    if activity:
        stamp, state = activity
        report["platform_activity"] = dict(state=state, updated_at=stamp)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("quota", "status"), required=True)
    parser.add_argument("--sessions-dir")
    live = parser.add_mutually_exclusive_group()
    live.add_argument("--live", action="store_true", help="允许通过 Codex app-server 查询实时额度")
    live.add_argument("--no-live", dest="live", action="store_false", help="仅查询会话额度")
    parser.set_defaults(live=False)
    args = _common.arguments(parser)
    result = probe(args.mode, sessions_dir=args.sessions_dir, live=args.live, root=args.root, isolated=args.isolated)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
