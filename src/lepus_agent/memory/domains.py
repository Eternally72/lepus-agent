"""L2 groups active, independently sourced statements across topic labels."""

from dataclasses import dataclass
from itertools import groupby

from lepus_agent.shared.lexical import normalize

from .evidence import independent
from .policy import DEFAULT_POLICY, RetrievalConfig
from .store import COLUMNS, TABLES, AtomicStore
from .topics import Topic


@dataclass(frozen=True)
class Domain(Topic):
    level = "L2"


def domains(
    store: AtomicStore,
    label: str | None = None,
    *,
    query: str | None = None,
    limit: int = 20,
) -> list[Domain]:
    """Read original L0 versions directly so overlapping L1 labels do not add votes."""
    where, params = store.view().predicate()
    label = normalize(label) if label is not None else None
    rows = store.db.execute(
        f"""SELECT {COLUMNS}, s.turn_id FROM {TABLES}
        JOIN memory_sources s ON s.version_id=v.id
        WHERE {where} AND v.domain!='' AND (? IS NULL OR v.domain=?)
        AND (? IS NULL OR (length(v.domain)>=2 AND instr(?,v.domain)>0))
        ORDER BY m.workspace DESC, length(v.domain) DESC, v.domain, v.id DESC, s.turn_id""",
        (*params, label, label, query, query),
    )
    result = []
    records = ((store.memory(row[:-1]), row[-1]) for row in rows)
    for (scope, name), group in groupby(
        records, lambda r: (r[0].workspace, r[0].domain)
    ):
        members = independent(group, limit=8)
        if len(members) >= 2:
            result.append(Domain(name, scope, len(members), members))
            if len(result) == limit:
                break
    return result


def describe_domains(
    items: list[Domain],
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
        or "暂无匹配领域。需要至少两条来自不同轮次、内容不同的同领域记忆。"
    )
