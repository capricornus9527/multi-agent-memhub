"""桌宠落盘协议。时间为 Unix 秒，启用标记是采集开关的唯一依据。"""
from contextlib import nullcontext
from enum import StrEnum
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

from memhub.models import HubError, invalid
from memhub.config import data_path, runtime

from .model_router import clean_model_name, validate_model_mappings


class PetState(StrEnum):
    OFFLINE = "offline"
    IDLE = "idle"
    WORKING = "working"
    WAITING_INPUT = "waiting_input"
    DONE = "done"
    ERROR = "error"


SUPPORTED_STATES = tuple(state.value for state in PetState)
INTERACTION_SCRIPTS = ("delegate_supervise", "handoff", "cheer")
_LABELS = dict(delegate_supervise="派单督工", handoff="任务交接", cheer="协同鼓励")


def default_config():
    return dict(enabled=False, sound_enabled=False, poll_interval_sec=2.0,
                collapsed=False, positions={}, hidden_platforms=[], desktop_scale=1.0,
                desktop_positions={}, desktop_mini_helper=True, desktop_physics=True, desktop_stroll=True,
                custom_process_rules={}, pack_bindings={}, stage_cast=[], llm=default_llm_config(),
                permissions=dict(sample=False, sessions=False, session_sources=[], network=False,
                                 background=False, model=False, context=False),
                summon_mode="on_demand", idle_hide_sec=300, model_mappings={}, providers_file="")


def default_llm_config():
    return dict(enabled=False, base_url="", model="", cooldown_sec=900, use_memhub_context=False)


def validate_llm(settings):
    if not isinstance(settings, dict) or settings.keys() - default_llm_config().keys():
        invalid("LLM 设置含未知字段")
    for key, value in settings.items():
        if key in ("enabled", "use_memhub_context") and type(value) is not bool:
            invalid("LLM 开关须为布尔值")
        if key == "cooldown_sec" and (type(value) is not int or not 60 <= value <= 7200):
            invalid("台词冷却须为 60 至 7200 秒的整数")
        if key in ("base_url", "model") and (not isinstance(value, str) or len(value) > 512
                or value != value.strip() or not value.isprintable() and value != ""):
            invalid("模型或接口地址无效")
        if key == "base_url" and value:
            try:
                parts = urlsplit(value)
                parts.port  # 非法端口会抛出 ValueError
                valid = (parts.scheme in ("http", "https") and parts.hostname and
                         parts.username is None and not parts.query and not parts.fragment
                         and "\\" not in value and not any(c.isspace() for c in value))
            except ValueError:
                valid = False
            if not valid:
                invalid("接口须为不含凭据、查询参数和片段的 HTTP(S) 地址")


def _local(path):
    if path.is_symlink() or path.is_junction() or path.is_file() and path.stat().st_nlink != 1:
        raise ValueError(f"桌宠数据路径不能重定向：{path.name}")
    return path


def pet_dir(root):
    return data_path(runtime(root).user_root, "data", "pet")


def is_enabled(root):
    return _local(pet_dir(root) / "enabled").is_file()


def permission(root, name, *, source=None):
    grants = read_config_readonly(root)["permissions"]
    if name == "sessions" and source is not None:
        if source in ("qoder-cn", "qoder"):
            source = "qoder_cn"
        return grants["sample"] and grants["sessions"] and source in grants["session_sources"]
    if name == "network":
        return grants["sample"] and grants["network"] and source == "qoder_cn"
    return grants.get(name) is True


def _read_object(path, *, strict=False):
    # Windows 原子换票据或删除旧文件的短瞬间，读取也可能遇到共享冲突。
    for delay in (0.01, 0.03, 0.1, None):
        try:
            value = json.loads(_local(path).read_text("utf-8-sig"))
            break
        except PermissionError:
            if os.name != "nt" or delay is None:
                raise
            time.sleep(delay)
        except FileNotFoundError:
            return {}
        except (ValueError, RecursionError):
            if strict:
                invalid(f"{path.name} 无法解析，请修复后再保存，原文件已保留")
            return {}
    if strict and not isinstance(value, dict):
        invalid(f"{path.name} 顶层须为 JSON 对象，原文件已保留")
    return value if isinstance(value, dict) else {}


