"""Ground single-valued claims and review cues in verbatim user statements."""

import re
from dataclasses import dataclass

_CHANGE_TO = r"改名为|改[成为用到至]|(?:更新|变更|调整)[至到为]|迁至|切换到|换成"
_CONDITION = r"如果|假如|假设|倘若|要是"
_DENIAL = r"(?:请)?(?:不要|别|勿)(?:把|将)|(?:我们?)?(?:从未|没有?)(?:说|确认)过?"
_QUALIFIER = (
    rf"{_CONDITION}|若|"
    r"(?:并|尚|暂|还)?(?:未|没有?|不[要会能再应是]?)|并非|是否|可能|"
    r"打算|计划|准备|拟|考虑|建议|即将|将要?"
)
_TENTATIVE_CHANGE = rf"(?:{_QUALIFIER})\s*(?:正式|实际|最终)?\s*(?:{_CHANGE_TO})"
_EFFECTIVE = (
    r"(?:从|自)?(?:\d{4}年\d{1,2}月\d{1,2}[日号]|\d{4}-\d{2}-\d{2}|"
    r"(?:下|本|这)(?:周|星期)[一二三四五六天日]|明天|后天)(?:起|开始|生效)"
    r"|从(?:今天|现在|即日)起|即日起|今后|往后|以后"
)
_ERROR = r"(?:说|记|写|填|录|标|弄)(?:错|反)"
_CORRECT = re.compile(
    rf"纠正|更正|{_ERROR}|有误|应为|本来就是|其实是|"
    r"\b(?:correction|incorrect|mistaken|actually|was wrong)\b",
    re.IGNORECASE,
)
_INTRO = re.compile(
    rf"^(?:更正|纠正|correction|{_EFFECTIVE}|"
    rf"(?:我)?(?:之前|上次|刚才)?(?:登记|记录|填写|录入)?(?:时)?{_ERROR}了?|"
    r"(?:我)?(?:刚刚?|又|再)?(?:查|核对|确认|核实)(?:了|过|一下|一遍)?|"
    r"(?:有)?新安排了?)\s*[，,：:]\s*",
    re.IGNORECASE,
)
_PREFIX = re.compile(
    rf"^(?:{_CONDITION}|{_DENIAL}|我(?:这里|这边)?(?:记|记录)的是|{_EFFECTIVE})\s*"
)
_UNCERTAIN = re.compile(
    rf"{_CONDITION}|{_DENIAL}|{_TENTATIVE_CHANGE}|不是|并非|是否|可能|[?？]|[吗么呢]\s*(?:[。！]|$)|"
    r"\b(?:if|whether|might|would|never said|did(?: not|n't) say|"
    r"(?:is|was|has)(?: not|n't)|not (?:yet )?(?:changed|moved|renamed|switched))\b",
    re.IGNORECASE,
)
# Deliberately require an explicit possessive and a value. A topic alone is not a key.
_ATTRIBUTE = re.compile(
    r"(?P<entity>[^，。！？；,\n]{1,80}?)(?:的|['’]s\s+)"
    r"(?P<attribute>[\w \-]{1,48}?)(?:已经|现已|目前|现在|已|原来|原本|仍然|一直|依旧|再次|再度)?"
    rf"(?:{_EFFECTIVE})?"
    rf"(?:叫作|叫做|定[在为]|设[在为]|就用|{_TENTATIVE_CHANGE}|{_CHANGE_TO}|应为|其实是|还是|仍是|不是|并非|是|为|叫|[:：=]|"
    r"\s+(?:(?:is|was)\s+(?:now\s+)?|(?:has been )?(?:renamed|changed) to\s+))"
    r"(?P<value>[^，。！？；,\n]{1,120})",
    re.IGNORECASE,
)


def _statement(text: str) -> str:
    body = _INTRO.sub("", text.strip(), count=1)
    if _CORRECT.search(text) and body != text.strip():
        body = body.removeprefix("正确的")
    return _PREFIX.sub("", body, count=1)


_BOUNDARY = re.compile(r"(?<=[。！？!?；;\n])|(?<=\.)\s+")
_TAKE_BACK = re.compile(
    rf"^(?:(?:这|刚才|上)(?:个说法|条消息|句|句话|那句|一点)?(?:是)?(?:不对|错误|不正确|有误|{_ERROR})|"
    rf"我(?:刚才)?{_ERROR}|(?:that|this) (?:was|is) (?:wrong|incorrect)\b|i was wrong\b)",
    re.IGNORECASE,
)


def sentences(text: str) -> list[str]:
    return [part.strip() for part in _BOUNDARY.split(text) if part.strip()]


def statements(text: str) -> list[str]:
    """An explicit take-back in the same quotation must travel with the claim."""
    parts = sentences(text)
    if any(_TAKE_BACK.match(part) for part in parts[1:]):
        return [text]
    return parts


_TIME_LIMIT = re.compile(
    r"以前|曾经|以往|过去|最近|不再|仅在|只在|那时|当时|暂时|这次|本次|限定|直到|为止"
    r"|\b(?:used to|no longer|only (?:in|on|when|during|until)|previously|temporarily|"
    r"haven['’]t|hasn['’]t|(?:it['’]s|it has) been .{1,48} since|lately|recently)\b",
    re.IGNORECASE,
)


def tentative_quote(prompt: str, evidence: str) -> bool:
    """A verbatim excerpt can still omit a negation or a trailing question mark."""
    if _UNCERTAIN.search(evidence):
        return True
    parts = sentences(prompt)
    return any(_TAKE_BACK.match(s) for s in parts[1:]) or any(
        evidence in s and _UNCERTAIN.search(s) for s in parts
    )


