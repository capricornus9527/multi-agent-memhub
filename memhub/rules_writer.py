"""本机规则文件的分级授权、发布与逆向合并。"""
import codecs
from contextlib import contextmanager, suppress
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from . import prompts, sync
from .catalog import plain_file
from .config import data_path
from .models import HubError, invalid, now
from .scope import validate_project_path


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _save(path, obj):
    temp = path.with_suffix("." + uuid.uuid4().hex)
    try:
        sync._flush(temp, json.dumps(obj, ensure_ascii=False).encode())
        sync._retry(os.replace, temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _load(path):
    plain_file(path)
    return json.loads(path.read_bytes())


def _record(root, group, op_id):
    if not isinstance(op_id, str) or not re.fullmatch("[a-f0-9]{32}", op_id):
        invalid("无效规则操作编号")
    return data_path(root, group, op_id + ".json")


def _read(path):
    if plain_file(path).st_size > prompts.MAX_FILE_BYTES:
        invalid("规则文件过大")
    return sync._read(path)


@contextmanager
def _locked(hub):
    if not hub._writable:
        raise HubError("FORBIDDEN", "只读模式不能变更规则")
    with prompts.host_rules_lock(hub.runtime) as root:
        for item in data_path(root, "intents").glob("*.json"):
            op = _load(item)
            path = Path(op["path"])
            if path != _target(hub, op["host_id"], op["workspace_path"]):
                invalid("规则目标变更，需检查未完成写入")
            _finish(root, op)
        try:
            yield root
        except UnicodeError as exc:
            raise HubError("INVALID_ARGUMENT", "规则文件须使用有效 UTF-8 编码") from exc


def _finish(root, op):
    key = op["op_id"]
    path = Path(op["path"])
    temp, recovery = sync.Sync._slots(path, key)
    current = _sha(_read(path))
    if recovery.exists() and _sha(_read(recovery)) != op["before_sha256"]:
        # ReplaceFileW 接管的实际旧版本才是编辑器最后一次保存的结果。
        if current == op["after_sha256"]:
            displaced = recovery.with_suffix(".displaced")
            sync._retry(sync._replace_file, path, recovery, displaced)
            if _sha(_read(displaced)) == current:
                displaced.unlink()
        if recovery.exists():
            raise HubError("RULE_CONFLICT", f"并发版本已保全，请检查 {recovery}")
        _record(root, "intents", key).unlink()
        raise HubError("RULE_CONFLICT", "替换期间发生并发编辑，已还原编辑器版本")
    if recovery.exists() or current == op["after_sha256"]:
        _save(_record(root, "journal", key), op)
        recovery.unlink(missing_ok=True)
    temp.unlink(missing_ok=True)
    _record(root, "intents", key).unlink()
    if current != op["after_sha256"]:
        raise HubError("RULE_CONFLICT", "规则文件已变化，已停止写回")


def _rule_path(root, name, roots):
    path = Path(root) / name
    known = {".gemini", ".codex", ".claude", ".cursor", ".dsh", ".workbuddy", ".antigravity", ".agents"}
    for folder in path.parents:
        if folder.name.casefold() not in ("skills", ".skills"):
            continue
        if folder.parent.name.casefold() in known or folder.parent.match(".gemini/antigravity"):
            invalid("禁止向宿主技能目录写入规则")
    for host, base in roots.items():
        directory = prompts.resolve_host_layout(host).skills_dir or "skills"
        if path.is_relative_to(Path(base) / directory):
            invalid("禁止向宿主技能目录写入规则")
    return path


def _target(hub, host, workspace):
    roots = prompts.get_prompt_roots(hub.runtime)["host_roots"]
    if workspace is not None:
        if host is not None:
            invalid("宿主与项目只能选择一个")
        root = validate_project_path(workspace, paths=hub.runtime)
        state = hub.local_state.project_snapshot()
        scope = state["path_to_scope"].get(root)
        if not scope or scope in state["archived_scopes"]:
            invalid("仅接受已绑定的活跃项目目录")
        return _rule_path(root, "AGENTS.md", roots)
    layout = prompts.resolve_host_layout(host)
    if layout.rules_file is None:
        invalid("该宿主不支持通用规则写入")
    source = roots.get(host)
    if not source:
        invalid("未绑定规则宿主")
    root = prompts.resolve_host_root_dir(source, hub_root=hub.runtime)
    if str(root).lower() in hub.local_state.project_snapshot()["path_to_scope"]:
        invalid("不能将项目目录用作全局宿主")
    return _rule_path(root, layout.rules_file, roots)


def _hunks(before, after):
    a, b = before.splitlines(True), after.splitlines(True)
    return [dict(start=i, result_start=k, old=a[i:j], new=b[k:l],
                 left=b[max(0, k-2):k], right=b[l:l+2])
            for tag, i, j, k, l in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
            if tag != "equal"]


def _operation(path, before, after, **metadata):
    if len(after) > prompts.MAX_FILE_BYTES:
        invalid("规则文件过大")
    text = before.decode("utf-8-sig")
    result = after.decode("utf-8-sig")
    prompts.managed_ranges(result)
    key = uuid.uuid4().hex
    return dict(op_id=key, path=str(path), before_sha256=_sha(before), after_sha256=_sha(after),
                before_file=f"backups/{key}.bak", bom=before.startswith(codecs.BOM_UTF8),
                newline="\r\n" if "\r\n" in text else "\n", encoding="utf-8",
                hunks=_hunks(text, result), created_at=now(), **metadata)


def _apply_hunks(before, op):
    lines = before.decode("utf-8-sig").splitlines(True)
    for h in reversed(op["hunks"]):
        i = h["start"]
        lines[i:i+len(h["old"])] = h["new"]
    return _encode(before, "".join(lines))


def _encode(raw, text):
    return text.encode("utf-8-sig" if raw.startswith(codecs.BOM_UTF8) else "utf-8")


def _publish(hub, root, op):
    from .skills import forbid_export

    path = _target(hub, op["host_id"], op["workspace_path"])
    key = op["op_id"]
    before = _read(path)
    if str(path) != op["path"] or _sha(before) != op["before_sha256"]:
        raise HubError("RULE_CONFLICT", "目标或内容已变化，需重新核对差异")
    after = _apply_hunks(before, op)
    if _sha(after) != op["after_sha256"]:
        invalid("规则差异校验失败")
    # 提案后可能新增候选。重建完整目标分区，包含未变的上下文和删除后相邻的行。
    def section(raw):
        text = raw.decode("utf-8-sig")
        ranges = prompts.managed_ranges(text)
        if op["zone"] == "project" and not ranges:
            return text
        start, end = ranges.get(op["zone"], (0, 0))
        return text[start:end]

    forbid_export(hub, section(after), before=section(before))
    if op["zone"] == "l0" and op.get("confirmed_at"):
        from .briefing import render_l0_pointer

        text = after.decode("utf-8-sig")
        start, end = prompts.managed_ranges(text)["l0"]
        if text[start:end].splitlines() != render_l0_pointer(hub).splitlines():
            raise HubError("RULE_CONFLICT", "L0 指针已变化，请重新同步后确认")
    backup = data_path(root, "backups", key + ".bak")
    if not backup.exists():
        sync._flush(backup, before)
    if _read(backup) != before:
        invalid("规则备份校验失败")
    temp, recovery = sync.Sync._slots(path, key)
    intent = _record(root, "intents", key)
    _save(intent, op)
    sync._flush(temp, after)
    if _read(path) != before:
        temp.unlink()
        intent.unlink()
        raise HubError("RULE_CONFLICT", "编辑器已保存新内容")
    sync._retry(sync._replace_file, path, temp, recovery)
    _finish(root, op)
    return dict(status="applied", **op)


def set_policy(hub, policy):
    if policy not in ("moderate", "strict"):
        invalid("无效规则授权档位")
    with _locked(hub) as root:
        _save(root / "policy.json", policy)
    return dict(policy=policy)


def proposals(hub):
    root = prompts._local_dir(hub.runtime, "rules", "proposals")
    items = []
    for file in sorted(root.glob("*.json")):
        with suppress(FileNotFoundError):
            items.append(_load(file))
    return items


def journal(hub):
    root = prompts._local_dir(hub.runtime, "rules", "journal")
    return sorted((_load(p) for p in root.glob("*.json")),
                  key=lambda op: op["created_at"], reverse=True)


def confirm(hub, op_id):
    with _locked(hub) as root:
        path = _record(root, "proposals", op_id)
        try:
            op = _load(path)
        except FileNotFoundError as exc:
            raise HubError("NOT_FOUND", "规则提案已处理或不存在") from exc
        result = _publish(hub, root, dict(op, confirmed_at=now()))
        path.unlink()
        return result


_REDLINE = re.compile(r"红线|\bred[ -]?lines?\b", re.I)
_READ_SCOPE = re.compile(r"(?:可读(?:取)?|允许读取|读取授权)(?:的)?(?:目录|范围|路径|项目|文件)")
_READ_GRANT = re.compile(r"(?:可以?|允许|授权|准许|获准)读取|可读(?:目录|范围|路径|项目|文件)")
_OUTBOUND = re.compile(r"上传|外发|对外(?:发送|分享|发布)|\b(?:upload|send|share)\b", re.I)
_MUTATION = re.compile(r"写回|写入|提交|推送|发布|覆盖|删除|\b(?:write[ -]?back|commit|push|delete)\b", re.I)
_PERMIT = re.compile(r"允许|放行|可以|自动|免核对|无需|直接|\bauto(?:matically)?\b|\bwithout\b", re.I)
_RESTRICT = re.compile(r"禁止|严禁|不得|不允许|须(?:先)?(?:确认|核对)|\b(?:never|must not|do not)\b", re.I)


def _rule_boundaries(text):
    """按整区提取红线、授权和约束，避免仅凭变更行或语气词判断。"""
    redlines, grants, restrictions = [], set(), set()
    level = 0
    section = {}
    for line in text.splitlines():
        heading = re.match(r"^\s*(#{1,6})\s+", line)
        if heading:
            depth = len(heading[1])
            section = {k: v for k, v in section.items() if k < depth}
            section[depth] = line.strip()
            if not level or depth <= level:
                level = depth if _REDLINE.search(line) else 0
        if level or re.match(r"^\s*[-*【\[]*\s*(?:全局|硬)?(?:红线|redline)", line, re.I):
            redlines.append(line.strip())
        context = tuple(section.values())
        item = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.+)", line)
        if item and any(_READ_SCOPE.search(title) for title in context):
            grants.add((context, item[1].strip()))
        for clause in re.split(r"[。；;，,]|\.(?=\s|$)", line):
            restriction = _RESTRICT.search(clause)
            permit = _PERMIT.search(clause)
            if (_OUTBOUND.search(clause) or _READ_GRANT.search(clause)
                    or (restriction and (_MUTATION.search(clause) or "读取" in clause))
                    or (permit and _MUTATION.search(clause, permit.end()))):
                target = restrictions if restriction else grants
                target.add((context, clause.strip()))
    return redlines, grants, restrictions