def _validate_preference(name, value):
    from memhub.platforms import validate_platform_id
    if name in ("sound_enabled", "collapsed", "desktop_mini_helper", "desktop_physics", "desktop_stroll"):
        if type(value) is not bool:
            invalid(f"{name} 须为布尔值")
    elif name == "poll_interval_sec":
        if type(value) not in (int, float) or not 0.5 <= value <= 300:
            invalid("采样间隔须为 0.5 至 300 秒")
    elif name == "desktop_scale":
        if type(value) not in (int, float) or not 0.6 <= value <= 2.0:
            invalid("桌面缩放须在 0.6 到 2.0 之间")
    elif name == "summon_mode":
        if value not in ("on_demand", "always"):
            invalid("召唤模式须为 on_demand 或 always")
    elif name == "idle_hide_sec":
        if type(value) is not int or not 0 <= value <= 86400:
            invalid("空闲隐藏时间须为 0..86400 秒的整数")
    elif name == "model_mappings":
        validate_model_mappings(value)
    elif name == "providers_file":
        if not isinstance(value, str) or len(value) > 512:
            invalid("提供方配置文件须为相对路径或空字符串")
        if value:
            parts = value.replace("\\", "/").split("/")
            if (PureWindowsPath(value).anchor or not value.isprintable()
                    or re.search(r'[<>:"|?*]', value) or parts[-1] == "."
                    or any(not p or (p != "." and p.endswith((" ", "."))) or PureWindowsPath(p).is_reserved()
                           for p in parts)):
                invalid("提供方配置文件须为安全相对路径")
    elif name == "pack_bindings":
        if not isinstance(value, dict) or len(value) > 64:
            invalid("平台形象绑定须为按平台 ID 索引的对象，最多 64 条")
        for platform, pack in value.items():
            validate_platform_id(platform)
            if pack != "":
                validate_platform_id(pack)
    elif name == "desktop_positions":
        if not isinstance(value, dict) or len(value) > 64:
            invalid("桌面坐标须为按平台 ID 索引的对象，最多保存 64 个位置")
        for key, point in value.items():
            validate_platform_id(key)
            if (not isinstance(point, dict) or point.keys() != {"x", "y"}
                    or any(type(n) is not int or abs(n) > 131072 for n in point.values())):
                invalid("桌面像素坐标须为 -131072..131072 的整数")
    elif name in ("hidden_platforms", "stage_cast"):
        if not isinstance(value, list):
            invalid("角色选择须为 ID 列表")
        for key in value:
            validate_platform_id(key)
        if name == "stage_cast" and (len(value) != len(set(value)) or len(value) > 32):
            invalid("工作室最多可选择 32 个不同的角色")
    elif name == "llm":
        validate_llm(value)
    elif name == "permissions":
        if (not isinstance(value, dict) or value.keys() - default_config()["permissions"].keys()
                or any(type(v) is not bool for k, v in value.items() if k != "session_sources")):
            invalid("桌宠授权须逐项指定布尔开关")
        sources = value.get("session_sources", [])
        if not isinstance(sources, list) or len(sources) > 64:
            invalid("请逐项选择会话来源")
        for source in sources:
            validate_platform_id(source)
    elif name in ("positions", "custom_process_rules"):
        if not isinstance(value, dict):
            invalid(f"{name} 须为按平台 ID 索引的对象")
        for key, item in value.items():
            validate_platform_id(key)
            if name == "positions":
                if (not isinstance(item, dict) or item.keys() != {"x", "y"}
                        or any(type(n) not in (int, float) or not 0 <= n <= 1 for n in item.values())):
                    invalid("工位坐标 x、y 须在 0..1 之间")
            else:
                names = [item] if isinstance(item, str) else item
                if not isinstance(names, list) or any(
                    not isinstance(n, str) or not n.strip() or len(n) > 255
                    or any(ord(ch) < 32 or ch in '/\\:*?"<>|' for ch in n) for n in names
                ):
                    invalid("自定义进程规则须为进程文件名或文件名列表")
    else:
        invalid("桌宠配置项无效")


