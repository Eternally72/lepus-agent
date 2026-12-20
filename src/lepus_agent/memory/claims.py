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
_EFFECTIVE = r"从(?:今天|现在|即日)起|即日起|今后|往后|以后"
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


def tentative_quote(prompt: str, evidence: str) -> bool:
    """A verbatim excerpt can still omit a negation or a trailing question mark."""
    if _UNCERTAIN.search(evidence):
        return True
    sentences = re.split(r"(?<=[。！？!?；;\n])|(?<=\.)\s+", prompt)
    return any(evidence in s and _UNCERTAIN.search(s) for s in sentences)


@dataclass(frozen=True)
class Claim:
    entity: str
    attribute: str
    value: str

    @property
    def value_hash(self) -> str:
        # Values can be case-sensitive (branch names, identifiers).
        return hashlib.sha256(self.value.encode()).hexdigest()

    @property
    def key(self) -> str:
        data = [normalize(self.entity), normalize(self.attribute)]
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
