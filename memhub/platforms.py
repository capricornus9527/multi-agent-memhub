"""用户目录持有平台登记，程序目录只生成可重建的接入片段。"""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time
from types import MappingProxyType
import unicodedata
import uuid

from .config import ENTRY, PYTHON, checked_path, data_path, desktop_root, project_path, runtime, test_host
from .db import file_lock
from .models import HubError, diagnostic_error, invalid, is_uuid4, line

FORMATS = ("mcp_json", "mcp_toml", "cli")
DEFAULT_SERVER_NAME = "capricornus_memobridge"
LEGACY_SERVER_NAME = "memhub"
RESERVED_NAMES = frozenset({"platforms", "con", "prn", "aux", "nul"} |
                           {f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(1, 10)})
ANTIGRAVITY_HOST_ARGS = ("--host-platform", "antigravity", "--host-surface", "desktop")
_REGISTRY = "platforms.json"
_LOCK = ".platforms.lock"
_SETTINGS = ("name", "format", "server_name", "agent", "notes")


def _builtin(key, name, fmt="mcp_json"):
    return MappingProxyType(dict(id=key, name=name, category="builtin", format=fmt,
                                 server_name=DEFAULT_SERVER_NAME, agent=key, notes=""))


BUILTIN_PLATFORMS = MappingProxyType({
    "antigravity": _builtin("antigravity", "Antigravity"),
    "codex": _builtin("codex", "Codex", "mcp_toml"),
})
# 宿主文件能力与接入模板分开登记，避免把 v1.1 中的同名自定义模板升级成不可删除的内置项。
PLATFORM_CAPABILITIES = MappingProxyType({
    "codex": dict(format="toml", files=("config.toml",), rules=("AGENTS.md",), skills="skills"),
    "antigravity": dict(format="json", files=("mcp_config.json", "antigravity/mcp_config.json"),
                        rules=("AGENTS.md", "rules/*.md"), skills="skills"),
    "workbuddy": dict(format="json", files=("mcp.json",),
                      rules=("rules/global-memobridge.md", "rules/*.md"), skills="skills"),
    "dsh": dict(format="yaml_patch", files=("profiles/desktop/cordis.patch.yml",),
                rules=("AGENTS.md",), skills=None),
})
# 仅用于还原旧版差量，不参与新建平台的默认值或内置列表。
_RETIRED_DEFAULTS = {
    key: dict(name=name, format="mcp_json", server_name=LEGACY_SERVER_NAME, agent=key,
              notes="预留接入槽位，可切换模板或按平台要求适配。")
    for key, name in (("dsh", "DSH"), ("workbuddy", "WorkBuddy"))
}
_HOST_DEFAULTS = BUILTIN_PLATFORMS | {
    host: _builtin(host, _RETIRED_DEFAULTS[host]["name"]) for host in ("workbuddy", "dsh")
}
_DISCOVERY = {
    "codex": ("CODEX_HOME", ".codex"),
    "antigravity": ("GEMINI_HOME", ".gemini/antigravity"),
    "workbuddy": ("WORKBUDDY_HOME", ".workbuddy"),
    "dsh": ("DSH_HOME", ".dsh"),
}
_CLI_ADAPTERS = dict(codex="codex_cli", antigravity="agy_cli", workbuddy="workbuddy_cli", dsh="dsh_cli")


def validate_platform_id(value):
    if (not isinstance(value, str) or not re.fullmatch("[a-z0-9][a-z0-9_-]{0,47}", value)
            or value in RESERVED_NAMES):
        invalid("平台 ID 须为 1..48 位小写字母、数字、下划线或连字符，以字母或数字开头且非保留名")
    return value


def validate_agent(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 64 or value.startswith("-")
            or any(c.isspace() or unicodedata.category(c) in ("Cc", "Cs") for c in value)):
        invalid("agent 须为 1..64 字，不能含空白、控制符或以 - 开头")
    return value


def _platform(data, previous=None):
    key = validate_platform_id(data.get("id"))
    default = BUILTIN_PLATFORMS.get(key)
    base = previous or default or dict(format="mcp_json", agent=key, server_name=DEFAULT_SERVER_NAME, notes="")
    item = {**base, **data}
    fmt, server, notes = item["format"], item["server_name"], item["notes"]
    if fmt not in FORMATS:
        invalid("未知的接入模板")
    if not isinstance(server, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,48}", server):
        invalid("server_name 须为 1..48 位字母、数字、下划线或连字符")
    if not isinstance(notes, str) or len(notes) > 500:
        invalid("notes 最长 500 字")
    return dict(id=key, name=line(item.get("name"), "name", 64),
                category=default["category"] if default else "custom", format=fmt,
                server_name=server, agent=validate_agent(item["agent"]), notes=notes)


