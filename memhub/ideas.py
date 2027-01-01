"""本机灵感。专用槽位用于隔离，所有权还需要首版创建凭据。"""
from datetime import date
import json
import re
import uuid

from . import changes, lineage
from .archive import _hash
from .models import (HubError, evidence_json, expiration, invalid, is_uuid4, line,
                     meta_revision, now, validate_body, validate_tags)

PERSONAL = "domain:ideas"
PREFIX = "idea.local."
TOOLS = ("manual", "local_mcp", "web_ui", "steward")
WEB_TOOL = "web_chatgpt_memory"
ACTIONS = ("create", "revise", "defer", "archive", "restore", "undo")
OPERATIONS = frozenset("idea_" + a for a in ACTIONS)
CONFLICT = "内容或授权有变化，请重新核对"


def is_slot(slot):
    return isinstance(slot, str) and slot.startswith(PREFIX)


def ordinary_sql(alias="m"):
    # 旧库允许普通槽位使用该前缀。只有主链首版的创建凭据能划归灵感。
    return f"""({alias}.slot IS NULL OR {alias}.slot NOT GLOB '{PREFIX}*' OR NOT EXISTS (
        SELECT 1 FROM memory_change ic JOIN version iv ON iv.vuid=ic.vuid AND iv.mid=ic.mid
        WHERE ic.mid={alias}.mid AND ic.operation='idea_create' AND iv.rev=1))"""


def guard(slot):
    if is_slot(slot):
        raise HubError("FORBIDDEN", "请在灵感与想法中管理这条记录")


def valid_ref(ref):
    if not isinstance(ref, dict):
        return False
    fields = {"proposer", "confirmed_by", "tool", "source"}
    if ref.get("tool") == WEB_TOOL:
        return ref == dict(tool=WEB_TOOL, source="网页直接提交", proposer="unknown", confirmed_by=None)
    if ref.get("tool") == "steward":
        fields.add("proof")
        if ref.get("source") != "会话原话" or not re.fullmatch("[0-9a-f]{64}", str(ref.get("proof"))):
            return False
    return (set(ref) == fields
            and ref["proposer"] in ("user", "ai") and ref["confirmed_by"] == "user"
            and ref["tool"] in TOOLS and ref["source"] in ("手动保存", "会话原话")
            and (ref["proposer"] == "user" or ref["source"] == "会话原话"))


def _valid_evidence(items, ref):
    if ref["source"] in ("手动保存", "网页直接提交"):
        return items == []
    roles = ["assistant", "user"] if ref["proposer"] == "ai" else ["user"]
    return (isinstance(items, list) and len(items) == len(roles)
            and all(isinstance(e, dict) and set(e) == {"kind", "ref", "revision", "snippet_hash", "seq", "role"}
                    and e["kind"] == "session" and e["role"] == role
                    and all(re.fullmatch("[0-9a-f]{64}", e[k]) for k in ("ref", "revision", "snippet_hash"))
                    for e, role in zip(items, roles))
            and (len(items) == 1 or (items[0]["ref"] == items[1]["ref"]
                 and items[0]["revision"] == items[1]["revision"] and items[0]["seq"] < items[1]["seq"])))


