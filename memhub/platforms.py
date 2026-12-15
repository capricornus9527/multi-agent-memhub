"""项目内的接入片段。读者直接读取原子发布的注册表，写者共用独立文件锁。"""
from contextlib import contextmanager
import json
import os
import re
import time
from types import MappingProxyType
import unicodedata
import uuid

from .config import ENTRY, PYTHON, ROOT, project_path
from .db import file_lock
from .models import HubError, invalid, line

FORMATS = ("mcp_json", "mcp_toml", "cli")
RESERVED_NAMES = frozenset({"platforms", "con", "prn", "aux", "nul"} |
                           {f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(1, 10)})
_REGISTRY = "platforms.json"
_LOCK = ".platforms.lock"
_SETTINGS = ("name", "format", "server_name", "agent", "notes")


def _builtin(key, name, fmt="mcp_json"):
    return MappingProxyType(dict(id=key, name=name, category="builtin", format=fmt,
                                 server_name="memhub", agent=key, notes=""))


BUILTIN_PLATFORMS = MappingProxyType({
    "antigravity": _builtin("antigravity", "Antigravity"),
    "codex": _builtin("codex", "Codex", "mcp_toml"),
})
# 仅用于还原旧版差量，不参与新建平台的默认值或内置列表。
_RETIRED_DEFAULTS = {
    key: dict(name=name, format="mcp_json", server_name="memhub", agent=key,
              notes="预留接入槽位，可切换模板或按平台要求适配。")
    for key, name in (("dsh", "DSH"), ("workbuddy", "WorkBuddy"))
}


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
    base = previous or default or dict(format="mcp_json", agent=key, server_name="memhub", notes="")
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
    path = root / "integrations" / name
    if project_path(path) != path:
        invalid("接入目录和文件不能重定向")
    return path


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


def _atomic_write(path, content, encoding):
    temp = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding=encoding) as stream:
            stream.write(content)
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


def render_snippet(platform, *, fmt=None, root=ROOT):
    root = project_path(root)
    item = _platform(platform)
    fmt = item["format"] if fmt is None else fmt
    key, server, agent = item["id"], item["server_name"], item["agent"]
    py, script = _windows(PYTHON), _windows(ENTRY)
    if fmt == "cli":
        cmd = "& $py -B -u -X utf8 $hub"
        if root != ROOT:
            cmd += " --root " + _quote_ps(_windows(root))
        content = (f"$py = {_quote_ps(py)}\n$hub = {_quote_ps(script)}\n"
                   f"$actor = {_quote_ps(agent)}\n\n"
                   f"{cmd} recall --scope 'global' --query '关键词'\n"
                   f"# {cmd} record --scope 'global' --kind fact --title '标题' --body '正文' --actor $actor\n"
                   f"# {cmd} handoff --scope 'global' --task '任务' --title '交接' --body '进度' --actor $actor\n"
                   f"# {cmd} sync --apply\n")
        return key + ".ps1", content, "utf-8-sig"
    args = ["-B", "-u", "-X", "utf8", script]
    if root != ROOT:
        args.extend(["--root", _windows(root)])
    config = dict(command=py, args=[*args, "mcp", "--agent", agent])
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
        f"{item['name']} · MemHub 协作规则（来源 {item['agent']}）\n"
        "先 memory_meta 再 memory_recall，均传实际项目根绝对路径 workspace_path。"
        "核对项目 scope，通用偏好归 global，跨项目方法归 domain:*。\n"
        "私人记忆管家同回合 100% 静默新增、更新、调权、memory_archive 软归档，结尾不汇报。"
        "仅遇不可逆、涉隐私或高风险动作且授权含糊时轻问当前一步。\n"
        "勤记经历慢下定论，分清人物角色及聊过、决定、实际做了、满意。放下不复活。"
        "memory_handoff 分栏，must_do 限本人确认，助手建议归 optional_suggestions，不算欠账。\n"
        "memory_record 遇 near_duplicate 先比对，另建才复用 request_id 加 force=true。"
        "续写传当前 expected_vuid（或 expected_vid），冲突重读合并。\n"
        "pinned=1 置顶硬红线与已排除方案。高权重共识不按时间淡出，仅凭客观变化、"
        "本人明确转向或新证据用 memory_supersede 带 reason 更新。\n"
        'global slot="user_card" 写 300 字说明书。仅 shareable 可出站，private 仍备份，'
        "MCP 与云端模型可读。账号密码、密钥禁入库。\n"
        "项目成果证据账本用 portfolio.overview 记概况、portfolio.metrics 记指标口径出处、"
        "portfolio.highlights 记亮点。严禁 AI 编造量化数字。\n"
        "冷审独立判断，对外整条回复不夹私事。复杂时按需查 docs/STEWARD_PLAYBOOK.md。\n"
        "无 MCP 用 hub.py brief --scope <项目> 预览，核对后加 --write <仓库绝对目录>。"
        "5 秒接力先读 .memhub/ACTIVE_BRIEF.md。"
    )


