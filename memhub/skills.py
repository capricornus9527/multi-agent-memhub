"""本机技能试验区。只读引用项目记忆，只写独立状态，没有发布或正式记忆写入路径。"""
from hashlib import sha256
import re
import uuid

from . import evidence, skill_validation as validation
from .config import data_path
from .coordination import read_state, save_state
from .db import file_lock
from .models import HubError, expiration, invalid, line, now, validate_body
from .scope import is_reserved_scope


def _path(hub):
    return data_path(hub.root, "data", "skill_trials.json")


def _strings(row, fields):
    return isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip() for k in fields.split())


def _refs(row):
    return isinstance(row.get("source_refs"), list) and all(
        isinstance(value, str) and value.strip() for value in row["source_refs"])


def _receipt_shape(row):
    return (_strings(row, "skill_id scope skill_revision content_hash revision_digest root_task_id task_id "
                     "task_family environment_digest test_spec_digest issuer receipt_id issued_at")
            and _refs(row) and row["source_refs"] and isinstance(row.get("reason"), str)
            and row.get("severity") in ("standard", "high")
            and row.get("verdict") in ("pass", "counterexample", "fail")
            and (row["artifact_digest"] is None and row["verdict"] == "fail"
                 or isinstance(row["artifact_digest"], str)))


def _revision_shape(key, item):
    if not (_strings(item, "skill_id revision title scope task_family body generator created_at content_hash "
                      "revision_digest") and item["skill_id"] == key and re.fullmatch("[0-9a-f]{32}", item["revision"])
            and item.get("status") in ("candidate", "verified_local", "paused_on_failure", "rejected", "withdrawn")
            and item.get("risk") in ("low", "standard", "high")
            and (item["review_after"] is None or expiration(item["review_after"]))
            and validation.normalize_environment(item["environment"]) == item["environment"]
            and isinstance(item["sources"], list) and item["sources"]
            and isinstance(item["receipts"], list) and all(map(_receipt_shape, item["receipts"]))):
        return False
    for source in item["sources"]:
        if not (_strings(source, "mid vuid title meta") and _refs(source)
                and isinstance(source.get("evidence"), list)
                and all(_strings(ref, "kind ref") for ref in source["evidence"])):
            return False
    approval = item["approval"]
    return (_strings(approval, "issuer revision content_hash revision_digest")
            if item["status"] == "verified_local" else approval is None)


def _read(hub):
    path = _path(hub)
    message = "技能试验记录 skill_trials.json 损坏，已保留原文件，请核对后恢复"
    try:
        state = read_state(path)
        if state is None:
            return {}
        if type(state["format"]) is not int or state["format"] != 1 or not isinstance(state["items"], dict):
            raise ValueError
        for key, versions in state["items"].items():
            if (not re.fullmatch("[0-9a-f]{32}", key) or not isinstance(versions, list) or not versions
                    or not all(_revision_shape(key, item) for item in versions)
                    or len({item["revision"] for item in versions}) != len(versions)):
                raise ValueError
        return state["items"]
    except HubError as exc:
        if exc.code not in ("INVALID_ARGUMENT", "RECOVERY_REQUIRED"):
            raise
        raise HubError("INVALID_STATE", message) from exc
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise HubError("INVALID_STATE", message) from exc


def _current(items, skill_id, revision=None):
    versions = items.get(line(skill_id, "skill_id"))
    if not versions:
        raise HubError("NOT_FOUND", "找不到本机技能候选")
    item = versions[-1]
    if revision is not None and item["revision"] != revision:
        raise HubError("VERSION_CONFLICT", "正文已修改，请刷新后重试")
    return item


def _change(hub, skill_id, revision, update):
    if not hub._writable:
        raise HubError("FORBIDDEN", "当前服务为只读")
    path = _path(hub)
    skill_id = line(skill_id, "skill_id")
    with file_lock(path.with_suffix(".lock")):
        items = _read(hub)
        if revision is None:
            versions = items[skill_id] = []
        else:
            item = _current(items, skill_id, line(revision, "revision"))
            if item["status"] in ("rejected", "withdrawn"):
                invalid("候选已结束，不能再修改")
            versions = items[skill_id]
        update(versions)
        result = dict(_view(versions[-1]), sources_valid=_valid(versions[-1], hub))
        save_state(path, dict(format=1, items=items))
        return result


def _revision(body):
    body = validate_body(body)
    if not body.strip() or len(body) > 32000:
        invalid("步骤与约束须为 1 至 32000 字")
    return dict(revision=uuid.uuid4().hex, created_at=now(), body=body,
                content_hash=sha256(body.encode()).hexdigest(), status="candidate", receipts=[], approval=None)


def create_candidate(hub, *, scope, title, task_family, environment, body, sources, generator,
                     risk="standard", review_after=None):
    scope = line(scope, "项目")
    task_family = line(task_family, "任务族", 128)
    generator = line(generator, "生成者")
    if (is_reserved_scope(scope.casefold()) or scope == "*" or
            not re.fullmatch(r"[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)*", task_family)
            or task_family == "global" or risk not in ("low", "standard", "high")):
        invalid("请指定项目、具体任务族、风险和独立于验证器的生成者")
    validation.check_generator(generator)
    environment = validation.normalize_environment(environment)
    if (not isinstance(sources, list) or not 1 <= len(sources) <= 32
            or any(not isinstance(s, dict) or s.keys() != {"mid", "vuid"}
                   or not all(isinstance(value, str) for value in s.values()) for s in sources)):
        invalid("请绑定原始记忆及其版本")
    bound = evidence.skill_sources(hub, scope, sources)
    if not bound:
        invalid("来源已失效或证据无法核验")
    key = uuid.uuid4().hex
    item = dict(_revision(body), skill_id=key, title=line(title, "标题"), scope=scope,
                task_family=task_family, environment=environment, generator=generator, risk=risk,
                review_after=expiration(review_after, "review_after"), sources=bound)
    item["revision_digest"] = validation.revision_digest(item)
    return _change(hub, key, None, lambda versions: versions.append(item))


