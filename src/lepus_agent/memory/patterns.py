"""Small, extractive observations. A pattern is a hint, never a new source."""

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from lepus_agent.shared.lexical import normalize

from .choices import personal_choice
from .claims import Claim, qualified_choice, tentative_quote
from .store import Memory


@dataclass(frozen=True)
class Observation:
    subject: str
    attribute: str
    value: str
    source: Memory
    personal: bool = False

    @property
    def statement(self) -> str:
        return f"{self.attribute}={self.value}"


@dataclass(frozen=True)
class Pattern:
    statement: str
    subjects: tuple[str, ...]
    sources: tuple[Memory, ...]
    exceptions: tuple[Observation, ...] = ()

    @property
    def evidence(self) -> tuple[Memory, ...]:
        return self.sources + tuple(e.source for e in self.exceptions)


_FACT = re.compile(
    r"(?P<subject>[\w.-]{1,80})的(?P<attribute>[\w-]{1,40}?)(?:是|为)\s*"
    r"(?P<value>[\w.+/-]{1,60})[。！]?"
)
_ENGLISH_FACT = re.compile(
    r"(?P<subject>[\w .-]{1,80})['’]s (?P<attribute>[\w -]{1,40}?) is "
    r"(?P<value>[\w.+/-]{1,60}?)[.!]?",
    re.IGNORECASE,
)


def observation(item: Memory, claim: Claim | None = None) -> Observation | None:
    """Require a complete statement with an independently tagged subject."""
    if item.declared:
        return None
    if choice := personal_choice(item):
        if item.signal and normalize(item.signal.partition("=")[2]) != normalize(
            choice.value
        ):
            return None
        return Observation(choice.entity, choice.attribute, choice.value, item, True)
    if item.kind not in ("fact", "decision"):
        return None
    match = _FACT.fullmatch(item.content) or _ENGLISH_FACT.fullmatch(item.content)
    if not match and not claim:
        return None
    if qualified_choice(item.content) or tentative_quote(item.content, item.content):
        return None
    if (
        claim
        and not claim.derived
        and item.kind == "fact"
        and normalize(claim.entity) in item.aliases
        and not re.search(r"[，,。.!！;；\n]", item.content.rstrip("。.!！"))
    ):
        return Observation(
            normalize(claim.entity), normalize(claim.attribute), claim.value, item
        )
    if not match or normalize(match["subject"]) not in item.aliases:
        return None
    return Observation(
        normalize(match["subject"]),
        normalize(match["attribute"]),
        match["value"],
        item,
    )


def common_patterns(entries: Iterable[Observation]) -> tuple[Pattern, ...]:
    """Find repetitions across different subjects, omitting conflicting values."""
    entries = tuple(entries)
    by_statement = defaultdict(dict)
    values = defaultdict(set)
    for entry in entries:
        by_statement[entry.statement].setdefault(entry.subject, entry.source)
        values[entry.subject, entry.attribute].add(entry.value)
    result = []
    for statement, subjects in by_statement.items():
        key = statement.partition("=")[0]
        usable = {
            name: item for name, item in subjects.items() if len(values[name, key]) == 1
        }
        if len(usable) >= 2:
            exceptions = tuple(
                e for e in entries if e.attribute == key and e.statement != statement
            )
            result.append(
                Pattern(statement, tuple(usable), tuple(usable.values()), exceptions)
            )
    return tuple(result)
