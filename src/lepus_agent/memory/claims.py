"""Ground single-valued claims and review cues in verbatim user statements."""

import hashlib
import json
import re
from dataclasses import dataclass

from lepus_agent.shared.lexical import normalize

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
_UPDATE = re.compile(
    rf"{_CHANGE_TO}|改名|从(?:今天|现在|即日)起|即日起|现已|不再|"
    r"(?:今后|往后|以后)[^，。！？；\n]{0,120}?(?:就用|使用|采用|以.+为准)|"
    r"\b(?:now|renamed|changed|switched|moved|replaced|no longer)\b",
    re.IGNORECASE,
)
# Strip a tightly bounded discourse marker, never an arbitrary leading clause.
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


def complete_quote(prompt: str, evidence: str) -> str:
    """Restore an omitted cue only for a single, complete quoted assertion."""
    text = prompt.strip()
    if len(text) > 400 or not text.isprintable() or text == evidence:
        return evidence
    intro = _INTRO.match(text)
    if intro:
        body = text[intro.end() :]
        if _CORRECT.search(intro[0]):
            body = body.removeprefix("正确的")
        if body.rstrip("。.!！") == evidence.rstrip("。.!！"):
            return text
    return evidence


def _statement(text: str) -> str:
    body = _INTRO.sub("", text.strip(), count=1)
    if _CORRECT.search(text) and body != text.strip():
        body = body.removeprefix("正确的")
    return _PREFIX.sub("", body, count=1)


def review_action(evidence: str) -> str:
    if _CORRECT.search(evidence):
        return "correct"
    if _UPDATE.search(evidence):
        return "update"
    return "conflict"


_BOUNDARY = re.compile(r"(?<=[。！？!?；;\n])|(?<=\.)\s+")
_TIME_LIMIT = re.compile(
    r"以前|曾经|以往|过去|最近|不再|仅在|只在|那时|当时|暂时|这次|本次|限定|直到|为止"
    r"|\b(?:used to|no longer|only (?:in|on|when|during|until)|previously|temporarily|"
    r"haven['’]t|hasn['’]t|(?:it['’]s|it has) been .{1,48} since|lately|recently)\b",
    re.IGNORECASE,
)


def bounded_statement(prompt: str, evidence: str) -> str | None:
    """An excerpt must not turn a time-limited choice into a lasting one."""
    if prompt.count(evidence) != 1:
        return None
    for part in _BOUNDARY.split(prompt):
        text = part.strip()
        if evidence in text and _TIME_LIMIT.search(text):
            return text
    return None


def tentative_quote(prompt: str, evidence: str) -> bool:
    """A verbatim excerpt can still omit a negation or a trailing question mark."""
    if _UNCERTAIN.search(evidence):
        return True
    sentences = _BOUNDARY.split(prompt)
    return any(evidence in s and _UNCERTAIN.search(s) for s in sentences)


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
    parts = [s.strip() for s in _BOUNDARY.split(text) if s.strip()]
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


_RELATIVE_DATE = re.compile(
    r"\b(?:(?:last|this|next) (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"weekend|week|month|year)|yesterday|tomorrow|today)\b|(?:上|这|本|下)(?:周|星期)[一二三四五六日天末]?|[昨今明]天",
    re.IGNORECASE,
)
_ASIDE = re.compile(
    r"(?:sounds (?:good|great)|thanks|thank you|great|okay|好的|谢谢)(?:[,，] [\w -]+)?[!！。.]*"
    r"|it(?:['’]ll| will) be (?:a |an )?(?:fun|great|exciting|wonderful)[\w ]{0,50}[!.]?",
    re.IGNORECASE,
)


def topic_for_quote(label: str, text: str, quote: str) -> bool:
    """Keep abstract labels, but discard dates and names from discarded clauses."""
    if _RELATIVE_DATE.fullmatch(label):
        return False
    return normalize(label) not in normalize(text) or normalize(label) in normalize(
        quote
    )


_FIRST_PERSON_EVENT = re.compile(
    r"(?:(?:yesterday|today|last \w+),? )?I (?:visited|attended|took|joined|finished|went to|travelled to|traveled to) "
    r"(?!it\b|that\b|the same\b|one\b|there\b)"
    r"|(?:(?:昨|今|前)天|上周[一二三四五六日天])?我(?:(?:昨|今|前)天|上周[一二三四五六日天])?"
    r"(?:去过|去了|参加了|完成了|参观了)(?!那里|那个|这次|它)",
    re.IGNORECASE,
)


def atomic_quotes(text: str, kind: str) -> list[str]:
    """Split only when every clause independently names its subject and property."""
    parts = [s.strip() for s in _BOUNDARY.split(text) if s.strip()]
    if (
        kind in ("experience", "event")
        and len(parts) > 1
        and all(
            _FIRST_PERSON_EVENT.match(s) and not tentative_quote(text, s) for s in parts
        )
    ):
        return parts
    if kind in ("plan", "event") and len(parts) > 1:
        dated = [s for s in parts if not _ASIDE.fullmatch(s)]
        if len(dated) == 1 and _RELATIVE_DATE.search(dated[0]):
            return dated
    if (
        kind in ("fact", "decision")
        and len(parts) > 1
        and all(identify(s, s) and not tentative_quote(text, s) for s in parts)
    ):
        return parts
    return [text]


@dataclass(frozen=True)
class Claim:
    entity: str
    attribute: str
    value: str
    derived: bool = False

    @property
    def value_hash(self) -> str:
        # Values can be case-sensitive (branch names, identifiers).
        return hashlib.sha256(self.value.encode()).hexdigest()

    @property
    def key(self) -> str:
        data = [normalize(self.entity), normalize(self.attribute)]
        if self.derived:
            data.insert(0, "personal_measurement")
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def identify(evidence: str, content: str, hints: dict | None = None) -> Claim | None:
    """Only accept fields grounded in one quote. Ignore untrusted action/target fields."""
    if hints:
        parts = [hints.get(k) for k in ("entity", "attribute", "value")]
        if (
            all(
                isinstance(v, str)
                and 0 < len(v.strip()) <= limit
                and v.strip() in evidence
                for v, limit in zip(parts, (80, 48, 120), strict=True)
            )
            and parts[2].strip() in content
        ):
            return Claim(*(v.strip() for v in parts))
    for text in (evidence, content):
        match = _ATTRIBUTE.match(_statement(text))
        if not match:
            continue
        parts = [part.strip(" .\"'“”") for part in match.groups()]
        if all(part and part in evidence for part in parts) and parts[2] in content:
            return Claim(*parts)
    return None
