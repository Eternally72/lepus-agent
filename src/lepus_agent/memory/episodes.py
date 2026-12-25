"""L1 situations built from adjacent, authorized statements within a session."""

import json
from collections import defaultdict
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date

from lepus_agent.shared.lexical import normalize
from lepus_agent.storage.transaction import new_transaction

from .choices import personal_choice
from .provenance import Evidence, approved_spans
from .store import COLUMNS, TABLES, AtomicStore, Memory


def _day(item: Memory) -> date | None:
    return (
        date.fromtimestamp(item.occurred_at) if item.occurred_at is not None else None
    )


@dataclass(frozen=True)
class Episode:
    level = "L1"
    session_id: str | None
    members: tuple[Memory, ...]
    evidence: tuple[Evidence, ...]

    @property
    def occurred_on(self) -> date | None:
        days = {_day(m) for m in self.members}
        return days.pop() if len(days) == 1 else None

    @property
    def stated_at(self) -> float:
        return (
            self.evidence[-1].stated_at
            if self.evidence
            else self.members[0].recorded_at
        )

    def describe(self, *, show_ids: bool = True) -> str:
        head = f"L1 情境 · 记录于 {date.fromtimestamp(self.stated_at)}"
        common_day = self.occurred_on
        if common_day:
            head += f" · 发生于 {common_day}"
        lines = [head]
        for member in self.members:
            line = f"  {member.content}"
            if not common_day and (day := _day(member)):
                line += f" · 发生于 {day}"
            if show_ids:
                line += f" [{member.id} v{member.version}]"
            lines.append(line)
        return "\n".join(lines)


def _relations(store: AtomicStore, ids: set[int]) -> dict[int, set[int]]:
    """Only committed directional edges between visible, cited versions."""
    neighbors = defaultdict(set)
    if len(ids) > 1:
        rows = store.db.execute(
            """SELECT src,dst FROM memory_edges
               WHERE src IN (SELECT value FROM json_each(?))
                 AND relation IN ('caused_by','depends_on','supports')""",
            (json.dumps(sorted(ids)),),
        )
        for src, dst in rows:
            if dst in ids:
                neighbors[src].add(dst)
                neighbors[dst].add(src)
    return neighbors


def _linked_groups(
    store: AtomicStore,
    evidence: tuple[Evidence, ...],
    items: dict[tuple[str, int], Memory],
) -> dict[tuple[str, int], list[Evidence]]:
    """Resolve small connected components inside each authorized turn only."""
    turns = defaultdict(dict)
    for span in evidence:
        item = items[span.memory_id, span.version]
        turns[span.turn_id][item.rowid] = _day(item)
    related = _relations(
        store, {i for ids in turns.values() if len(ids) > 1 for i in ids}
    )
    groups = {}
    for turn, days in turns.items():
        remaining = set(days).intersection(related)
        while remaining:
            stack = [remaining.pop()]
            members = set()
            while stack:
                node = stack.pop()
                members.add(node)
                new = related[node] & remaining
                stack.extend(new)
                remaining.difference_update(new)
            # A missing date must not bridge two different known event days.
            if len(members) > 1 and len({days[i] for i in members} - {None}) <= 1:
                group = []
                for i in members:
                    groups[turn, i] = group
    return groups


def episode_views(
    store: AtomicStore, atoms: Iterable[Memory], evidence: Iterable[Evidence]
) -> tuple[Episode, ...]:
    """A gap, change of date or change of subject starts a fresh situation."""
    by_version = {(m.id, m.version): m for m in atoms}
    evidence = tuple(evidence)
    # A topic such as "handover" may be shared by several projects. A named
    # subject can bridge an unstructured note only when its own quote names it.
    known = defaultdict(set)
    subjects = {}
    for span in evidence:
        item = by_version[span.memory_id, span.version]
        if claim := span.claim or personal_choice(item):
            subject = normalize(claim.entity)
            subjects[span] = subject
            known[span.session_id, date.fromtimestamp(span.stated_at)].add(subject)
    for span in evidence:
        if span in subjects:
            continue
        item = by_version[span.memory_id, span.version]
        candidates = known.get(
            (span.session_id, date.fromtimestamp(span.stated_at)), set()
        )
        names = [
            name
            for name in item.aliases
            if name in candidates and name in normalize(span.quote)
        ]
        if len(names) == 1:
            subjects[span] = names[0]
    linked = _linked_groups(store, evidence, by_version)
    groups: list[list[Evidence]] = []
    latest: dict[str, list[Evidence]] = {}
    covered = set()
    for span in evidence:
        item = by_version[span.memory_id, span.version]
        covered.add(item.rowid)
        # Keep the original quote order, even when a third statement lies
        # between two endpoints. A weak topic must not widen a linked group.
        if (group := linked.get((span.turn_id, item.rowid))) is not None:
            latest.pop(span.session_id, None)
            if not group:
                groups.append(group)
            group.append(span)
            continue
        group = latest.get(span.session_id)
        if not group or not _continues(group, span, by_version, subjects):
            group = latest[span.session_id] = []
            groups.append(group)
        group.append(span)
    episodes = []
    for group in groups:
        members = dict.fromkeys(by_version[s.memory_id, s.version] for s in group)
        episodes.append(Episode(group[0].session_id, tuple(members), tuple(group)))
    # Explicitly recorded events may have no transcript. Never invent adjacency.
    episodes.extend(
        Episode(None, (m,), ())
        for m in by_version.values()
        if m.rowid not in covered and m.kind in ("experience", "event", "plan")
    )
    return tuple(sorted(episodes, key=lambda e: e.stated_at, reverse=True))


def _continues(
    group: list[Evidence],
    span: Evidence,
    items: dict[tuple[str, int], Memory],
    subjects: dict[Evidence, str],
) -> bool:
    previous = group[-1]
    if previous.turn_id not in (span.turn_id, span.previous_turn):
        return False
    first = group[0]
    if date.fromtimestamp(first.stated_at) != date.fromtimestamp(span.stated_at):
        return False
    old = items[first.memory_id, first.version]
    new = items[span.memory_id, span.version]
    if _day(old) != _day(new):
        return False
    if first in subjects or span in subjects:
        return subjects.get(first) == subjects.get(span)
    return bool(set(old.aliases).intersection(new.aliases))


def episodes(store: AtomicStore, *, limit: int = 20) -> list[Episode]:
    with (
        nullcontext()
        if store.db.in_transaction
        else new_transaction(store.db, write=False)
    ):
        where, params = store.view().predicate()
        rows = store.db.execute(
            f"SELECT {COLUMNS} FROM {TABLES} WHERE {where} ORDER BY v.id", params
        )
        atoms = tuple(store.memory(row) for row in rows)
        return list(episode_views(store, atoms, approved_spans(store, atoms))[:limit])


def describe_episodes(store: AtomicStore, *, show_ids: bool = True) -> str:
    return (
        "\n\n".join(item.describe(show_ids=show_ids) for item in episodes(store))
        or "暂无情境记忆"
    )