def read_config_readonly(root, *, preserve_invalid=None):
    """只返回有效偏好。写入方额外保留未修改的异常字段，损坏的文档禁止覆盖。"""
    config = default_config()
    stored = _read_object(pet_dir(root) / "config.json", strict=preserve_invalid is not None)
    if isinstance(stored.get("sampling_epoch"), str) and re.fullmatch("[0-9a-f]{32}", stored["sampling_epoch"]):
        config["sampling_epoch"] = stored["sampling_epoch"]
    for key in config:
        if key in ("enabled", "sampling_epoch") or key not in stored:
            continue
        try:
            _validate_preference(key, stored[key])
        except HubError:
            if preserve_invalid is not None:
                preserve_invalid[key] = stored[key]
            continue
        if key == "pack_bindings":
            config[key] = {platform: pack for platform, pack in stored[key].items() if pack}
        else:
            config[key] = {**config[key], **stored[key]} if key in ("llm", "permissions") else stored[key]
    if not config["permissions"]["model"]:
        config["llm"]["enabled"] = False
    if not config["permissions"]["context"]:
        config["llm"]["use_memhub_context"] = False
    config["enabled"] = is_enabled(root)
    return config


def read_state_readonly(root):
    snapshot = _read_object(pet_dir(root) / "state.json")
    if "platforms" in snapshot:
        snapshot.setdefault("characters", [])
    return snapshot


def read_acknowledgements(root):
    return _read_object(pet_dir(root) / "acknowledged.json")


def custom_packs_dir(root):
    return _local(pet_dir(root) / "custom_packs")


