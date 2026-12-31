"""短答只补同一档案快照中的原话，不把选项卡本身当作用户确认。"""
import re

from .archive import _hash
from .consolidation import idea_intent, idea_name, invalid_idea_object, is_operation, save_object, withdrawal_targets


_NUMBER = r"[一二三四五六七八九十]|\d{1,2}"
_ORDINAL = rf"第\s*({_NUMBER})\s*(?:个|种|项|条|款|套|号)(?:方案)?"
_CHOICE = re.compile(rf"(?:我)?(?:还是|就|那就|改成|换成|改为)?(?:选|选择|用|要|采用)?\s*"
                     rf"{_ORDINAL}(?:吧|了)?[。！!]?")
_PREFIX = re.compile(r"那个\s*([A-Za-z]+)\s*开头的不用管[。！!]?")
_CARD = re.compile(r"(?:(?:选项|候选(?:方案)?|(?:我的|以下是|我有|有|给你)?(?:三[个项条种])?"
                   r"(?:建议|想法|方案))[：:]|从左到右分别可做)\s*(.+)", re.S)
_LABEL = re.compile(rf"(?:^|[\n；;，,、 \t])(?:第)?({_NUMBER})(?:种|个|项)?[.、:：)）]\s*")
_REPORTED = re.compile(r"^(?:[\[【<]?(?:压缩摘要|上下文摘要|摘要|转述|复述|会话摘要|context summary|"
                       r"conversation summary|compacted context)|用户(?:说|要求|已选|已确认))", re.I)
_TRUNCATED = re.compile(r"…|\.\.\.|\btruncated\b|(?:^|[【\[（(]|原文|内容|上下文|文本|消息|部分|中间)"
                        r"(?:已|被)?(?:截断|省略)(?=$|[\s。！!】\]）)]|\d)", re.I)
_UNSAFE = re.compile(r"摘自|废案|引述|引用|转述|压缩摘要|" + _TRUNCATED.pattern, re.I)
_RESET = re.compile(r"(?:上一组|上面|以上|之前|刚才的?)(?:选项|候选|方案)(?:全部)?(?:作废|撤回|取消)[。！!]?")
_POLITE = r"(?:请|麻烦)?(?:你)?(?:替我|帮我|给我)?"
_ACTION = r"(?:记下(?:来)?|记住|保存(?:下来|一下)?|存档|收录|记录(?:一下)?)"
_KEEP = _POLITE + r"(?:先)?" + _ACTION
_APPROVE = r"(?:我)?(?:认可|赞同|同意|喜欢|采纳|决定采用)"
_GOOD = rf"(?:不错|很好|挺好|很好用|可行|有价值|很有意思|{_APPROVE})"
_QUOTES = {"“": "”", "‘": "’", "「": "」", "『": "』", '"': '"'}
_OBJECT = r'(?:[\w +./-]{2,160}?|[“‘「『"][^“”‘’「」『』"\n]{1,160}[”’」』"])'
_REFERENT = re.compile(r"(?:(?:刚才|上面|前面|之前)?的?[这那](?:一?[个项条种])(?:建议|方案|想法)?|"
                       r"(?:刚才|上面|前面|之前|上一条)的?(?:建议|方案|想法)?)")
_LEAD = re.compile(r"^(?:我(?:的)?建议(?:是)?|建议|可以考虑|不妨试试|方案|想法)[：:\s]*")
_PROPOSAL = re.compile(r"^(?:(?:逐|每|分|隔)[\w]{1,5}?|定期|定时|分别)?"
                       r"(?:先|优先|尝试|试试|采用|使用|改用|增加|引入|改为|通过|按|把|将|用|让|"
                       r"对比|保留|记录|设置|建立|测量|测试|验证|检查|固定|轮换|分层|动态|限制|优化).{2,}")
