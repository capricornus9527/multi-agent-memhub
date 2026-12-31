"""网页 AI 回复只是一组写入建议。预览和逐条提交分别在各自的快照校验。"""
import json
import re
import sqlite3

from . import ideas, receipts
from .models import (KINDS, LEVELS, REQUIRED_SLOT, STATES, HubError, compact, evidence_json, expiration,
                     flag, invalid, is_uuid4, line, meta_revision, validate_body, validate_tags,
                     visibility_value, weight)
from .scope import is_reserved_scope, resolve_scope
from .search import find_near_duplicates
from .service import _check_mid, _handoff_slot, _unique_keys

_ACTIONS = ("record", "supersede", "handoff", "promote")
_FENCE = re.compile(r"^[ \t]*`{3}json[ \t]*\r?\n(.*?)^[ \t]*`{3}[ \t]*\r?$", re.I | re.M | re.S)
_CURRENT = """SELECT m.scope,m.kind,m.slot,m.visibility,m.pinned,m.state,m.constraint_level,
                     m.archived_at,m.meta_device,m.meta_updated_at,v.*
              FROM memory m JOIN current_version v USING(mid) WHERE m.archived_at IS NULL AND """


def parse_import_payload(raw_text_or_obj):
    data = raw_text_or_obj
    try:
        if isinstance(data, str):
            text = data.strip()
            blocks = _FENCE.findall(text)
            if len(blocks) > 1:
                invalid("一次只能导入一个 json 围栏块")
            data = json.loads(blocks[0] if blocks else text, object_pairs_hook=_unique_keys,
                              parse_constant=lambda _: invalid("非法 JSON 数值"))
        if isinstance(data, dict):
            data = data.get("items")
        if not isinstance(data, list) or not 1 <= len(data) <= 50:
            invalid("需要 1..50 条建议")
        # 拒绝 NaN、Infinity 与孤立代理码点，包含直接传入的 Python 对象。
        compact(data).encode("utf-8")
    except (ValueError, TypeError, OverflowError, RecursionError):
        invalid("无效的 JSON 导入内容")
    for item in data:
        if not isinstance(item, dict) or item.get("action") not in _ACTIONS:
            invalid("导入条目必须指定 record、supersede、handoff 或 promote")
    return data


def _check_current(row, expected, report, applying):
    if row is None:
        raise HubError("NOT_FOUND", "记忆不存在或已归档")
    for key in ("mid", "vid", "vuid", "title", "visibility"):
        report["current_" + key] = row[key]
    report["current_meta"] = meta_revision(row)
    if expected is None and not applying:
        report["warnings"].append("确认续写或升格时请携带当前版本的 expected_vuid")
    elif not is_uuid4(expected):
        invalid("必须提供 UUID4 格式的 expected_vuid")
    elif expected != row["vuid"]:
        raise HubError("VERSION_CONFLICT", f"当前 vid 为 {row['vid']}，请先重读")


def _slot_owner(conn, scope, kind, slot):
    if slot is not None:
        return conn.execute(_CURRENT + "m.scope=? AND m.kind=? AND m.slot=?", (scope, kind, slot)).fetchone()


def _promotion_options(item):
    if "expires_at" in item:
        invalid("promote 不支持 expires_at")
    if "visibility" in item:
        visibility_value(item["visibility"])
    options = {key: item[key] for key in ("kind", "slot", "title", "body", "tags", "importance",
                                          "pinned", "actor", "reason", "archive_source", "expected_meta") if key in item}
    if "expected_visibility" in item:
        options["expected_visibility"] = visibility_value(item["expected_visibility"])
    if item.get("visibility") == "private":
        options["expected_visibility"] = "private"
    return options


