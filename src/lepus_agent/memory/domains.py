"""L2 groups active, independently sourced statements across topic labels."""

import json
from dataclasses import dataclass, replace
from datetime import date
from itertools import groupby

from lepus_agent.shared.lexical import normalize

from .claims import Claim
from .evidence import independent
from .patterns import Pattern, common_patterns, observation
from .policy import DEFAULT_POLICY, RetrievalConfig
from .provenance import Evidence, approved_spans
from .store import COLUMNS, TABLES, AtomicStore, Memory
from .topics import Topic, compact_topics, topic_views


@dataclass(frozen=True)
class Domain(Topic):
    level = "L2"
    index_topics: tuple[str, ...] = ()
    findings: tuple[Pattern, ...] = ()
    changes: tuple[Memory, ...] = ()

    @property
    def patterns(self) -> tuple[Pattern, ...]:
        return tuple(
            p for p in self.findings if all(m in self.members for m in p.evidence)
        )

    def _overview(
        self, members: list[Memory], expand_index: bool
    ) -> list[tuple[str, tuple[Memory, ...]]]:
        # Never present a conclusion when context limits dropped some of its evidence.
        summaries = []
        covered = set()
        for pattern in self.patterns:
            if (
                not all(m in members for m in pattern.evidence)
                or pattern.sources[0] in covered
            ):
                continue
            text = f"共同记录 · {'、'.join(pattern.subjects)} · {pattern.statement}"
            if pattern.exceptions:
                text += " · 例外 " + "、".join(
                    f"{o.subject} {o.statement}" for o in pattern.exceptions
                )
            summaries.append((text, pattern.evidence))
            covered.update(pattern.evidence)
        for m in self.changes:
            if m in members:
                detail = m.content if m not in covered else " / ".join(m.aliases[:2])
                summaries.append(
                    (f"变更 · {date.fromtimestamp(m.valid_from)} 起 · {detail}", (m,))
                )
        if (
            not summaries
            and self.index_topics
            and not expand_index
            and len(members) == self.count
        ):
            return [
                (
                    "同一主题的记录，详见 L1 · " + " / ".join(self.index_topics),
                    self.members,
                )
            ]
        return summaries


def domains(
    store: AtomicStore,
    label: str | None = None,
    *,
    query: str | None = None,
    limit: int | None = 20,
) -> list[Domain]:
    """Read original L0 versions directly so overlapping L1 labels do not add votes."""
    return domain_views(store, label=label, query=query, limit=limit)


def _claims(spans: tuple[Evidence, ...]) -> dict[tuple[str, int, str], Claim]:
    # Only an exact approved statement can be abstracted directly. Do not
    # combine a label from one restatement with a value from another.
    return {(e.memory_id, e.version, e.quote): e.claim for e in spans if e.claim}


def domain_views(
    store: AtomicStore,
    *,
    label: str | None = None,
    query: str | None = None,
    limit: int | None = None,
    spans: tuple[Evidence, ...] | None = None,
    atoms: tuple[Memory, ...] | None = None,
) -> list[Domain]:
    known = _claims(spans) if spans is not None else None
    # A full snapshot has already materialized these versions in this transaction.
    indexed = {m.rowid: m for m in atoms} if atoms is not None else None
    columns = "v.id" if indexed is not None else COLUMNS
    where, params = store.view().predicate()
    label = normalize(label) if label is not None else None
    rows = store.db.execute(
        f"""SELECT {columns}, s.turn_id,
           v.version>1 AND EXISTS(SELECT 1 FROM memory_versions prev
             WHERE prev.memory_id=v.memory_id AND prev.closed_by='superseded'
             AND prev.valid_until=v.valid_from AND prev.valid_from<prev.valid_until)
           FROM {TABLES}
        JOIN memory_sources s ON s.version_id=v.id
        WHERE {where} AND v.domain!='' AND (? IS NULL OR v.domain=?)
        AND (? IS NULL OR (length(v.domain)>=2 AND instr(?,v.domain)>0))
        ORDER BY m.workspace DESC, length(v.domain) DESC, v.domain, v.id DESC, s.turn_id""",
        (*params, label, label, query, query),
    )
    result = []
    records = (
        (
            indexed[row[0]] if indexed is not None else store.memory(row[:-2]),
            row[-2],
            row[-1],
        )
        for row in rows
    )
    for (scope, name), group in groupby(
        records, lambda r: (r[0].workspace, r[0].domain)
    ):
        records_in_domain = list(group)
        changed = {m.rowid for m, _, has_previous in records_in_domain if has_previous}
        evidence = [(m, turn) for m, turn, _ in records_in_domain]
        # Restrict L1 to this domain before borrowing its representatives.
        # Cross-domain aliases cannot import otherwise unrelated sources.
        subjects = compact_topics(topic_views(m for m, _ in evidence))
        heads = {t.members[0].rowid for t in subjects}
        if heads:
            # A new L0 record need not wait for a second record to form a topic.
            heads.add(evidence[0][0].rowid)
            evidence.sort(key=lambda row: row[0].rowid not in heads)
        full = independent(evidence, limit=len(evidence))
        if heads:
            full = tuple(sorted(full, key=lambda m: m.rowid not in heads))
        members = full[:8]
        if len(members) >= 2:
            fields = (
                known if known is not None else _claims(approved_spans(store, full))
            )
            findings = common_patterns(
                o
                for m in full
                if (o := observation(m, fields.get((m.id, m.version, m.content))))
            )
            area = Domain(
                name,
                scope,
                len(full),
                members,
                findings=findings,
                changes=tuple(m for m in full if m.rowid in changed),
            )
            if len(subjects) == 1 and subjects[0].count == len(members):
                topic = subjects[0]
                if (
                    set(topic.members) == set(members)
                    and all(m in members for m, _ in evidence)
                    and not area.patterns
                ):
                    area = replace(area, index_topics=(topic.label, *topic.aliases))
            result.append(area)
            if len(result) == limit:
                break

    # A topic may also include records outside the requested domain. Check
    # all proposed links together, under the same workspace and time predicate.
    labels = {tag for area in result for tag in area.index_topics}
    if not labels:
        return result
    shared = set(
        store.db.execute(
            f"""SELECT m.workspace,a.alias FROM {TABLES}
            JOIN memory_aliases a ON a.version_id=v.id
            WHERE {where} AND a.alias IN (SELECT value FROM json_each(?))
            GROUP BY m.workspace,a.alias HAVING min(v.domain) != max(v.domain)""",
            (*params, json.dumps(sorted(labels))),
        )
    )
    return [
        replace(area, index_topics=())
        if any((area.workspace, t) in shared for t in area.index_topics)
        else area
        for area in result
    ]


def describe_domains(
    items: list[Domain],
    *,
    lifecycle: bool = True,
    config: RetrievalConfig = DEFAULT_POLICY.retrieval,
    show_ids: bool = True,
    expand_index: bool = False,
) -> str:
    return (
        "\n\n".join(
            item.describe(
                lifecycle=lifecycle,
                config=config,
                show_ids=show_ids,
                expand_index=expand_index,
            )
            for item in items
        )
        or "暂无匹配领域。需要至少两条来自不同轮次、内容不同的同领域记忆。"
    )
