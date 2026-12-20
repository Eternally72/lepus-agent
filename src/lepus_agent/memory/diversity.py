"""Spread lexical evidence across its originating sessions without dropping facts."""

import json
from collections import Counter, defaultdict
from collections.abc import Mapping

from .store import AtomicStore


def session_order(
    store: AtomicStore,
    versions: list[int],
    *,
    source_sessions: Mapping[str, str] | None,
    max_per_session: int,
    keep_top: int,
    limit: int,
    stats: dict | None,
) -> list[int]:
    """Rank one item per source first, then refill in original relevance order."""
    sources = defaultdict(set)
    rows = store.db.execute(
        """SELECT s.version_id, s.turn_id, t.session_id
           FROM memory_sources s LEFT JOIN turns t
             ON t.turn_id=s.turn_id AND t.workspace=?
           WHERE s.version_id IN (SELECT value FROM json_each(?))""",
        (store.workspace, json.dumps(versions)),
    )
    for version, turn, session in rows:
        if session is not None:
            group = ("session", session)
        elif source_sessions is not None and turn in source_sessions:
            group = ("external", source_sessions[turn])
        else:
            group = ("turn", turn)
        sources[version].add(group)

    frequency = Counter(key for choices in sources.values() for key in choices)
    counts = Counter()
    assigned = {}
    tier = {}
    for version in versions:
        # Count a merged version once. Prefer its rarer source on ties so
        # a later record with only the common source can still be selected.
        choices = sources[version]
        group = min(
            choices,
            key=lambda key: (counts[key], frequency[key], key),
            default=("unknown", version),
        )
        assigned[version] = group
        tier[version] = min(counts[group], max_per_session)
        counts[group] += 1
    # Protected hits still count towards each session's share.
    ordered = versions[:keep_top] + sorted(versions[keep_top:], key=tier.get)
    if stats is not None:
        stats.update(
            groups_before=len({assigned[v] for v in versions[:limit]}),
            groups_after=len({assigned[v] for v in ordered[:limit]}),
            changed=ordered != versions,
        )
    return ordered
