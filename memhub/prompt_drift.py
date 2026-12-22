"""仅供 MCP 的轻提醒与显式检查时的本机回执清理。"""
import difflib
import os
import re

from .catalog import open_file, plain_file, verified_info
from .inbox import _delete_handle
from .models import HubError
from .prompts import (HOST_ID_PATTERN, HOST_LAYOUTS, _affected, _local_dir, _pinned_dir,
                      evaluate_prompts, get_prompt_roots, resolve_host_root_dir, validate_host_id)

_RECEIPT = re.compile(r"([0-9a-f]{16})\." + HOST_ID_PATTERN + r"\.seen")


def _rule_sources(hub, redact, unavailable):
    from .config import test_host
    from .models import now
    from .prompts import MAX_FILE_BYTES, _read_bytes, resolve_host_layout, split_markdown_sections

    if test_host() is not None and not hub.runtime.isolated:
        raise HubError("INVALID_ARGUMENT", "隔离模式必须指定模拟宿主")
    config = get_prompt_roots(hub.runtime)
    if "global_rules" not in config["host_only_overrides"]:
        for host, raw in config["host_roots"].items():
            rules_file = resolve_host_layout(host).rules_file
            if rules_file is None:
                continue
            try:
                path = resolve_host_root_dir(raw, hub_root=hub.runtime) / rules_file
                text = _read_bytes(path, plain_file(path), MAX_FILE_BYTES).decode("utf-8-sig")
                shared = split_markdown_sections(text)["shared"]
                if shared is None or redact(text) != text:
                    unavailable.append(host)
                    continue
                yield "global", f"{host}/{rules_file}", shared, True
            except (OSError, ValueError, HubError):
                unavailable.append(host)
    archived = hub.local_state.project_snapshot()["archived_scopes"]
    with hub.db.read_strict() as conn:
        rows = conn.execute("""
            SELECT m.scope, v.title, v.body FROM memory m JOIN current_version v USING(mid)
            WHERE m.visibility='shareable' AND m.archived_at IS NULL
              AND m.state IN ('active','implemented') AND (v.expires_at IS NULL OR v.expires_at>?)
              AND (m.kind IN ('decision','preference','pitfall') OR
                   (m.kind='fact' AND (m.constraint_level!='none' OR m.slot GLOB 'rule.*')))
            ORDER BY CASE WHEN m.scope='global' THEN 0 WHEN m.scope GLOB 'domain:*' THEN 1 ELSE 2 END,
                     m.scope, m.mid""", (now(),))
        for scope, title, body in rows:
            if scope not in archived:
                yield scope, scope + " / " + title, body, False


def _rule_lines(body):
    fence, paragraph = None, []
    for number, line in enumerate(body.splitlines() + [""], 1):
        text = line.strip()
        if fence:
            if text.startswith(fence):
                fence = None
            continue
        marker = next((m for m in ("```", "~~~") if text.startswith(m)), None)
        skip = marker or not text or text.startswith(("#", ">"))
        if paragraph and (skip or re.match(r"(?:[-*+]|\d+[.)])\s+", text)):
            # 保留短行的条款边界，仅对软换行造成的超长自然段合并计数。
            if len(paragraph) > 1 and sum(len(t) for _, t in paragraph) > 500:
                yield paragraph[0][0], " ".join(t for _, t in paragraph)
            else:
                yield from paragraph
            paragraph.clear()
        if marker:
            fence = marker
        elif not skip:
            paragraph.append((number, text))


