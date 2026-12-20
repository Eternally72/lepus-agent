"""L1 is a read-time view of active, approved atoms with a shared topic label."""

import hashlib
from dataclasses import dataclass
from typing import ClassVar

from lepus_agent.shared.lexical import normalize
from lepus_agent.storage.transaction import new_transaction

from .lifecycle import assess
from .policy import DEFAULT_POLICY, RetrievalConfig
from .store import COLUMNS, TABLES, AtomicStore, Memory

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

    @property
    def revision(self) -> str:
        versions = " ".join(f"{m.id}/{m.version}" for m in self.members)
        return hashlib.sha256(
            f"{self.label} {self.count} {versions}".encode()
        ).hexdigest()[:12]

    def describe(
        self,
        *,
        exclude: tuple[str, ...] = (),
        limit: int = 8,
        lifecycle: bool = True,
        config: RetrievalConfig = DEFAULT_POLICY.retrieval,
        show_ids: bool = True,
    ) -> str:
        groups: dict[str, list[str]] = {}
        members = [m for m in self.members if m.id not in exclude][:limit]
        if not members:
            return ""
        for item in members:
            text = " ".join(item.content.split())
            if len(text) > 110:
                text = text[:109] + "…"
            if self.level == "L2" and item.aliases:
                text = f"「{' / '.join(item.aliases[:2])}」{text}"
            warning = assess(item, config=config).warning if lifecycle else ""
            suffix = f" [{item.id} v{item.version}{warning}]" if show_ids else warning
            groups.setdefault(item.kind, []).append(text + suffix)
        scope = "项目" if self.workspace else "全局"
        amount = (
            f"{len(members)} 条摘录"
            if self.level == "L2"
            else f"{len(members)}/{self.count} 条"
        )
        revision = f" · {self.revision}" if show_ids else ""
        lines = [f"{self.level} · {self.label} · {scope} · {amount}{revision}"]
        for kind, label in _LABELS.items():
            if kind in groups:
                lines.append(f"{label} · " + " / ".join(groups[kind]))
        return "\n".join(lines)


def topics(
    store: AtomicStore, label: str | None = None, *, limit: int = 20
) -> list[Topic]:
    """Never merge project evidence into a global topic, even for identical labels."""
    if label is not None:
        label = normalize(label)
    db = store.db
    where, params = store.view().predicate()
    tables = f"{TABLES} JOIN memory_aliases a ON a.version_id=v.id"
    result = []
    with new_transaction(db, write=False):
        groups = db.execute(
            f"""SELECT a.alias,m.workspace,count(DISTINCT v.content)
            FROM {tables} WHERE {where} AND (? IS NULL OR a.alias=?)
            GROUP BY a.alias,m.workspace HAVING count(DISTINCT v.content)>=2
            ORDER BY m.workspace DESC,max(v.id) DESC,a.alias LIMIT ?""",
            (*params, label, label, limit),
        ).fetchall()
        for name, scope, count in groups:
            # Pick the most recent version of each distinct statement. A
            # repeated observation is not independent evidence.
            rows = db.execute(
                f"""SELECT {COLUMNS} FROM {TABLES} WHERE v.id IN (
                  SELECT max(v.id) FROM {tables} WHERE {where} AND a.alias=? AND m.workspace=?
                  GROUP BY v.content ORDER BY max(v.id) DESC LIMIT 8
                ) ORDER BY v.id DESC""",
                (*params, name, scope),
            )
            result.append(
                Topic(name, scope, count, tuple(store.memory(row) for row in rows))
            )
    return result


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
            for item in items
        )
        or "暂无匹配主题。至少需要两条内容不同、共享主题标签的有效记忆。"
    )
