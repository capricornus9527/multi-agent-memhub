"""模型来源按证据分别展示。只使用已授权历史和本机无头成功回执。"""
from pathlib import Path
import os
import re
import sqlite3
import time

from . import history_sources
from .archive import Archive
from .archive_collectors import _pages, _default_path, collect_dsh
from .config import checked_path, data_path, test_host
from .coordination import read_state
from .models import HubError, invalid

PLATFORMS = ("codex", "antigravity", "workbuddy", "dsh")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")


def validate(platform, model):
    if platform not in PLATFORMS or not isinstance(model, str) or (model and not MODEL.fullmatch(model)):
        invalid("无效的平台或模型标识")


def _live(hub):
    runtime = hub.runtime
    profile = history_sources.default_profile(runtime, "codex")
    with history_sources.open_source("codex", profile, runtime.user_root,
            binary=history_sources.executable(runtime, "codex"), isolated=runtime.isolated,
            scratch_root=hub.db.directory, account_models=True) as client:
        for row in _pages(client, "model/list"):
            yield row.get("model") or row.get("id")


def discover(hub, platform, *, custom_id=None):
    validate(platform, "" if custom_id is None else custom_id)
    result = dict(platform=platform, default="", discovered=[], observed=[], verified=[],
                  custom=[custom_id] if custom_id else [], errors=[])
    if platform == "dsh":
        result.update(default="default", custom=[])
    archive = Archive(hub)
    live = not hub.runtime.isolated and test_host() is None

    def add(key, model):
        if isinstance(model, str) and MODEL.fullmatch(model) and model not in result[key]:
            result[key].append(model)

    if live and platform == "codex":
        try:
            for model in _live(hub):
                add("discovered", model)
        except (HubError, OSError, ValueError, RuntimeError) as exc:
            result["errors"].append("实时模型发现失败：" + type(exc).__name__)
    try:
        if platform in archive.grants():
            if archive.path.exists():
                with archive._read() as db:
                    for row in db.execute("""SELECT model_observed FROM conversations WHERE platform=?
                            AND status='active' AND model_observed IS NOT NULL
                            ORDER BY updated_at DESC LIMIT 200""", (platform,)):
                        add("observed", row[0])
            if live and platform == "workbuddy":
                from addons.pet.providers.workbuddy_cli import _records
                for _, provider in _records(checked_path(_default_path(hub.runtime, platform, "").parent)):
                    add("observed", provider.get("model"))
            if live and platform == "dsh":
                for row in collect_dsh(checked_path(_default_path(hub.runtime, platform, ""))):
                    add("observed", row["model_observed"])
    except (HubError, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        result["errors"].append("模型发现未完成：" + type(exc).__name__)
    directory = data_path(hub.root, "data", "steward")
    for path in directory.glob("account-*.json"):
        record = read_state(checked_path(path)) or {}
        if record.get("platform") == platform:
            for model, stamp in record.get("verified", {}).items():
                if (platform != "dsh" or model == "default") and stamp >= time.time() - 30 * 86400:
                    add("verified", model)
    return result


def cockpit():
    directory = checked_path(Path(os.getenv("MEMHUB_PET_COCKPIT_DIR") or Path.home() / ".cockpit_tools"))
    try:
        directory.stat()
    except FileNotFoundError:
        return None if not os.getenv("MEMHUB_PET_COCKPIT_DIR") else directory
    return directory


def local_health(hub, platform, model):
    """沿用 agy_cli 和 workbuddy_cli 的窗口解析，积分消耗不能当成剩余百分比。"""
    if platform == "dsh":
        return dict(quota_state="quota_unexposed")
    if hub.runtime.isolated or test_host() is not None:
        if platform == "workbuddy":
            return dict(quota_state="quota_unexposed")
        return dict(reason="隔离运行未连接余额探针")
    if platform == "antigravity":
        from addons.pet.providers.agy_cli import read_antigravity_quota
        directory = cockpit()
        if directory is None:
            return dict(quota_state="quota_unexposed")
        pools = ["claude" if "claude" in model.lower() else "gemini"] if model else ["gemini", "claude"]
        values = []
        for pool in pools:
            windows, _ = read_antigravity_quota(directory, time.time(), pool)
            if not windows:
                return dict(reason="Cockpit 当前账户缺少有效额度窗口：" + pool)
            values.extend(100 - window["used_percent"] for window in windows.values())
        return dict(remaining=min(values))
    if platform == "workbuddy" and platform in Archive(hub).grants():
        from addons.pet.providers.workbuddy_cli import _records, _usage
        report = _usage(_records(checked_path(_default_path(hub.runtime, platform, "").parent)), time.time())
        values = [item["remaining_percent"] for item in report["items"]
                  if type(item.get("remaining_percent")) in (int, float)
                  and (not model or model.lower() == "auto" or item["label"].startswith(model + " "))]
        if values:
            return dict(remaining=min(values))
    if platform == "workbuddy":
        return dict(quota_state="quota_unexposed")
    return dict(reason="未授权或未连接本机额度来源")