def _path(root, name):
    return data_path(root, "integrations", name)


def _output(paths, name):
    return project_path(checked_path(paths.integration_output / name))


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        invalid("平台注册表含重复键")
    return obj


def parse_registry(raw):
    """仅返回文件中显式配置的平台，补齐旧差量但不改动快照原始字节。"""
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as exc:
        raise HubError("INVALID_ARGUMENT", "无法解析平台注册表") from exc
    if not isinstance(data, dict) or data.keys() - {"overrides", "custom"}:
        invalid("平台注册表结构无效")
    overrides, custom = data.get("overrides", {}), data.get("custom", [])
    if not isinstance(overrides, dict) or not isinstance(custom, list):
        invalid("平台覆盖项须为对象，自定义平台须为列表")
    items = {}
    for key, settings in overrides.items():
        if (key not in BUILTIN_PLATFORMS and key not in _RETIRED_DEFAULTS
                or not isinstance(settings, dict) or settings.keys() - _SETTINGS):
            invalid("无效的内置平台覆盖项")
        items[key] = _platform(dict(settings, id=key), _RETIRED_DEFAULTS.get(key))
    for item in custom:
        if not isinstance(item, dict) or item.keys() - _SETTINGS - {"id", "category"}:
            invalid("无效的自定义平台字段")
        key = validate_platform_id(item.get("id"))
        if key in items or key in BUILTIN_PLATFORMS:
            invalid("平台 ID 重复")
        items[key] = _platform(item)
    return items


def registration_revision(root):
    """同名重建也会替换登记文件。授权方须复核本机实例。"""
    try:
        info = _path(root, _REGISTRY).stat()
        return info.st_dev, info.st_ino, info.st_mtime_ns
    except FileNotFoundError:
        return None


def _read(root):
    items = {key: dict(item) for key, item in BUILTIN_PLATFORMS.items()}
    try:
        raw = _path(root, _REGISTRY).read_bytes()
    except FileNotFoundError:
        return items
    return items | parse_registry(raw)


@contextmanager
def _locked(root):
    lock = _path(root, _LOCK)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(lock):
        yield


def _snippet_bytes(content, encoding):
    return content.replace("\n", os.linesep).encode(encoding)


def _proof(info, raw):
    if not info.st_ino:
        raise HubError("RECOVERY_REQUIRED", "无法核对接入片段的文件身份")
    return dict(sha256=sha256(raw).hexdigest(), device=info.st_dev, inode=info.st_ino)


def _atomic_write(path, content, encoding, *, replace=True, on_create=None):
    temp = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding=encoding) as stream:
            stream.write(content)
            if not replace and on_create is not None:
                stream.flush()
                os.fsync(stream.fileno())
                # 同目录 rename 保留文件身份。回调持久化完成前不发布，未发布的意图不等于已创建。
                on_create(path.name, _proof(os.fstat(stream.fileno()), _snippet_bytes(content, encoding)))
        if not replace:
            # Windows rename 不覆盖目标，防止检查之后出现的手改文件被替换。
            temp.rename(path)
            return
        # Windows 无锁读者短暂持有目标文件时，替换可能遇到共享冲突。
        for delay in (0.01, 0.03, 0.1, None):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if delay is None:
                    raise
                time.sleep(delay)
    finally:
        temp.unlink(missing_ok=True)


def registry_data(items):
    overrides, custom = {}, []
    for key, item in items.items():
        if key in BUILTIN_PLATFORMS:
            diff = {k: item[k] for k in _SETTINGS if item[k] != BUILTIN_PLATFORMS[key][k]}
            if diff:
                overrides[key] = diff
        else:
            custom.append(item)
    return dict(overrides=overrides, custom=custom)


def _save(root, items):
    text = json.dumps(registry_data(items), indent=2, ensure_ascii=False)
    _atomic_write(_path(root, _REGISTRY), text + "\n", "utf-8")


def _windows(path):
    text = str(path)
    return text[:1].lower() + text[1:]