def _risk(change, op, before, after):
    if op["zone"] == "l0":
        return None  # 本机生成的指针，已单独校验来源。
    if change in ("redline", "authorization", "cross_layer", "conflict", "invalid_path"):
        return change
    # 同一句写到另一个项目标题下也会扩大范围，不能凭全文件去重结果免审。
    old, granted, restricted = _rule_boundaries(before)
    new, grants, restrictions = _rule_boundaries(after)
    if old != new or grants - granted or restricted - restrictions:
        return "sensitive_rule"
    return None


def reject(hub, op_id):
    with _locked(hub) as root:
        try:
            _record(root, "proposals", op_id).unlink()
        except FileNotFoundError as exc:
            raise HubError("NOT_FOUND", "规则提案已处理或不存在") from exc
    return dict(status="rejected", op_id=op_id)


def policy(hub):
    path = prompts._local_dir(hub.runtime, "rules") / "policy.json"
    return _load(path) if path.exists() else "moderate"


def _discard_proposals(previous, keep=None):
    for file, _ in previous:
        if file != keep:
            with suppress(FileNotFoundError):
                sync._retry(file.unlink)


def propose_or_apply(hub, *, host_id=None, workspace_path=None, zone="shared",
                     content, change="new_principle", reason, expected_sha256=None, automatic=False):
    from .skills import forbid_export

    forbid_export(hub, content)
    if change not in ("explicit", "mechanical", "routine", "redline", "authorization",
                      "cross_layer", "conflict", "new_principle", "invalid_path"):
        invalid("无效规则变更类别")
    if not isinstance(content, str) or not isinstance(reason, str) or not reason.strip():
        invalid("需要规则正文与变更理由")
    if zone not in ("shared", "project", "l0") or (zone == "project") != (workspace_path is not None):
        invalid("规则分区和目标不匹配")
    if zone == "project" and (change != "explicit" or re.search(
            r"动态记忆|活跃简报|近期对话|memory_brief|memory_relay|^<!-- MEMOBRIDGE:", content, re.M)):
        invalid("项目规则仅接受明确的静态规则调整")
    if prompts.managed_ranges(content) or re.search(r"^##\s+宿主专属", content, re.M):
        invalid("正文不能携带分区标记")
    with _locked(hub) as root:
        if automatic:
            from .steward import builtin_config

            live = builtin_config(hub)["live_brief_sync"]
            if not live["enabled"] or host_id not in live["hosts"]:
                return dict(status="skipped")
        if zone == "l0":
            from .briefing import render_l0_pointer
            if len(content) > 400 or content != render_l0_pointer(hub):
                invalid("仅可同步本机生成的 L0 指针")
        hosts = [host for host in prompts.get_prompt_roots(hub.runtime)["host_roots"]
                 if prompts.resolve_host_layout(host).rules_file is not None] if host_id == "*" else [host_id]
        if not hosts:
            invalid("没有已绑定宿主")
        ops = []
        mode = policy(hub)
        scanned, unchanged = set(), set()
        for host in hosts:
            path = _target(hub, host, workspace_path)
            raw = _read(path)
            if expected_sha256 is not None and _sha(raw) != expected_sha256:
                raise HubError("RULE_CONFLICT", "规则已更新")
            text = raw.decode("utf-8-sig")
            zones = prompts.managed_ranges(text)
            newline = "\r\n" if "\r\n" in text else "\n"
            body = newline.join(content.splitlines())
            if body and (zone != "project" or text.endswith("\n")):
                body += newline
            initialize_l0 = automatic and host == "dsh" and zone == "l0" and "l0" not in zones
            if zone == "project" and not zones:
                if expected_sha256 is None:
                    invalid("无托管边界的项目规则写入须提供 expected_sha256")
                i, j = 0, len(text)
                if prompts.split_markdown_sections(text)["host_only"]:
                    invalid("项目规则不能覆盖宿主专属区")
            elif zone in zones:
                i, j = zones[zone]
            elif initialize_l0:
                i = j = 0
                body = f"<!-- MEMOBRIDGE:L0:START -->{newline}{body}<!-- MEMOBRIDGE:L0:END -->{newline}{newline}"
            else:
                invalid("请先修复或建立显式托管边界")
            after = _encode(raw, text[:i] + body + text[j:])
            scanned.add(path)
            if after != raw:
                op = _operation(path, raw, after, change=change, zone=zone, reason=reason,
                                host_id=host, workspace_path=workspace_path)
                if zone == "l0":
                    old_summary = text[i:j].partition("。活跃项目：")[0] or "全局红线摘要："
                    new_summary = content.partition("。活跃项目：")[0]
                    op["redline_changed"] = old_summary != new_summary
                risk = "strict" if mode != "moderate" else _risk(change, op, text, after.decode("utf-8-sig"))
                ops.append((op, risk))
            else:
                unchanged.add(path)
        previous_by_path = {}
        for file in sorted(data_path(root, "proposals").glob("*.json")):
            old = _load(file)
            path = Path(old["path"])
            if path in scanned and old["zone"] == zone:
                previous_by_path.setdefault(path, []).append((file, old))
        for path in unchanged:
            _discard_proposals(previous_by_path.get(path, ()))
        if not ops:
            return dict(status="unchanged")
        results = []
        for op, risk in ops:
            previous = previous_by_path.get(Path(op["path"]), ())
            keep = None
            if risk:
                op["risk"] = risk
                for file, old in previous:
                    if all(old[k] == op[k] for k in ("before_sha256", "after_sha256", "risk")):
                        keep, op = file, old
                        break
                else:
                    _save(_record(root, "proposals", op["op_id"]), op)
                results.append(dict(status="proposed", **op))
            else:
                results.append(_publish(hub, root, op))
            _discard_proposals(previous, keep)
        return dict(status="batch", items=results) if host_id == "*" else results[0]