_LIMITED_CHOICE = re.compile(
    r"不|未|没|而非|打算|计划|临时|暂|这次|本次|今天|要求|规定|只能|必须|强制|被迫|以前|曾经"
    r"|(?:朋友|同事|团队)(?:更|也)?(?:喜欢|选择|偏好)"
    r"|\b(?:today|temporarily|this time|must|required|forced|used to|not|never|instead of|rather than)\b",
    re.IGNORECASE,
)


def qualified_choice(text: str) -> bool:
    """Do not infer a durable choice from a denial, exception or obligation."""
    return bool(_LIMITED_CHOICE.search(text) or _TIME_LIMIT.search(text))


def containing_sentence(prompt: str, text: str) -> str:
    """Expand a uniquely located fragment without splicing different statements."""
    for part in _BOUNDARY.split(prompt):
        if text in part:
            return part.strip()
    # For a uniquely located, contiguous excerpt, expand its two ends only.
    # Keep punctuation and everything in between, including qualifications.
    if not text or prompt.count(text) != 1:
        raise ValueError("引文无法唯一定位")
    start = prompt.index(text)
    stop = start + len(text)
    left = 0
    for boundary in _BOUNDARY.finditer(prompt):
        if boundary.end() <= start:
            left = boundary.end()
        if boundary.start() >= stop:
            return prompt[left : boundary.start()].strip()
    return prompt[left:].strip()


def ordered_sentences(prompt: str, text: str) -> bool:
    """Every sentence must occur exactly once, in the cited order."""
    parts = sentences(text)
    if len(parts) < 2:
        return False
    positions = {}
    for i, s in enumerate(_BOUNDARY.split(prompt)):
        sentence = s.strip()
        positions[sentence] = i if sentence not in positions else -1
    previous = -1
    for part in parts:
        current = positions.get(part, -1)
        if current <= previous:
            return False
        previous = current
    return True


def whole_statement(prompt: str, text: str) -> bool:
    """Keep the subject and qualifiers when a choice becomes profile evidence."""
    sentences = _BOUNDARY.split(prompt)
    return any(s.strip().rstrip("。.！!") == text.rstrip("。.！!") for s in sentences)


@dataclass(frozen=True)
class Claim:
    entity: str
    attribute: str
    value: str


def identify(text: str) -> Claim | None:
    """Recognize a named attribute only when all three parts occur in the record."""
    match = _ATTRIBUTE.match(_statement(text))
    if match:
        parts = [part.strip(" .\"'“”") for part in match.groups()]
        if all(parts):
            return Claim(*parts)
    return None


_MOVE = r"[搬迁移][至到往]"
_REPLACE = rf"{_MOVE}|改为|改成|改到|换成|变更为|调整至"
UNRESOLVED = frozenset({"未知", "待定", "不确定", "未定", "未确认", "unknown", "tbd"})
_CONTEXT_BOUND = re.compile(
    r"那边|那里|可能|假如|如果|大概|不确定|未确认|曾经|以前|原来|原先|原本|临时|暂时"
    r"|不再|[不未没曾暂]在|"
    rf"(?:{_QUALIFIER}|明天|下周|下月|明年)[\w ]{{0,12}}(?:{_REPLACE})|"
    r"\b(?:will|may|plans? to|going to|yet to)\b[^.,!?]{0,40}\b(?:move|change|switch)\b|"
    r"\b(?:there|maybe|if|previously|formerly|not|no longer|used to|temporarily)\b",
    re.IGNORECASE,
)
_LOCATION = re.compile(
    r"([\w· -]{1,80}?)(?:的|['’]s\s+)([\w -]{1,48}?)"
    r"(?:[设定]?在|\s+is\s+(?:at|in)\s+)([\w· -]{2,60})[。.!！]?",
    re.IGNORECASE,
)


def linkable_statement(text: str) -> bool:
    """A conditional or a former address may be quoted, but cannot complete a link."""
    return not (_CONTEXT_BOUND.search(text) or tentative_quote(text, text))


_REPLACEMENT = re.compile(
    r"([\w· -]{1,80}?)(?:的|['’]s\s+)([\w -]{1,48}?)"
    r"(?:(?:现在|目前|现)?(?:已(?:经)?)?(?:正式)?"
    rf"(?:{_REPLACE})了?"
    r"|\s+(?:has (?:been )?)?(?:moved|changed|switched) to\s+)"
    r"(?P<value>[\w· -]{2,60})[。.!！]?",
    re.IGNORECASE,
)


def replacement(text: str) -> Claim | None:
    """A self-contained change, without a date, condition, or implied subject."""
    if not (match := _REPLACEMENT.fullmatch(text)):
        return None
    if not linkable_statement(text) or _TIME_LIMIT.search(text):
        return None
    field = match[2].strip()
    if re.search(_QUALIFIER, field) or re.search(
        r"已经|之前|原定|\d+[年月日号]|\b(?:will|may|might|could|was|would|should|never)\b",
        field,
        re.IGNORECASE,
    ):
        return None
    value = match["value"].strip()
    if not field or value.casefold() in UNRESOLVED:
        return None
    return Claim(match[1].strip(), field, value)


def assignment(text: str) -> Claim | None:
    """Only a literal, unqualified assignment can name a lookup value."""
    if _TIME_LIMIT.search(text) or not linkable_statement(text):
        return None
    # A locative phrase is only useful to the mention index. Do not widen
    # the single-valued claims used to update or supersede existing records.
    location = _LOCATION.fullmatch(text)
    claim = Claim(*location.groups()) if location else identify(text)
    if not claim or not re.fullmatch(r"[\w· -]{2,60}", claim.value):
        return None
    if re.search(_QUALIFIER, claim.attribute) or claim.attribute.endswith(
        ("之前", "现", "正", "还", "仍")
    ):
        return None
    if claim.value.casefold() in UNRESOLVED:
        return None
    return claim