_FILE = r"(?:留作|作为|保留为|存为)(?:我的?)?(?:一个|一条)?(?:待验证的?|待核实的?)?(?:想法|灵感|假设|备选|提案)"
_DEFER = re.compile(r"[，,。；;]\s*(?:不过|但是|但)?(?:暂时|暂且|先|暂)?(?:别|不要|不)(?:立项|实施|执行|落地|启动|开发)$")
_SAVE = re.compile(rf"(?:{_KEEP}[，,：:\s]*(?P<first>{_OBJECT})|"
                   rf"(?:我觉得|{_POLITE}(?:把|将)?)(?P<last>{_OBJECT})[，, ]?"
                   rf"(?:{_GOOD}[，,。 ]*)?(?:{_KEEP}|{_FILE}))")
_AGREE = re.compile(rf"(?:{_APPROVE}[，,：:\s]*(?P<first>{_OBJECT})|"
                    rf"(?:我觉得)?(?P<last>{_OBJECT})[，, ]?{_GOOD})")


def _unquote(text):
    if text and text[-1] == _QUOTES.get(text[0]):
        return text[1:-1].strip()
    return text


def confirmation(text, *, require_save=False):
    """只接受完整指令。仅剥离独立的认可前导和推迟执行子句，保留保存动作的宾语边界。"""
    if (_REPORTED.search(text) or _UNSAFE.search(text) or is_operation(text)
            or any(action is not None for action in withdrawal_targets(text))):
        return None
    clause = _DEFER.sub("", text.strip().rstrip("。！!"))
    clause = re.sub(rf"^(?:好的?|{_APPROVE})[，,。]\s*", "", clause).removesuffix("吧")
    match = _SAVE.fullmatch(clause)
    if not match and not require_save:
        match = _AGREE.fullmatch(clause.removesuffix("了"))
    if match:
        raw = (match["first"] or match["last"]).strip()
        # 无引号、无指代、无“把/将”等边界时，句尾“存档”也可能是名词（如“使用本机存档”）。
        if (clause == raw + "存档" and raw[0] not in _QUOTES
                and not _REFERENT.fullmatch(raw.removeprefix("就")) and not re.fullmatch(_ORDINAL, raw)):
            return None
        if raw.startswith("就") and _REFERENT.fullmatch(raw[1:]):
            raw = raw[1:]
        if not raw or raw[0] in _QUOTES and _QUOTES[raw[0]] != raw[-1]:
            return None
        return _unquote(raw)
    # 带分句的主动保存也须核对前文。不能因宾语超出短答语法就跳过来源校验。
    if (body := save_object(text)) and idea_intent(text):
        return body


def _single(card, *, implicit=False):
    """只取一个完整建议。顺承步骤可紧随主句，并列选项、残缺列表和多句均不猜测。"""
    text = _unquote(card.strip().rstrip("。！!"))
    if implicit and not (_LEAD.match(text) or _PROPOSAL.match(text)):
        return None
    text = _LEAD.sub("", text)
    text = _unquote(text).rstrip("。！!")
    parts = re.split(r"[，,]\s*(?:然后|接着|再|这样(?:可以|能)|从而|以便)", text, maxsplit=1)
    if (not _UNSAFE.search(card) and not _REPORTED.search(card)
            and not re.search(r"或|还是|也可|另一|分别|[两二三四五六七八九十\d]+[个项条种](?:方案|建议|想法)", text)
            and all(re.fullmatch(r"[\w +/-]{2,160}", p) for p in parts)):
        return parts[0]


def _proposal_values(card):
    """点名与复述使用同一组完整建议，不能跨相邻项拼出新对象。"""
    values = _options(card)
    if not values:
        if single := _single(card):
            values = [single]
        else:
            values = [value for s in re.split(r"[。!！；;\n]", card)
                      if (value := _single(s, implicit=True))]
    return values


def _named_matches(obj, card):
    return [value for value in _proposal_values(card) if obj == value or
            min(len(value), len(obj)) >= 4 and (obj in value or value in obj)]


