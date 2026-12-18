"""Versioned memory references carried by the raw conversation window."""

import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path

type Citation = tuple[str | None, int | None]
type Source = tuple[str | None, int | None, str]


@dataclass(frozen=True)
class ReplaySources:
    """Depth 1 is the newest turn. Never send this snapshot to the model."""

    rows: tuple[tuple[int, str | None, int | None, str], ...] = field(
        default=(), repr=False
    )

    def inputs(self, count: int) -> list[Source]:
        sources = (
            (key, version, text)
            for depth, key, version, text in self.rows
            if depth <= count
        )
        return list(dict.fromkeys(sources))


def capture_replay(
    db: sqlite3.Connection, session_id: str, workspace: Path | None, limit: int
) -> ReplaySources:
    """Count unscoped legacy turns for budget alignment, never as project evidence."""
    if workspace is None or limit <= 0:
        return ReplaySources()
    rows = db.execute(
        """WITH recent AS (
             SELECT turn_id,row_number() OVER (ORDER BY id DESC) AS depth
             FROM turns WHERE session_id=? AND (workspace=? OR workspace IS NULL)
             ORDER BY id DESC LIMIT ?
           ), inputs AS (
             SELECT depth,turn_id,version_id FROM recent JOIN skill_memory_inputs USING(turn_id)
             UNION SELECT depth,turn_id,version_id FROM recent JOIN memory_sources USING(turn_id)
             UNION SELECT depth,turn_id,NULL FROM recent JOIN memory_forgotten USING(turn_id)
           )
           SELECT i.depth,v.memory_id,v.version,
                  coalesce(v.content,json_extract(t.messages,'$[#-1].content'))
           FROM inputs i JOIN turns t USING(turn_id)
           LEFT JOIN memory_versions v ON v.id=i.version_id
           WHERE t.workspace=?""",
        (session_id, str(workspace), limit, str(workspace)),
    )
    return ReplaySources(tuple(rows))


def cited_versions(
    *texts: str, retrieved: Iterable[Source], replay: Iterable[Source]
) -> list[Citation]:
    """Only explicit version IDs or complete quotes establish a dependency."""
    refs = {ref for text in texts for ref in re.findall(r"[a-f0-9]{32} v[0-9]+", text)}
    matches: dict[Citation, None] = {}
    for key, version, content in chain(retrieved, replay):
        quoted = bool(content) and len(content) >= 8 and any(content in t for t in texts)
        if key is None or version is None:
            # Only the prior final answer remains after a previous erasure.
            if quoted:
                matches[None, None] = None
        elif quoted or content in texts or f"{key} v{version}" in refs:
            matches[key, version] = None
    return list(matches)


def bind_citations(
    db: sqlite3.Connection, turn_id: str, citations: Sequence[Citation]
) -> None:
    """Resolve stable IDs at commit. A deleted version leaves a NULL barrier."""
    if citations:
        db.executemany(
            """INSERT INTO skill_memory_inputs(turn_id,version_id)
               VALUES(?,(SELECT id FROM memory_versions WHERE memory_id=? AND version=?))""",
            ((turn_id, key, version) for key, version in dict.fromkeys(citations)),
        )
