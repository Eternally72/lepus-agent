"""Rule identities for immutable skill snapshots."""

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from .models import RuleKind, SkillDocument, SkillRule

if TYPE_CHECKING:
    from .edits import Edit


@dataclass(frozen=True)
class RuleRevision:
    id: str
    revision: int
    kind: RuleKind
    start_line: int
    end_line: int
    content_hash: str


@dataclass(frozen=True)
class SkillVersion:
    skill_id: int
    version: int
    parent_version: int | None
    author: str
    reason: str
    created_at: float
    document: SkillDocument
    rules: tuple[RuleRevision, ...]


def _parts(doc: SkillDocument) -> list[tuple[str, SkillRule]]:
    return [(section.title, rule) for section in doc.sections for rule in section.rules]


def _body(rule: SkillRule) -> str:
    # A list marker may change when the user inserts or moves an earlier step.
    return re.sub(r"^ {0,3}(?:\d+[.)]|[-+*])[ \t]+", "", rule.text).strip()


def revisions(
    doc: SkillDocument,
    previous: SkillVersion | None,
    *,
    edit: Edit | None = None,
    replacements: bool = False,
) -> tuple[RuleRevision, ...]:
    """Match unique content first, then one unambiguous edit within a section."""
    current = _parts(doc)
    prior = _parts(previous.document) if previous else []
    matched: dict[int, RuleRevision] = {}
    used = set()
    if previous and replacements:
        # S41 verified that these are in-place replacements at base positions.
        if [(title, r.kind) for title, r in current] != [
            (title, r.kind) for title, r in prior
        ]:
            raise ValueError("代批只能原位替换已有步骤")
        matched = dict(enumerate(previous.rules))
    elif previous and edit is not None:
        # Reviewed operations identify exact positions even with duplicate text.
        rules = previous.document.rules
        order = list(range(len(rules)))
        index = rules.index(edit.locate(previous.document))
        if edit.action == "insert":
            order.insert(index + 1, -1)
        elif edit.action == "delete":
            order.pop(index)
        elif edit.action == "move":
            dest = rules.index(edit.locate(previous.document, edit.destination))
            order.insert(dest, order.pop(index))
        if len(order) != len(current):
            raise ValueError("补丁与规则数量不一致")
        matched = {i: previous.rules[j] for i, j in enumerate(order) if j >= 0}
    elif previous and previous.document.body == doc.body:
        # Metadata-only edits can shift source lines even for identical repeated steps.
        matched = dict(enumerate(previous.rules))
    elif previous:
        for by_content in (True, False):
            old_groups = defaultdict(list)
            new_groups = defaultdict(list)
            for parts, groups, skip in (
                (prior, old_groups, used),
                (current, new_groups, matched),
            ):
                for i, (title, rule) in enumerate(parts):
                    if i not in skip:
                        key = (rule.kind, _body(rule) if by_content else title)
                        groups[key].append(i)
            for key, new in new_groups.items():
                old = old_groups.get(key, ())
                if len(old) == len(new) == 1:
                    matched[new[0]] = previous.rules[old[0]]
                    used.add(old[0])

    result = []
    for i, (_, rule) in enumerate(current):
        old = matched.get(i)
        digest = rule.content_hash
        result.append(
            RuleRevision(
                old.id if old else uuid4().hex,
                old.revision + (old.content_hash != digest) if old else 1,
                rule.kind,
                rule.start_line,
                rule.end_line,
                digest,
            )
        )
    return tuple(result)
