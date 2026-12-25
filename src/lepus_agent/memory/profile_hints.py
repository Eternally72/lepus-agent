"""Find independent L0 choices without depending on upper-layer display limits."""

import json
from collections import defaultdict
from collections.abc import Iterable, Iterator

from lepus_agent.learning.sources import UserSource

from .claims import whole_statement
from .evidence import independent
from .patterns import common_patterns, observation
from .store import COLUMNS, TABLES, AtomicStore, Memory

type Pair = tuple[int, int]


def _origin(a: Memory, b: Memory) -> str:
    if a.domain and a.domain == b.domain:
        return "L2"
    if set(a.aliases).intersection(b.aliases):
        return "L1"
    return "L0"


def verify_choices(
    store: AtomicStore, confirmed: Iterable[Pair], *, discover: bool
) -> Iterator[tuple[str, str, tuple[Memory, ...]]]:
    """Recheck exact confirmations on chat. Only inspect all choices on demand."""
    pairs = list(confirmed)
    if not pairs and not discover:
        return
    where, params = store.view().predicate()
    if not discover:
        ids = sorted({v for pair in pairs for v in pair})
        where += " AND v.id IN (SELECT value FROM json_each(?))"
        params = (*params, json.dumps(ids))
    rows = store.db.execute(
        f"""SELECT {COLUMNS},s.turn_id,s.operation_id,
            EXISTS(SELECT 1 FROM turns WHERE turn_id=s.turn_id),c.session_id
            FROM {TABLES}
            JOIN memory_sources s ON s.version_id=v.id LEFT JOIN {store.card_sources} c ON c.version_id=v.id
            WHERE {where} AND v.declared=0 AND m.kind IN ('decision','preference')
            ORDER BY v.id DESC,s.turn_id""",
        params,
    )
    evidence = defaultdict(list)
    observations = {}
    for row in rows:
        item = store.memory(row[:-4])
        turn, operation, chat, sid = row[-4:]
        if turn.startswith("import-"):
            continue
        entry = observation(item)
        if not entry or not entry.personal:
            continue
        if chat or operation.startswith("review-"):
            original = UserSource.load(store.db, store.workspace, turn)
            if not original or not (
                original.text.strip() == item.content
                or whole_statement(original.text, item.content)
            ):
                continue
        observations[item.rowid] = entry
        evidence[item.rowid].append((item, "session:" + sid if sid else turn))

    for a, b in pairs:
        left, right = observations.get(a), observations.get(b)
        if (
            not left
            or not right
            or left.subject == right.subject
            or left.statement != right.statement
        ):
            continue
        sources = independent(evidence[a] + evidence[b], limit=2)
        if len(sources) == 2 and sources[0].workspace == sources[1].workspace:
            yield "", left.statement, sources
    if not discover:
        return
    scopes = defaultdict(list)
    for entry in observations.values():
        scopes[entry.source.workspace].append(entry)
    for group in scopes.values():
        for pattern in common_patterns(group):
            # Each subject contributes one representative. No quadratic pair search.
            sources = independent(
                (r for m in pattern.sources for r in evidence[m.rowid]), limit=2
            )
            if len(sources) == 2:
                yield _origin(*sources), pattern.statement, sources