def _confirms(obj, value):
    # 包含只用于发现可能的出处。不同宾语或否定不能靠截取公共片段变成用户认可。
    if invalid_idea_object(value) or invalid_idea_object(obj):
        return False
    if obj == value:
        return True
    shorter, longer = sorted((obj, value), key=len)
    prefix, _, suffix = longer.partition(shorter)
    if prefix not in ("", "让", "使", "尝试", "先", "可以"):
        return False
    if not suffix:
        return True
    # 目的补语必须有结果谓词和受事，不能把排除、时间范围或替换对象解释成用途。
    return bool(not re.search(r"[以之][外前后]|[替取]代|代替|而非|相反|另[一外]", suffix)
                and re.fullmatch(r"(?:以便?|来|用于|从而|进而)(?:降低|减少|节省|节约|提高|提升|改善|增加|"
                                 r"避免|缩短|延长|加快|优化|验证|预测|检测|识别|提醒|提示)\w+", suffix))


def confirmed_body(text, card):
    obj = confirmation(text)
    if not obj:
        return None
    if _REFERENT.fullmatch(obj):
        return _single(card, implicit=True)
    if re.fullmatch(_ORDINAL, obj):
        return selected(obj, card)
    matches = _named_matches(obj, card)
    if len(matches) == 1 and _confirms(obj, matches[0]):
        return matches[0]


def manual_confirmation(archive, evidence, texts, body):
    obj = confirmation(texts[1], require_save=True)
    if not obj or re.fullmatch(_ORDINAL, obj):
        return False
    # 点名与指代都核对完整建议和前文唯一性，禁止凭两条证据截取否定或转述中的子串。
    assistant, user = evidence
    turn = dict(user, cid=user["ref"], text=texts[1])
    stones = archive.tombstone_filter()
    with archive._read() as db:
        ref = resolve(db, user["ref"], turn, stones)
    return (isinstance(ref, list) and ref[0]["seq"] == assistant["seq"]
            and confirmed_body(texts[1], ref[0]["text"]) == body)


def _number(value):
    return int(value) if value.isdecimal() else "一二三四五六七八九十".index(value) + 1


def _options(text):
    if len(text) > 4096:
        return []
    card = _CARD.fullmatch(text)
    body = (card[1] if card else text).rstrip("。")
    labels = list(_LABEL.finditer(body))
    if labels:
        if labels[0].start() or any(_number(m[1]) != i for i, m in enumerate(labels, 1)):
            return []
        ends = [m.start() for m in labels[1:]] + [len(body)]
        values = [body[m.end():end].strip().rstrip("。；;") for m, end in zip(labels, ends)]
    elif card:
        values = [s.strip() for s in re.split(r"[、，,；;\n]", body)]
    else:
        return []
    # 只接受完整、互异的短对象，拒绝带有说明、引文或嵌套清单的材料。
    if (len(set(values)) != len(values) or len(values) < 2 or _UNSAFE.search(text)
            or card and "三" in text[:card.start(1)] and len(values) != 3):
        return []
    return values if all(re.fullmatch(r"[\w +./-]{1,80}", v) for v in values) else []


def is_reference(query):
    return bool(_CHOICE.fullmatch(query) or _PREFIX.fullmatch(query))


def selected(query, card):
    """仅用于定位对象；调用方仍以用户整条原话及其指纹作为确认依据。"""
    choices = _options(card)
    if match := _CHOICE.fullmatch(query):
        n = _number(match[1])
        if 1 <= n <= len(choices):
            return choices[n-1]
    elif match := _PREFIX.fullmatch(query):
        matches = [s for s in choices if s.startswith(match[1])]
        if len(matches) == 1:
            return "停止 " + matches[0]


def _position(body, card):
    values = _options(card["text"]) if card else []
    return values.index(body) + 1 if body in values else None


_FOLLOWUP = re.compile(r"[，,]?\s*(?:是这个意思吗|对不对|是不是|(?:对|是|行|好|可以)吗|[吗么呢吧呀啊])$")


def _echo_key(text, proposals):
    """先比整句，再试去掉追问尾。只用于当前话题的来源匹配，不改写保存宾语。"""
    quote = text.rstrip("。！!？?").strip()
    if quote not in proposals:
        quote = _FOLLOWUP.sub("", quote).rstrip()
    if quote in proposals and not confirmation(text):
        return quote