def validate_snapshot(db, error):
    for r in db.execute("""SELECT m.*,v.rev,v.evidence_json,v.review_after,v.expires_at,
            c.source_ref_json,c.operation,b.body,b.actor,b.evidence_json AS initial_evidence,
            a.source_ref_json AS initial_source FROM memory m JOIN version v USING(mid)
            LEFT JOIN version b ON b.mid=m.mid AND b.rev=1
            LEFT JOIN memory_change a ON a.mid=m.mid AND a.vuid=b.vuid AND a.operation='idea_create'
            LEFT JOIN memory_change c ON c.mid=m.mid AND c.vuid=v.vuid
                AND json_type(c.source_ref_json,'$.parent_vuid') IS NOT NULL
            WHERE a.mid IS NOT NULL OR json_type(c.source_ref_json,'$.idea') IS NOT NULL"""):
        ref = json.loads(r["source_ref_json"] or "{}").get("idea")
        if (not valid_ref(ref) or not is_slot(r["slot"]) or not is_uuid4(r["slot"][len(PREFIX):])
                or (r["rev"] == 1) != (r["operation"] == "idea_create")
                or r["state"] not in ("considering", "deferred")
                or r["visibility"] != "private" and ref["tool"] != WEB_TOOL
                or r["kind"] != "fact" or r["pinned"] or r["constraint_level"] != "none"
                or r["review_after"] or r["expires_at"] or r["scope"] == "global"
                or r["scope"].startswith("domain:") and not _personal_scope(r["scope"])):
            raise error
        evidence = json.loads(r["evidence_json"])
        evidence_json(evidence)
        if (not _valid_evidence(evidence, ref) or ref["tool"] != r["actor"]
                or ref != json.loads(r["initial_source"] or "{}").get("idea")
                or evidence != json.loads(r["initial_evidence"])
                or ref["tool"] == "steward" and ref["proof"] != _hash([r["scope"], r["body"], evidence])):
            raise error


def _turns(hub, items, *, recheck=False):
    from .evidence import verify_evidence
    if hub.archive.tombstone_filter()._blocks_ref(items[0]["ref"]):
        raise HubError("FORBIDDEN", "会话来源不可用")
    texts = []
    for e in items:
        page = hub.archive.conversation_chapter(e["ref"], around_turn=e["seq"])
        # 追加后的详情按原位置重验全文，首次手动引用仍要求当前修订。
        check = dict(e, revision=page["conversation"]["revision"]) if recheck else e
        if (page["conversation"].get("binding_status") == "historical"
                or verify_evidence(check, session_revisions={e["ref"]: page}) != "MATCH"):
            raise HubError("VERSION_CONFLICT", CONFLICT)
        texts.append(next(t["text"] for t in page["turns"] if t["seq"] == e["seq"]))
    return texts


def _personal(hub, db):
    from .external_agent import get_agents
    taken = {s for agent in get_agents(hub).values() for s in agent["allowed_scopes"]}
    taken.update(r[0] for r in db.execute("SELECT scope FROM scope_meta WHERE scope GLOB 'domain:ideas*'"))
    taken.update(r[0] for r in db.execute(f"""SELECT scope FROM memory m
                 WHERE scope GLOB 'domain:ideas*' AND {ordinary_sql()} AND NOT EXISTS (
                     SELECT 1 FROM memory_change c WHERE c.mid=m.mid AND c.operation='idea_adopt')"""))
    i, scope = 0, PERSONAL
    while scope in taken:
        i += 1
        scope = f"{PERSONAL}.local{i}"
    return scope


def _personal_scope(scope):
    return scope == PERSONAL or bool(re.fullmatch(r"domain:ideas\.local[1-9][0-9]*", scope))


def _rows(hub, db, *, mid=None, scope=None, steward=False):
    from .eligibility import conflicted_mids
    from .search import tombstone_sql
    # 主动保存的摘录属于个人原件。档案授权只管回原话，显式隐藏、清除和撤回仍阻断原件。
    stones = hub.archive.tombstone_filter()
    stones.sources = stones.hidden | stones.purged
    visible = tombstone_sql(db, stones)
    blocked = conflicted_mids(db)
    archived = hub.local_state.project_snapshot()["archived_scopes"]
    rows = db.execute(f"""SELECT m.*,v.vuid,v.rev,v.title,v.body,v.tags_json,v.evidence_json,v.actor,
            v.created_at AS updated_at,c.source_ref_json,c.before_json,b.body AS initial_body,
            b.vuid AS initial_vuid,b.actor AS initial_actor,a.source_ref_json AS initial_source,
            a.next_meta_revision AS initial_meta,c.operation AS current_operation
        FROM memory m JOIN current_version v USING(mid)
        JOIN version b ON b.mid=m.mid AND b.rev=1
        JOIN memory_change a ON a.mid=m.mid AND a.vuid=b.vuid AND a.operation='idea_create'
        JOIN memory_change c ON c.mid=m.mid AND c.vuid=v.vuid
            AND json_type(c.source_ref_json,'$.parent_vuid') IS NOT NULL
        WHERE m.slot GLOB '{PREFIX}*' AND m.kind='fact'
            AND (m.visibility='private' OR b.actor='{WEB_TOOL}')
            AND m.pinned=0 AND m.constraint_level='none' AND m.state IN ('considering','deferred')
            AND v.review_after IS NULL AND v.expires_at IS NULL AND {visible}
            AND (? IS NULL OR m.mid=?) AND (? IS NULL OR m.scope=?)
            AND (?=0 OR b.actor='steward')
        ORDER BY {"m" if steward else "v"}.created_at DESC,m.mid""", (mid, mid, scope, scope, steward))
    for r in rows:
        if (r["mid"] in blocked or r["scope"] in archived or r["scope"] == "global"
                or r["scope"].startswith("domain:") and not _personal_scope(r["scope"])):
            continue
        ref = json.loads(r["source_ref_json"]).get("idea")
        if (valid_ref(ref) and is_uuid4(r["slot"][len(PREFIX):])
                and ref["tool"] == r["initial_actor"] and ref == json.loads(r["initial_source"]).get("idea")):
            yield r, ref


