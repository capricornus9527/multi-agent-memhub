"""HTTP 参数白名单与 MCP 动作分派。两条入口共用引擎和事务。"""
import re

from ..models import HubError, invalid, line
from .engine import RoundtableEngine
from .store import RoundtableStore

_WEBP_KEYS = ("antigravity", "web_gemini", "codex", "web_chatgpt", "claude", "claude_saint",
              "deepseek", "qwen", "kimi", "grok", "glm", "doubao", "minimax",
              "host_raiden", "host_cyrene", "host_stelle", "host_march7th")
STATIC_TYPES = {
    "roundtable.css": "text/css; charset=utf-8",
    "roundtable.js": "text/javascript; charset=utf-8",
    "rt_avatars.json": "application/json; charset=utf-8",
    **{f"rt_avatar_{key}.svg": "image/svg+xml"
       for key in ("antigravity", "codex", "claude", "chatgpt", "gemini", "host")},
    **{f"rt_avatars/{style}_{key}.webp": "image/webp"
       for style in ("storybook", "sticker") for key in _WEBP_KEYS},
}

_CREATE = ("title", "topic", "seat_ids")
_OPTIONS = ("scope", "effort", "max_rounds")
_PAGE = ("after_msg_id", "limit", "include_full", "max_chars")


def _fields(args, required=(), optional=()):
    if args.keys() - set(required) - set(optional):
        invalid("当前操作不支持这些参数")
    missing = set(required) - args.keys()
    if missing:
        invalid("缺少参数 " + ", ".join(sorted(missing)))
    if "request_id" in args:
        line(args["request_id"], "request_id")
    if "expected_state_version" in args and type(args["expected_state_version"]) is not int:
        invalid("expected_state_version 必须为整数")
    if "forced_task_id" in args:
        line(args["forced_task_id"], "forced_task_id")
    return args


def _query(args):
    result = {}
    for key, value in args.items():
        if key == "meeting_id":
            result[key] = line(value, key)
        elif key == "include_full":
            if value not in ("0", "1", "true", "false"):
                invalid("include_full 须为布尔值")
            result[key] = value in ("1", "true")
        elif not re.fullmatch(r"-?[0-9]{1,19}", value):
            invalid(f"{key} 需要整数")
        else:
            result[key] = int(value)
    return result


def get(server, route, args):
    engine = server.roundtable
    store = engine.store
    if route == "rt_appearance":
        return store.get_appearance()
    if route == "rt_seats":
        return {"items": store.list_seats()}
    if route == "rt_meetings":
        params = _query(_fields(args, optional=("limit",)))
        return {"items": store.list_meetings(**params)}
    if not store.path.exists():
        raise HubError("NOT_FOUND", "会议不存在")
    if route == "rt_poll":
        params = _query(_fields(args, ("meeting_id",), ("after_id", "state_version")))
        return dict(store.poll_meeting(**params), leader_online=engine.lease.online())
    if route == "rt_detail":
        return store.read_detail(**_query(_fields(args, ("meeting_id",), _PAGE)))
    invalid("未知圆桌查询")


def write(server, route, key, body):
    engine = server.roundtable
    if route == "rt_appearance":
        return engine.store.save_appearance(body)
    if route == "rt_create":
        return engine.create_meeting(**_fields(body, ("request_id", *_CREATE), _OPTIONS))
    if route == "rt_ingest":
        return engine.ingest_web_reply(key, **_fields(body, ("request_id", "raw_text"),
                                                      ("forced_seat_id", "forced_task_id")))
    if route == "rt_interject":
        return engine.host_interject(key, **_fields(body, ("request_id", "text")))
    action = line(body.get("action"), "action")
    if route == "rt_action":
        actions = dict(pause=engine.pause, resume=engine.resume, cancel=engine.cancel,
                       add_rounds=engine.add_rounds, claude_review=engine.request_claude_review,
                       ready_finalize=engine.mark_ready_to_finalize, archive=engine.archive)
    elif route == "rt_task_action":
        actions = dict(copied=engine.mark_copied, retry=engine.retry_task, skip=engine.skip_task)
    else:
        invalid("未知圆桌写操作")
    if action not in actions:
        invalid("未知圆桌动作")
    params = {k: v for k, v in body.items() if k != "action"}
    optional = {"count"} if action == "add_rounds" else set()
    if action in ("cancel", "skip", "retry", "ready_finalize", "add_rounds"):
        optional.add("expected_state_version")
    return actions[action](key, **_fields(params, ("request_id",), optional))


def invoke_mcp(hub, name, *, action, **args):
    store = RoundtableStore(hub.root)
    engine = RoundtableEngine(hub, store)
    if name == "roundtable_read":
        if action == "list":
            _fields(args, optional=("limit",))
            return {"items": store.list_meetings(**args)}
        _fields(args, ("meeting_id",), (*_PAGE, "wait_s", "after_state_version", "for_task_id"))
        if not store.path.exists():
            raise HubError("NOT_FOUND", "会议不存在")
        wait_s = args.pop("wait_s", 0)
        version = args.pop("after_state_version", None)
        if wait_s:
            mid = args["meeting_id"]
            if version is None:
                version = store.state_version(mid)
            engine.wait_for_update(mid, after_state_version=version, wait_s=wait_s)
        return store.read_detail(**args)
    if action == "create":
        return engine.create_meeting(**_fields(args, ("request_id", *_CREATE), _OPTIONS))
    if action == "post":
        return engine.submit_mcp_reply(**_fields(args, ("request_id", "task_id", "generation_epoch", "raw_text")))
    if action == "ready_finalize":
        return engine.mark_ready_to_finalize(**_fields(args, ("request_id", "meeting_id"), ("expected_state_version",)))
    if action == "save_finalize_plan":
        return engine.save_finalize_plan(**_fields(args, ("request_id", "meeting_id", "finalize_plan_json")))
    if action == "finalize":
        return engine.finalize(**_fields(args, ("request_id", "meeting_id", "final_summary", "linked_memory_ids"),
                                         ("export_path",)))
    invalid("未知圆桌动作")
