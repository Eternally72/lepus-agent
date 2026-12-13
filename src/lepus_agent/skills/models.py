"""Lossless source ranges for SKILL.md. Line numbers are one-based and inclusive."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal

type RuleKind = Literal[
    "prerequisite", "step", "constraint", "verification", "pitfall", "fallback", "other"
]


def text_hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SourceSpan:
    start_line: int
    end_line: int
    text: str

    @property
    def content_hash(self) -> str:
        return text_hash(self.text)


@dataclass(frozen=True)
class SkillRule(SourceSpan):
    """A candidate edit range. Persistent identity belongs to the version store."""

    kind: RuleKind


@dataclass(frozen=True)
class SkillSection(SourceSpan):
    """One top-level Markdown heading and its content up to the next heading."""

    title: str
    level: int
    rules: tuple[SkillRule, ...]


@dataclass(frozen=True)
class SkillDocument:
    source: str
    frontmatter: dict[str, Any]
    body: str
    sections: tuple[SkillSection, ...]

    @property
    def name(self) -> str:
        return self.frontmatter["name"]

    @property
    def description(self) -> str:
        return self.frontmatter["description"]

    @property
    def rules(self) -> tuple[SkillRule, ...]:
        return tuple(rule for section in self.sections for rule in section.rules)

    @property
    def content_hash(self) -> str:
        return text_hash(self.source)