class Dialogue:
    """同一快照按时间推进。模型只提名，提案、复述和撤回均从档案得到。"""

    def __init__(self):
        self.last = self.topic = self.reset = self.size = 0
        self.problem = None
        self.cards = []
        self.names = set()
        self.echoes = {}
        self.proposed = {}
        self.actions = {}

    def add(self, prior, stones):
        n, role, body = prior["seq"], prior["role"], prior["text"]
        self.size += len(body.encode())
        if n != self.last + 1 or self.size > 1024 * 1024:
            self.problem = "REFERENCE_TRUNCATED"
        self.last = n
        if stones.blocks_dream(body, prior["snippet_hash"]):
            self.problem = "REFERENCE_WITHDRAWN"
        if role == "outline" or _TRUNCATED.search(body) or _REPORTED.search(body):
            self.problem = "REFERENCE_UNTRUSTED"
        if role == "assistant":
            # 普通答复也能被复述，但只有真实建议的复述才须隔离于普通决定。
            values = _proposal_values(body)
            offered = bool(_LEAD.match(body) or _PROPOSAL.match(body) or _CARD.match(body)
                           or _LABEL.match(body) or len(values) > 1)
            for value in (body, *values):
                value = value.rstrip("。！!？?")
                self.proposed[value] = offered or self.proposed.get(value, False)
                self.names.add(idea_name(value))
        if role == "user":
            if _RESET.fullmatch(body):
                self.reset = n
            for target in withdrawal_targets(body, self.names):
                if target is None:
                    self.topic = n
                    self.proposed.clear()
                    self.names.clear()
                else:
                    self.actions.setdefault(n, []).append((self.topic, target))
            if (quote := _echo_key(body, self.proposed)) is not None:
                self.echoes[n] = self.proposed[quote]
            if obj := save_object(body):
                self.names.add(idea_name(obj))
                # 复述现有提案后另加表态，仍有既定出处，不能回落为用户原创。
                first = re.split(r"[，,。；;！？!?]", obj, maxsplit=1)[0].strip()
                if first != obj and first in self.proposed and not confirmation(body):
                    self.echoes[n] = True
        if role == "assistant" or _CARD.match(body) or _LABEL.match(body):
            self.cards.append(prior)

    def add_row(self, row, stones):
        raw = row["text_body"]
        self.add(dict(cid=row["cid"], seq=row["seq"], role=row["role"], text=raw.strip(),
                      snippet_hash=row["snippet_hash"], event_time=row["created_at"]), stones)
        if _hash(raw) != row["snippet_hash"]:
            self.problem = "REFERENCE_TRUNCATED"

    @staticmethod
    def matches(target, topic, seq, body, card, text):
        ordinal = _position(body, card)
        if target.ordinal and _number(target.ordinal) != ordinal:
            return False
        names = {idea_name(body), idea_name(text)}
        if saved := save_object(text):
            names.add(idea_name(saved))
        if not target.name:
            return seq >= topic
        if target.name in names:
            return True
        # 仅当中心词确为想法，才允许主题限定词命中正文。不能反向用正文匹配另一任务的宾语。
        return bool(target.about and target.head and target.name in idea_name(body))

    def retired(self, card, body):
        n = card["seq"]
        if n < self.reset:
            return True
        # 取消一次保存不会销毁选项卡。明确废止提案时才阻断再次引用该对象。
        return any((target.action in ("作废", "废弃", "否决") or
                    target.action in ("撤销", "撤回", "收回", "取消") and target.head in ("方案", "建议", "提议"))
                   and self.matches(target, topic, n, body, card, card["text"])
                   for seq, actions in self.actions.items() if seq > n for topic, target in actions)


def _earlier(db, cid, seq):
    # 从同一只读事务按真实序号翻页，完整拼回 UTF-8 字节后才核校。
    budget = 1024 * 1024
    while seq > 1:
        rows = db.execute("""SELECT seq,role,created_at,snippet_hash,
                          length(CAST(text_body AS BLOB)),substr(CAST(text_body AS BLOB),1,4096)
                          FROM turns WHERE cid=? AND seq<? ORDER BY seq DESC LIMIT 32""", (cid, seq))
        previous = seq
        for n, role, stamp, digest, size, chunk in rows:
            budget -= size
            if budget < 0 or n != seq-1:
                return
            data = bytearray(chunk)
            while len(data) < size:
                data.extend(db.execute("""SELECT substr(CAST(text_body AS BLOB),?,4096)
                                        FROM turns WHERE cid=? AND seq=?""", (len(data)+1, cid, n)).fetchone()[0])
            body = data.decode()
            if _hash(body) != digest:
                return
            seq = n
            yield dict(cid=cid, seq=n, role=role, text=body.strip(), event_time=stamp, snippet_hash=digest)
        if seq == previous:
            return