def _quote_ps(value):
    # Windows PowerShell 也把这四种弯引号当作单引号定界符。
    return "'" + re.sub("['‘’‚‛]", lambda match: match[0] * 2, value) + "'"


def title_writeback_host(root, agent, host_platform):
    """显式平台优先。旧片段仅在操作者名称未被其他平台注册时兼容。"""
    if host_platform is not None:
        return host_platform == "antigravity"
    if agent.lower() != "antigravity":
        return False
    try:
        return not any(key != "antigravity" and item["agent"].lower() == "antigravity"
                       for key, item in _read(root).items())
    except (HubError, OSError):
        return False


def render_snippet(platform, *, fmt=None, root=None):
    paths = runtime(root)
    item = _platform(platform)
    fmt = item["format"] if fmt is None else fmt
    key, server, agent = item["id"], item["server_name"], item["agent"]
    py, script = _windows(PYTHON), _windows(ENTRY)
    if fmt == "cli":
        options = " ".join(s if s.startswith("--") else _quote_ps(s) for s in paths.arguments())
        cmd = "& $py -B -u -X utf8 $hub " + options
        content = (f"$py = {_quote_ps(py)}\n$hub = {_quote_ps(script)}\n"
                   f"$actor = {_quote_ps(agent)}\n\n"
                   f"{cmd} recall --scope 'global' --query '关键词'\n"
                   f"# {cmd} record --scope 'global' --kind fact --title '标题' --body '正文' --actor $actor\n"
                   f"# {cmd} handoff --scope 'global' --task '任务' --title '交接' --body '进度' --actor $actor\n"
                   f"# {cmd} sync --apply\n")
        return key + ".ps1", content, "utf-8-sig"
    base = desktop_root(paths.install_root)
    if base:
        py = _windows(checked_path(base / "MemoBridgeMcp.exe"))
        args = paths.arguments()
    else:
        args = ["-B", "-u", "-X", "utf8", script, *paths.arguments(), "mcp"]
    config = dict(command=py, args=[*args, "--agent", agent])
    if key == "antigravity":
        config["args"].extend(ANTIGRAVITY_HOST_ARGS)
    if fmt == "mcp_json":
        text = json.dumps({"mcpServers": {server: config}}, indent=2, ensure_ascii=False)
        return key + ".json", text + "\n", "utf-8"
    if fmt == "mcp_toml":
        text = f"[mcp_servers.{server}]\n" + "".join(
            f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in config.items())
        return key + ".toml", text, "utf-8"
    invalid("未知的接入模板")


def render_collaboration_rules(platform, *, root):
    item = _platform(platform)
    return (
        f"{item['name']} · 忆桥 MemoBridge 协作规则（来源 {item['agent']}）\n"
        "先 memory_meta 再 memory_recall，workspace_path 传项目绝对路径。"
        "核对 scope，偏好 global，方法 domain:*，其余留项目。\n"
        "获准跨窗“继续”，即使召回为空也调 memory_relay 核现场。歧义先问。\n"
        "同回合获准且有依据才静默维护或 memory_archive，调权另问。建档/会话只交溯源草稿，本机确认私存。验 request_id/vuid。"
        "不可逆、隐私、授权含糊先问。\n"
        "区分角色、聊过、决定、实际做了、满意。放下不复活。"
        "memory_handoff 的 must_do 限本人确认，建议归 optional_suggestions。\n"
        "memory_record 遇 near_duplicate 先比对，另建才复用 request_id 加 force=true。"
        "续写传 expected_vuid 或 expected_vid，冲突重读。\n"
        "pinned=1 置顶硬红线和已排除方案。高权重共识不按时间淡出，条件变化、"
        "本人转向或新证据才用 memory_supersede 带 reason 更新。\n"
        'global slot="user_card" 写 300 字说明书。仅 shareable 可出站，private 仍备份，'
        "MCP 与云端模型可读。账号密码、密钥禁入库。\n"
        "成果证据账本 portfolio.overview 概况、portfolio.metrics 指标口径出处、"
        "portfolio.highlights 亮点。严禁 AI 编造量化数字。\n"
        "独立冷审，对外不夹私事。见 docs/STEWARD_PLAYBOOK.md\n"
        "无 MCP 用 hub.py brief --scope <项目>，核对后加 --write <目录>。"
        "5 秒接力先读 .memhub/ACTIVE_BRIEF.md。"
    )


