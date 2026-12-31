"""四端 MCP 清点与首次接入。写入仅面向已登记并明确授权的宿主。"""
from contextlib import ExitStack
import hmac
import json
import os
from pathlib import Path
import re
import tomllib
import uuid

from . import portable, prompts, rules_writer as rules, sync
from .catalog import plain_file
from .config import checked_path, data_path
from .models import HubError, compact, invalid, now
from .platforms import PLATFORM_CAPABILITIES as HOSTS, _unique_object


_ERRORS = (OSError, ValueError, RecursionError, HubError)
_PREVIEW_KEY = os.urandom(32)
_NAME = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
_SENSITIVE = re.compile(
    r"(?i)(?:api[-_]?key|password|passwd|secret|token|credential|authorization|bearer|"
    r"private[-_]?key|://[^/\s]*@|[?&]\w+=|--(?:auth|key|jwt|header)(?:\b|=))")


def _safe(text):
    return not _SENSITIVE.search(text) and not portable.scan_secret_hits(text.encode())[0]


def _name(value):
    return isinstance(value, str) and _NAME.fullmatch(value) and _safe(value)


def _read(path):
    checked_path(path)
    try:
        path.lstat()
        info = plain_file(path)
    except FileNotFoundError:
        return None
    return prompts._read_bytes(path, info, prompts.MAX_FILE_BYTES)


def _enabled(entry):
    if not isinstance(entry, dict) or any(type(entry.get(k, False)) is not bool
                                          for k in ("enabled", "disabled")):
        invalid("服务状态不可识别")
    return entry.get("enabled", True) and not entry.get("disabled", False)


def _portable(entry):
    """只迁移明确支持的传输字段。含环境、请求头、工具权限等配置的服务整体跳过。"""
    if entry.keys() - {"command", "args", "url", "disabled", "enabled", "type", "transport"}:
        return None
    if not _safe(compact(entry)):
        return None
    command, url, args = entry.get("command"), entry.get("url"), entry.get("args", [])
    if isinstance(command, str) and command and not url and isinstance(args, list) and all(
            isinstance(a, str) for a in args):
        return dict(command=command, args=args)
    if not command and not args and isinstance(url, str) and url.startswith("https://") and (
            entry.get("type", entry.get("transport", "http")) in ("http", "streamable-http")):
        return dict(url=url)
    return None


def _dsh(text):
    """仅识别直接的 manager servers 映射和独立 server 行，未知 YAML 结构不推测。"""
    entries = {}
    if re.search(r"(?m)^[ \t]*[^#\n]*?(?:[ \t][&*!|>]|<<:|\t)", text):
        return None
    level = row = None
    name = None
    for line in text.splitlines():
        line = line.split("#", 1)[0].rstrip()
        if not line:
            continue
        indent = len(line) - len(line.lstrip())
        key = line.strip()
        if key in ("servers:", "mcpServers:"):
            level, row, name = indent, None, None
            continue
        if level is not None and indent <= level:
            level = name = None
        if level is not None and indent == level + 2:
            match = re.fullmatch(r"""["']?([\w.-]+)["']?:""", key)
            if not match:
                return None
            name = match[1]
            row = indent
            if name in entries:
                return None
            entries[name] = {}
        elif key.startswith("- id:"):
            name = None
            match = re.fullmatch(r"- id: mcp-server-([\w.-]+)", key)
            if match:
                name = match[1]
                row = indent
                if name in entries:
                    return None
                entries[name] = {}
        elif name and indent == row + 2 and key.startswith(("enabled:", "disabled:")):
            field, state = key.split(":", 1)
            if state.strip() not in ("true", "false"):
                return None
            entries[name][field] = state.strip() == "true"
    return entries or None


def _json(text):
    def reject(_):
        invalid("JSON 数值不合法")
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=reject)