def _get(hub, db, mid):
    from .service import _check_mid
    item = next(_rows(hub, db, mid=_check_mid(mid)), None)
    if item is None:
        raise HubError("NOT_FOUND", "灵感不存在或暂不可用")
    return item


def _audience(scope):
    return "仅本机私有 · " + ("个人灵感" if _personal_scope(scope) else scope)


def _receipt(r, status="saved", *, replaying=False):
    archived = r["archived"] if replaying else bool(r["archived_at"])
    return dict(mid=r["mid"], vuid=r["vuid"], meta_revision=r["meta_revision"] if replaying else meta_revision(r),
                scope=r["scope"], state=r["state"], archived=archived, visible_to=_audience(r["scope"]),
                status=status, message=("已处理此请求" if status == "duplicate" else
                                        "已采纳为正式记录" if r["state"] == "active" else
                                        "已收起灵感" if archived else
                                        "已搁置灵感" if r["state"] == "deferred" else "已记为待验证灵感"))


def replay(db, saved, report_duplicate):
    from .receipts import replay as verify
    verify(db, saved)
    current = changes.snapshot(db, saved["mid"])
    if (not current or current["scope"] != saved.get("scope")
            or current["visibility"] != "private" and not is_slot(current["slot"])
            or saved.get("state") not in ("considering", "deferred", "active")
            or saved.get("status") not in ("saved", "duplicate") or type(saved.get("archived")) is not bool
            or not re.fullmatch("[0-9a-f]{64}", str(saved.get("meta_revision")))):
        raise HubError("VERSION_CONFLICT", CONFLICT)
    return _receipt(saved, "duplicate" if report_duplicate else saved["status"], replaying=True)


def _origin(scope, body, evidence):
    # cid、位置、角色与全文指纹定位发言。正文区分同一轮提到的不同对象。
    scope = PERSONAL if not scope or _personal_scope(scope) else scope
    e = evidence[0]
    return _hash([scope, e["ref"], e["seq"], e["role"], e["snippet_hash"], body])


def steward_key(scope, body, evidence, *, legacy=False):
    origin = _origin(scope, body, evidence)
    if len(evidence) == 2 and not legacy:
        # 提案可以复用。用户在撤回之后重新确认属于一次新请求，不能重放已撤销的首版。
        confirm = evidence[-1]
        origin = _hash([origin, confirm["seq"], confirm["snippet_hash"]])
    return "dream-idea-" + origin


