"""对最终紧凑 JSON（含预算统计本身）计费。所有中间估值都用整数。"""

from bisect import bisect_right
import re
from unicodedata import normalize

from .models import compact, invalid

HAN = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
_CJK = re.compile(f"[{HAN}\u3040-\u30ff\uac00-\ud7af]+")
_NON_ASCII = re.compile(r"[^\x00-\x7f]+")


def _size(text):
    """字节数和 1/14 token 数。余数仅在最后合并时向上取整。"""
    if text.isascii():
        return len(text), 4 * len(text)
    utf8 = len(text.encode("utf-8"))
    rest = _CJK.sub("", text)
    cjk = len(text) - len(rest)
    ascii_count = len(_NON_ASCII.sub("", rest))
    other_bytes = len(rest.encode("utf-8")) - ascii_count
    return utf8, 21 * cjk + 4 * ascii_count + 14 * other_bytes


def estimated_tokens(text):
    return (_size(text)[1] + 13) // 14


def account(result, *, item_bytes=0, item_units=0):
    """按最终紧凑 JSON 回填自计费字段，直至统计数字的位宽也稳定。"""
    result.update(utf8_bytes=0, estimated_tokens=0)
    while True:
        text = compact(result)
        size, units = _size(text)
        size += item_bytes
        tokens = (units + item_units + 13) // 14
        if (size, tokens) == (result["utf8_bytes"], result["estimated_tokens"]):
            return result
        result.update(utf8_bytes=size, estimated_tokens=tokens)
        if "budget_mode" in result:
            result["used_budget"] = result[result["budget_mode"]]
        elif "budget" in result:
            result["budget"]["used"] = len(text)


def validate_budget(token_budget, budget_mode):
    if type(token_budget) is not int or not 256 <= token_budget <= 65536:
        invalid("token_budget 必须是 256..65536 的整数")
    if budget_mode not in ("utf8_bytes", "estimated_tokens"):
        invalid("不支持的 budget_mode")


def fold_text(text):
    return normalize("NFKC", text).casefold()


def _center(body, needles):
    if not needles:
        return 0
    folded = fold_text(body)
    for needle in needles:
        target = fold_text(needle)
        start = folded.find(target)
        if start >= 0:
            center = start + len(target) // 2
            if body.isascii() or folded == body:
                return center
            # 按需计算原文前缀到折叠文本的偏移，避免逐字符归一化拆散组合字符。
            return bisect_right(range(len(body) + 1), center,
                                key=lambda end: len(fold_text(body[:end]))) - 1
    return 0


_QUOTAS = {"constraint": 20, "related": 55, "handoff": 15, "review": 10}
_OUTPUT_ORDER = ("constraint", "related", "review", "handoff")


def select_groups(groups, limit):
    """先为各非空类留一席，余下按配额补位。单条预算保持硬约束优先。"""
    counts = dict.fromkeys(_QUOTAS, 0)
    for _ in range(limit):
        available = [k for k in _QUOTAS if counts[k] < len(groups[k])]
        if not available:
            break
        key = min(available, key=lambda k: (counts[k] + 1) / _QUOTAS[k] if counts[k] else 0)
        counts[key] += 1
    return [(k, item) for k in _OUTPUT_ORDER for item in groups[k][:counts[k]]]


def select_primary(ranked, levels, limit):
    """先保留约束和原查询强命中，同层沿用组内名次，其余名额才参与分组配额。"""
    priority = []
    remaining = {key: [] for key in _QUOTAS}
    for group, vid in ranked:
        if group == "constraint" or levels.get(vid, 0):
            priority.append((group, vid))
        else:
            remaining[group].append(vid)
    priority.sort(key=lambda pair: (0, 0) if pair[0] == "constraint" else (1, -levels[pair[1]]))
    return priority[:limit] + select_groups(remaining, max(0, limit - len(priority)))


def _reduced(row):
    """配额估算与实际装填共用的窄窗口投影，保留版本、约束和否决身份。"""
    item = {k: v for k, v in row.items() if v is not None and v != []}
    evidence = item.pop("evidence", None)
    if evidence:
        item["evidence_count"] = len(evidence)
    return item


def _cost(row, mode):
    size, units = _size(compact(row))
    return size if mode == "utf8_bytes" else (units + 13) // 14


