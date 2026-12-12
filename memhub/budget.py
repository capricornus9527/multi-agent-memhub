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


def pack(rows, needles, token_budget, budget_mode, extra_meta: dict | None = None):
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
        while True:
            b, u = _size(compact(meta))
            b += size + commas
            t = (u + cost + 4 * commas + 13) // 14
            if (b, t) == (meta["utf8_bytes"], meta["estimated_tokens"]):
                return meta
            meta.update(utf8_bytes=b, estimated_tokens=t,
                        used_budget=b if budget_mode == "utf8_bytes" else t)

    def fits(item, shortened):
        b, u = _size(compact(item))
        meta = measure(len(items) + 1, shortened, total_bytes + b, units + u)
        return meta["used_budget"] <= token_budget

    # 极小预算可能连完整路径都容不下。优先保留冲突状态和建议名称。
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

    for row in rows:
        if not fits(row, False):
            body = row["body"]
            center = _center(body, needles)
            # 随长度增加，窗口只向两侧扩展，JSON 转义后成本也单调。
            low, high = 0, min(len(body) - 1, token_budget * 4)
            best = None
            while low <= high:
                length = (low + high) // 2
                start = max(0, min(len(body) - length, center - length // 2))
                part = dict(row, body=body[start:start + length])
                if fits(part, True):
                    best = part
                    low = length + 1
                else:
                    high = length - 1
            if best is None:
                break
            row = best
            cut = True
        b, u = _size(compact(row))
        total_bytes += b
        units += u
        items.append(row)
        if cut:
            break
    result = measure(len(items), cut, total_bytes, units)
    result["items"] = items
    payload = compact(result)
    assert result["utf8_bytes"] == len(payload.encode("utf-8"))
    assert result["estimated_tokens"] == estimated_tokens(payload)
    assert result["used_budget"] <= token_budget
    return result