def _matches(path, content, encoding):
    """缺失、完全相同、与本次生成内容不同。读取上限由模板而非外部文件决定。"""
    expected = _snippet_bytes(content, encoding)
    try:
        with path.open("rb") as f:
            return f.read(len(expected) + 1) == expected
    except FileNotFoundError:
        return None


def _card(paths, item):
    previews, exported_formats = {}, {}
    for fmt in FORMATS:
        filename, previews[fmt], encoding = render_snippet(item, fmt=fmt, root=paths)
        path = _output(paths, filename)
        exported_formats[fmt] = _matches(path, previews[fmt], encoding) is True
        if fmt == item["format"]:
            exported = dict(path=str(path), exists=exported_formats[fmt], format=fmt)
    default = BUILTIN_PLATFORMS.get(item["id"])
    return dict(item, builtin=default is not None, customized=default is not None and item != default,
                rules_template=render_collaboration_rules(item, root=paths.user_root),
                previews=previews, exported=exported, exported_formats=exported_formats)


def list_platforms(root=None):
    paths = runtime(root)
    return [_card(paths, item) for item in _read(paths.user_root).values()]


def _inspect_host(hub, item, roots):
    from .platform_sync import _Host

    host = item["id"]
    layout = PLATFORM_CAPABILITIES.get(host)
    if layout is None:
        toml = item["format"] == "mcp_toml"
        layout = dict(format="toml" if toml else "json",
                      files=("config.toml",) if toml else ("mcp.json", "mcp_config.json"))
    return _Host(hub, host, roots, layout=layout)


def _host_health(paths, item, inspected, *, registered):
    host = item["id"]
    result = dict(id=host, name=item["name"], status="unregistered", read="unknown", write="unknown",
                  duplicate_root=False, old_path=False, reload=False)
    if not registered:
        return result
    if inspected.status != "unconfigured":
        return dict(result, status="offline" if inspected.status == "offline" else "unavailable")
    try:
        servers = inspected.servers
        names = tuple(dict.fromkeys((item["server_name"], DEFAULT_SERVER_NAME, LEGACY_SERVER_NAME)))
        if host == "dsh":
            entries = [servers[name] for name in names if name in servers]
            if len(entries) > 1:
                return dict(result, status="conflict")
            if entries:
                enabled = entries[0].get("enabled", True) and not entries[0].get("disabled", False)
                return dict(result, status="configured" if enabled else "disabled")
            return dict(result, status="missing")
        found = {}
        for key in names:
            if key not in servers:
                continue
            entry = servers[key]
            if not isinstance(entry, dict):
                invalid("配置段格式错误")
            args = entry.get("args", [])
            if not isinstance(args, list) or not all(isinstance(s, str) for s in args):
                invalid("宿主参数格式错误")
            # 同名第三方服务不能仅凭键名判为冲突。仅词法比较，不探测目标库或解释器。
            script = next((Path(s) for s in args if Path(s).name.casefold() == "hub.py"), None)
            command = Path(entry.get("command", ""))
            shim = command.name.casefold() == "memobridgemcp.exe"
            if (not shim and (not script or "mcp" not in args)) or args.count("--root") != 1:
                continue
            root = Path(args[args.index("--root") + 1])
            base = desktop_root(paths.install_root)
            old = (command != base / "MemoBridgeMcp.exe" if base else script != ENTRY or command != PYTHON)
            found[key] = (entry, root, old)
        if not found:
            return dict(result, status="unrecognized" if servers.keys() & {
                item["server_name"], DEFAULT_SERVER_NAME, LEGACY_SERVER_NAME} else "missing")
        legacy, current = found.get(LEGACY_SERVER_NAME), found.get(DEFAULT_SERVER_NAME)
        duplicate = bool(legacy and current and legacy[1].is_absolute() and legacy[1] == current[1])
        old = any(value[2] for value in found.values())
        entry, root, stale = next(iter(found.values()))
        status = ("conflict" if duplicate else "other_root" if root != paths.user_root else
                  "old_path" if stale else "configured")
        enabled = entry.get("enabled_tools")
        disabled = entry.get("disabled_tools", entry.get("disabledTools", []))
        if not isinstance(disabled, list) or enabled is not None and not isinstance(enabled, list):
            invalid("工具开关格式错误")

        def capability(tool):
            if "--work" in entry["args"] or tool == "memory_record" and "--readonly" in entry["args"]:
                return "blocked"
            if entry.get("disabled") or entry.get("enabled") is False or tool in disabled or (
                    enabled is not None and tool not in enabled):
                return "blocked"
            return "configured" if status == "configured" else "unknown"

        return dict(result, status=status, duplicate_root=duplicate, old_path=old, reload=old or duplicate,
                    read=capability("memory_recall"), write=capability("memory_record"))
    except (HubError, OSError, ValueError, TypeError, IndexError, RecursionError):
        return dict(result, status="unavailable")


