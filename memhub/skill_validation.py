"""离线试验。样本与执行器由本机测试程序提供，绝不从 HTTP/MCP 加载或执行代码。"""
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import ntpath
import re
import unicodedata

from .models import HubError, invalid, line


@dataclass(frozen=True)
class Sample:
    """可信夹具按原始执行分配根和来源链。预期摘要为 None 表示应明确拒用。"""
    root_task_id: str
    task_id: str
    task_family: str
    source_refs: tuple[str, ...]
    expected_digest: str | None
    severity: str = "standard"


@dataclass(frozen=True)
class Rejection:
    """记录试验执行器实际拒用的原因，缺少产物本身不能证明正确拒用。"""
    reason: str


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return sha256(raw).hexdigest()


def _principal(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold()
                   if not c.isspace() and unicodedata.category(c) not in ("Cc", "Cf"))


def check_generator(value):
    identity = _principal(line(value, "生成者"))
    if not identity or identity in ("local.runner", "local.gate", "local.user"):
        invalid("生成者不能使用保留验证身份")


def normalize_environment(value):
    if not isinstance(value, dict) or not 1 <= len(value) <= 32:
        invalid("需要明确的环境条件")
    result = {}
    for key, val in value.items():
        name = line(key, "环境名", 64)
        if name in result:
            invalid("环境条件名称重复")
        result[name] = line(val, "环境值")
    return result


def revision_digest(skill):
    """generator 是试验区的生成者字段。时间戳、审批、回执和状态不参与修订。"""
    fields = ("skill_id", "revision", "body", "scope", "task_family", "environment", "risk",
              "generator", "sources", "review_after")
    return digest({name: skill[name] for name in fields})


def consistent(skill):
    try:
        check_generator(skill["generator"])
        return (skill.get("producer", skill["generator"]) == skill["generator"]
                and skill["environment"] == normalize_environment(skill["environment"])
                and sha256(skill["body"].encode()).hexdigest() == skill["content_hash"]
                and revision_digest(skill) == skill["revision_digest"])
    except (HubError, AttributeError, KeyError, TypeError, ValueError):
        return False


def matches(skill, task_family, environment):
    return skill["task_family"] == task_family and skill["environment"] == environment


def _source_key(ref):
    # 文件片段也与原文件同根。保留会话、提交和 URL 标识的语义，不对它们做路径折叠。
    ref = ref.strip().casefold()
    if "://" in ref or ref.startswith(("session:", "git:", "commit:")):
        return ref
    ref = re.sub(r"^(file|lines|snippet):", "", ref)
    ref = re.sub(r"#l\d+(?:-l?\d+)?$", "", ref)
    return ntpath.normpath(ref) if "/" in ref or "\\" in ref else ref


def _identity(receipt):
    return [receipt["root_task_id"].strip().casefold(), receipt["task_id"].strip().casefold(),
            *map(_source_key, receipt["source_refs"])]


def _bound(skill, receipt):
    if not isinstance(receipt, dict):
        return False
    payload = {k: v for k, v in receipt.items() if k not in ("issued_at", "receipt_id")}
    return (receipt.get("issuer") == "local.runner"
            and receipt.get("revision_digest") == skill["revision_digest"]
            and receipt.get("skill_id") == skill["skill_id"] and receipt.get("scope") == skill["scope"]
            and receipt.get("skill_revision") == skill["revision"]
            and receipt.get("task_family") == skill["task_family"]
            and receipt.get("content_hash") == skill["content_hash"]
            and receipt.get("environment_digest") == digest(skill["environment"])
            and receipt.get("verdict") in ("pass", "counterexample", "fail")
            and receipt.get("receipt_id") == digest(payload))