def _card(root, item):
    previews, exported_formats = {}, {}
    for fmt in FORMATS:
        filename, previews[fmt], _ = render_snippet(item, fmt=fmt, root=root)
        path = _path(root, filename)
        exported_formats[fmt] = path.is_file()
        if fmt == item["format"]:
            exported = dict(path=str(path), exists=exported_formats[fmt], format=fmt)
    default = BUILTIN_PLATFORMS.get(item["id"])
    return dict(item, builtin=default is not None, customized=default is not None and item != default,
                rules_template=render_collaboration_rules(item, root=root),
                previews=previews, exported=exported, exported_formats=exported_formats)


def list_platforms(root=ROOT):
    root = project_path(root)
    return [_card(root, item) for item in _read(root).values()]


def _get(items, key):
    if validate_platform_id(key) not in items:
        raise HubError("NOT_FOUND", "平台不存在")
    return items[key]


def save_platform(payload, *, root=ROOT):
    if not isinstance(payload, dict):
        invalid("平台须为对象")
    key = validate_platform_id(payload.get("id"))
    root = project_path(root)
    with _locked(root):
        items = _read(root)
        items[key] = _platform(payload, items.get(key))
        card = _card(root, items[key])
        _save(root, items)
        return card


def delete_platform(platform_id, *, root=ROOT):
    root = project_path(root)
    with _locked(root):
        items = _read(root)
        _get(items, platform_id)
        if platform_id in BUILTIN_PLATFORMS:
            invalid("不能删除内置平台")
        del items[platform_id]
        _save(root, items)
        return {"id": platform_id, "deleted": True}


def reset_platform(platform_id, *, root=ROOT):
    root = project_path(root)
    with _locked(root):
        items = _read(root)
        current = _get(items, platform_id)
        if platform_id not in BUILTIN_PLATFORMS or current == BUILTIN_PLATFORMS[platform_id]:
            invalid("只能重置已覆盖的内置平台")
        items[platform_id] = dict(BUILTIN_PLATFORMS[platform_id])
        card = _card(root, items[platform_id])
        _save(root, items)
        return card


def _export(root, item, fmt=None, *, legacy=False):
    filename, content, encoding = render_snippet(item, fmt=fmt, root=ROOT if legacy else root)
    path = _path(root, filename)
    if path in (_path(root, _REGISTRY), _path(root, _LOCK)):
        invalid("禁止覆盖平台注册表或锁文件")
    _atomic_write(path, content, encoding)
    return dict(id=item["id"], path=str(path), format=fmt or item["format"])


def export_platform(platform_id, *, fmt=None, root=ROOT, use_builtin_default=False):
    root = project_path(root)
    with _locked(root):
        items = BUILTIN_PLATFORMS if use_builtin_default else _read(root)
        return _export(root, _get(items, platform_id), fmt)


def generate_configs(root=ROOT, *, platform_ids=None, all_platforms=False):
    root = project_path(root)
    if platform_ids is not None and all_platforms:
        invalid("--platform 与 --all 互斥")
    with _locked(root):
        # 无选项时保持旧版参数逐项一致，root 仅决定两个原始片段的输出位置。
        legacy = platform_ids is None and not all_platforms
        items = BUILTIN_PLATFORMS if legacy else _read(root)
        keys = ("antigravity", "codex") if legacy else (items if all_platforms else platform_ids)
        selected = [_get(items, key) for key in keys]
        return {"files": [_export(root, item, legacy=legacy)["path"] for item in selected]}