def _isolated(paths):
    return paths.isolated or test_host() is not None


def _discovery_paths(host, *, home=None, override=None):
    variable, fallback = _DISCOVERY[host]
    include_default = home is None
    if include_default:
        home, override = Path.home(), os.getenv(variable)
    paths = []
    if override and Path(override).is_absolute():
        base = Path(override)
        paths.append(base)
        if host == "antigravity" and base.name.casefold() != "antigravity":
            paths.insert(0, base / "antigravity")
    if not override or include_default:
        paths.append(home / fallback)
        if host == "antigravity":
            paths.append(home / ".gemini")
    return dict.fromkeys(paths)


def _mcp_summary(inspected):
    if inspected.status == "unconfigured":
        return "configured" if inspected.servers else "unconfigured"
    return inspected.status


def _discover(hub, item, registered, inspected):
    host = item["id"]
    if host not in _DISCOVERY:
        return []
    override = os.getenv(_DISCOVERY[host][0])
    try:
        home = Path.home()
    except RuntimeError:
        home = Path(os.getenv("HOME") or ".")
    if _isolated(hub.runtime):
        # 测试包把系统环境变量指向进程共用的空宿主。只接受当前夹具内的显式替身。
        sandbox = hub.runtime.sandbox
        if not sandbox:
            return []
        if override and Path(override) == test_host():
            override = None
        if not override and not home.is_relative_to(sandbox):
            home = next((p for name in ("USERPROFILE", "HOME") if (raw := os.getenv(name))
                         and (p := Path(raw)).is_relative_to(sandbox)), None)
            if home is None:
                return []
    candidates, files = [], set()
    if host == "antigravity" and override:
        # GEMINI_HOME 也可以是包含 .gemini 的用户根，避免把整个用户根推荐为配置目录。
        parent = Path(override)
        if (parent.is_absolute() and ".." not in parent.parts and parent.name.casefold() != ".gemini"
                and (not hub.runtime.isolated or parent.is_relative_to(hub.runtime.sandbox))):
            nested = parent / ".gemini"
            if parent == home or _inspect_host(hub, item, {host: str(nested)}).status == "unconfigured":
                override = str(nested)
    for directory in _discovery_paths(host, home=home, override=override):
        if not directory.is_absolute() or ".." in directory.parts:
            continue
        if hub.runtime.isolated and not directory.is_relative_to(hub.runtime.sandbox):
            continue
        source = inspected if registered and directory == Path(registered) else _inspect_host(
            hub, item, {host: str(directory)})
        if source.status == "offline":
            continue
        if (host == "antigravity" and source.status == "unconfigured" and source.raw is None
                and any(Path(c["path"]) == directory / "antigravity" for c in candidates)):
            continue
        if source.raw is not None:
            if source.path in files:
                continue
            files.add(source.path)
        candidates.append(dict(path=str(directory), mcp=_mcp_summary(source)))
    return candidates


def _root_status(registered, inspected, candidates, health):
    if registered:
        if inspected.status == "offline":
            return "offline"
        if inspected.status != "unconfigured" or health["status"] in ("conflict", "unavailable"):
            return "conflict"
        return "registered" if inspected.servers else "unconfigured"
    if not candidates:
        return "not_found"
    configured = [entry for entry in candidates if entry["mcp"] == "configured"]
    if len(configured) > 1 or any(entry["mcp"] in ("unreadable", "unsupported") for entry in candidates):
        return "conflict"
    return "discovered" if configured else "unconfigured"


