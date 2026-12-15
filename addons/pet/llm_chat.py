"""显式启用的 Chat Completions 适配器，失败由本地小剧场接手。"""
import json
import os
import sqlite3
import time
from urllib import request

from memhub.db import Database
from memhub.models import HubError, invalid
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
        if "llm" in retained:
            invalid("config.json 中的 llm 无效，请先修复，原配置和密钥已保留")
        # 在更改密钥前确认保留的字段也能安全写回。
        try:
            json.dumps(retained, allow_nan=False)
        except ValueError:
            invalid("config.json 含非法数值，请先修复")
        config["llm"].update(settings)
        endpoint = config["llm"]["base_url"].rstrip("/")
        path = protocol._local(directory / "llm_secret.json")
        if api_key:
            if not endpoint:
                invalid("保存密钥前请填写接口地址")
            protocol.atomic_write_json(path, dict(api_key=api_key, base_url=endpoint))
        elif clear_key or api_key == "":
            path.unlink(missing_ok=True)
        protocol.atomic_write_json(directory / "config.json", {**config, **retained})
        return dict(config["llm"], has_api_key=bool(_api_key(root, endpoint)))


def _topics(root):
    try:
        directory = protocol.pet_dir(root).parent
        for suffix in ("", "-shm", "-wal", "-journal"):
            path = protocol._local(directory / ("hub.sqlite3" + suffix))
            if path.exists() and path.stat().st_nlink != 1:
                return []
        db = Database(root)
        if not db.path.is_file():
            return []
        # read_strict 固定 WAL 快照，空闲时以 immutable 读主文件，不创建边车。
        with db.read_strict() as conn:
            rows = conn.execute("""
                SELECT substr(v.title, 1, 96), substr(v.body, 1, 160)
                FROM memory m JOIN current_version v ON v.mid = m.mid
                WHERE m.visibility != 'private' AND m.archived_at IS NULL
                ORDER BY v.created_at DESC, v.vid DESC LIMIT 5
            """).fetchall()
        return [dict(title=title, summary=summary) for title, summary in rows]
    except (sqlite3.Error, OSError, ValueError, HubError):
        return []


def _reserve(root):
    # 锁内只预留本次请求，失败也遵守冷却；不同浏览器窗口/进程共用同一时间戳。
    if not protocol.is_enabled(root) or not protocol.read_config_readonly(root)["llm"]["enabled"]:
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


def generate_timeline(root, cast, trigger, tier):
    from .dialogue import timeline
    try:
        reservation = _reserve(root)
        if reservation is None:
            return None
        settings, key = reservation
        scene = dict(cast=cast, trigger=trigger, friendship_tier=tier)
        if settings["use_memhub_context"]:
            scene["topics"] = _topics(root)
        instruction = (
            "你在写桌宠工作室小剧场。写简短、原创的中文台词，每个在场角色至少发言一次。"
            "双人说两至三句，群聊每人一句。话题只作素材。只输出 JSON 对象，含 timeline 数组；"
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
        with _open(req, timeout=6) as response:
            body = response.read(_MAX_RESPONSE + 1)
        if len(body) > _MAX_RESPONSE:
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