def atomic_write_json(path, value):
    """调用方持有目录，完整编码后才发布；短暂共享冲突最多重试三次。"""
    path = _local(Path(path))
    content = json.dumps(value, ensure_ascii=False, allow_nan=False,
                         separators=(",", ":")) + "\n"
    temp = path.with_name(f".{uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        for delay in (0.01, 0.03, 0.1, None):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if delay is None:
                    raise
                time.sleep(delay)
    finally:
        temp.unlink(missing_ok=True)


def _switch_lock(directory, timeout):
    from memhub.db import file_lock
    return file_lock(_local(directory / ".config.lock"), timeout=timeout)


def set_enabled(root, enabled):
    directory = pet_dir(root)
    if not enabled and not directory.is_dir():
        return default_config()
    directory.mkdir(parents=True, exist_ok=True)
    with _switch_lock(directory, timeout=2):
        marker = _local(directory / "enabled")
        if not enabled:
            # 即使配置损坏，也必须能撤销唯一的采集开关。
            marker.unlink(missing_ok=True)
        retained = {}
        try:
            config = read_config_readonly(root, preserve_invalid=retained)
        except HubError:
            if enabled:
                raise
            return read_config_readonly(root)
        config["enabled"] = bool(enabled)
        if enabled:
            _local(directory / "events").mkdir(exist_ok=True)
        atomic_write_json(directory / "config.json", {**config, **retained})
        if enabled and not marker.is_file():
            atomic_write_json(marker, True)
    return config


def update_config(root, changes):
    """校验并原子更新偏好。工位按平台合并，允许多个窗口同时拖拽。"""
    if not isinstance(changes, dict) or not changes:
        invalid("桌宠配置项无效")
    for key, value in changes.items():
        _validate_preference(key, value)
    directory = pet_dir(root)
    desktop_change = any(key.startswith("desktop_") for key in changes)

    def check_desktop():
        if desktop_change and not is_enabled(root):
            from .desktop.manager import desktop_is_running
            if not desktop_is_running(root):
                raise HubError("INVALID_STATE", "请先开启办公区或放出桌面角色")

    check_desktop()
    directory.mkdir(parents=True, exist_ok=True)
    with _switch_lock(directory, timeout=2):
        check_desktop()
        retained = {}
        config = read_config_readonly(root, preserve_invalid=retained)
        for key in changes:
            retained.pop(key, None)
        if changes.get("desktop_positions"):
            positions = {**config["desktop_positions"], **changes["desktop_positions"]}
            _validate_preference("desktop_positions", positions)
            changes = dict(changes, desktop_positions=positions)
        if "positions" in changes:
            changes = dict(changes, positions={**config["positions"], **changes["positions"]})
        if "pack_bindings" in changes:
            bindings = {**config["pack_bindings"], **changes["pack_bindings"]}
            bindings = {platform: pack for platform, pack in bindings.items() if pack}
            _validate_preference("pack_bindings", bindings)
            changes = dict(changes, pack_bindings=bindings)
        if "permissions" in changes:
            if changes["permissions"].keys() & {"model", "context"}:
                invalid("模型及记忆授权须在台词设置中按目的端确认")
            changes = dict(changes, permissions={**config["permissions"], **changes["permissions"]})
        if any(changes.get(k, config[k]) != config[k] for k in ("permissions", "providers_file")):
            config["sampling_epoch"] = uuid4().hex
        if "llm" in changes:
            options = changes["llm"]
            if options.get("enabled") or options.get("use_memhub_context"):
                invalid("请通过台词设置确认模型和记忆权限")
            settings = {**config["llm"], **options}
            if any(settings[k] != config["llm"][k] for k in ("base_url", "model")):
                settings.update(enabled=False, use_memhub_context=False)
            grants = dict(changes.get("permissions", config["permissions"]))
            if not settings["enabled"]:
                grants["model"] = False
            if not settings["use_memhub_context"]:
                grants["context"] = False
            changes = dict(changes, llm=settings, permissions=grants)
        config.update(changes)
        atomic_write_json(directory / "config.json", {**config, **retained})
        return config


def acknowledge_done(root, platform, *, petted=False):
    """确认时间与摸头信号一起发布，旧的完成提醒不会在动作过期后重新出现。"""
    if not is_enabled(root):
        return None
    directory = pet_dir(root)
    with _switch_lock(directory, timeout=2):
        if not is_enabled(root):
            return None
        latest = read_acknowledgements(root)
        entry = dict(id=uuid4().hex, created_at=time.time(), petted=petted)
        latest[_platform(platform)] = entry
        atomic_write_json(directory / "acknowledged.json", latest)
        if petted:
            from .dialogue import record_counter_locked
            record_counter_locked(root, platform, "pats")
        return entry["id"]


def _platform(value):
    # 平台 ID 和平台注册表的 agent 别名均可用作事件源。
    from memhub.platforms import validate_agent
    return validate_agent(value)


def clean_tool_name(value):
    """仅接受单个工具标识符。先检查完整输入，避免截断时误收路径或参数。"""
    if not isinstance(value, str):
        return ""
    name = value.strip()
    return name[:64] if re.fullmatch(r"[\w][\w.-]*", name) else ""


def clean_metadata(value, *, model=False):
    """仅收取有界的单个标识符；保留原始大小写以便区分会话与请求。"""
    if model:
        return clean_model_name(value)
    if not isinstance(value, str) or len(value) > 128:
        return ""
    name = value.strip(" ")
    return name if re.fullmatch(r"[\w][\w.:@+-]*", name) else ""


def append_event(root, event=None, *, force=False, automatic=False, **fields):
    """发布活动或联动，返回是否写入。事件文件名和 ID 由本地生成。"""
    if automatic:
        force = False
    if not force and not is_enabled(root):
        return False
    data = {**(event or {}), **fields}
    kind = data.get("type", "activity")
    ttl = data.get("ttl_sec", 120)
    if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("事件有效期须为有限正数")
    created = data.get("created_at", time.time())
    if type(created) not in (int, float) or not math.isfinite(created):
        raise ValueError("事件创建时间须为 Unix 秒")
    item = dict(id=uuid4().hex, type=kind, created_at=created, ttl_sec=ttl)
    if kind == "interaction":
        script = data.get("script")
        if script not in INTERACTION_SCRIPTS:
            raise ValueError("未知的跨宠剧本")
        label = data.get("label") or _LABELS[script]
        if not isinstance(label, str) or len(label) > 128:
            raise ValueError("联动标签最长 128 字")
        item.update(from_platform=_platform(data.get("from_platform")),
                    to_platform=_platform(data.get("to_platform")), script=script, label=label)
    elif kind == "activity":
        state = data.get("state")
        if state not in SUPPORTED_STATES:
            raise ValueError("未知的桌宠状态")
        item.update(platform=_platform(data.get("platform")), state=state)
        if item["platform"] == "antigravity":
            number = data.get("invocation_num")
            if type(number) is int and 0 <= number < 2**63:
                item["invocation_num"] = number
        if (item["platform"] in ("qoder_cn", "qoder-cn", "qoder")
                and state == "idle" and data.get("model_selected") is True):
            item["model_selected"] = True
            previous = clean_metadata(data.get("from_model"), model=True)
            if previous:
                item["from_model"] = previous
        if item["platform"] in ("antigravity", "qoder_cn", "qoder-cn", "qoder"):
            if state == "working" and data.get("tool_heartbeat") is True:
                item["tool_heartbeat"] = True
            if state in ("done", "idle", "error") and data.get("run_finished") is True:
                item["run_finished"] = True
        for key in ("model", "session_id", "run_id"):
            raw = data.get(key)
            if raw is None or raw == "":
                continue
            value = clean_metadata(raw, model=key == "model")
            if value:
                item[key] = value
            elif key != "model":
                # 不把错误的精确释放请求降级为整个会话的释放。
                raise ValueError("会话或请求 ID 无效")
        if "tool_name" in data:
            tool = data["tool_name"]
            if not isinstance(tool, str) or not re.fullmatch(r"[\w.:-]{1,256}", tool):
                raise ValueError("工具名无效")
            item["tool_name"] = tool
    else:
        raise ValueError("未知的桌宠事件类型")
    directory = pet_dir(root)
    with nullcontext() if force else _switch_lock(directory, timeout=0.2):
        if not force and not _local(directory / "enabled").is_file():
            return False
        if automatic:
            if not permission(root, "sample"):
                return False
            if not permission(root, "sessions", source=item["platform"]):
                for name in ("session_id", "run_id", "from_model", "model", "invocation_num",
                             "tool_heartbeat", "model_selected", "run_finished"):
                    item.pop(name, None)
        events = _local(directory / "events")
        events.mkdir(parents=True, exist_ok=True)
        atomic_write_json(events / (item["id"] + ".json"), item)
        if not force and kind == "activity" and state == "done":
            from .dialogue import record_counter_locked
            record_counter_locked(root, item["platform"], "rounds")
    return True


def record_mcp_activity(root, agent, tool_name, phase, *, ok=True):
    """MCP 热路径，只记录工具名与状态。上报失败不影响工具调用。"""
    try:
        if not is_enabled(root):
            return False
        states = {"start": "working", "begin": "working", "before": "working",
                  "end": "done", "finish": "done", "after": "done"}
        state = states.get(phase, phase) if ok else "error"
        return append_event(root, platform=agent, state=state, tool_name=tool_name, automatic=True)
    except Exception:
        return False