class _Host:
    def __init__(self, hub, host, roots, *, layout=None):
        if layout is None and host not in HOSTS:
            invalid("未知宿主")
        self.id = host
        self.layout = layout if layout is not None else HOSTS[host]
        self.root = self.path = self.raw = None
        self.relative = self.layout["files"][0]
        self.doc, self.servers = {}, {}
        self.status = "unreadable"
        if host not in roots:
            self.status = "unregistered"
            return
        try:
            self.root = prompts.resolve_host_root_dir(roots[host], hub_root=hub.runtime, detect_offline=True)
            documents = []
            for name in self.layout["files"]:
                raw = _read(self.root / name)
                if raw is not None:
                    documents.append((raw, name))
            if len(documents) > 1:
                return
            if documents:
                self.raw, self.relative = documents[0]
            elif host == "antigravity" and self.root.name.casefold() == ".gemini":
                self.relative = "antigravity/mcp_config.json"
            self.path = self.root / self.relative
            text = (self.raw or b"").decode("utf-8-sig")
            if host == "dsh":
                parsed = _dsh(text) if self.raw is not None else {}
                if parsed is None:
                    self.status = "unsupported"
                    return
            else:
                codex = self.layout["format"] == "toml"
                self.doc = tomllib.loads(text) if codex else (_json(text) if self.raw is not None else {})
                if not isinstance(self.doc, dict):
                    return
                parsed = self.doc.get("mcp_servers" if codex else "mcpServers", {})
            if not isinstance(parsed, dict):
                return
            for entry in parsed.values():
                _enabled(entry)
            self.servers = parsed
            self.status = "unconfigured"
        except FileNotFoundError:
            self.status = "offline"
        except _ERRORS:
            pass

    def state(self, name):
        if name not in self.servers:
            return self.status
        return "enabled" if _enabled(self.servers[name]) else "disabled"

    def format_entry(self, config, enabled):
        if self.id == "codex":
            return dict(config, enabled=enabled)
        return dict(config, disabled=not enabled)


def mcp_matrix(hub, *, hosts=None):
    if hosts is None:
        roots = prompts.get_prompt_roots(hub.runtime)["host_roots"]
        hosts = [_Host(hub, key, roots) for key in HOSTS]
    rows = []
    names = {k for h in hosts for k in h.servers if _name(k)}
    for name in sorted(names):
        states = {h.id: h.state(name) for h in hosts}
        configs = [h.servers[name] for h in hosts if name in h.servers and h.id != "dsh"]
        values = [{k: v for k, v in c.items() if k not in ("enabled", "disabled")} for c in configs]
        rows.append(dict(server=name, states=states,
                         different=len(set(states.values())) > 1 or any(v != values[0] for v in values),
                         blocked=any(_portable(c) is None for c in configs)))
    return dict(platforms=list(HOSTS), rows=rows, status={h.id: h.status for h in hosts})


def _toml_toggle(text, name, enabled, expected):
    # 只接受独立的节标题和布尔赋值。重解析全文件验证除目标项外语义完全一致。
    section = re.compile(r'(?m)^[ \t]*\[\s*mcp_servers\s*\.\s*(?:' + re.escape(name)
                         + "|" + re.escape(json.dumps(name)) + "|'"
                         + re.escape(name) + r"')\s*\][ \t]*(?:#[^\r\n]*)?\r?$")
    header = list(section.finditer(text))
    if len(header) != 1:
        return None
    start = header[0].end() - int(header[0][0].endswith("\r"))
    boundary = re.search(r"(?m)^[ \t]*\[", text[start:])
    end = start + boundary.start() if boundary else len(text)
    body = text[start:end]
    updated = False
    for key, flag in (("enabled", enabled), ("disabled", not enabled)):
        if key not in expected:
            continue
        body, count = re.subn(r"(?m)^([ \t]*" + key + r"[ \t]*=[ \t]*)(true|false)(?=[ \t]*(?:#.*)?\r?$)",
                              lambda m: m[1] + str(flag).lower(), body)
        if count > 1:
            return None
        updated |= bool(count)
    if not updated:
        body = ("\n" if "\r\n" not in text else "\r\n") + "enabled = " + str(enabled).lower() + body
    return text[:start] + body + text[end:]


