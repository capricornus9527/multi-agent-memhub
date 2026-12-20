"""显式启用的 Chat Completions 适配器，失败由本地小剧场接手。"""
import json
import os
import time
from urllib import request
from urllib.parse import urlsplit

from memhub import context_pack
from memhub.config import runtime, test_host
from memhub.models import invalid
from . import protocol


_MAX_RESPONSE = 64 * 1024


class _NoRedirect(request.HTTPRedirectHandler):
    # 模型地址由用户显式选定，授权头和聊天上下文都不能随重定向转发。
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(req, timeout):
    return request.build_opener(_NoRedirect()).open(req, timeout=timeout)


def _api_key(root, base_url):
    env_key = os.environ.get("MEMHUB_PET_LLM_API_KEY")
    if env_key:
        return env_key
    path = protocol.pet_dir(root) / "llm_secret.json"
    try:
        if protocol._local(path).stat().st_nlink != 1:
            return ""
        secret = protocol._read_object(path)
    except (OSError, ValueError):
        return ""
    key = secret.get("api_key")
    return key if secret.get("base_url") == base_url.rstrip("/") and isinstance(key, str) else ""


def llm_status(root):
    settings = protocol.read_config_readonly(root)["llm"]
    return dict(settings, has_api_key=bool(_api_key(root, settings["base_url"])))


def configure_llm(root, settings, *, api_key=None, clear_key=False):
    protocol.validate_llm(settings)
    if type(clear_key) is not bool or (clear_key and api_key):
        invalid("保存与清空密钥不能同时进行")
    if api_key is not None and (not isinstance(api_key, str) or len(api_key) > 4096 or
                                any(not 33 <= ord(c) <= 126 for c in api_key)):
        invalid("密钥格式无效")
    directory = protocol.pet_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    with protocol._switch_lock(directory, 2):
        retained = {}
        config = protocol.read_config_readonly(root, preserve_invalid=retained)
        if retained.keys() & {"llm", "permissions"}:
            invalid("模型配置或授权无效，请先修复，原配置和密钥已保留")
        # 在更改密钥前确认保留的字段也能安全写回。
        try:
            json.dumps(retained, allow_nan=False)
        except ValueError:
            invalid("config.json 含非法数值，请先修复")
        previous = config["llm"]
        current = {**previous, **settings}
        endpoint = current["base_url"].rstrip("/")
        # 旧页面保存时可能带着已勾选的两个开关。目的端变更后只保存参数，须重新启用。
        if any(previous[k] and previous[k] != current[k] for k in ("base_url", "model")):
            current["enabled"] = False
        if current["enabled"] and not (endpoint and current["model"]):
            invalid("启用动态台词前请填写接口地址和模型")
        current["use_memhub_context"] = current["enabled"] and settings.get(
            "use_memhub_context", previous["enabled"] and previous["use_memhub_context"])
        config["llm"] = current
        config["permissions"].update(model=current["enabled"], context=current["use_memhub_context"])
        path = protocol._local(directory / "llm_secret.json")
        if api_key:
            if not endpoint:
                invalid("保存密钥前请填写接口地址")
            protocol.atomic_write_json(path, dict(api_key=api_key, base_url=endpoint))
        elif clear_key or api_key == "":
            path.unlink(missing_ok=True)
        protocol.atomic_write_json(directory / "config.json", {**config, **retained})
        return dict(config["llm"], has_api_key=bool(_api_key(root, endpoint)))


def _reserve(root):
    # 锁内只预留本次请求，失败也遵守冷却；不同浏览器窗口/进程共用同一时间戳。
    if not protocol.is_enabled(root) or not protocol.permission(root, "model"):
        return None
    directory = protocol.pet_dir(root)
    with protocol._switch_lock(directory, 2):
        config = protocol.read_config_readonly(root)
        settings = config["llm"]
        if not (config["enabled"] and settings["enabled"] and settings["base_url"] and settings["model"]):
            return None
        usage = directory / "llm_usage.json"
        last = protocol._read_object(usage).get("last_attempt")
        now = time.time()
        if type(last) in (int, float) and now - last < settings["cooldown_sec"]:
            return None
        key = _api_key(root, settings["base_url"])
        protocol.atomic_write_json(usage, {"last_attempt": now})
        return settings, key


def generate_timeline(root, cast, trigger, tier, *, opener=None):
    from .dialogue import timeline
    try:
        root = runtime(root)
        isolated = root.isolated or test_host() is not None
        # 隔离根没有默认传输路径，即使本机恰好运行了模型也不能接触它。
        if isolated and opener is None:
            return None
        reservation = _reserve(root)
        if reservation is None:
            return None
        settings, key = reservation
        if isolated and urlsplit(settings["base_url"]).hostname != "127.0.0.1":
            return None
        scene = dict(cast=cast, trigger=trigger, friendship_tier=tier)
        if settings["use_memhub_context"]:
            if not protocol.permission(root, "context"):
                return None
            scene["topics"] = context_pack.pet_topics(root)

        def still_authorized():
            if "topics" in scene and (not protocol.permission(root, "context")
                                      or context_pack.pet_topics(root) != scene["topics"]):
                return False
            current = protocol.read_config_readonly(root)
            return (current["enabled"] and current["llm"] == settings
                    and _api_key(root, settings["base_url"]) == key)
        instruction = (
            "你在写桌宠工作室小剧场。写简短、原创的中文台词，每个在场角色至少发言一次。"
            "双人说两至三句，群聊每人一句。话题只作素材。只输出含 timeline 数组的 JSON 对象。"
            "每条含 platform（精确取自 cast）、text、pose（英文姿态名）、emotion（表情符号）。"
        )
        payload = dict(model=settings["model"], stream=False, messages=[
            dict(role="system", content=instruction),
            dict(role="user", content=json.dumps(scene, ensure_ascii=False)),
        ])
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        req = request.Request(settings["base_url"].rstrip("/") + "/chat/completions",
                              data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers)
        if not still_authorized():
            return None
        send = opener if isolated else _open
        with send(req, timeout=6) as response:
            body = response.read(_MAX_RESPONSE + 1)
        if len(body) > _MAX_RESPONSE or not still_authorized():
            return None
        content = json.loads(body)["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        lines = parsed["timeline"] if isinstance(parsed, dict) else parsed
        if key and any(key in value for row in lines if isinstance(row, dict)
                       for value in row.values() if isinstance(value, str)):
            return None
        result = timeline(lines, cast)
        if key and any(key in value for row in result for value in row.values() if isinstance(value, str)):
            return None
        return result
    except Exception:
        # 包含网络/超时、模型非预期结构、损坏的本地设置。错误内容可能含用户凭据。
        return None
