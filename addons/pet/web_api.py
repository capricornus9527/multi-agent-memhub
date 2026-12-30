"""办公区剧场的只读快照、静态资源与显式写操作。"""
from functools import partial
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import unquote

from memhub.models import HubError, invalid
from memhub.config import checked_path
from memhub.pet_component import check_resource
from memhub.platforms import validate_platform_id

from .animation_spec import shared_spec
from .collectors import collect_snapshot, resolve_pack_id
from .daemon import daemon_status, start_daemon, stop_daemon, switch_pet
from .desktop.manager import desktop_status, reset_desktop_positions, start_desktop, stop_desktop
from .dialogue import pick_dialogue, record_social, social_summary
from .hooks import render_hooks
from .llm_chat import configure_llm, llm_status
from .packs import (STUDIO_PARTS, custom_bg_dir, custom_studio_asset, discover_packs,
                    discover_studio_desks, prepare_bg_dir, resolve_asset_path,
                    resolve_studio_asset, resolve_studio_desk)
from .protocol import (INTERACTION_SCRIPTS, SUPPORTED_STATES, acknowledge_done,
                       append_event, custom_packs_dir, read_config_readonly,
                       read_state_readonly, update_config, permission)
from .provider_runner import load_providers, run_provider_test


_STAGE = Path(__file__).parent
_STATIC = {"stage.js": ("web_stage.js", "text/javascript; charset=utf-8"),
           "crosspet.js": ("web_crosspet.js", "text/javascript; charset=utf-8"),
           "dialogue.js": ("web_dialogue.js", "text/javascript; charset=utf-8"),
           "stage.css": ("web_stage.css", "text/css; charset=utf-8")}
_MIME = {".gif": "image/gif", ".webp": "image/webp", ".png": "image/png",
         ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".apng": "image/apng", ".svg": "image/svg+xml", ".webm": "video/webm"}


def overview(root):
    config = read_config_readonly(root)
    daemon = daemon_status(root)
    enabled = config["enabled"]
    grants = config["permissions"]
    snapshot = read_state_readonly(root) if enabled and daemon["running"] and grants["sample"] else {}
    if snapshot:
        from .provider_runner import sampling_revision
        if not snapshot.get("sampling_revision") or snapshot["sampling_revision"] != sampling_revision(root):
            snapshot = {}
    sampled = snapshot.get("updated_at")
    interval = config["poll_interval_sec"]
    fresh = (type(sampled) in (int, float) and 0 <= time.time() - sampled <= 2 * interval + 5
             and snapshot.get("daemon", {}) == daemon and isinstance(snapshot.get("platforms"), list)
             and isinstance(snapshot.get("interactions"), list))
    if fresh:
        packs = discover_packs(root)
        snapshot["packs"] = packs
        for pet in snapshot["platforms"]:
            pet["pack_id"] = resolve_pack_id(pet["id"], packs, config)
    else:
        snapshot = collect_snapshot(root, process_probe=None if enabled else tuple,
                                    sessions_dir=None if enabled else False,
                                    cleanup_expired=False)
        packs = snapshot["packs"]
    return dict(enabled=enabled, config=config, snapshot=snapshot, daemon=daemon,
                workload=shared_spec()["workload"],
                social_summary=social_summary(root), llm_status=llm_status(root),
                desktop=desktop_status(root), hooks=render_hooks(root), packs=packs,
                custom_packs_dir=str(custom_packs_dir(root).absolute()),
                custom_bg_dir=str(custom_bg_dir(root)),
                studio_desks=discover_studio_desks(root),
                custom_bg_active={part: custom_studio_asset(root, part) is not None
                                  for part in STUDIO_PARTS})


def _static_bytes(filename):
    path = checked_path(_STAGE / filename)
    content = path.read_bytes()
    check_resource(_STAGE.parents[1], path, content)
    return content


def resource(root, key):
    """由已认证的 GET 路由调用。路径按段解码一次，nosniff 由 HTTP 层统一发送。"""
    if key in _STATIC:
        filename, mime = _STATIC[key]
        content = _static_bytes(filename)
        if key == "stage.js":
            content = _static_bytes("web_player.js") + b"\n" + content
        return content, mime, {}
    missing = HubError("NOT_FOUND", "剧场素材不存在")
    if not key.startswith(("asset/", "studio/")):
        raise missing
    try:
        if key.startswith("studio/"):
            # 管理台禁止资源查询参数，刷新编号只参与浏览器 URL 区分。
            match = re.fullmatch(r"studio/(day|night|desk(?:/([^/]+))?)(?:/v/[1-9][0-9]*)?", key)
            if not match:
                raise missing
            resolve = (partial(resolve_studio_desk, root, match[2]) if match[2]
                       else partial(resolve_studio_asset, root, match[1]))
        else:
            key = re.sub(r"(\.(?i:webp|png))/v/[1-9][0-9]*\Z", r"\1", key)
            parts = [unquote(segment, errors="strict") for segment in key[6:].split("/")]
            if (len(parts) < 3 or re.search(r"%(?![a-fA-F0-9]{2})", key)
                    or any("/" in part or "\\" in part for part in parts)):
                raise missing
            source, pack_id, *names = parts
            resolve = partial(resolve_asset_path, root, source, pack_id, "/".join(names))
        path = resolve()
        if path.is_relative_to(_STAGE):
            checked_path(path)
        mime = _MIME.get(path.suffix.lower())
        if mime is None:
            raise missing
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise missing
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            current = resolve().lstat()
            if opened.st_nlink != 1 or not os.path.samestat(opened, current) or not os.path.samestat(before, opened):
                raise missing
            content = stream.read()
        if path.is_relative_to(_STAGE):
            check_resource(_STAGE.parents[1], path, content)
    except (OSError, RuntimeError, ValueError) as exc:
        raise missing from exc
    headers = {"Content-Security-Policy": "sandbox; default-src 'none'"} if mime == "image/svg+xml" else {}
    return content, mime, headers