def _existing(hub, db, scope, body, evidence, *, automatic):
    # 仅认主库首版与创建凭据。标题、正文、状态的人工修订不改变最初来源。
    key = _origin(scope, body, evidence)
    for mid, stored_scope, raw, undone in db.execute(f"""SELECT m.mid,m.scope,v.evidence_json,
            m.archived_at IS NOT NULL AND EXISTS(SELECT 1 FROM memory_change c
                JOIN version u ON u.vuid=c.vuid WHERE c.mid=m.mid AND c.operation='idea_undo'
                AND u.parent_vuid=v.vuid)
            FROM memory m JOIN version v USING(mid)
            JOIN memory_change a ON a.mid=m.mid AND a.vuid=v.vuid AND a.operation='idea_create'
            WHERE m.slot GLOB '{PREFIX}*' AND v.rev=1 AND v.body=?
            ORDER BY m.archived_at IS NOT NULL,m.created_at DESC""", (body,)):
        refs = json.loads(raw)
        if refs and _origin(stored_scope, body, refs) == key:
            # 撤销首版的变更凭据随主库迁移。后续显式新请求才允许另存。
            if automatic:
                if undone and len(refs) == len(evidence) == 2 and refs[-1]["seq"] < evidence[-1]["seq"]:
                    continue
                return _receipt(changes.snapshot(db, mid), "duplicate")
            if not undone:
                return _receipt(_get(hub, db, mid)[0], "duplicate")


def save_steward(hub, scope, body, evidence):
    """在主库写事务外核对当前档案。仅内部提炼流程可提供已核验原话。"""
    from .consolidation import idea_intent
    from .dream_reference import confirmed_body
    texts = _turns(hub, evidence)
    if len(texts) == 1:
        if texts[0].strip() != body or not idea_intent(body):
            invalid("灵感原话不符")
    elif confirmed_body(texts[1].strip(), texts[0].strip()) != body:
        invalid("建议与用户确认不符")
    # 先复用首版回执，追加消息后不以新修订重放旧请求。主库事务内再查一次防并发。
    with hub.db.read_strict() as db:
        if prior := _existing(hub, db, scope, body, evidence, automatic=True):
            return prior
    return hub._write("idea", request_id=steward_key(scope, body, evidence),
                      sync=False, action="create", tool="steward", mid=None, expected_vuid=None,
                      scope=scope, body=body, evidence=evidence, verified=texts, _report_duplicate=True)


def _create(hub, db, scope, body, title, tags, tool, evidence, verified, readback):
    from .service import _require_project
    scope = PERSONAL if scope in (None, "") else line(scope, "scope")
    if scope == PERSONAL:
        scope = _personal(hub, db)
    else:
        snapshot = hub.local_state.project_snapshot()
        _require_project(db, snapshot, scope)
        if scope in snapshot["archived_scopes"]:
            raise HubError("FORBIDDEN", "项目已归档")
    evidence_json(evidence)
    ref = dict(proposer="ai" if evidence and evidence[0].get("role") == "assistant" else "user",
               tool=tool, confirmed_by="user", source="会话原话" if evidence else "手动保存")
    if tool == WEB_TOOL:
        ref = dict(tool=tool, source="网页直接提交", proposer="unknown", confirmed_by=None)
    if tool == "steward":
        ref["proof"] = _hash([scope, body, evidence])
    if not valid_ref(ref) or not _valid_evidence(evidence, ref):
        invalid("会话引用需要精确发言及确认依据")
    if evidence:
        texts = verified if tool == "steward" else _turns(hub, evidence)
        if body not in texts[0]:
            invalid("未能在指定发言中定位原话")
        if tool != "steward" and len(texts) == 2:
            from .dream_reference import manual_confirmation
            if not manual_confirmation(hub.archive, evidence, texts, body):
                invalid("需要用户明确指定要保存的唯一建议")
        if prior := _existing(hub, db, scope, body, evidence, automatic=tool == "steward"):
            return prior
    result = hub._append(db, "record", scope=scope, kind="fact", slot=PREFIX + uuid.uuid4().hex,
                         title=title or " ".join(body.split())[:48], body=body, tags=tags, importance=0.5,
                         actor=tool, reason="create", expires_at=None,
                         visibility="shareable" if readback else "private", state="considering",
                         constraint_level="none", evidence=evidence, change_operation="idea_create",
                         source=dict(idea=ref))
    return _receipt(changes.snapshot(db, result["mid"]))