def platform_overview(hub):
    from .platform_sync import mcp_matrix, _snippet
    from .prompts import get_prompt_roots, resolve_host_layout

    roots = get_prompt_roots(hub.runtime)["host_roots"]
    saved = _read(hub.root)
    cards, known = {}, []
    for host, item in (_HOST_DEFAULTS | saved).items():
        registered = roots.get(host)
        inspected = _inspect_host(hub, item, roots)
        if host in PLATFORM_CAPABILITIES:
            known.append(inspected)
        candidates = _discover(hub, item, registered, inspected)
        health = _host_health(hub.runtime, item, inspected, registered=registered)
        status = _root_status(registered, inspected, candidates, health)
        card = _card(hub.runtime, item)
        if host == "dsh":
            cfg = json.loads(card["previews"]["mcp_json"])["mcpServers"]
            card["previews"]["yaml_patch"] = _snippet(host, {
                name: dict(entry, disabled=False) for name, entry in cfg.items()})
            card["format"] = "yaml_patch"
        cards[host] = dict(card, root=registered, root_status=status, candidates=candidates,
                           recommended=bool(candidates) and not registered and status != "conflict",
                           safe_write=host in PLATFORM_CAPABILITIES and host != "dsh",
                           mcp=_mcp_summary(inspected), config_file=inspected.relative,
                           health=health, cli=hub.platform_probes.get(host, {
                               "status": "unchecked" if host in _CLI_ADAPTERS else "unsupported"}),
                           rules_writable=resolve_host_layout(host).rules_file is not None,
                           builtin_host=host in PLATFORM_CAPABILITIES, template_registered=host in saved)
    return dict(platforms=cards, matrix=mcp_matrix(hub, hosts=known))


def probe_platform(hub, platform_id, *, refresh=False):
    from .prompts import get_prompt_roots
    from .roundtable.adapters import get_adapter

    host = validate_platform_id(platform_id)
    item = _get(_HOST_DEFAULTS | _read(hub.root), host)
    roots = get_prompt_roots(hub.runtime)["host_roots"]
    adapter = _CLI_ADAPTERS.get(host)
    if not adapter or _isolated(hub.runtime):
        cli = dict(status="unsupported" if not adapter else "isolated")
    else:
        try:
            get_adapter(adapter, hub.runtime, {}).check_execution(refresh=refresh)
            cli = dict(status="available")
        except HubError as exc:
            diag = diagnostic_error(exc)
            cli = dict(status="unavailable" if exc.code == "NOT_CONFIGURED" else "failed",
                       code=exc.code, reason=diag["message"])
        except (OSError, ValueError) as exc:
            diag = diagnostic_error(exc)
            cli = dict(status="failed", code=diag.get("code") or "CLI_ERROR", reason=diag["message"])
    hub.platform_probes[host] = cli
    return dict(id=host, cli=cli,
                health=_host_health(hub.runtime, item, _inspect_host(hub, item, roots),
                                    registered=host in roots))


def host_health(hub):
    """配置证据和接力授权分列，不启动宿主，不模拟一次记忆写入。"""
    from importlib.metadata import PackageNotFoundError, version

    from .history import History, _fingerprint
    from .prompts import get_prompt_roots
    from .version import VERSION

    if test_host() is not None and not hub.runtime.isolated:
        invalid("隔离模式必须指定模拟宿主")
    roots = get_prompt_roots(hub.runtime)["host_roots"]
    items = _read(hub.root)
    items.update({host: item for host, item in _HOST_DEFAULTS.items() if host in roots and host not in items})
    hosts = [_host_health(hub.runtime, item, _inspect_host(hub, item, roots), registered=host in roots)
             for host, item in items.items()]
    history = History(hub)
    relay = history.status()
    grants = history._load()
    directions = []
    for project in relay["projects"]:
        for row in project["directions"]:
            grant = grants.get(_fingerprint([row["source"], row["reader"], project["primary_workspace"]]), {})
            permission = "none"
            if row["status"] == "enabled" and grant.get("agent") and grant.get("scope") == project["scope"]:
                permission = "fragments" if grant.get("fragments") else "list"
            directions.append(dict(scope=project["scope"], source=row["source"], reader=row["reader"],
                                   status=row["status"], permission=permission))
    try:
        sdk = version("mcp")
    except PackageNotFoundError:
        sdk = None
    return dict(version=VERSION, mcp_version=sdk, hosts=hosts, auto_grant=relay["auto_grant"], directions=directions)


def _get(items, key):
    if validate_platform_id(key) not in items:
        raise HubError("NOT_FOUND", "平台不存在")
    return items[key]