def _valid(item, hub):
    return (bool(item["sources"]) and validation.consistent(item)
            and (not item["review_after"] or item["review_after"] > now())
            and evidence.skill_sources(hub, item["scope"], item["sources"]) == item["sources"])


def _view(item):
    return dict(item, summary=validation.summarize(item, item["receipts"]))


def details(hub, skill_id):
    items = _read(hub)
    item = _current(items, skill_id)
    return dict(_view(item), sources_valid=_valid(item, hub), history=items[item["skill_id"]][:-1])


def list_candidates(hub):
    rows = []
    for versions in reversed(_read(hub).values()):
        item = versions[-1]
        row = dict(_view(item), sources_valid=_valid(item, hub))
        del row["receipts"]  # 仅在查看回执时传输明细。
        rows.append(row)
    return rows


def edit(hub, skill_id, revision, *, body):
    def update(versions):
        item = versions[-1]
        new = _revision(body)
        if new["body"] != item["body"]:
            revised = item | new
            revised["revision_digest"] = validation.revision_digest(revised)
            versions.append(revised)

    return _change(hub, skill_id, line(revision, "revision"), update)


def dismiss(hub, skill_id, revision, *, action):
    if action not in ("reject", "withdraw"):
        invalid("只可拒绝或撤回候选")

    def update(versions):
        versions[-1].update(status="rejected" if action == "reject" else "withdrawn", approval=None)

    return _change(hub, skill_id, line(revision, "revision"), update)


def _approval(item):
    return dict(issuer="local.gate" if item["risk"] == "low" else "local.user",
                revision=item["revision"], content_hash=item["content_hash"], revision_digest=item["revision_digest"])


def approve(hub, skill_id, revision, *, confirm):
    def update(versions):
        item = versions[-1]
        if (confirm is not True or item["risk"] == "low" or item["status"] != "candidate"
                or not _valid(item, hub) or not _view(item)["summary"]["eligible"]):
            invalid("请先完成本修订的独立验证，再由本机用户批准")
        item.update(approval=_approval(item), status="verified_local")

    return _change(hub, skill_id, line(revision, "revision"), update)


def _check_trial(hub, item):
    if item["status"] not in ("candidate", "verified_local") or not _valid(item, hub):
        invalid("本修订已停止、到期或来源失效，不能验证")


def validate_local(hub, skill_id, revision, samples, *, environment, runner, issuer="local.runner"):
    """只允许可信的本机代码调用。执行阶段不持文件锁，落盘前重新核对修订、来源和状态。"""
    if not hub._writable:
        raise HubError("FORBIDDEN", "当前服务为只读")
    revision = line(revision, "revision")
    item = _current(_read(hub), skill_id, revision)
    _check_trial(hub, item)
    result = validation.replay_validation(item, samples, environment=environment, runner=runner, issuer=issuer)
    if result["cross_family_injections"]:
        invalid("任务族不匹配")

    def update(versions):
        current = versions[-1]
        _check_trial(hub, current)
        if current["revision_digest"] != item["revision_digest"]:
            raise HubError("VERSION_CONFLICT", "验证期间适用条件或来源变化，请刷新后重试")
        receipts = current["receipts"]
        seen = {r["receipt_id"] for r in receipts}
        for receipt in result["receipts"]:
            if receipt["receipt_id"] in seen:
                continue
            seen.add(receipt["receipt_id"])
            receipts.append(dict(receipt, issued_at=now()))
            if receipt["verdict"] == "fail" and (
                    current["status"] == "verified_local" or receipt["severity"] == "high"
                    or len(receipts) >= 2 and receipts[-2]["verdict"] == "fail"):
                current.update(status="paused_on_failure", approval=None)
        if _view(current)["summary"]["eligible"]:
            if current["risk"] == "low":
                current.update(status="verified_local", approval=_approval(current))
        elif current["status"] == "verified_local":
            current.update(status="candidate", approval=None)

    return _change(hub, skill_id, revision, update)


def preview(hub, scope, task_family, environment):
    """仅供显式本机预览。常规简报、冷审、规则均不调用。"""
    scope = line(scope, "项目")
    task_family = line(task_family, "任务族", 128)
    if environment == {}:
        return []
    environment = validation.normalize_environment(environment)
    result = []
    for versions in _read(hub).values():
        item = versions[-1]
        if (item["status"] != "verified_local" or item["scope"] != scope or is_reserved_scope(scope)
                or not validation.matches(item, task_family, environment)
                or item["approval"] != _approval(item) or not _valid(item, hub)):
            continue
        view = _view(item)
        if view["summary"]["eligible"]:
            result.append(view)
    return result


def forbid_export(hub, text, *, before=None):
    """拒绝试验对象、带标识的引用和直接搬运的正文，覆盖旧修订及待确认规则。"""
    if not isinstance(text, str):
        invalid("技能试验对象不能写入正式记忆或规则")
    normalized = " ".join(text.split())
    previous = " ".join(before.split()) if before is not None else ""
    for key, versions in _read(hub).items():
        if normalized.count(key) > previous.count(key):
            invalid("试验区内容不能写入正式记忆或宿主规则")
        for item in versions:
            body = " ".join(item["body"].split())
            if body not in normalized:
                continue
            pattern = re.compile(r"(?<!\w)" + re.escape(body) + r"(?!\w)")
            if len(pattern.findall(normalized)) > len(pattern.findall(previous)):
                invalid("试验区内容不能写入正式记忆或宿主规则")
