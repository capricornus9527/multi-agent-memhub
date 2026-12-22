"""HTTP 参数白名单与 MCP 动作分派。两条入口共用引擎和事务。"""
import re

from ..models import HubError, invalid, line
from .engine import RoundtableEngine
from .store import GATE_ADAPTERS, RoundtableStore

_WEBP_KEYS = ("antigravity", "web_gemini", "codex", "web_chatgpt", "claude", "claude_saint",
              "deepseek", "qwen", "kimi", "grok", "glm", "doubao", "minimax", "hunyuan", "wenxin",
              "host_raiden", "host_cyrene", "host_stelle", "host_march7th")
AVATAR_FILES = frozenset(f"rt_avatars/{style}_{key}.webp"
                         for style in ("storybook", "sticker") for key in _WEBP_KEYS)
STATIC_TYPES = {
    "roundtable.css": "text/css; charset=utf-8",
    "roundtable.js": "text/javascript; charset=utf-8",
    "rt_avatars.json": "application/json; charset=utf-8",
    **dict.fromkeys(AVATAR_FILES, "image/webp"),
}

_CREATE = ("title", "topic", "seat_ids")
_OPTIONS = ("scope", "effort", "max_rounds", "workspace_path", "enable_round_gate",
            "coordinator", "gate_seat", "include_context", "expected_seat_modes", "expected_context")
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
        if key in ("meeting_id", "for_seat_id", "scope"):
            result[key] = line(value, key)
        elif key in ("include_full", "independent"):
            if value not in ("0", "1", "true", "false"):
                invalid(f"{key} 须为布尔值")
            result[key] = value in ("1", "true")
        elif not re.fullmatch(r"-?[0-9]{1,19}", value):
            invalid(f"{key} 需要整数")
        else:
            result[key] = int(value)
    return result


def _clipboard_state(engine):
    relay = engine.clipboard_relay
    if engine.is_leader and relay is not None:
        return dict(relay.status(), is_leader=True)
    return dict(enabled=False, is_leader=False, meeting_id=None, active_task_id=None, seat_id=None,
                warning=False, message="请在主管理台开启剪贴板接力")


def get(server, route, args):
    engine = server.roundtable
    store = engine.store
    if route == "rt_appearance":
        return store.get_appearance()
    if route == "rt_seats":
        return {"items": store.list_seats(), "gate_adapters": GATE_ADAPTERS}
    if route == "rt_context":
        return engine.preview_context(**_query(_fields(args, optional=("scope", "independent"))))
    if route == "rt_meetings":
        params = _query(_fields(args, optional=("limit",)))
        return {"items": store.list_meetings(**params)}
    if not store.path.exists():
        raise HubError("NOT_FOUND", "会议不存在")
    if route == "rt_poll":
        params = _query(_fields(args, ("meeting_id",), ("after_id", "state_version")))
        return dict(store.poll_meeting(**params), leader_online=engine.lease.online(),
                    clipboard_relay=_clipboard_state(engine))
    if route == "rt_detail":
        return store.read_detail(**_query(_fields(args, ("meeting_id",), (*_PAGE, "for_seat_id"))))
    invalid("未知圆桌查询")


def _create(engine, body, *, initiator="manual"):
    options = (*_OPTIONS, "independent") if initiator == "manual" else _OPTIONS
    return engine.create_meeting(initiator=initiator, **_fields(body, ("request_id", *_CREATE), options))


