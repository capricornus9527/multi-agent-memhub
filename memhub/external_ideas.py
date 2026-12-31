"""个人网页灵感。主库只保存候选，提交意图、精确许可和审核回执只在本机。"""
from collections import Counter
from hashlib import sha256
import json
import re
import uuid

from . import external_agent as ext, ideas, receipts
from .eligibility import checked_sources
from .models import HubError, invalid, is_uuid4, line, meta_revision, now, validate_body, validate_tags


def _trusted_submission(hub, agent):
    # 当前隧道没有可独立核实的提出者与保存意图。无法归因时只能交本机审核。
    return False


def _policy(hub, agent_id):
    agent = ext._bound(hub, agent_id)
    access = ext.preview(hub, agent_id)
    if agent_id != ext.WEB or not access["ideas"] or agent["auth_generation"] != access["auth_generation"]:
        ext._forbidden()
    return agent, access["ideas"]


def _category(scope):
    return ideas.PERSONAL if ideas._personal_scope(scope) else scope


def _grant(agent, row):
    return dict(agent_id=agent["agent_id"], auth_generation=agent["auth_generation"],
                scope=row["scope"], mid=row["mid"], vuid=row["vuid"], meta=meta_revision(row))


def _eligible(hub, db, *, mid=None):
    for row, ref in ideas._rows(hub, db, mid=mid):
        if (ref["tool"] == ideas.WEB_TOOL and row["actor"] == ideas.WEB_TOOL
                and row["visibility"] == "shareable" and not row["archived_at"]
                and row["state"] == "considering" and row["evidence_json"] == "[]"):
            yield row


def _install(hub, agent, mid, vuid, meta, scope):
    with hub.db.read_strict() as db:
        row = next(_eligible(hub, db, mid=mid), None)
        if (row is None or row["vuid"] != vuid or meta_revision(row) != meta
                or _category(row["scope"]) != scope):
            raise HubError("VERSION_CONFLICT", ideas.CONFLICT)
        grant = _grant(agent, row)
    agents = ext.get_agents(hub)
    if agents[ext.WEB] != agent or not ext._verified_binding(hub, agent):
        ext._forbidden()
    agents[ext.WEB]["idea_grants"][mid] = grant
    ext._store_agents(ext._path(hub, "agents"), agents)


def grant_readback(hub, *, mid, expected_vuid, expected_meta, expected_generation):
    """仅本机在核对网页原件后重新签发。权限调整绝不批量沿用旧许可。"""
    if not hub._writable:
        ext._forbidden()
    with ext._locked(ext._path(hub, "agents")):
        agent, policies = _policy(hub, ext.WEB)
        if type(expected_generation) is not int or expected_generation != agent["auth_generation"]:
            raise HubError("VERSION_CONFLICT", ideas.CONFLICT)
        with hub.db.read_strict() as db:
            row = next(_eligible(hub, db, mid=mid), None) if is_uuid4(mid) else None
            if not row or not policies.get(scope := _category(row["scope"]), ext._OFF)["read"]:
                ext._forbidden()
        _install(hub, agent, mid, expected_vuid, expected_meta, scope)
    return {"status": "granted"}


def _projection(hub, db, policies):
    from .service import _project_names

    allowed = {s for s, p in policies.items() if p["read"]}
    hidden = _project_names(db, hub.local_state.project_snapshot()) - allowed - {"global"}
    names = sorted((s for s in hidden if not ideas._personal_scope(s)), key=len, reverse=True)

    def clean(text):
        text = re.sub(r"(?i)(?:session|conversation|thread|cid|会话|主题|topic)(?:_id)?[ :=/：]+[\w.-]+",
                      "[已脱敏]", ext._redact(text))
        for name in names:
            text = text.replace(name, "[已脱敏]")
        return text
    return clean


def _project(row, clean):
    return dict(mid=row["mid"], vuid=row["vuid"], meta_revision=meta_revision(row),
                title=clean(row["title"]), body=clean(row["body"]), state="considering",
                status="待验证", created_at=row["created_at"], updated_at=row["updated_at"])


