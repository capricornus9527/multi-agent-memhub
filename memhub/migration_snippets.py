"""离线辨认旧接入片段。只报告固定的差异字段和建议，绝不解析主机目录或执行命令。"""
import json
from pathlib import Path
import tomllib

from .config import ENTRY, PYTHON
from .local_state import unique_keys
from .platforms import ANTIGRAVITY_HOST_ARGS, BUILTIN_PLATFORMS, DEFAULT_SERVER_NAME, LEGACY_SERVER_NAME


LEGACY_SNIPPETS = {"integrations/codex.toml": "codex", "integrations/antigravity.json": "antigravity"}


def _path(value):
    # 旧片段可以指向已经卸载的程序，不能探测实际文件或展开环境变量。
    path = Path(value)
    return path if path.is_absolute() and ".." not in path.parts and "\0" not in value else None


def inspect_snippet(path, name, item, source, target):
    default = BUILTIN_PLATFORMS[item["id"]]
    fmt = default["format"]
    wrapper = "mcp_servers" if fmt == "mcp_toml" else "mcpServers"
    overrides = [k for k in ("server_name", "agent", "format") if item[k] != default[k]]
    result = dict(path=name, format=fmt, status="invalid", template="unknown", root="unknown",
                  script="unknown", differences=["format"], overrides=overrides, action="repair")
    try:
        raw = path.read_text("utf-8-sig")
        config = tomllib.loads(raw) if fmt == "mcp_toml" else json.loads(raw, object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        return result
    if not isinstance(config, dict):
        return result
    servers = config.get(wrapper)
    if not isinstance(servers, dict) or not servers:
        return dict(result, status="unknown", differences=["servers"])
    if len(servers) != 1:
        return dict(result, status="modified", differences=["servers"], action="merge")
    (server, params), = servers.items()
    if not isinstance(params, dict):
        return dict(result, differences=["server"])
    command, args = params.get("command"), params.get("args")
    if not isinstance(command, str) or not command:
        return dict(result, differences=["command"])
    if not isinstance(args, list) or not all(isinstance(v, str) for v in args) or len(args) < 8:
        return dict(result, differences=["args"])
    exe, script = _path(command), _path(args[4])
    if not script or script.name.lower() != "hub.py":
        return dict(result, status="unknown", differences=["script"])
    result["script"] = "current" if script == ENTRY else "relocated"
    # 只信任本次启动的安装。别处同名的 hub.py 和相邻解释器不能证明归属。
    manual = exe != PYTHON or script != ENTRY
    changes = []
    if exe != PYTHON:
        changes.append("command")
    if script != ENTRY:
        changes.append("script")
    if config.keys() != {wrapper} or params.keys() != {"command", "args"}:
        changes.append("extra_fields")
        manual = True
    if item["id"] == "antigravity" and tuple(args[-4:]) == ANTIGRAVITY_HOST_ARGS:
        args = args[:-4]
    if args[:4] != ["-B", "-u", "-X", "utf8"] or args[-3:-1] != ["mcp", "--agent"]:
        return dict(result, status="modified", differences=changes + ["args"], action="merge")
    options = args[5:-3]
    if not options:
        result.update(template="legacy", root="implicit")
        if target and source != target.install_root:
            manual = True
    elif options[0] == "--root" and len(options) >= 2 and (root := _path(options[1])):
        if root == source:
            result.update(template="legacy", root="source")
        else:
            result.update(template="current", root="target" if target and root == target.user_root else "other")
            if not target or root != target.user_root:
                manual = True
        if options[2:] not in ([], ["--isolated"]):
            changes.append("options")
            manual = True
    else:
        return dict(result, status="unknown", differences=changes + ["root"])
    if result["root"] != "target":
        changes.append("root")
    if target and target.isolated != ("--isolated" in options):
        changes.append("mode")
        # 无根旧模板早于隔离开关。显式根的模式不同则须核对。
        if options:
            manual = True
    registered = {(p["server_name"], p["agent"]) for p in (default, item)}
    if item["server_name"] == DEFAULT_SERVER_NAME and item["format"] == fmt:
        registered.add((LEGACY_SERVER_NAME, item["agent"]))
    if (server, args[-1]) not in registered:
        manual = True
    if not manual and server == LEGACY_SERVER_NAME and item["server_name"] == DEFAULT_SERVER_NAME:
        result["server_rename"] = {"from": LEGACY_SERVER_NAME, "to": DEFAULT_SERVER_NAME}
    changes.extend(k for k, value in (("server_name", server), ("agent", args[-1]), ("format", fmt))
                   if value != item[k])
    return dict(result, differences=changes, status="modified" if manual else "compatible",
                action="merge" if manual else "regenerate" if changes else "keep")