def _fields(data, required, optional=()):
    if not set(required) <= data.keys() or data.keys() - set(required) - set(optional):
        invalid("桌宠操作字段无效")


def _switch(root, enable):
    try:
        config, status = switch_pet(root, enable, start_sampler=enable and permission(root, "sample"))
    except (ValueError, OSError, RuntimeError) as exc:
        raise HubError("IO_ERROR", "采样器启停失败，请检查状态后重试") from exc
    return dict(enabled=config["enabled"], daemon=status)


def write(root, body):
    action = body.get("action")
    if action == "provider_test":
        _fields(body, ("action", "platform"), ("mode", "pool"))
        provider = load_providers(root).get(validate_platform_id(body["platform"]))
        if provider is None:
            raise HubError("NOT_FOUND", "未注册的探针平台")
        if not provider.enabled:
            raise HubError("INVALID_STATE", "探针已停用")
        mode, pool = body.get("mode", "quota"), body.get("pool")
        if mode not in provider.modes:
            invalid("平台不支持所选探针模式")
        if "pool" in body and (mode != "quota" or pool not in provider.quota_pools):
            invalid("额度池须为该平台已配置的池")
        return {"result": run_provider_test(root, provider, mode, pool)}
    if action in ("desktop_start", "desktop_stop", "desktop_reset_positions"):
        _fields(body, ("action",))
        try:
            if action == "desktop_reset_positions":
                return {"config": reset_desktop_positions(root)}
            return {"desktop": (start_desktop if action == "desktop_start" else stop_desktop)(root)}
        except ValueError as exc:
            raise HubError("INVALID_STATE", str(exc)) from exc
        except (OSError, RuntimeError) as exc:
            raise HubError("IO_ERROR", f"桌面浮窗操作失败：{exc}") from exc
    if action == "prepare_bg_dir":
        _fields(body, ("action",))
        try:
            return {"custom_bg_dir": str(prepare_bg_dir(root))}
        except (ValueError, RuntimeError):
            invalid("背景目录不能重定向")
        except OSError as exc:
            raise HubError("IO_ERROR", "无法创建背景目录") from exc
    if action in ("enable", "disable", "refresh_packs", "prepare_packs_dir"):
        _fields(body, ("action",))
        if action in ("enable", "disable"):
            return _switch(root, action == "enable")
        if action == "refresh_packs":
            return {"packs": discover_packs(root)}
        directory = custom_packs_dir(root)
        directory.mkdir(parents=True, exist_ok=True)
        return {"custom_packs_dir": str(directory.absolute())}
    if action == "config":
        _fields(body, ("action", "config"))
        config = update_config(root, body["config"])
        if config["enabled"] and "sample" in body["config"].get("permissions", {}):
            (start_daemon if config["permissions"]["sample"] else stop_daemon)(root)
        return {"config": config}
    if action == "llm_config":
        _fields(body, ("action", "llm"), ("api_key", "clear_key"))
        status = configure_llm(root, body["llm"], api_key=body.get("api_key"),
                               clear_key=body.get("clear_key", False))
        return {"llm_status": status}
    if action == "dialogue":
        _fields(body, ("action",), ("cast_ids", "trigger", "mode"))
        mode = body.get("mode", "auto")
        if mode not in ("auto", "local", "llm"):
            invalid("台词模式须为 auto、local 或 llm")
        cast = body.get("cast_ids", read_config_readonly(root)["stage_cast"])
        if cast == []:
            cards = overview(root)["snapshot"]["platforms"]
            cast = [card["id"] for card in cards if card["state"] != "offline"] or ["antigravity", "codex"]
        return pick_dialogue(root, cast, trigger=body.get("trigger", "idle"), prefer_llm=mode != "local")
    receipt = None
    if action == "interact" and body.get("script") == "shaken":
        _fields(body, ("action", "platform", "script"))
        written = record_social(root, validate_platform_id(body["platform"]), "shakes")
    elif ((action == "emit" and "clear_done" in body)
            or (action == "interact" and body.get("script") == "petted")):
        option = "clear_done" if action == "emit" else "script"
        _fields(body, ("action", "platform", option))
        if action == "emit" and body[option] is not True:
            invalid("clear_done 须为 true")
        platform = validate_platform_id(body["platform"])
        receipt = acknowledge_done(root, platform, petted=action == "interact")
        written = receipt is not None
    elif action == "emit":
        _fields(body, ("action", "platform", "state"))
        if body["state"] not in SUPPORTED_STATES:
            invalid("未知的桌宠状态")
        written = append_event(root, platform=validate_platform_id(body["platform"]), state=body["state"])
    elif action == "interact":
        _fields(body, ("action", "script", "from_platform", "to_platform"))
        source, target = (validate_platform_id(body[key]) for key in ("from_platform", "to_platform"))
        if body["script"] not in INTERACTION_SCRIPTS or source == target:
            invalid("跨宠互动须选择剧本和两个不同的平台")
        written = append_event(root, type="interaction", script=body["script"],
                               from_platform=source, to_platform=target)
    else:
        invalid("未知的桌宠操作")
    if not written:
        raise HubError("INVALID_STATE", "请先启用桌宠")
    result = {"written": True}
    if receipt:
        result["id"] = receipt
    return result