def external_idea_search(hub, agent_id, *, query="", tags=None, scope=None, mid=None,
                         since=None, until=None, limit=20, offset=0):
    agent, policies = _policy(hub, agent_id)
    allowed = {s for s, p in policies.items() if p["read"] and scope in (None, s)}
    if not allowed or mid is not None and not is_uuid4(mid):
        ext._forbidden()
    ideas._page(offset, limit, 100)
    query = query.strip().casefold()
    if re.fullmatch(r"(?:请|帮我)?(?:找|查找|查看)?(?:还没确定|尚未确定|未确定|待验证)的?(?:想法|灵感)[？?。]?", query):
        query = ""
    tags = set(validate_tags(tags))
    since, until = ideas._time(since), ideas._time(until, True)
    if since and until and since > until:
        invalid("起始时间晚于结束时间")
    items = []
    total = 0
    with checked_sources(hub):
        with hub.db.read_strict() as db:
            clean = _projection(hub, db, policies)
            for row in _eligible(hub, db, mid=mid):
                if (_category(row["scope"]) not in allowed
                        or agent["idea_grants"].get(row["mid"]) != _grant(agent, row)
                        or since and row["created_at"] < since or until and row["created_at"] > until):
                    continue
                item = _project(row, clean)
                labels = {clean(t) for t in json.loads(row["tags_json"])}
                if not tags <= labels or query and not any(query in s.casefold()
                                                            for s in (item["title"], item["body"], *labels)):
                    continue
                if offset <= total < offset + limit:
                    items.append(item)
                total += 1
        if agent != ext._bound(hub, agent_id) or mid is not None and not items:
            ext._forbidden()
    return dict(items=items, total=total, next_offset=offset + limit if offset + limit < total else None)


def _response(hub, saved, agent):
    if saved.get("auth_generation") != agent["auth_generation"]:
        ext._forbidden()
    if saved["status"] == "ignored":
        return dict(status="ignored", message="本机已忽略")
    if saved["status"] not in ("accepted", "auto_applied"):
        return dict(status="queued", message="已提交，等待本机确认")
    result = dict(status="saved", message="已记为待验证灵感")
    grant = agent["idea_grants"].get(saved["mid"])
    if grant:
        if grant["vuid"] != saved["applied_vuid"]:
            ext._forbidden()
        with hub.db.read_strict() as db:
            row = next(_eligible(hub, db, mid=grant["mid"]), None)
            if row is None or grant != _grant(agent, row):
                ext._forbidden()
        result.update(mid=grant["mid"], vuid=grant["vuid"], meta_revision=grant["meta"], state="considering")
    return result


def _check_target(hub, agent, policies, args):
    if not args.keys() & ext._TARGET:
        scope = line(args.get("scope", ideas.PERSONAL), "scope")
        return scope, None
    if ext._TARGET - args.keys() or "scope" in args or not is_uuid4(args["mid"]):
        invalid("修订须提供 mid、expected_vuid 和 expected_meta，不能更改范围")
    mid = args["mid"]
    grant = agent["idea_grants"].get(mid)
    if not grant or not policies.get(scope := _category(grant["scope"]), ext._OFF)["read"]:
        ext._forbidden()
    with hub.db.read_strict() as db:
        row = next(_eligible(hub, db, mid=mid), None)
        if row is None or grant != _grant(agent, row):
            ext._forbidden()
    return scope, row


def external_idea_save(hub, agent_id, *, _generation=None, **args):
    path = ext._path(hub, "proposals")
    with ext._locked(path), ext._locked(ext._path(hub, "agents")):
        agent, policies = _policy(hub, agent_id)
        if _generation is not None and _generation != agent["auth_generation"]:
            ext._forbidden()
        if not any(p["write"] != "off" for p in policies.values()):
            ext._forbidden()
        if args.keys() - ({"scope", "request_id", "body", "title", "tags"} | ext._TARGET):
            invalid("未知灵感参数")
        request = line(args.get("request_id"), "request_id")
        digest = sha256(ext._canonical(dict(args, operation="idea"))).hexdigest()
        box = ext._box(hub)
        prior = box["ledger"].get(f"{agent_id}:{request}")
        if prior:
            scope = prior.get("idea_scope")
            if (prior.get("auth_generation") != agent["auth_generation"]
                    or policies.get(scope, ext._OFF)["write"] == "off"):
                ext._forbidden()
            if prior["payload_digest"] != digest:
                raise HubError("ID_REUSE", "请求号已用于其他内容")
            if prior["status"] == "applying":
                card = ext._find(box["proposals"], prior["proposal_id"])
                prior = commit(hub, box, card)
                agent = ext._bound(hub, agent_id)
            return _response(hub, prior, agent)
        scope, row = _check_target(hub, agent, policies, args)
        rule = policies.get(scope, ext._OFF)
        if rule["write"] == "off":
            ext._forbidden()
        body = validate_body(args.get("body"))
        if not body.strip():
            invalid("请填写灵感内容")
        if "title" in args:
            line(args["title"], "title", 512)
        validate_tags(args.get("tags"))
        findings = Counter()
        payload = dict(args, operation="idea", scope=scope, request_id=request)
        for key in ("body", "title", "tags"):
            if key in payload:
                payload[key] = ext._inspect_text(payload[key], findings)
        source = {k: agent[k] for k in ("agent_id", "display_name", "auth_generation")}
        target = {k: args.get(k) for k in ext._TARGET}
        if row:
            target.update(current_title=row["title"], current_body=row["body"])
        conflict = bool(row and (row["vuid"] != args["expected_vuid"] or meta_revision(row) != args["expected_meta"]))
        codes = []
        if conflict:
            codes.append("VERSION_CONFLICT")
        if findings:
            codes.append("SENSITIVE_CONTENT")
        if agent["approval_mode"] == "manual_all":
            codes.append("MANUAL_ALL")
        if rule["write"] == "propose" or not _trusted_submission(hub, agent):
            codes.append("IDEA_REVIEW")
        card = dict(id=uuid.uuid4().hex, type="external_proposal_v1", time=now(), operation="idea",
                    title=payload.get("title") or payload["body"][:48], scope=scope, source=source,
                    request_id=request, payload_digest=digest, payload=payload, target=target, checks={},
                    review_codes=codes, reviewed=False, review_note="", proposal_rev=1,
                    credentials_redacted=bool(findings.keys() & {"密钥", "私钥"}),
                    conflict_reason=ideas.CONFLICT if conflict else None,
                    state="conflict" if conflict else "queued")
        box["proposals"].append(card)
        saved = ext._receipt(box, card, "queued" if codes else "applying")
        ext.save_state(path, box)
        if not codes:
            saved = commit(hub, box, card)
            agent = ext._bound(hub, agent_id)
        return _response(hub, saved, agent)