def prepare_item(conn, item, *, applying, report=None, reference_time=None):
    """显式提取可写字段，所有 current_*、effective_visibility 和预检成功标记均不作为输入。"""
    if report is None:
        report = dict(warnings=[])
    action = item["action"]
    # move_scope 仅供服务内部调用，不扩展 JSON 导入的动作白名单。
    copying = action in ("promote", "move_scope")
    expected = item.get("expected_vuid")
    archive_mid = source = None
    visibility = visibility_value(item.get("visibility", "shareable"))
    if action == "supersede" or copying:
        mid = _check_mid(item.get("source_mid" if copying else "mid"))
        source = conn.execute(_CURRENT + "m.mid=?", (mid,)).fetchone()
        if source:
            ideas.guard(source["slot"])
        _check_current(source, expected, report, applying)
        if copying:
            _promotion_options(item)
            scope = line(item.get("target_scope"), "target_scope")
            if action == "move_scope":
                scope = resolve_scope(conn, {}, explicit_scope=scope, workspace_path=None)["scope"]
                if scope == "domain:" or scope == source["scope"]:
                    invalid("目标作用域必须有效且不同于源作用域")
            elif not is_reserved_scope(scope) or scope == "domain:":
                invalid("升格目标必须是 global 或非空的 domain:*")
            if type(item.get("archive_source", False)) is not bool:
                invalid("archive_source 必须是布尔值")
            if item.get("archive_source"):
                archive_mid = mid
        else:
            scope = source["scope"]
    else:
        scope = resolve_scope(conn, {}, explicit_scope=line(item.get("scope"), "scope"),
                              workspace_path=None)["scope"]
        if action == "handoff":
            slot = _handoff_slot(item.get("task"))
            source = _slot_owner(conn, scope, "handoff", slot)
            if source:
                report["slot_conflict"] = True
                _check_current(source, expected, report, applying)
            elif expected is not None:
                raise HubError("VERSION_CONFLICT", "交接槽位已释放，不能续写")
        elif expected is not None:
            invalid("record 不接受 expected_vuid")

    if source:
        if "expected_meta" in item and item["expected_meta"] != report["current_meta"]:
            raise HubError("VERSION_CONFLICT", "源记忆的范围或属性已变更，请刷新后重新确认")
        if copying:
            from .eligibility import conflicted_mids
            if source["mid"] in conflicted_mids(conn):
                raise HubError("CONFLICT_PENDING", "请先裁决源记忆的同步冲突")
        if source["visibility"] == "private" and item.get("visibility") == "shareable":
            report["warnings"].append("源记忆为 private，禁止改为 shareable，强制继承 private")
        # 续写与复制都要保留预览时的限制，单独恢复共享不会改变正文版本。
        expected_visibility = visibility_value(item.get("expected_visibility", "shareable"))
        if "private" in (source["visibility"], expected_visibility):
            visibility = "private"
    report["effective_visibility"] = visibility

    def field(key, default=None):
        if source and item.get(key) is None:
            return source[key]
        return item.get(key, default)

    tags = validate_tags(item.get("tags"))
    if source and (copying or item.get("tags") is None):
        tags = validate_tags(list(dict.fromkeys(json.loads(source["tags_json"]) + tags)))
    reason = item.get("reason", "")
    if action == "promote" and reason is None:
        reason = "升格自 " + source["mid"]
    if action == "move_scope" and reason is None:
        reason = f"调整范围自 {source['scope']}（{source['mid']}）"
    if not isinstance(reason, str):
        invalid("reason 必须为文本")
    fields = dict(title=line(field("title"), "title", 512), body=validate_body(field("body")),
                  tags=tags, actor=line(item.get("actor", "user"), "actor"), reason=reason,
                  importance=weight(field("importance", 0.5)),
                  expires_at=source["expires_at"] if copying else expiration(item.get("expires_at")))

    if action == "supersede" or (action == "handoff" and source):
        # 交接槽位已按规范化 task 定位。续写仅允许收紧隐私，绝不自动公开。
        fields.update(mid=source["mid"], expected_vuid=expected, visibility=visibility)
        if action == "handoff" and "pinned" in item:
            fields["pinned"] = flag(item["pinned"], "pinned")
        return "supersede", fields, None

    if action == "handoff":
        kind = "handoff"
    else:
        kind, slot = field("kind"), field("slot")
    if kind not in KINDS:
        invalid("未知的记忆类型")
    if slot is not None or kind in REQUIRED_SLOT:
        slot = line(slot, "slot")
        ideas.guard(slot)
    fields.update(scope=scope, kind=kind, slot=slot, pinned=flag(field("pinned", 0), "pinned"),
                  visibility=visibility)
    if copying:
        # 原件的资格和证据由本次事务确定。换类型、改正文、导入建议均不构成转正。
        level = source["constraint_level"]
        if archive_mid is None and level != "redline" and item.get("pinned") is not None:
            level = "core" if fields["pinned"] else "none"
        fields.update(state=source["state"], constraint_level=level, review_after=source["review_after"],
                      evidence=json.loads(source["evidence_json"]))
    else:
        for key, choices in (("state", STATES), ("constraint_level", LEVELS)):
            if item.get(key) is not None:
                if item[key] not in choices:
                    invalid(f"未知的 {key}")
                fields[key] = item[key]
        fields["review_after"] = expiration(item.get("review_after"), "review_after")
        if item.get("evidence") is not None:
            evidence_json(item["evidence"])
            fields["evidence"] = item["evidence"]
    owner = _slot_owner(conn, scope, kind, slot)
    if owner:
        report["slot_conflict"] = True
        report["slot_mid"] = owner["mid"]
        if not source:
            _check_current(owner, None, report, False)
    if action == "record":
        if type(item.get("force", False)) is not bool:
            invalid("force 必须为布尔值")
        candidates = find_near_duplicates(conn, scope, kind, fields["title"], fields["body"],
                                          reference_time=reference_time)
        report["candidates"] = candidates
        if candidates and not owner and not item.get("force"):
            raise HubError("NEAR_DUPLICATE", "存在近似记忆，请核对后再确认新增")
    if owner:
        raise HubError("SLOT_CONFLICT", "目标槽位已占用")
    return "record", fields, archive_mid


