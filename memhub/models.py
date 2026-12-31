from datetime import UTC, datetime
import hashlib
import json
import math
import re
from typing import Callable
import uuid

KINDS = ("decision", "pitfall", "fact", "preference", "handoff")
REQUIRED_SLOT = {"decision", "preference", "handoff"}
LEVELS = ("none", "core", "redline")
STATES = ("active", "implemented", "considering", "deferred", "rejected")


def is_uuid4(value):
    try:
        return isinstance(value, str) and uuid.UUID(value).version == 4
    except ValueError:
        return False


def visibility_value(value):
    if value not in ("shareable", "private"):
        invalid("visibility 必须为 shareable 或 private")
    return value


def flag(value, name):
    if type(value) not in (int, bool) or value not in (0, 1):
        invalid(f"{name} 必须是布尔值或 0/1")
    return int(value)


class HubError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)

    def as_dict(self):
        error = {"code": self.code, "message": self.message}
        if self.code in ("LOCK_TIMEOUT", "DB_BUSY", "CLOUD_SYNCING"):
            error["retryable"] = True
        return {"error": error}


def diagnostic_error(exc):
    """仅信任业务错误描述，外部异常正文可能包含路径、密钥或对话。"""
    if isinstance(exc, HubError):
        from .context_pack import redact_outbound_text
        message = redact_outbound_text(exc.message)[0]
        return dict(code=exc.code, message=" ".join(message.split())[:400] or "操作未完成")
    if isinstance(exc, TimeoutError):
        return dict(code="TIMEOUT", message="操作超时")
    if isinstance(exc, PermissionError):
        return dict(code="FORBIDDEN", message="系统拒绝访问所需资源")
    if isinstance(exc, FileNotFoundError):
        return dict(code="NOT_FOUND", message="所需文件已移动或不存在")
    if isinstance(exc, OSError):
        return dict(code="IO_ERROR", message="本机资源读写失败")
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return dict(code="INVALID_RESPONSE", message="数据格式不受支持或缺少必要字段")
    return dict(code="INTERNAL_ERROR", message="处理过程中发生内部错误")


_RUNTIME_ERROR_LABELS = {
    "HubError": "操作未完成，请重新核验",
    "RuntimeError": "运行失败，请重新核验",
    "OSError": "本机资源读写失败",
    "ValueError": "数据格式不受支持",
    "TimeoutError": "操作超时",
    "PermissionError": "系统拒绝访问所需资源",
    "FileNotFoundError": "所需文件已移动或不存在",
    "CalledProcessError": "命令执行失败",
    "TimeoutExpired": "命令执行超时",
    "TypeError": "数据类型不受支持",
    "KeyError": "缺少必要字段",
}
_RUNTIME_ERROR_NAME = re.compile(r"(?a:\b(?:" + "|".join(_RUNTIME_ERROR_LABELS) + r")\b)")


def normalize_runtime_errors(fields):
    def normalize(text):
        if isinstance(text, str):
            return _RUNTIME_ERROR_NAME.sub(lambda match: _RUNTIME_ERROR_LABELS[match[0]], text)
        return text

    result = fields.copy()
    for key in ("reason", "error", "current_error", "last_error"):
        if key in result:
            value = result[key]
            result[key] = ({k: normalize(v) if k in ("message", "suggestion") else v for k, v in value.items()}
                           if isinstance(value, dict) else normalize(value))
    return result


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def meta_revision(row):
    fields = ("mid", "scope", "visibility", "pinned", "archived_at", "meta_updated_at", "meta_device")
    # 老库等价映射保持已有 CAS 令牌，新增语义参与修订。
    if "state" in row.keys() and (row["state"] != "active"
                                 or row["constraint_level"] != ("core" if row["pinned"] else "none")):
        fields += ("constraint_level", "state")
    return hashlib.sha256(compact([row[k] for k in fields]).encode()).hexdigest()


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def invalid(message):
    raise HubError("INVALID_ARGUMENT", message)


def line(value, name, length=256):
    if (not isinstance(value, str) or not value.strip() or len(value) > length
            or any(ch in value for ch in "\n\r\0") or len(value.splitlines()) != 1):
        invalid(f"{name} 必须是 1..{length} 字的非空单行文本")
    return value.strip()


def validate_tags(tags):
    if tags is None:
        return []
    if not isinstance(tags, list) or len(tags) > 32:
        invalid("tags 必须是最多 32 项的列表")
    result = []
    for tag in tags:
        tag = line(tag, "tag", 64)
        if "," in tag:
            invalid("标签禁止内嵌逗号")
        if tag not in result:
            result.append(tag)
    return result


def validate_body(body):
    if not isinstance(body, str) or any(k in body for k in (
            "\0", "<!-- MEMHUB:BEGIN -->", "<!-- MEMHUB:END -->")):
        invalid("body 必须是文本且不能含有保留标记或 NUL")
    return body.replace("\r\n", "\n").replace("\r", "\n")


def weight(value):
    if type(value) not in (int, float) or not 0 <= value <= 1 or not math.isfinite(value):
        invalid("importance 必须在 0..1 之间")
    return float(value)


def expiration(value, field="expires_at"):
    if value is None or value == "":
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is not None:
            return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError):
        pass
    invalid(f"{field} 需要带时区的 ISO 8601 时间")


def evidence_json(items):
    if not isinstance(items, list) or len(items) > 32:
        invalid("evidence 必须是最多 32 项的数组")
    for item in items:
        if not isinstance(item, dict):
            invalid("证据必须为对象")
        line(item.get("kind"), "kind", 64)
        line(item.get("ref"), "ref", 1024)
        session = item["kind"] in ("session", "session_revision")
        if ("confirmed_by_seq" in item) != ("confirmed_by_role" in item):
            invalid("确认发言需要同时给出序号和角色")
        for key, value in item.items():
            if session and key in ("seq", "confirmed_by_seq"):
                if type(value) is not int or not 1 <= value <= 2**31 - 1:
                    invalid("证据发言序号无效")
            elif session and key in ("role", "proposer", "confirmed_by_role"):
                if value not in ("user", "assistant"):
                    invalid("证据发言角色无效")
            elif key in ("start_line", "end_line"):
                if type(value) is not int or not 1 <= value <= 2**31 - 1:
                    invalid("证据行号无效")
            elif key not in ("kind", "ref", "digest", "snippet_hash", "revision"):
                invalid("未知证据字段")
            else:
                line(value, key, 1024)
        if "confirmed_by_seq" in item and (not {"seq", "role"} <= item.keys()
                                          or item["confirmed_by_seq"] <= item["seq"]):
            invalid("确认引用必须定位在提议发言之后")
    return compact(items)


# 仅隔离测试进程在内存中注入回调。生产路径没有环境变量或命令行后门。
fault_hook: Callable[[str], None] | None = None


def fault(point):
    if fault_hook is not None:
        fault_hook(point)