def _committed(hub, request, fields, meta):
    # 已持久化的旧提案不含当时的读取位。只认两种完整载荷摘要和可核验的原始版本。
    with hub.db.read_strict() as db:
        for readback in (True, False):
            digest = receipts.request_digest("idea", dict(fields, readback=readback), expected_meta=meta)
            try:
                saved = receipts.lookup(db, request, digest)
            except HubError as exc:
                if readback and exc.code == "IDEMPOTENCY_CONFLICT":
                    continue
                raise
            return ideas.replay(db, saved, False) if saved else None, readback


def commit(hub, box, card, *, close_only=False):
    """调用者依次持提案锁和注册表锁。关闭操作只确认已提交版本，不写主库或补签许可。"""
    scope, payload = card["scope"], card["payload"]
    mid = payload.get("mid")
    request = ext._request_id("idea", card["id"])
    fields = dict(action="revise" if mid else "create", scope=None if mid else scope,
                  tool=ideas.WEB_TOOL, mid=mid, expected_vuid=payload.get("expected_vuid"),
                  title=payload.get("title"), body=payload["body"], tags=payload.get("tags"))
    meta = payload.get("expected_meta")
    path = ext._path(hub, "proposals")
    result, readback = _committed(hub, request, fields, meta)
    if close_only and result is None:
        return None
    rule = ext._OFF
    if not close_only:
        try:
            agent, policies = _policy(hub, card["source"]["agent_id"])
            if agent["auth_generation"] == card["source"]["auth_generation"]:
                rule = policies.get(scope, ext._OFF)
        except HubError as exc:
            if result is None or exc.code not in ("NOT_ENABLED", "FORBIDDEN"):
                raise
    if result is None:
        if rule["write"] == "off" or card["state"] == "conflict" or card["credentials_redacted"]:
            raise HubError("VERSION_CONFLICT", ideas.CONFLICT)
        if not card["review_codes"] and (rule["write"] != "write" or not _trusted_submission(hub, agent)):
            ext._forbidden()
        if mid:
            actual, row = _check_target(hub, agent, policies, {k: payload[k] for k in ext._TARGET})
            if actual != scope or row is None:
                ext._forbidden()
        if box["ledger"][ext._ledger_key(card)]["status"] != "applying":
            ext._receipt(box, card, "applying")
            ext.save_state(path, box)
        readback = rule["read"]
        result = ext._writable_hub(hub)._write("idea", request_id=request, sync=False,
                                               expected_meta=meta, readback=readback, **fields)
    if close_only:
        outcome = "declined"
    elif rule["write"] == "off" or readback != rule["read"]:
        outcome = "authorization_changed"
    elif not readback:
        outcome = "not_requested"
    else:
        try:
            _install(hub, agent, result["mid"], result["vuid"], result["meta_revision"], scope)
            outcome = "granted"
        except HubError as exc:
            if exc.code not in ("VERSION_CONFLICT", "FORBIDDEN"):
                raise
            outcome = "version_changed" if exc.code == "VERSION_CONFLICT" else "authorization_changed"
    box["proposals"].remove(card)
    receipt = ext._receipt(box, card, "accepted" if card["review_codes"] else "auto_applied",
                           mid=result["mid"], vuid=result["vuid"])
    receipt["readback"] = outcome
    ext.save_state(path, box)
    return receipt