def resolve(db, cid, turn, stones, *, history=None):
    """调用方先核验来源及绑定。返回普通消息 None、待核原因或唯一候选原话。"""
    query = turn["text"].strip()
    if turn["role"] != "user":
        return None
    if _REPORTED.search(query) or _TRUNCATED.search(query):
        return "REFERENCE_UNTRUSTED"
    if is_operation(query):
        return None
    obj = confirmation(query)
    implicit = obj and _REFERENT.fullmatch(obj)
    named = obj and not re.fullmatch(_ORDINAL, obj)
    choice = obj if obj and not named else query
    if not (named or _CHOICE.fullmatch(choice) or _PREFIX.fullmatch(choice)):
        if any(t is not None and t.ordinal for t in withdrawal_targets(query)):
            return None
        if len(query) <= 80 and (re.search(r"第\s*[一二三四五六七八九十百\d]+\s*[个种项条款套号]", query)
                                 or "开头的" in query):
            return "REFERENCE_AMBIGUOUS"
        return None
    if cid != turn["cid"] or cid in stones.sources or stones.blocks_dream(query, turn["snippet_hash"]):
        return "REFERENCE_WITHDRAWN"
    source = db.execute("""SELECT text_body FROM conversations c JOIN turns t USING(cid)
                         WHERE cid=? AND content_hash=? AND c.status IN ('active','archived')
                         AND seq=? AND role='user' AND snippet_hash=?""",
                        (cid, turn["revision"], turn["seq"], turn["snippet_hash"])).fetchone()
    if not source:
        return "REFERENCE_WITHDRAWN"
    if source[0].strip() != query or _hash(source[0]) != turn["snippet_hash"]:
        return "REFERENCE_TRUNCATED"
    if history is None:
        history = Dialogue()
        for prior in reversed(list(_earlier(db, cid, turn["seq"]))):
            history.add(prior, stones)
    if history.last != turn["seq"] - 1:
        return "REFERENCE_TRUNCATED"
    if history.problem:
        return history.problem
    card, retired = None, False
    for prior in reversed(history.cards):
        body = prior["text"]
        if named:
            if prior["role"] != "assistant":
                continue
            if implicit:
                if prior["seq"] <= max(history.topic, history.reset):
                    continue
                candidate = _unquote(body.rstrip("。！!"))
                if card and not (_LEAD.match(candidate) or _PROPOSAL.match(candidate)
                                 or _CARD.match(candidate) or _LABEL.match(candidate)):
                    continue
                value = _single(body, implicit=True)
                if prior["seq"] != turn["seq"]-1 or not value:
                    return "REFERENCE_AMBIGUOUS"
            else:
                matches = _named_matches(obj, body)
                if not matches:
                    if obj in body:
                        return "REFERENCE_AMBIGUOUS"
                    continue
                if len(matches) != 1:
                    return "REFERENCE_AMBIGUOUS"
                value = matches[0]
                if not _confirms(obj, value):
                    return "REFERENCE_UNTRUSTED"
        else:
            if prior["seq"] <= max(history.topic, history.reset):
                continue
            if not (_CARD.match(body) or _LABEL.match(body)):
                continue
            value = selected(choice, body)
            if not value or (choice != query and prior["role"] != "assistant"):
                return "REFERENCE_AMBIGUOUS"
        if history.retired(prior, value):
            retired = True
            continue
        if card:
            return "REFERENCE_AMBIGUOUS"
        card = dict(prior, revision=turn["revision"])
    if card:
        return [card]
    if retired:
        return "REFERENCE_WITHDRAWN"
    if named and not implicit and save_object(query) and idea_intent(query):
        return None
    return "REFERENCE_MISSING"