def _reverse(op, original, current):
    after = _apply_hunks(original, op).decode("utf-8-sig").splitlines(True)
    text = current.decode("utf-8-sig")
    current_lines = text.splitlines(True)
    live = current_lines.copy()
    start, end = 0, len(live)
    if op["zone"] != "project":
        zone = prompts.managed_ranges(text).get(op["zone"])
        if not zone:
            return None
        start, end = (len(text[:i].splitlines()) for i in zone)
    matching = difflib.SequenceMatcher(None, after, current_lines, autojunk=False).get_matching_blocks()
    positions = {i+n: j+n for i, j, count in matching for n in range(count)}
    for h in reversed(op["hunks"]):
        k, size = h["result_start"], len(h["new"])
        if size == 0:
            left = positions.get(k - 1) if k else -1
            right = positions.get(k) if k < len(after) else len(current_lines)
            if left is None or right is None or not start <= left + 1 <= right <= end:
                return None
            gap = current_lines[left + 1:right]
            if gap and gap != h["old"]:
                return None
            # 重复上下文可能让三方对齐选中错误的删除位置。
            before, after_gap = h["left"], h["right"]
            matches = [(i, j) for i in range(start, end + 1)
                       for j in (i, i + len(h["old"])) if j <= end
                       and (current_lines[max(0, i-len(before)):i] == before if before else i == 0)
                       and (current_lines[j:j+len(after_gap)] == after_gap if after_gap else j == len(current_lines))
                       and (j == i or current_lines[i:j] == h["old"])]
            if matches != [(left + 1, right)]:
                return None
            if not gap:
                live[left + 1:right] = h["old"]
            continue
        i = positions.get(k, len(live) if k == len(after) else None)
        if i is None or i < start or i + size > end:
            return None
        if size == len(h["old"]):
            for n in reversed(range(size)):
                j = positions.get(k+n)
                if j is None or j >= end or live[j] != h["new"][n]:
                    return None
                live[j] = h["old"][n]
            continue
        if any(positions.get(k+n) != i+n for n in range(size)) or live[i:i+size] != h["new"]:
            return None
        live[i:i+size] = h["old"]
    return _encode(current, "".join(live))


def undo(hub, op_id):
    with _locked(hub) as root:
        op = _load(_record(root, "journal", op_id))
        if any(row.get("undo_of") == op_id for row in journal(hub)):
            return dict(status="already_undone", op_id=op_id)
        path = _target(hub, op["host_id"], op["workspace_path"])
        if str(path) != op["path"]:
            invalid("规则目标已变化")
        original = _read(data_path(root, "backups", op_id + ".bak"))
        if _sha(original) != op["before_sha256"]:
            invalid("原始快照损坏")
        current = _read(path)
        prompts.managed_ranges(current.decode("utf-8-sig"))
        restore = original if _sha(current) == op["after_sha256"] else _reverse(op, original, current)
        if restore is None:
            return dict(status="conflict", op_id=op_id, before=original.decode("utf-8-sig"),
                        after=_apply_hunks(original, op).decode("utf-8-sig"),
                        current=current.decode("utf-8-sig"))
        inverse = _operation(path, current, restore, undo_of=op_id, reason="精确撤回",
                             host_id=op["host_id"], workspace_path=op["workspace_path"], zone=op["zone"])
        return _publish(hub, root, inverse)