def write(server, route, key, body):
    engine = server.roundtable
    if route == "rt_seat_mode":
        return engine.store.set_seat_mode(**_fields(body, ("seat_id", "adapter_type")))
    if route == "rt_clipboard":
        _fields(body, optional=("enabled", "meeting_id", "refill"))
        if "enabled" in body and type(body["enabled"]) is not bool:
            invalid("enabled 须为布尔值")
        if body.get("meeting_id") is not None:
            line(body["meeting_id"], "meeting_id")
        relay = engine.clipboard_relay
        if not engine.is_leader or relay is None:
            raise HubError("INVALID_STATE", "请在主管理台开启剪贴板接力")
        return dict(relay.configure(**body), is_leader=True)
    if route == "rt_appearance":
        return engine.store.save_appearance(body)
    if route == "rt_create":
        return _create(engine, body)
    if route == "rt_ingest":
        return engine.ingest_web_reply(key, **_fields(body, ("request_id", "raw_text"),
                                                      ("forced_seat_id", "forced_task_id", "forced_receipt")))
    if route == "rt_interject":
        return engine.host_interject(key, **_fields(body, ("request_id", "text")))
    action = line(body.get("action"), "action")
    if route == "rt_action":
        actions = dict(pause=engine.pause, resume=engine.resume, cancel=engine.cancel,
                       add_rounds=engine.add_rounds, claude_review=engine.request_claude_review,
                       answer_gate=engine.store.answer_gate, skip_gate=engine.store.skip_gate,
                       ready_finalize=engine.mark_ready_to_finalize, archive=engine.archive)
    elif route == "rt_task_action":
        if action == "prompt":
            params = _fields({k: v for k, v in body.items() if k != "action"},
                             ("expected_epoch", "expected_attempt", "expected_rev"))
            return dict(prompt_text=engine.store.web_prompt(key, **params))
        actions = dict(copied=engine.mark_copied, retry=engine.retry_task, skip=engine.skip_task,
                       fallback_web=engine.store.fallback_web)
    else:
        invalid("未知圆桌写操作")
    if action not in actions:
        invalid("未知圆桌动作")
    params = {k: v for k, v in body.items() if k != "action"}
    optional = {"count"} if action == "add_rounds" else set()
    if action == "copied":
        # 兼容已经成功的无修订旧回执。新请求在事务入口验证三项修订。
        optional.update(("expected_epoch", "expected_attempt", "expected_rev"))
    if action in ("cancel", "skip", "retry", "ready_finalize", "add_rounds", "archive"):
        optional.add("expected_state_version")
    required = ["request_id"]
    if action in ("fallback_web", "answer_gate", "skip_gate"):
        required.append("expected_state_version")
    if action == "answer_gate":
        required.append("text")
    result = actions[action](key, **_fields(params, required, optional))
    if action == "skip_gate":
        engine._cancel_obsolete()
    if action in ("fallback_web", "answer_gate", "skip_gate"):
        engine._notify_relay(result, select=True)
    return result


def invoke_mcp(hub, name, *, action, readonly=False, agent="mcp", **args):
    store = RoundtableStore(hub.runtime)
    engine = RoundtableEngine(hub, store)
    if name == "roundtable_read":
        if action == "list":
            _fields(args, optional=("limit",))
            return {"items": store.list_meetings(**args)}
        _fields(args, ("meeting_id",), (*_PAGE, "wait_s", "after_state_version", "for_task_id", "for_seat_id"))
        if not store.path.exists():
            raise HubError("NOT_FOUND", "会议不存在")
        wait_s = args.pop("wait_s", 0)
        version = args.pop("after_state_version", None)
        if type(wait_s) not in (int, float) or not 0 <= wait_s <= 30:
            invalid("wait_s 应在 0..30 秒之间")
        if wait_s:
            mid = args["meeting_id"]
            # 首次等待前复用详情的完整参数及参会校验，不能因预检而认领。
            view = store.read_detail(**args, readonly=readonly or "for_task_id" in args)
            if version is None:
                version = view["meeting"]["state_version"]
            if readonly:
                engine.wait_for_update(mid, after_state_version=version, wait_s=wait_s, heartbeat=False)
                return store.read_detail(**args, readonly=True)
            while wait_s > 0:
                store.touch_mcp_heartbeat(mid, for_task_id=args.get("for_task_id"), for_seat_id=args.get("for_seat_id"))
                span = min(5, wait_s)
                state = engine.wait_for_update(mid, after_state_version=version, wait_s=span)
                if state["state_version"] != version:
                    break
                wait_s -= span
        return store.read_detail(**args, readonly=readonly)
    if readonly:
        raise HubError("UNKNOWN_TOOL", "未注册的工具")
    if action == "create":
        # 只有启动连接给定的标识可用作发起方，不接受会议信息里的身份声明。
        origin = agent if re.fullmatch("[a-z0-9][a-z0-9_-]{0,47}", agent) and agent not in ("manual", "user") else "mcp"
        return _create(engine, args, initiator=origin)
    if action == "post":
        return engine.submit_mcp_reply(**_fields(args, ("request_id", "task_id", "generation_epoch", "raw_text"),
                                                 ("attempt_no", "prompt_rev")))
    if action == "ready_finalize":
        return engine.mark_ready_to_finalize(**_fields(args, ("request_id", "meeting_id"), ("expected_state_version",)))
    if action == "save_finalize_plan":
        return engine.save_finalize_plan(**_fields(args, ("request_id", "meeting_id", "finalize_plan_json"),
                                                   ("expected_state_version", "finalize_token", "takeover")))
    if action == "finalize":
        return engine.finalize(**_fields(args, ("request_id", "meeting_id", "final_summary", "linked_memory_ids"),
                                         ("export_path", "expected_state_version", "finalize_token")))
    invalid("未知圆桌动作")
