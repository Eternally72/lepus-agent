"""Small, query-local constraints for evidence selection. Never writes facts."""

import re
from dataclasses import dataclass

_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_PERIOD = re.compile(
    r"\b(?:before|after|since|until|from|between)\b|之前|之后|以来|截至"
)
_PAST = re.compile(r"\b(?:have|has|did|ever|went|been|were)\b|曾经|过哪些|参加过")
_DETAIL = re.compile(r"\b(?:what|why|where|how|which|who)\b|什么|哪|谁")
_DURATION = re.compile(
    r"\b(?:how long|how (?:much time|many (?:seconds?|minutes?|hours?|days?|weeks?|months?|years?))"
    r"|time (?:between|since)|elapsed time)\b|相隔|间隔|多久|多少(?:天|周|个月|年|小时|分钟)"
)
_HAPPENED = re.compile(
    r"\b(?:i|we)(?:'ve| have)?(?: just| recently)? "
    r"(?:\w{3,}ed|went|took|saw|won|bought|got|made|had|did|read|ran|flew)\b"
    r"|我(?:们)?(?:刚|曾|去过|参加过)",
    re.IGNORECASE,
)
# Expand roles from broad to specific only. A relative is a clue, not proof
# of a joint activity or of the identity of any particular family member.
_FAMILY = frozenset(
    [
        "mother",
        "mom",
        "father",
        "dad",
        "parent",
        "son",
        "daughter",
        "sister",
        "brother",
        "husband",
        "wife",
        "kid",
        "child",
        "children",
        "家人",
        "父母",
        "妈妈",
        "爸爸",
        "姐姐",
        "妹妹",
        "哥哥",
        "弟弟",
        "孩子",
    ]
)


def reports_event(text: str) -> bool:
    return bool(_HAPPENED.search(text))


@dataclass(frozen=True)
class Slots:
    year: str | None
    past: bool
    relatives: frozenset[str]
    detail: bool
    duration: bool

    @classmethod
    def parse(cls, text: str) -> Slots:
        years = _YEAR.findall(text)
        return cls(
            years[0] if len(years) == 1 and not _PERIOD.search(text) else None,
            bool(_PAST.search(text)),
            _FAMILY if re.search(r"\bfamily\b|家人|家属", text) else frozenset(),
            bool(_DETAIL.search(text)),
            bool(_DURATION.search(text)),
        )

    def weight(self, text: str, tokens: frozenset[str]) -> float:
        factor = 1.0
        if self.year and (years := _YEAR.findall(text)):
            factor *= 1.5 if self.year in years else 0.5
        if self.past and not self.relatives.isdisjoint(tokens) and reports_event(text):
            factor *= 1.7
        return factor