def apply(hub, db, *, action, mid, expected_vuid, expected_meta, tool, scope=None, body=None,
          title=None, tags=None, kind=None, evidence=None, verified=None, readback=None):
    if tool == WEB_TOOL:
        if action not in ("create", "revise") or type(readback) is not bool or evidence is not None:
            invalid("网页提交仅支持受限候选")
    elif readback is not None or tool not in TOOLS or tool == "steward" and (action != "create" or not verified):
        invalid("记录工具无效")
    if action in ("create", "revise"):
        body = validate_body(body)
        if not body.strip():
            invalid("请填写灵感内容")
        if title is not None:
            title = line(title, "title", 512) if title != "" else None
    if action == "create":
        if mid is not None or expected_meta is not None or expected_vuid is not None:
            invalid("新建不能指定版本")
        return _create(hub, db, scope, body, title, tags, tool, [] if evidence is None else evidence, verified, readback)
    if not is_uuid4(expected_vuid) or not isinstance(expected_meta, str) or not expected_meta:
        invalid("需要 mid、expected_vuid 和 expected_meta")
    if (scope is not None or evidence is not None or action not in (*ACTIONS, "adopt")
            or (kind is not None and action != "adopt")):
        invalid("不支持该灵感操作或参数")
    r, ref = _get(hub, db, mid)
    if tool == WEB_TOOL and (not readback or ref["tool"] != WEB_TOOL or r["visibility"] != "shareable"
                             or r["actor"] != WEB_TOOL or r["state"] != "considering"):
        raise HubError("FORBIDDEN", CONFLICT)
    if r["vuid"] != expected_vuid or meta_revision(r) != expected_meta:
        raise HubError("VERSION_CONFLICT", CONFLICT)
    if r["archived_at"] and action not in ("restore", "undo"):
        invalid("请先恢复已收起的灵感")
    if action == "adopt":
        if kind not in ("decision", "fact", "plan"):
            invalid("请明确选择事实、决策或计划")
        result = hub._append(db, "record", scope=r["scope"], kind="decision" if kind == "plan" else kind,
                             slot=kind + "." + uuid.uuid4().hex, title=r["title"], body=r["body"],
                             tags=json.loads(r["tags_json"]), importance=0.5, actor="user", reason="采纳灵感",
                             expires_at=None, visibility="private", pinned=0, change_operation="idea_adopt",
                             source=dict(source_mid=mid, source_vuid=r["vuid"]))
        lineage.link(db, result["mid"], mid, r["vuid"])
        return _receipt(changes.snapshot(db, result["mid"]))
    before = changes.snapshot(db, mid)
    archived, state = r["archived_at"], r["state"]
    if action == "defer":
        state = "deferred"
    elif action == "archive":
        archived = now()
    elif action == "restore":
        archived, state = None, "considering"
    elif action == "undo":
        if r["rev"] == 1:
            archived = now()
        else:
            prev = db.execute("SELECT * FROM version WHERE mid=? AND rev=?", (mid, r["rev"] - 1)).fetchone()
            delta = json.loads(r["before_json"])
            archived, state = delta.get("archived_at", archived), delta.get("state", state)
            title, body, tags = prev["title"], prev["body"], json.loads(prev["tags_json"])
    if archived != r["archived_at"]:
        db.execute("UPDATE memory SET archived_at=? WHERE mid=?", (archived, mid))
    hub._append(db, "supersede", mid=mid, expected_vuid=expected_vuid, before_archive=before,
                title=title, body=body, tags=tags, importance=None, actor=tool, reason=action,
                expires_at=None, state=state, change_operation="idea_" + action, source=dict(idea=ref),
                visibility="private" if tool != WEB_TOOL and r["visibility"] != "private" else None)
    return _receipt(changes.snapshot(db, mid))


def _summary(r, ref):
    return dict(mid=r["mid"], vuid=r["vuid"], meta_revision=meta_revision(r), title=r["title"],
                tags=json.loads(r["tags_json"]), state=r["state"], archived=bool(r["archived_at"]),
                scope=r["scope"], visible_to=("个人网页按当前类别和项目权限回读" if r["visibility"] == "shareable"
                                              else _audience(r["scope"])), visibility=r["visibility"],
                created_at=r["created_at"], updated_at=r["updated_at"],
                **{k: v for k, v in ref.items() if k != "proof"})