def preview_import(db, raw_payload, *, reference_time=None):
    items = parse_import_payload(raw_payload)
    reports = []
    with db.read_strict() as conn:
        for item in items:
            report = dict(action=item["action"], item=item, ok=True, warnings=[], candidates=[], slot_conflict=False)
            try:
                prepare_item(conn, item, applying=False, report=report, reference_time=reference_time)
            except HubError as exc:
                report.update(ok=False, **exc.as_dict())
            reports.append(report)
    return dict(items=reports)


def apply_import(service, items, *, request_id=None):
    results = []
    if isinstance(items, dict) and request_id is None:
        request_id = items.get("request_id")
    items = parse_import_payload(items)
    if request_id is not None:
        # 批次固定内容及顺序，逐项事务保留原有的部分成功语义。建议正文不能指定本机请求 ID。
        request_id = line(request_id, "request_id")
        digest = receipts.request_digest("import_batch", {"items": [receipts.import_fields(i) for i in items]})
        with service.db.write() as conn:
            if receipts.lookup(conn, request_id, digest) is None:
                receipts.save(conn, request_id, digest, {"_batch": True})
    for index, item in enumerate(items):
        action = item["action"]
        key = (receipts.request_digest("import_item", {"batch": request_id, "index": index})
               if request_id is not None else None)
        try:
            if action == "promote":
                result = service.promote_memory(item.get("source_mid"), item.get("expected_vuid"),
                                                item.get("target_scope"), request_id=key, **_promotion_options(item))
            else:
                result = service._write("import", item=item, request_id=key, sync=True)
            results.append(dict(action=action, ok=True, **result))
        except HubError as exc:
            results.append(dict(action=action, ok=False, **exc.as_dict()))
        except (sqlite3.Error, OSError):
            results.append(dict(action=action, ok=False, error=dict(
                code="INTERNAL_ERROR", message="写入失败，已保留之前成功的条目")))
            for skipped in items[index + 1:]:
                results.append(dict(action=skipped["action"], ok=False, skipped=True, error=dict(
                    code="ABORTED", message="前序写入失败，已中止后续条目")))
            break
    return dict(results=results, applied=sum(r["ok"] for r in results))