def _snippet(host_id, additions):
    if host_id == "codex":
        return "".join(f'[mcp_servers.{json.dumps(name)}]\n' + "".join(
            f"{key} = {json.dumps(val, ensure_ascii=False)}\n" for key, val in cfg.items())
                       for name, cfg in additions.items())
    if host_id == "dsh":
        # DSH 的 servers 覆盖整张表。独立的 insert 行不会替换继承配置。
        parts = []
        for name, cfg in additions.items():
            entry = dict(serverName=name, transport="stdio" if "command" in cfg else "streamable-http",
                         **{k: v for k, v in cfg.items() if k != "disabled"})
            parts.append(f"- insert:\n    - id: mcp-server-{name}\n"
                         "      name: '@deepseek-ai/dsh-mcp-manager/server'\n"
                         f"      disabled: {str(cfg['disabled']).lower()}\n"
                         + "      config:\n" + "".join(
                             f"        {k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in entry.items()))
        return "".join(parts)
    return json.dumps({"mcpServers": additions}, ensure_ascii=False, indent=2)


def _config_edit(target, changes, *, toggle=False):
    raw = target.raw or b""
    text = raw.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    servers = target.servers | changes
    if target.id == "codex":
        if toggle:
            name, entry = next(iter(changes.items()))
            result = _toml_toggle(text, name, _enabled(entry), entry)
        else:
            result = text + (newline if text and not text.endswith("\n") else "") + (
                _snippet(target.id, changes).replace("\n", newline))
        if result is None or tomllib.loads(result) != target.doc | {"mcp_servers": servers}:
            invalid("无法无损修改 TOML 节")
    else:
        result = json.dumps(target.doc | {"mcpServers": servers}, ensure_ascii=False, indent=2,
                            allow_nan=False).replace("\n", newline) + newline
    return rules._encode(raw, result)


def _digest(raw):
    return rules._sha(raw) if raw is not None else None


def _binding(hub, target):
    roots = prompts.get_prompt_roots(hub.runtime)["host_roots"]
    root = prompts.resolve_host_root_dir(roots.get(target), hub_root=hub.runtime)
    if str(root).lower() in hub.local_state.project_snapshot()["path_to_scope"]:
        invalid("项目目录不能用作全局宿主")
    return root


def _checked_target(hub, operation, edit):
    target = operation["target"]
    layout = HOSTS[target]
    root = _binding(hub, target)
    if (target == "dsh" or str(root) != operation["root"]
            or edit["file"] not in (*layout["files"], layout["rules"][0])):
        invalid("宿主绑定已变更，不能写回")
    return checked_path(root / edit["file"])


def _backup(root, op_id, index, edit, side="before"):
    from .archive_backup import _dpapi
    if edit[side] is None:
        return None
    path = data_path(root, f"{op_id}.{index}.{side}.bak")
    raw = _dpapi(path.read_bytes(), protect=False)
    if _digest(raw) != edit[side]:
        invalid("本机快照校验失败")
    return raw


def _resolve_intent(hub, root, intent):
    """重入时只认实际磁盘内容。若替换接管了并发版本，先还原编辑器版本。"""
    op = rules._load(intent)
    conflict = False
    for edit in op["edits"]:
        path = _checked_target(hub, op, edit)
        temp, recovery = sync.Sync._slots(path, op["op_id"])
        old = _read(recovery)
        if old is not None and _digest(old) != edit["before"]:
            if _digest(_read(path)) == edit["after"]:
                displaced = recovery.with_suffix(".displaced")
                if edit["after"] is None:
                    sync._retry(os.rename, recovery, path)
                elif not displaced.exists():
                    sync._retry(sync._replace_file, path, recovery, displaced)
                    if _digest(_read(displaced)) == edit["after"]:
                        displaced.unlink()
            if recovery.exists():
                raise HubError("CONFLICT", "宿主文件发生并发修改，已保全冲突版本")
            conflict = True
        current = _digest(_read(path))
        if current not in (edit["before"], edit["after"]):
            conflict = True
        edit["applied"] = current == edit["after"]
        temp.unlink(missing_ok=True)
        recovery.unlink(missing_ok=True)
    rules._save(rules._record(root, "journal", op["op_id"]), op)
    intent.unlink()
    if conflict and not any(e["applied"] for e in op["edits"]):
        raise HubError("CONFLICT", "宿主文件已变更，已保留编辑器版本")
    return op


def _commit(hub, target, edits, *, undo_of=None):
    from .archive_backup import _dpapi
    with rules._locked(hub), prompts._pinned_dir(hub.runtime, "platform_sync") as root, ExitStack() as pins:
        intent = data_path(root, "intent.json")
        if intent.exists():
            _resolve_intent(hub, root, intent)
        op_id = uuid.uuid4().hex
        op = dict(op_id=op_id, target=target.id, root=str(target.root), undo_of=undo_of,
                  created_at=now(), edits=[])
        slots = []
        for index, (relative, before, after) in enumerate(edits):
            if after is not None and len(after) > prompts.MAX_FILE_BYTES:
                invalid("目标文件过大")
            edit = dict(file=relative, before=_digest(before), after=_digest(after))
            path = _checked_target(hub, op, edit)
            path.parent.mkdir(parents=True, exist_ok=True)
            pins.enter_context(portable._pin(path.parent))
            if _read(path) != before:
                raise HubError("CONFLICT", "宿主文件已变更，请重新预览")
            # 写前和写后图像只供本机逆向合并，避免把目标的凭据明文写入流水。
            for side, raw in (("before", before), ("after", after)):
                if raw is not None:
                    sync._flush(data_path(root, f"{op_id}.{index}.{side}.bak"), _dpapi(raw, protect=True))
                    _backup(root, op_id, index, edit, side)
            op["edits"].append(edit)
            slots.append((path, *sync.Sync._slots(path, op_id), before, after))
        rules._save(intent, op)
        try:
            for path, temp, recovery, before, after in slots:
                if after is not None:
                    sync._flush(temp, after)
                if _read(path) != before:
                    raise HubError("CONFLICT", "编辑器已保存新内容")
                if before is None:
                    sync._retry(os.rename, temp, path)
                elif after is None:
                    sync._retry(os.rename, path, recovery)
                else:
                    sync._retry(sync._replace_file, path, temp, recovery)
                if before is not None and _read(recovery) != before:
                    raise HubError("CONFLICT", "宿主文件发生并发修改")
        except (OSError, HubError):
            result = _resolve_intent(hub, root, intent)
            if not any(e["applied"] for e in result["edits"]):
                raise
        else:
            result = _resolve_intent(hub, root, intent)
        files = [e["file"] for e in result["edits"] if e["applied"]]
        return dict(status="applied" if len(files) == len(edits) else "partial", op_id=op_id, files=files)


def _reverse(path, before, after, live):
    if live is None or after is None:
        return None
    before = before or b""
    toml = path.suffix == ".toml"
    if path.suffix in (".json", ".toml"):
        parse = tomllib.loads if toml else _json
        section = "mcp_servers" if toml else "mcpServers"
        docs = [parse(raw.decode("utf-8-sig")) if raw else {} for raw in (before, after, live)]
        if any(not isinstance(doc, dict) or not isinstance(doc.get(section), dict) and section in doc
               for doc in docs):
            return None
        old, written, latest = [dict(doc.get(section, {})) for doc in docs]
        for key in old.keys() | written.keys():
            if old.get(key) == written.get(key):
                continue
            if latest.get(key) != written.get(key):
                return None
            if key in old:
                latest[key] = old[key]
            else:
                latest.pop(key)
        expected = docs[2] | {section: latest}
        if not latest and section not in docs[0]:
            expected.pop(section)
        if not toml:
            newline = "\r\n" if b"\r\n" in live else "\n"
            text = json.dumps(expected, indent=2, ensure_ascii=False, allow_nan=False)
            return rules._encode(live, text.replace("\n", newline) + newline)
    else:
        prompts.managed_ranges(live.decode("utf-8-sig"))
    op = dict(zone="project", hunks=rules._hunks(before.decode("utf-8-sig"), after.decode("utf-8-sig")))
    restored = rules._reverse(op, before, live)
    if restored is not None:
        if toml:
            if tomllib.loads(restored.decode("utf-8-sig")) != expected:
                return None
        else:
            prompts.managed_ranges(restored.decode("utf-8-sig"))
    return restored


def undo_migration(hub, op_id):
    with prompts._pinned_dir(hub.runtime, "platform_sync", create=False) as root:
        op = rules._load(rules._record(root, "journal", op_id))
        target = _Host(hub, op["target"], prompts.get_prompt_roots(hub.runtime)["host_roots"])
        edits = []
        for index, edit in enumerate(op["edits"]):
            if not edit["applied"]:
                continue
            path = _checked_target(hub, op, edit)
            live = _read(path)
            if _digest(live) == edit["before"]:
                continue
            restore = _backup(root, op_id, index, edit)
            if _digest(live) != edit["after"]:
                after = _backup(root, op_id, index, edit, "after")
                try:
                    restore = _reverse(path, restore, after, live)
                except _ERRORS:
                    restore = None
                if restore is None:
                    return dict(status="conflict", op_id=op_id)
            edits.append((edit["file"], live, restore))
        if edits:
            return _commit(hub, target, edits, undo_of=op_id)
        return dict(status="already_undone", op_id=op_id)


def _require(authorized):
    if authorized is not True:
        raise HubError("FORBIDDEN", "需要明确授权写入目标宿主")


def _verify_connection(hub, config):
    """仅用本机生成的可信入口进行只读握手，绝不执行宿主文件中的命令。"""
    import subprocess
    from threading import Timer
    from .roundtable.win_job import WinJobObject

    env = {k: os.environ[k] for k in (
        "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "USERPROFILE", "HOME", "APPDATA",
        "LOCALAPPDATA", "TEMP", "TMP", "MEMHUB_TEST_HOST") if k in os.environ}
    if hub.runtime.isolated:
        env["MEMHUB_TEST_ROOT"] = str(hub.root)
    argv = [config["command"], *config["args"], "--readonly"]
    try:
        with WinJobObject() as job, job.spawn(
                argv, cwd=Path(argv[0]).parent, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            def send(method, seq=None, **params):
                frame = dict(jsonrpc="2.0", method=method, params=params)
                if seq is not None:
                    frame["id"] = seq
                proc.stdin.write((compact(frame) + "\n").encode())
                proc.stdin.flush()
                if seq is not None:
                    reply = json.loads(proc.stdout.readline(1024 * 1024))
                    if reply.get("id") != seq or "error" in reply:
                        raise ValueError
                    return reply["result"]

            timer = Timer(15, job.terminate)
            timer.start()
            try:
                send("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                     clientInfo=dict(name="MemoBridge", version="1"))
                send("notifications/initialized")
                tools = send("tools/list", 2)["tools"]
                if not any(tool["name"] == "memory_recall" for tool in tools):
                    raise ValueError
            finally:
                try:
                    proc.stdin.close()
                    proc.wait()
                finally:
                    timer.cancel()
                    timer.join()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HubError("UNAVAILABLE", "忆桥服务没有正常响应，请检查本机安装后重试") from exc
    return dict(status="verified", message="忆桥服务已响应，能读取记忆工具列表。请重启宿主以加载配置。")


def _insert_json(target, additions):
    """只向已严格解析的对象插入新键，保留其他字段的缩进、转义和数值精度。"""
    text = target.raw.decode("utf-8-sig")
    start = text.index("{") + 1
    if "mcpServers" in target.doc:
        # 逐个跳过顶层键值对，不能误命中字符串或嵌套对象里的同名字段。
        decoder, whitespace = json.JSONDecoder(), re.compile(r"\s*")
        for _ in target.doc:
            key, end = decoder.raw_decode(text, whitespace.match(text, start).end())
            value = whitespace.match(text, text.index(":", end) + 1).end()
            if key == "mcpServers":
                start = value + 1
                break
            _, end = decoder.raw_decode(text, value)
            start = text.index(",", end) + 1
        payload, occupied = additions, target.servers
    else:
        payload, occupied = {"mcpServers": additions}, target.doc
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = json.dumps(payload, ensure_ascii=False, indent=2).split("\n")
    fragment = newline + newline.join(lines[1:-1])
    result = text[:start] + fragment + ("," if occupied else newline) + text[start:]
    if _json(result) != target.doc | {"mcpServers": target.servers | additions}:
        invalid("无法安全合并服务")
    return rules._encode(target.raw, result)


def connect_platform(hub, host, action, *, revision=None, confirm=False):
    """只添加缺失的忆桥服务。预览仅展示新增行，不回传已有服务或凭据。"""
    from . import platforms

    if platforms.validate_platform_id(host) not in HOSTS or host == "dsh":
        invalid("此平台仅支持手动合并接入片段")
    if action not in ("preview", "apply", "verify"):
        invalid("未知接入操作")
    if action == "apply":
        _require(confirm)
    item = (platforms._HOST_DEFAULTS | platforms._read(hub.root))[host]
    name = item["server_name"]
    snippet = platforms.render_snippet(item, fmt="mcp_json", root=hub.runtime)[1]
    config = json.loads(snippet)["mcpServers"][name]
    target = _Host(hub, host, prompts.get_prompt_roots(hub.runtime)["host_roots"])
    if target.status != "unconfigured" or target.root != _binding(hub, host):
        invalid("请先登记可用的配置文件夹，确认配置文件可以读取")
    existing = {name, platforms.DEFAULT_SERVER_NAME, platforms.LEGACY_SERVER_NAME} & target.servers.keys()
    if action == "verify":
        entry = target.servers.get(name)
        if existing != {name} or not _enabled(entry):
            invalid("配置与当前接入片段不一致，请先核对服务与启用状态")
        # 保留宿主超时、审批偏好和已有路径设置，仅运行本机生成的入口。
        options = {"enabled", "disabled", "env", "command", "args"}
        if host == "codex":
            options.update(("startup_timeout_sec", "tool_timeout_sec", "default_tools_approval_mode"))
        env = entry.get("env", {})
        local = str(hub.runtime.local_app_data or os.getenv("LOCALAPPDATA", ""))
        command = entry.get("command")
        if (entry.keys() - options or not isinstance(command, str) or Path(command) != Path(config["command"])
                or not isinstance(env, dict) or env.keys() - {"PATH", "LOCALAPPDATA"}
                or env.get("LOCALAPPDATA", local) != local):
            invalid("配置与当前接入片段不一致，请先核对服务与启用状态")
        # 自启入口显式传本机目录，旧宿主使用等价的环境变量。
        expected = config["args"].copy()
        args = entry.get("args", [])
        if not isinstance(args, list):
            invalid("服务参数格式错误")
        if "--local-app-data" in expected and "--local-app-data" not in args and "LOCALAPPDATA" in env:
            index = expected.index("--local-app-data")
            del expected[index:index+2]
        # 旧版 Antigravity 未声明标题回写宿主。按原参数验证，不补授回写能力。
        if host == "antigravity" and args == expected[:-len(platforms.ANTIGRAVITY_HOST_ARGS)]:
            del config["args"][-len(platforms.ANTIGRAVITY_HOST_ARGS):]
        elif args != expected:
            invalid("配置与当前接入片段不一致，请先核对服务与启用状态")
        return _verify_connection(hub, config)
    if existing:
        raise HubError("CONFLICT", "已存在忆桥或同名服务，请核对原有配置，不会覆盖")
    additions = {name: target.format_entry(config, True)}
    try:
        after = (_insert_json(target, additions) if host != "codex" and target.raw
                 else _config_edit(target, additions))
    except (ValueError, RecursionError):
        invalid("此配置无法安全合并，请手动核对")
    payload = compact([host, str(target.path), _digest(target.raw), _digest(after)]).encode()
    stamp = hmac.digest(_PREVIEW_KEY, payload, "sha256").hex()
    if action == "preview":
        diff = "\n".join("+ " + part for part in _snippet(host, additions).splitlines())
        return dict(status="preview", path=str(target.path), diff=diff, revision=stamp)
    if revision != stamp:
        raise HubError("CONFLICT", "配置或接入片段已变更，请重新预览")
    return _commit(hub, target, [(target.relative, target.raw, after)])


def _manual(target, patch):
    return dict(status="manual", patch=patch, target=target.id,
                prompt="请在目标宿主核对补丁，只合并缺失项，保留已有专属配置，在本机另行设置凭据。"
                       + (" DSH 只插入独立服务行，已继承或重名的服务请在设置中编辑。"
                          if target.id == "dsh" else ""))


def set_mcp_enabled(hub, host_id, server, enabled, *, authorized=False):
    _require(authorized)
    if not _name(server) or type(enabled) is not bool:
        invalid("无效的服务名或开关")
    target = _Host(hub, host_id, prompts.get_prompt_roots(hub.runtime)["host_roots"])
    if host_id == "dsh":
        return _manual(target, {target.relative: f"- id: mcp-server-{server}\n"
                                f"  disabled: {str(not enabled).lower()}\n"})
    flag = "enabled" if host_id == "codex" else "disabled"
    value = enabled if flag == "enabled" else not enabled
    patch = {target.relative: dict(server=server, field=flag, value=value)}
    if target.status != "unconfigured":
        return _manual(target, patch)
    if server not in target.servers:
        invalid("服务未配置")
    entry = target.servers[server].copy()
    if _enabled(entry) == enabled:
        return dict(status="unchanged")
    if "enabled" in entry or "disabled" in entry:
        if "enabled" in entry:
            entry["enabled"] = enabled
        if "disabled" in entry:
            entry["disabled"] = not enabled
    else:
        entry[flag] = value
    try:
        after = _config_edit(target, {server: entry}, toggle=True)
    except _ERRORS:
        return _manual(target, patch)
    try:
        return _commit(hub, target, [(target.relative, target.raw, after)])
    except OSError:
        return _manual(target, patch)


def _inventory(hub, source, items):
    """画像只统计，不把动态内容固化进目标规则。复杂 Skill 留作可选项。"""
    with hub.db.read_strict() as conn:
        count = conn.execute(f"""SELECT count(*) FROM memory m JOIN current_version v USING(mid)
            WHERE m.scope='global' AND m.state='active' AND m.visibility='shareable'
              AND {hub._active_sql(conn)} AND (m.slot='user_card' OR m.slot GLOB 'profile.*')""", (now(),)).fetchone()[0]
    items.append(dict(kind="profile", count=count, group="optional", reason="通过忆桥按需读取"))
    if not source.root or not source.layout["rules"]:
        return None
    primary, *patterns = source.layout["rules"]
    try:
        skills = checked_path(source.root / source.layout["skills"])
        for path in sorted(skills.glob("*")):
            if _name(path.name) and checked_path(path / "SKILL.md").is_file():
                items.append(dict(kind="skill", name=path.name, group="optional"))
        for pattern in patterns:
            checked_path(source.root / Path(pattern).parent)
            for path in sorted(source.root.glob(pattern)):
                if path != source.root / primary and _name(path.name) and checked_path(path).is_file():
                    items.append(dict(kind="rule", name=path.name, group="optional"))
    except _ERRORS:
        items.append(dict(kind="assets", group="skip", reason="目录不可读"))
    try:
        raw = _read(source.root / primary)
        if not raw:
            return None
        text = raw.decode("utf-8-sig")
        zones = prompts.managed_ranges(text)
        parts = prompts.split_markdown_sections(text)
        if parts["host_only"]:
            items.append(dict(kind="host_only", group="skip"))
        shared = text[slice(*zones["shared"])] if "shared" in zones else parts["shared"]
        if not _safe(shared) or prompts.managed_ranges(shared):
            invalid("不迁移敏感或受管内容")
        return shared.strip("\r\n")
    except _ERRORS:
        items.append(dict(kind="rule", group="skip", reason="不可读、含敏感信息或边界异常"))
        return None


def _merge_rules(raw, shared):
    text = raw.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    shared = newline.join(shared.splitlines()) + newline
    zones = prompts.managed_ranges(text)
    if "shared" in zones:
        start, end = zones["shared"]
        old = text[start:end]
        if shared in old:
            return raw
        result = text[:end] + shared + text[end:]
    else:
        private = prompts.split_markdown_sections(text)["host_only"]
        i = text.index(private) if private else len(text)
        block = ("<!-- MEMOBRIDGE:SHARED:START -->" + newline + shared
                 + "<!-- MEMOBRIDGE:SHARED:END -->" + newline)
        result = text[:i] + (newline if i and not text[:i].endswith("\n") else "") + block + text[i:]
    prompts.managed_ranges(result)
    return rules._encode(raw, result)


def _plan(hub, source, target, servers, include_rules):
    if source == target:
        invalid("请选择不同的来源和目标")
    settings = prompts.get_prompt_roots(hub.runtime)
    src, dst = (_Host(hub, key, settings["host_roots"]) for key in (source, target))
    if src.root and src.root == dst.root:
        invalid("来源和目标不能共用目录")
    if servers is not None and (not isinstance(servers, (list, tuple)) or not all(_name(n) for n in servers)):
        invalid("无效的服务选择")
    items, additions, patch, edits = [], {}, {}, []
    manual = target == "dsh" or dst.status != "unconfigured"
    if src.status != "unconfigured":
        items.append(dict(kind="mcp", group="skip", reason="来源不可读或不支持"))
    for name in sorted(set(servers if servers is not None else src.servers)):
        if not _name(name):
            items.append(dict(kind="mcp", group="skip", reason="服务名不适合传输"))
            continue
        entry = src.servers.get(name)
        config = _portable(entry) if entry else None
        if name in dst.servers or not config:
            items.append(dict(kind="mcp", name=name, group="skip", reason=(
                "目标已配置" if name in dst.servers else "来源缺失、含凭据或需要手动适配")))
            continue
        additions[name] = dst.format_entry(config, _enabled(entry))
        items.append(dict(kind="mcp", name=name, group="host_adapt"))
    if additions:
        patch[dst.relative] = _snippet(dst.id, additions)
        if not manual:
            try:
                edits.append((dst.relative, dst.raw, _config_edit(dst, additions)))
            except _ERRORS:
                manual = True
    shared = _inventory(hub, src, items) if include_rules else None
    if shared and "global_rules" in settings["host_only_overrides"]:
        items.append(dict(kind="rule", group="skip", reason="已设为宿主专属"))
    elif shared:
        items.append(dict(kind="rule", group="shared_migrate"))
        relative = dst.layout["rules"][0] if dst.layout["rules"] else "共享规则.md"
        patch[relative] = _merge_rules(b"", shared).decode()
        if not manual:
            try:
                before = _read(dst.root / relative)
                after = _merge_rules(before or b"", shared)
                if before != after:
                    edits.append((relative, before, after))
            except _ERRORS:
                manual = True
    report = dict(source=source, target=target, items=items, patch=patch,
                  revision=rules._sha(compact([source, target, str(dst.root), patch,
                                               [_digest(before) for _, before, _ in edits]]).encode()))
    if manual:
        report.update(_manual(dst, patch))
    else:
        report["status"] = "preview"
    return report, dst, edits


def migration_preview(hub, source, target, *, servers=None):
    return _plan(hub, source, target, servers, True)[0]


def _apply(hub, source, target, servers, include_rules, authorized, revision=None):
    _require(authorized)
    report, dst, edits = _plan(hub, source, target, servers, include_rules)
    if revision is not None and revision != report["revision"]:
        raise HubError("CONFLICT", "迁移内容已变化，请重新预览")
    if report["status"] == "manual":
        return report
    if not edits:
        return dict(report, status="unchanged")
    try:
        report.update(_commit(hub, dst, edits))
    except OSError:
        report.update(_manual(dst, report["patch"]))
    return report


def apply_migration(hub, source, target, *, authorized=False, servers=None, revision=None):
    return _apply(hub, source, target, servers, True, authorized, revision)


def sync_mcp(hub, source, target, servers, *, authorized=False):
    if not servers:
        invalid("请选择需要同步的服务")
    return _apply(hub, source, target, servers, False, authorized)
