"""L1 is a read-time view of active, approved atoms with a shared topic label."""

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, replace
from itertools import islice
from typing import ClassVar

from lepus_agent.shared.lexical import normalize

from .lifecycle import assess
from .patterns import Observation, observation
from .policy import DEFAULT_POLICY, RetrievalConfig
from .store import COLUMNS, TABLES, AtomicStore, Memory
from .temporal import time_label

_LABELS = {
    "decision": "决策",
    "constraint": "约束",
    "plan": "计划",
    "experience": "经验",
    "preference": "偏好",
    "event": "事件",
    "fact": "事实",
}


@dataclass(frozen=True)
class Topic:
    level: ClassVar[str] = "L1"
    label: str
    workspace: str
    count: int
    members: tuple[Memory, ...]
    aliases: tuple[str, ...] = ()

    @property
    def observations(self) -> tuple[Observation, ...]:
        return tuple(o for item in self.members if (o := observation(item)))

    @property
    def revision(self) -> str:
        versions = " ".join(f"{m.id}/{m.version}" for m in self.members)
        return hashlib.sha256(
            f"{self.label} {self.count} {versions}".encode()
        ).hexdigest()[:12]

    def _overview(
        self, members: list[Memory], expand_index: bool
    ) -> list[tuple[str, tuple[Memory, ...]]]:
        return []

    def describe(
        self,
        *,
        exclude: tuple[str, ...] = (),
        limit: int = 8,
        lifecycle: bool = True,
        config: RetrievalConfig = DEFAULT_POLICY.retrieval,
        show_ids: bool = True,
        expand_index: bool = False,
        statements: dict[tuple[str, int], float] | None = None,
    ) -> str:
        groups: dict[str, list[str]] = {}
        members = [m for m in self.members if m.id not in exclude][:limit]
        if not members:
            return ""

        def citation(item: Memory) -> str:
            warning = assess(item, config=config).warning if lifecycle else ""
            return f" [{item.id} v{item.version}{warning}]" if show_ids else warning

        overview = self._overview(members, expand_index)
        covered = {item.rowid for _, sources in overview for item in sources}
        for item in members:
            if item.rowid in covered:
                continue
            text = " ".join(item.content.split())
            # Only the interactive overview may abbreviate an approved quote.
            # Model context is budgeted in whole references by core.context.
            if not expand_index and len(text) > 110:
                text = text[:109] + "…"
            stated = statements.get((item.id, item.version)) if statements else None
            if dates := time_label(item.kind, item.occurred_at, stated):
                text = f"{dates} · {text}"
            if self.level == "L2" and item.aliases:
                text = f"「{' / '.join(item.aliases[:2])}」{text}"
            groups.setdefault(item.kind, []).append(text + citation(item))
        scope = "项目" if self.workspace else "全局"
        amount = (
            f"{len(members)} 条摘录"
            if self.level == "L2"
            else f"{len(members)}/{self.count} 条"
        )
        revision = f" · {self.revision}" if show_ids else ""
        title = " / ".join((self.label, *self.aliases))
        lines = [f"{self.level} · {title} · {scope} · {amount}{revision}"]
        for summary, sources in overview:
            lines.append(summary + "".join(map(citation, sources)))
        for kind, label in _LABELS.items():
            if kind in groups:
                lines.append(f"{label} · " + " / ".join(groups[kind]))
        return "\n".join(lines)


def topic_views(
    items: Iterable[Memory],
    label: str | None = None,
) -> list[Topic]:
    """Project newest-first L0 records into L1 without counting a statement twice."""
    groups: dict[tuple[str, str], dict[str, Memory]] = {}
    for item in items:
        for name in item.aliases:
            if label is None or name == label:
                groups.setdefault((item.workspace, name), {}).setdefault(
                    item.content, item
                )
    return [
        Topic(name, scope, len(group), tuple(islice(group.values(), 8)))
        for (scope, name), group in groups.items()
        if len(group) >= 2
    ]


def compact_topics(items: Iterable[Topic]) -> list[Topic]:
    """Fold identical, fully visible source sets only in inspection and display."""
    result: list[Topic] = []
    positions: dict[tuple[str, frozenset[int]], int] = {}
    for item in items:
        if item.count == len(item.members):
            key = item.workspace, frozenset(m.rowid for m in item.members)
            if key in positions:
                pos = positions[key]
                first = result[pos]
                result[pos] = replace(
                    first, aliases=(*first.aliases, item.label, *item.aliases)
                )
                continue
            positions[key] = len(result)
        result.append(item)
    return result


def topics(
    store: AtomicStore, label: str | None = None, *, limit: int | None = 20
) -> list[Topic]:
    """Never merge project evidence into a global topic, even for identical labels."""
    where, params = store.view().predicate()
    if label is not None:
        label = normalize(label)
        where += " AND v.id IN (SELECT version_id FROM memory_aliases WHERE alias=?)"
        params = (*params, label)
    else:
        where += " AND v.aliases!='[]'"
    rows = store.db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES} WHERE {where}
            ORDER BY m.workspace DESC,v.id DESC""",
        params,
    )
    return topic_views((store.memory(row) for row in rows), label)[:limit]


def describe_topics(
    items: list[Topic],
    *,
    lifecycle: bool = True,
    config: RetrievalConfig = DEFAULT_POLICY.retrieval,
    show_ids: bool = True,
) -> str:
    return (
        "\n\n".join(
            item.describe(lifecycle=lifecycle, config=config, show_ids=show_ids)
            for item in compact_topics(items)
        )
        or "暂无匹配主题。至少需要两条内容不同、共享主题标签的有效记忆。"
    )
