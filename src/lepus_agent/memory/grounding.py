"""Narrow automatic evidence selection without changing stored facts or search."""

import re
from dataclasses import dataclass

from lepus_agent.shared.lexical import normalize, terms
from lepus_agent.shared.references import MemoryReference

from .claims import identify
from .identifiers import IDENTIFIER, single_identifier
from .query import is_relational
from .store import Memory

# Keep the gate small: a single named property of a single numbered subject.
_PROPERTY = re.compile(r"\s*的\s*([\w-]{2,32})")
_MULTIPLE = re.compile(
    r"和|或者?|以及|分别|对比|比较|区别|[、/]|所有|全部|相关信息|详情|概况"
)
_PROVISIONAL = re.compile(r"临时|暂时|暂定|暂用|候补|替补")
_PREFACE = re.compile(
    r"^(?:请|麻烦)?(?:帮我)?(?:记住|记下|记录|登记)(?:来|一下)?\s*[,：:]\s*"
)
_DETAIL = re.compile(
    r"\b(?:[A-Z][a-z]+(?:[A-Z][a-z]+)*|[a-z][A-Z][a-z]+|(?:19|20)\d{2})\b"
)


@dataclass(frozen=True)
class PropertyLookup:
    identifier: str
    field: str

    @classmethod
    def from_query(cls, query: str) -> PropertyLookup | None:
        code = single_identifier(query)
        if not code or is_relational(query):
            return None
        # Formatting instructions on an earlier line may themselves contain
        # conjunctions. Only restrict a direct request on the final line.
        line = query.rpartition("\n")[2]
        anchor = IDENTIFIER.search(line)
        if not anchor or _MULTIPLE.search(line):
            return None
        match = _PROPERTY.match(line, anchor.end())
        if not match or not re.search(
            r"[?？]|确认|查|回想|告诉|填表|提醒|记得|翻下", line
        ):
            return None
        return cls(code, match[1])

    def exclusion(self, item: Memory) -> str | None:
        # Never reject a whole paragraph based on the first clause.
        text = _PREFACE.sub("", normalize(item.content)).rstrip("。.!！")
        if re.search(r"[。.!！;；\n]", text) or "," in text.partition("的")[2]:
            return None
        claim = identify(text, text)
        if not claim or not (subject := single_identifier(claim.entity)):
            return None
        if subject != self.identifier:
            if (
                self.identifier not in IDENTIFIER.findall(text)
                and self.identifier not in item.aliases
            ):
                return "identifier_mismatch"
            return None
        if _PROVISIONAL.search(self.field) or any(
            alias in self.field for alias in item.aliases
        ):
            return None
        # An unrelated temporary assignment does not establish a regular
        # property. Keep synonyms and the ordinary unqualified form retrievable.
        if _PROVISIONAL.search(claim.attribute) and set(
            terms(claim.attribute)
        ).isdisjoint(terms(self.field)):
            return "attribute_mismatch"
        return None


def requested_details(prompt: str) -> frozenset[str]:
    """Case-sensitive cues for a soft warning, never grounds for suppression."""
    if "?" not in prompt and "？" not in prompt:
        return frozenset()
    details = set()
    for match in _DETAIL.finditer(prompt):
        # Initial capitals in a sentence are a poor cue for a name.
        prefix = prompt[: match.start()].rstrip()
        if match[0].isdigit() or (prefix and prefix[-1] not in ".!?。！？:："):
            details.add(normalize(match[0]))
    return frozenset(details)


def detail_warning(
    details: frozenset[str], refs: list[MemoryReference], *, searched: bool
) -> MemoryReference | None:
    """Recompute over the current selection. Do not echo prompt terms into system text."""
    if not details or not (searched or any(ref.sources for ref in refs)):
        return None
    missing = set(details)
    for ref in refs:
        missing.difference_update(terms(ref.content))
        if not missing:
            return None
    return MemoryReference(
        "所选记忆未逐字覆盖问题中的专名或年份。不要把拼写相似的人名、地点或不同时间的记录当作答案。"
        "只有能确认同一对象和条件时才能引用，否则说明依据不足。"
        + ("不要自行认定昵称或别名，缺少对应关系时向用户确认。" if searched else ""),
        "fixed",
        key="unmatched_detail",
    )