def save_platform(payload, *, root=None):
    if not isinstance(payload, dict):
        invalid("平台须为对象")
    key = validate_platform_id(payload.get("id"))
    paths = runtime(root)
    root = paths.user_root
    with _locked(root):
        items = _read(root)
        items[key] = _platform(payload, items.get(key))
        card = _card(paths, items[key])
        _save(root, items)
        return card


def delete_platform(platform_id, *, root=None):
    root = runtime(root).user_root
    with _locked(root):
        items = _read(root)
        _get(items, platform_id)
        if platform_id in BUILTIN_PLATFORMS:
            invalid("不能删除内置平台")
        del items[platform_id]
        _save(root, items)
        return {"id": platform_id, "deleted": True}


def reset_platform(platform_id, *, root=None):
    paths = runtime(root)
    root = paths.user_root
    with _locked(root):
        items = _read(root)
        current = _get(items, platform_id)
        if platform_id not in BUILTIN_PLATFORMS or current == BUILTIN_PLATFORMS[platform_id]:
            invalid("只能重置已覆盖的内置平台")
        items[platform_id] = dict(BUILTIN_PLATFORMS[platform_id])
        card = _card(paths, items[platform_id])
        _save(root, items)
        return card


def _export(paths, selected, fmt=None, *, on_create=None):
    # 多个用户根可能共用程序。先取得用户登记锁，再取得程序的生成锁。
    lock = _output(paths, ".generate.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    files, pending = [], {}
    with file_lock(lock):
        for item in selected:
            filename, content, encoding = render_snippet(item, fmt=fmt, root=paths)
            path = _output(paths, filename)
            same = _matches(path, content, encoding)
            if same is False:
                raise HubError("CONFLICT", f"{filename} 与待生成内容不同，请先核对并移走原文件")
            if same is None:
                pending[path] = content, encoding
            files.append(dict(id=item["id"], path=str(path), format=fmt or item["format"]))
        for path, (content, encoding) in pending.items():
            try:
                _atomic_write(path, content, encoding, replace=False, on_create=on_create)
            except FileExistsError as exc:
                raise HubError("CONFLICT", f"{path.name} 已在生成期间变动，请核对") from exc
    return files


def export_platform(platform_id, *, fmt=None, root=None, use_builtin_default=False):
    paths = runtime(root)
    with _locked(paths.user_root):
        items = _read(paths.user_root)
        item = _get(BUILTIN_PLATFORMS if use_builtin_default else items, platform_id)
        return _export(paths, [item], fmt)[0]


def generate_configs(root=None, *, platform_ids=None, all_platforms=False, on_create=None):
    paths = runtime(root)
    if platform_ids is not None and all_platforms:
        invalid("--platform 与 --all 互斥")
    with _locked(paths.user_root):
        # 无选项仍只生成两个内置模板，所有模板均携带本次启动的根和模式。
        items = _read(paths.user_root)
        if platform_ids is None and not all_platforms:
            items = BUILTIN_PLATFORMS
        selected = [_get(items, key) for key in (items if platform_ids is None else platform_ids)]
        return {"files": [item["path"] for item in _export(paths, selected, on_create=on_create)]}


def rollback_generated(root, batch, created):
    """按本批次记录、目标根模板及原文件身份核对，只停用仍然一致的生成物。"""
    from .catalog import open_file, verified_info
    from .inbox import _rename_handle

    if not is_uuid4(batch) or not isinstance(created, dict):
        invalid("接入片段回退批次或清单无效")
    if not created:
        return []
    paths = runtime(root)
    lock = _output(paths, ".generate.lock")
    disabled = []
    if not lock.parent.exists():
        return disabled
    with _locked(paths.user_root), file_lock(lock):
        # 文件名只由当前登记生成，迁移记录中的键不作为路径使用。
        for item in _read(paths.user_root).values():
            name, content, encoding = render_snippet(item, root=paths)
            if name not in created:
                continue
            path = _output(paths, name)
            if not path.is_file():
                continue
            expected = _snippet_bytes(content, encoding)
            info = path.lstat()
            with open_file(path, delete=True) as f:
                actual = verified_info(f, info)
                if _proof(actual, expected) != created[name] or f.read(len(expected) + 1) != expected:
                    continue
                _rename_handle(f, _output(paths, f".{batch}.{name}.disabled"))
                disabled.append(name)
    return disabled
