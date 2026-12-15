"""可嵌入顶层 argparse 的桌宠子命令。"""
import argparse
import json
from pathlib import Path
import sys

from memhub.models import HubError

from .protocol import (
    INTERACTION_SCRIPTS, SUPPORTED_STATES, append_event, clean_tool_name, is_enabled,
)


def register_subparser(subparsers):
    pet = subparsers.add_parser("pet", help="桌宠状态、事件和后台采样")
    configure_parser(pet)
    return pet


def configure_parser(pet):
    actions = pet.add_subparsers(dest="pet_action", required=True)

    def action_parser(name, help_text):
        action = actions.add_parser(name, help=help_text)
        action.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        return action

    for name, help_text in (
        ("enable", "允许桌宠写入事件"), ("disable", "关闭采集并停止采样器"),
        ("stop", "停止后台采样器"), ("packs", "查看可用角色包"),
    ):
        action_parser(name, help_text)
    provider = action_parser("provider", "列出或单次测试本地 CLI 探针")
    probes = provider.add_subparsers(dest="operation", required=True)
    for operation in ("list", "test"):
        command = probes.add_parser(operation)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if operation == "test":
            command.add_argument("platform")
            command.add_argument("--mode", choices=("quota", "status"), default="quota")
            command.add_argument("--pool", help="额度池，如 gemini 或 claude")
    desktop = action_parser("desktop", "管理 Windows 原生透明置顶浮窗")
    commands = desktop.add_subparsers(dest="operation", required=True)
    for name, help_text in (("start", "放出桌面浮窗"), ("stop", "收回全部浮窗"),
                            ("status", "查看桌面浮窗状态"), ("run", "前台运行桌面浮窗")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if name == "run":
            limit = command.add_mutually_exclusive_group()
            limit.add_argument("--once", action="store_true", help="绘制首帧后退出")
            limit.add_argument("--duration-sec", type=float, help="指定运行秒数后退出")
            command.add_argument("--token", help=argparse.SUPPRESS)
    crosspet = action_parser("import-crosspet", "导入本地 CrossPet 角色立绘与原许可，已有包会跳过")
    crosspet.add_argument("source_dir", type=Path, help="CrossPet 仓库根目录或 characters 目录")
    crosspet.add_argument("--characters", help="源角色 ID，以逗号分隔；默认导入可用的十个标准角色")
    crosspet.add_argument("--map", dest="character_maps", action="append", default=[],
                          metavar="源ID=目标ID", help="可重复，或用逗号分隔多组映射")
    for name, help_text in (("status", "查看各平台快照"), ("start", "启动后台采样器"),
                            ("daemon", "管理采样器或前台运行")):
        action = action_parser(name, help_text)
        if name == "daemon":
            action.add_argument("operation", nargs="?", default="status",
                                choices=("status", "start", "stop", "run"))
            action.add_argument("--token", help=argparse.SUPPRESS)
        action.add_argument("--sessions-dir", type=Path, help="指定 Codex 只读会话目录")
    hooks = action_parser("hooks", "预览上报配置与示例")
    hooks.epilog = ("Antigravity 的 --stdin-hook 自动读取 modelName、conversationId 与调用序号 invocationNum。"
                    "gemini-* 唤出 Gemini 娘，claude-* 唤出 Claude 娘，auto 跳过角色路由。"
                    "Qoder CN CLI 模板可合入项目的 .qoder/settings.json。")
    hooks.add_argument("target", nargs="?", default="all",
                       choices=("all", "antigravity", "claude", "codex", "qoder_cn", "cli"))
    hooks.add_argument("--platform", help="通用上报示例使用的平台 ID")
    emit = action_parser("emit", "上报平台状态")
    emit.add_argument("--platform", required=True)
    emit.add_argument("--state", choices=SUPPORTED_STATES, required=True)
    emit.add_argument("--tool", help="本次动作的工具名（最多 64 字符）")
    emit.add_argument("--model", help="本次调用的模型名")
    emit.add_argument("--session-id", help="本次调用所属会话的标识")
    emit.add_argument("--run-id", help="会话内请求或回合的标识")
    emit.add_argument("--stdin-hook", action="store_true", help="接收 Hook JSON 并回复空 JSON 对象")
    emit.add_argument("--notify", metavar="JSON", help=argparse.SUPPRESS)
    emit.add_argument("--quiet", action="store_true", help="静默上报")
    interact = action_parser("interact", "触发跨宠联动")
    interact.add_argument("--from", "--from-platform", dest="from_platform", required=True)
    interact.add_argument("--to", "--to-platform", dest="to_platform", required=True)
    interact.add_argument("--script", choices=INTERACTION_SCRIPTS, required=True)
    interact.add_argument("--label", help="显示在联动上的短标签")
    for producer in (emit, interact):
        producer.add_argument("--ttl-sec", type=float, default=120, help="有效秒数")
        producer.add_argument("--force", action="store_true", help="即使未启用也写入调试事件")


def _stdin_hook_metadata(platform):
    """只投影固定的 Hook 字段；租约标识交给事件协议统一验证。"""
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    if stream is None or stream.isatty():
        return {}
    limit = 64 * 1024
    try:
        raw = stream.read(limit + 1)
        if len(raw) > limit or (isinstance(raw, str) and len(raw.encode("utf-8")) > limit):
            return {}
        def reject_constant(_):
            raise ValueError("非法 JSON 数值")
        hook = json.loads(raw, parse_constant=reject_constant)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(hook, dict):
        return {}
    fields = {}
    for field, aliases in (
        ("model", ("modelName", "model", "model_id")),
        ("session_id", ("conversationId", "sessionId", "session_id")),
        ("run_id", ("invocationId", "turnId", "turn_id", "requestId", "run_id")),
    ):
        for alias in aliases:
            value = hook.get(alias)
            if value is not None and value != "":
                fields[field] = value
                break
    if platform in ("qoder_cn", "qoder-cn", "qoder"):
        event = hook.get("hook_event_name")
        if "run_id" not in fields and hook.get("request_set_id") not in (None, ""):
            fields["run_id"] = hook["request_set_id"]
        if event in ("SessionStart", "PostModelSwitch"):
            fields.update(state="idle", model_selected=True)
            if event == "PostModelSwitch":
                fields.update(model=hook.get("to_model", fields.get("model")), from_model=hook.get("from_model"))
        elif event == "QueryEnd":
            fields["run_finished"] = True
            reason = hook.get("reason")
            if reason in ("error", "max_turns", "repeated_tool_call_denied"):
                fields["state"] = "error"
            elif reason == "abort":
                fields["state"] = "idle"
            elif reason == "end_turn":
                fields["state"] = "done"
        elif event in ("PreToolUse", "PostToolUse"):
            fields["tool_heartbeat"] = True
        elif not event and not any(key in hook for key in ("tool_name", "toolName", "toolCall", "tool_use_id")):
            # 部分 Qoder 上报只带状态；工具成功本身不能终结仍在运行的回合。
            status = hook.get("status", hook.get("state"))
            if status in ("running", "working", "in_progress"):
                fields["state"] = "working"
            elif status in ("completed", "done"):
                fields["state"] = "done"
            elif status in ("error", "failed"):
                fields["state"] = "error"
            elif status in ("idle", "cancelled", "canceled"):
                fields["state"] = "idle"
    elif platform == "antigravity":
        fields["invocation_num"] = hook.get("invocationNum")
        event = hook.get("hookEventName")
        if event in ("PreToolUse", "PostToolUse"):
            fields["tool_heartbeat"] = True
        elif event == "Stop":
            fields["run_finished"] = True
            if hook.get("terminationReason") == "ERROR":
                fields["state"] = "error"
            elif hook.get("terminationReason") == "USER_CANCELED":
                fields["state"] = "idle"
    call = hook.get("toolCall")
    step = hook.get("stepType")
    prefix = "CORTEX_STEP_TYPE_"
    if isinstance(step, str) and step.startswith(prefix):
        step = step[len(prefix):].lower()
    for candidate in (hook.get("toolName"), hook.get("tool_name"),
                      call.get("name") if isinstance(call, dict) else None, step, hook.get("matcher")):
        name = clean_tool_name(candidate)
        if name:
            fields["tool_name"] = name
            break
    return fields


def _emit(args, root):
    if (args.stdin_hook or args.notify is not None) and not args.force and not is_enabled(root):
        return {"written": False}
    if args.notify is not None:
        # Codex 追加一个 JSON 参数。只判断通知类型，不回显、持久化正文。
        try:
            notice = json.loads(args.notify)
        except (ValueError, RecursionError):
            notice = None
        if not isinstance(notice, dict) or notice.get("type") != "agent-turn-complete":
            return {"written": False}
    fields = _stdin_hook_metadata(args.platform) if args.stdin_hook else {}
    if args.tool is not None:
        fields.pop("tool_name", None)
        if tool := clean_tool_name(args.tool):
            fields["tool_name"] = tool
    for key in ("model", "session_id", "run_id"):
        value = getattr(args, key, None)
        if value is not None:
            fields[key] = value
    fields.setdefault("state", args.state)
    return {"written": append_event(root, platform=args.platform,
                                    ttl_sec=args.ttl_sec, force=args.force, **fields)}


def handle_cli(args, root):
    """处理 register_subparser 产生的 Namespace，返回可序列化结果。"""
    action = args.pet_action
    if action == "provider":
        from .provider_runner import load_providers, provider_catalog, run_provider_test
        if args.operation == "list":
            return provider_catalog(root)
        provider = load_providers(root).get(args.platform)
        if provider is None:
            raise ValueError("未注册的探针平台")
        return run_provider_test(root, provider, args.mode, args.pool)
    if action == "import-crosspet":
        from .crosspet_import import import_crosspet, parse_mapping
        return import_crosspet(root, args.source_dir, characters=args.characters,
                               mapping=parse_mapping(args.character_maps))
    if action in ("enable", "disable"):
        from .daemon import switch_pet
        config, _ = switch_pet(root, action == "enable")
        return config
    if action == "status":
        from .collectors import collect_snapshot
        return collect_snapshot(root, sessions_dir=args.sessions_dir, cleanup_expired=False, provider_force=True)
    if action == "desktop":
        from .desktop.manager import desktop_status, run_desktop, start_desktop, stop_desktop
        if args.operation == "run":
            return run_desktop(root, once=args.once, duration_sec=args.duration_sec, _token=args.token)
        return {"status": desktop_status, "start": start_desktop, "stop": stop_desktop}[args.operation](root)
    if action in ("start", "stop", "daemon"):
        from .daemon import daemon_status, run_daemon_loop, start_daemon, stop_daemon
        operation = args.operation if action == "daemon" else action
        if operation == "start":
            return start_daemon(root, sessions_dir=args.sessions_dir)
        if operation == "stop":
            return stop_daemon(root)
        if operation == "run":
            run_daemon_loop(root, sessions_dir=args.sessions_dir, _token=args.token)
        return daemon_status(root)
    if action == "hooks":
        from .hooks import render_hooks
        snippets = render_hooks(root, platform=args.platform)
        return snippets if args.target == "all" else snippets[args.target]
    if action == "packs":
        from .packs import discover_packs
        return discover_packs(root)
    if action == "emit":
        if not args.stdin_hook:
            return _emit(args, root)
        try:
            _emit(args, root)
        except (HubError, OSError, RuntimeError, ValueError):
            pass  # 本地采集失败也要正常应答宿主。
        print("{}")
        return None
    if action == "interact":
        return {"written": append_event(root, type="interaction", script=args.script,
                                        from_platform=args.from_platform, to_platform=args.to_platform,
                                        label=args.label, ttl_sec=args.ttl_sec, force=args.force)}
    raise ValueError("未知的桌宠子命令")


def main(argv=None):
    cli = argparse.ArgumentParser(description="MemHub 桌宠")
    cli.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    register_subparser(cli.add_subparsers(dest="command", required=True))
    args = cli.parse_args(argv)
    try:
        result = handle_cli(args, args.root.resolve())
    except (HubError, OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    if result is not None and not getattr(args, "quiet", False):
        print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