def _allocate(groups, rows, available, mode, guard_floor):
    """先预留约束组的可交付投影，再为其余组保留首项，短组退还用不完的额度。"""
    demand, minimum = {}, {}
    for key, row in zip(groups, rows):
        demand[key] = demand.get(key, 0) + _cost(row, mode)
        if key not in minimum:
            minimum[key] = guard_floor if key == "constraint" else _cost(
                dict(_reduced(row), body=row["body"][:16]), mode)
    if len(demand) < 2 or sum(demand.values()) <= available:
        return None
    quotas = dict.fromkeys(demand, 0)
    # 极小预算无法容纳所有类别时，先保证静态约束和直接相关项。
    left = available
    active = []
    if minimum.get("constraint", 0) > left:
        return None
    for k in _QUOTAS:
        if k in demand and minimum[k] <= left:
            active.append(k)
            left -= minimum[k]
    if len(active) < 2:
        return None
    while active:
        weight = sum(_QUOTAS[k] for k in active)
        share = {k: available * _QUOTAS[k] // weight for k in active}
        small = next((k for k in active if share[k] < minimum[k]), None)
        spare = next((k for k in active if share[k] >= demand[k]), None)
        key = small or spare
        if not key:
            quotas.update(share)
            break
        quotas[key] = minimum[key] if small else demand[key]
        available -= quotas[key]
        active.remove(key)
    return quotas


def _remember_window(partial, vuid, start, end):
    """同一不可变版本内合并已下发的半开字符区间，只抑制完全覆盖的窗口。"""
    windows = partial.get(vuid, [])
    if isinstance(windows, int):
        # 旧回执只有长度，无法推断起点。首次重读后再按位置去重。
        windows = []
    if any(left <= start and end <= right for left, right in windows):
        return False
    merged = []
    for left, right in sorted([*windows, [start, end]]):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    partial[vuid] = merged
    return True


def pack(rows, needles, token_budget, budget_mode, extra_meta: dict | None = None, *,
         groups=None, partial_full=None):
    """按排名装填，二分搜索围绕命中位置的最大正文窗口。"""
    validate_budget(token_budget, budget_mode)
    items = []
    total_bytes = units = 0
    cut = False

    def measure(count, shortened, size, cost):
        # 空数组的括号已经计入。补回各项序列化成本和数组中的逗号。
        commas = max(count - 1, 0)
        meta = dict(items=[], used_budget=0, utf8_bytes=0, estimated_tokens=0,
                    token_budget=token_budget, budget_mode=budget_mode,
                    omitted_count=len(rows) - count, truncated=shortened or count < len(rows))
        if extra_meta:
            if meta.keys() & extra_meta.keys():
                invalid("附加字段不能覆盖预算统计")
            meta.update(extra_meta)
            if not count:
                meta.pop("pinned_heading", None)
        return account(meta, item_bytes=size + commas, item_units=cost + 4 * commas)

    def fits(item, shortened):
        b, u = _size(compact(item))
        if quotas and (b if budget_mode == "utf8_bytes" else (u + 13) // 14) > quotas[key] - reserved:
            return False
        meta = measure(len(items) + 1, shortened or cut, total_bytes + b, units + u)
        return meta["used_budget"] <= token_budget - reserved

    # 极小预算可能连完整路径都容不下。优先保留冲突状态和建议名称。
    if extra_meta and ("dormant" in extra_meta or "relay_hint" in extra_meta):
        # 可省提示不能把首条约束或命中项挤出窗口。
        minimum = _size(compact(dict(_reduced(rows[0]), body=rows[0]["body"][:16]))) if rows else (0, 0)
        for name in ("dormant", "relay_hint"):
            if name in extra_meta and measure(int(bool(rows)), True, *minimum)["used_budget"] > token_budget:
                extra_meta = dict(extra_meta)
                del extra_meta[name]
    if extra_meta and measure(0, False, 0, 0)["used_budget"] > token_budget:
        if "scope_alignment" in extra_meta:
            alignment = dict(extra_meta["scope_alignment"])
            extra_meta = dict(extra_meta, scope_alignment=alignment)
            for key in ("workspace_path", "hint", "source", "used_scope", "suggested_scope"):
                alignment.pop(key, None)
                if measure(0, False, 0, 0)["used_budget"] <= token_budget:
                    break
        if measure(0, False, 0, 0)["used_budget"] > token_budget:
            invalid("预算不足以容纳附加字段")

    quotas = None
    reserved = 0
    floors = {}
    if groups:
        # measure 已计逗号和附加字段。留出最终预算统计数字增长的空间。
        available = token_budget - measure(len(rows), True, 0, 0)["used_budget"] - 12
        # 保留首项及后续红线、否决的最低配额。普通置顶共享组内余额，不能挤掉直接命中。
        for index, (key, row) in enumerate(zip(groups, rows)):
            if key != "constraint":
                break
            if index and row.get("constraint_level") != "redline" and row.get("state") != "rejected":
                continue
            cost = _cost(dict(_reduced(row), body=row["body"][:16]), budget_mode)
            if index and reserved + cost > available:
                break
            floors[index] = cost
            reserved += cost
        quotas = _allocate(groups, rows, available, budget_mode, reserved)
    for index, row in enumerate(rows):
        key = groups[index] if groups else None
        reserved -= floors.get(index, 0)
        if quotas and not quotas[key]:
            continue
        shortened = not fits(row, False)
        if shortened:
            if not fits(dict(row, body=row["body"][:16]), True):
                row = _reduced(row)
            body = row["body"]
            center = _center(body, needles)
            # 随长度增加，窗口只向两侧扩展，JSON 转义后成本也单调。
            low, high = 0, min(len(body), token_budget * 4)
            best = None
            while low <= high:
                length = (low + high) // 2
                start = max(0, min(len(body) - length, center - length // 2))
                part = dict(row, body=body[start:start + length])
                if fits(part, True):
                    best = part, start, start + length
                    low = length + 1
                else:
                    high = length - 1
            if best is None:
                if quotas:
                    continue
                break
            row, start, end = best
            if partial_full is not None and not _remember_window(partial_full, row["vuid"], start, end):
                continue
            cut = True
        elif partial_full is not None:
            partial_full.pop(row["vuid"], None)
        b, u = _size(compact(row))
        total_bytes += b
        units += u
        items.append(row)
        if quotas:
            quotas[key] -= b if budget_mode == "utf8_bytes" else (u + 13) // 14
        elif cut and not reserved:
            break
    if extra_meta and not any(r.get("pinned") or r.get("constraint_level") in ("redline", "core")
                              or r.get("state") == "rejected" for r in items):
        extra_meta = {k: v for k, v in extra_meta.items() if k != "pinned_heading"}
    result = measure(len(items), cut, total_bytes, units)
    result["items"] = items
    payload = compact(result)
    assert result["utf8_bytes"] == len(payload.encode("utf-8"))
    assert result["estimated_tokens"] == estimated_tokens(payload)
    assert result["used_budget"] <= token_budget
    return result