def rule_slimming(hub, *, redact):
    """对已登记的共享规则和可分享的活跃约定出具建议，不推进治理基线或写回执。"""
    findings, seen, unavailable = [], {}, []
    withheld = 0
    for scope, label, body, host_rule in _rule_sources(hub, redact, unavailable):
        if redact(body) != body or redact(label) != label:
            withheld += 1
            continue
        level = "global" if scope == "global" else "domain" if scope.startswith("domain:") else "project"
        for line_no, text in _rule_lines(body):
            key = " ".join(re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", text).split())
            prior = seen.setdefault(key, {})
            # 不把两端刻意对齐的全局规则当作冗余，也不建议跨无关项目删规则。
            same = prior.get("global") or prior.get(scope)
            if host_rule and same and same[0] != label:
                continue
            prior.setdefault(scope, (label, line_no))
            if same:
                reason, suggestion = "duplicate", f"与 {same[0]} 第 {same[1]} 行相同，核对后只保留一处"
            elif len(text) > 500:
                reason, suggestion = "long", f"单段 {len(text)} 字，建议拆分并将操作步骤放入专门文档"
            elif level != "project" and re.search(r"本项目|当前仓库|仅限项目|[A-Za-z]:[\\/]", text):
                reason, suggestion = "move_down", "适用范围较窄，建议移入对应项目规则"
            else:
                continue
            excerpt = text if len(text) <= 500 else text[:497] + "…"
            diff = "\n".join(difflib.unified_diff([excerpt], ["（建议）" + suggestion],
                                                   fromfile=label, tofile="建议", lineterm=""))
            findings.append(dict(level=level, source=label, line=line_no, reason=reason,
                                 suggestion=suggestion, diff=diff))
            if len(findings) >= 100:
                return dict(findings=findings, unavailable=unavailable, withheld=withheld, truncated=True)
    return dict(findings=findings, unavailable=unavailable, withheld=withheld, truncated=False)


def _seen_dir(root, roots, *, create):
    for raw in roots.values():
        resolve_host_root_dir(raw, hub_root=root)
    return _pinned_dir(root, "drift_seen", create=create)


def snapshot_seen(root, *, layouts=HOST_LAYOUTS):
    snapshot = set()
    try:
        if not _local_dir(root, "drift_seen").exists():
            return snapshot
        roots = get_prompt_roots(root, layouts=layouts)["host_roots"]
        with _seen_dir(root, roots, create=False) as directory:
            for path in directory.iterdir():
                if not _RECEIPT.fullmatch(path.name):
                    continue
                try:
                    info = plain_file(path)
                    snapshot.add((path.name, info.st_ino, info.st_mtime_ns))
                except (OSError, HubError):
                    continue
    except (OSError, HubError, ValueError):
        pass
    return snapshot


def cleanup_stale_seen(root, *, active_fp, snapshot=None, layouts=HOST_LAYOUTS):
    if snapshot is None:
        snapshot = snapshot_seen(root, layouts=layouts)
    if not snapshot:
        return 0
    removed = 0
    try:
        roots = get_prompt_roots(root, layouts=layouts)["host_roots"]
        with _seen_dir(root, roots, create=False) as directory:
            for name, inode, stamp in snapshot:
                match = _RECEIPT.fullmatch(name)
                if not match or match[1] == active_fp:
                    continue
                path = directory / name
                try:
                    expected = plain_file(path)
                    with open_file(path, delete=True) as stream:
                        info = verified_info(stream, expected)
                        if (info.st_ino, info.st_mtime_ns) != (inode, stamp):
                            continue
                        _delete_handle(stream)
                    removed += 1
                except (OSError, HubError):
                    continue
    except (OSError, HubError, ValueError):
        pass
    return removed


class PromptDriftWatcher:
    def __init__(self):
        self.cache = {}

    def check_for_meta(self, root, *, agent, layouts=HOST_LAYOUTS):
        try:
            host = agent.strip().lower()
            if host == "user":
                return None
            validate_host_id(host)
            roots = get_prompt_roots(root, layouts=layouts)["host_roots"]
            if len(roots) < 2 or host not in roots:
                return None
            report = evaluate_prompts(root, layouts=layouts, cache=self.cache)
            fp = report["drift_fp"]
            if not fp or report["host_roots"] != roots:
                return None
            summary = [{key: item[key] for key in ("asset_id", "status", "warnings")}
                       for item in report["assets"].values() if _affected(item)]
            with _seen_dir(root, roots, create=True) as directory:
                fd = os.open(directory / f"{fp}.{host}.seen", os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
            return dict(drift_fp=fp, host=host, assets=summary, command="hub.py prompts brief")
        except FileExistsError:
            return None
        except Exception:
            # 可选提醒不能改变已成功的 memory_meta 结果。
            return None
