"""Small, extractive observations. A pattern is a hint, never a new source."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from lepus_agent.shared.lexical import normalize

from .choices import personal_choice
from .store import Memory


@dataclass(frozen=True)
class Observation:
    subject: str
    attribute: str
    value: str
    source: Memory

    @property
    def statement(self) -> str:
        return f"{self.attribute}={self.value}"


@dataclass(frozen=True)
class Pattern:
    statement: str
    sources: tuple[Memory, ...]


def observation(item: Memory) -> Observation | None:
    """Require a complete statement with an independently tagged subject."""
    if item.declared:
        return None
    if choice := personal_choice(item):
        if item.signal and normalize(item.signal.partition("=")[2]) != normalize(
            choice.value
        ):
            return None
        return Observation(choice.entity, choice.attribute, choice.value, item)
    return None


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
            result.append(Pattern(statement, tuple(usable.values())))
    return tuple(result)