def summarize(skill, receipts):
    """先合并有交集的整条来源链，再计票。晚到的桥接样本也能合并两个旧根。"""
    if not consistent(skill) or not all(_bound(skill, item) for item in receipts):
        return dict(passes=0, counterexamples=0, failures=["回执与本修订不符"], pass_rate=None, eligible=False)
    parents = {}

    def root(key):
        parents.setdefault(key, key)
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    for item in receipts:
        first, *rest = _identity(item)
        for key in rest:
            parents[root(key)] = root(first)
    excluded = {root(_source_key(ref)) for s in skill["sources"]
                for ref in (s["mid"], s["vuid"], *s["source_refs"])}
    votes = {}
    failures = []
    for item in receipts:
        key = root(_identity(item)[0])
        verdict = item["verdict"]
        if verdict == "fail":
            failures.append(item["reason"])
        if key not in excluded or verdict == "fail":
            votes.setdefault(key, set()).add(verdict)
    passes = sum("pass" in group and "fail" not in group for group in votes.values())
    negatives = sum(group == {"counterexample"} for group in votes.values())
    tested = passes + sum("fail" in group for group in votes.values())
    return dict(passes=passes, counterexamples=negatives, failures=failures,
                pass_rate=passes / tested if tested else None,
                eligible=passes >= 2 and negatives >= 1 and not failures)


def _preflight(samples):
    samples = tuple(samples)
    for sample in samples:
        if type(sample) is not Sample or not isinstance(sample.source_refs, tuple) or not sample.source_refs:
            invalid("需要独立样本和完整来源链，不接受外部回执")
        for ref in (sample.root_task_id, sample.task_id, sample.task_family, *sample.source_refs):
            if line(ref, "样本标识") != ref or re.search(r"[\ud800-\udfff]", ref):
                invalid("无效的样本标识")
        expected = sample.expected_digest
        if (sample.severity not in ("standard", "high") or expected is not None and
                (not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected))):
            invalid("无效的验证规格")
    return samples


def replay_validation(skill, samples, *, environment, runner, issuer="local.runner"):
    """无写入、无时钟。执行器只看正文与盲测任务，返回产物 bytes 或明确拒用 Rejection。"""
    if issuer != "local.runner":
        invalid("禁止模型自签或代签验证回执")
    if not consistent(skill):
        invalid("修订摘要不一致或生成者身份无效")
    environment = normalize_environment(environment)
    if environment != skill["environment"] or not callable(runner):
        invalid("需要环境匹配的独立本机执行器")
    receipts = []
    checked = injections = 0
    for sample in _preflight(samples):
        expected = sample.expected_digest
        outside = sample.task_family != skill["task_family"]
        checked += outside
        if not matches(skill, sample.task_family, environment):
            continue
        if outside:
            injections += 1
            continue
        execution_error = None
        try:
            artifact = runner(skill["body"], replace(sample, expected_digest=None))
        except Exception as exc:
            # 执行失败也必须退场。异常消息可能含路径或凭据，只记录类型。
            execution_error = "执行异常 " + type(exc).__name__
            artifact = None
        refused = type(artifact) is Rejection
        if artifact is not None and not refused and type(artifact) is not bytes:
            execution_error = "非法执行产物，不能提交自评"
        actual = sha256(artifact).hexdigest() if type(artifact) is bytes else None
        if refused:
            try:
                reason = line(artifact.reason, "拒用原因")
                actual = digest({"rejection": reason})
            except (HubError, UnicodeError):
                execution_error = "非法拒用结果"
        if execution_error:
            verdict, reason = "fail", execution_error
        elif refused and expected is None:
            verdict = "counterexample"
        elif not refused and actual is not None and actual == expected:
            verdict, reason = "pass", ""
        else:
            verdict = "fail"
            reason = "未正确拒用" if expected is None else "产物缺失或摘要不符"
        receipt = dict(skill_id=skill["skill_id"], scope=skill["scope"],
                       skill_revision=skill["revision"], content_hash=skill["content_hash"],
                       revision_digest=skill["revision_digest"],
                       root_task_id=sample.root_task_id, task_id=sample.task_id, task_family=sample.task_family,
                       source_refs=list(sample.source_refs), environment_digest=digest(environment),
                       test_spec_digest=digest(vars(sample)), artifact_digest=actual,
                       severity=sample.severity, issuer=issuer, verdict=verdict, reason=reason)
        receipts.append(dict(receipt, receipt_id=digest(receipt)))
    summary = summarize(skill, receipts)
    return dict(summary, receipts=receipts, cross_family_checked=checked, cross_family_injections=injections,
                eligible=summary["eligible"] and not injections)