def _page(offset, limit, maximum):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= maximum:
        invalid("分页范围无效")


def _time(value, end=False):
    if isinstance(value, str) and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat() + ("T23:59:59.999999Z" if end else "T00:00:00.000000Z")
        except ValueError:
            invalid("日期无效")
    return expiration(value, "时间")


def search(hub, db, query="", *, scope=None, tags=None, state=None, source=None, since=None,
           until=None, offset=0, limit=20):
    _page(offset, limit, 100)
    if not isinstance(query, str) or len(query) > 4096 or state not in (None, "considering", "deferred", "archived"):
        invalid("灵感查询或状态无效")
    if scope is not None:
        scope = line(scope, "scope")
    if source is not None:
        source = line(source, "source")
    tags = set(validate_tags(tags))
    since, until = _time(since), _time(until, True)
    if since and until and since > until:
        invalid("起始时间晚于结束时间")
    intent = re.fullmatch(r"(?:请|帮我|请帮我)?(?:找找|查找|找|查看)?(?:还没确定|尚未确定|未确定|待验证)的?(?:想法|灵感)[？?。]?", query.strip())
    if intent:
        state, query = state or "considering", ""
    term = query.strip().casefold()
    items, total = [], 0
    for r, ref in _rows(hub, db, scope=None if scope == PERSONAL else scope):
        if scope == PERSONAL and not _personal_scope(r["scope"]):
            continue
        if ((state == "archived") != bool(r["archived_at"])
                or state not in (None, "archived", r["state"])
                or source and source not in (ref["source"], ref["tool"])
                or since and r["created_at"] < since or until and r["created_at"] > until):
            continue
        labels = json.loads(r["tags_json"])
        if not tags.issubset(labels):
            continue
        if term and not any(term in s.casefold() for s in (r["title"], r["body"], r["initial_body"], *labels)):
            continue
        if offset <= total < offset + limit:
            items.append(dict(_summary(r, ref), summary=r["body"][:160], truncated=len(r["body"]) > 160))
        total += 1
    return dict(items=items, total=total, next_offset=offset + limit if offset + limit < total else None)


def detail(hub, db, mid, *, vuid=None, offset=0, limit=2000, original=False):
    _page(offset, limit, 10000)
    if type(original) is not bool or vuid is not None and not is_uuid4(vuid):
        invalid("版本或原话选项无效")
    r, ref = _get(hub, db, mid)
    result = _summary(r, ref)
    history = changes.history(db, mid)
    versions = [dict(row, state=history[row["vuid"]]["historical_state"]) for row in db.execute(
        "SELECT vuid,title,created_at,rev,reason,actor AS tool FROM version WHERE mid=? ORDER BY rev DESC", (mid,))]
    version = db.execute("SELECT * FROM version WHERE mid=? AND vuid=?",
                         (mid, versions[-1]["vuid"] if original else vuid or r["vuid"])).fetchone()
    if not version:
        raise HubError("NOT_FOUND", "未找到灵感版本")
    if original and vuid and vuid not in (version["vuid"], r["vuid"]):
        invalid("原话仅对应首版，请单独选择历史版本")
    result.update(vuid=version["vuid"], current_vuid=r["vuid"], title=version["title"],
                  tags=json.loads(version["tags_json"]))
    body, reason = version["body"], None
    evidence = json.loads(version["evidence_json"])
    if evidence:
        try:
            texts = _turns(hub, evidence, recheck=True)
            if original:
                body = texts[0]
        except HubError:
            evidence, reason = [], "原会话未授权、不可用或已修订"
            if original:
                body = ""
    suggestions = []
    for other, _ in _rows(hub, db, scope=r["scope"]):
        if (other["mid"] != mid and not other["archived_at"]
                and (other["title"] == r["title"] or other["body"] == r["body"])):
            suggestions.append(dict(mid=other["mid"], title=other["title"]))
            if len(suggestions) == 3:
                break
    more = len(body) > offset + limit
    return dict(result, body=body[offset:offset + limit], truncated=more, next_offset=offset + limit if more else None,
                history=versions, evidence=evidence, unavailable_reason=reason,
                suggestions=suggestions)
