"""Versioned memory references carried by the raw conversation window."""

import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import NamedTuple

from lepus_agent.storage.migration import schema_version

type Citation = tuple[str | None, int | None]
type Source = tuple[str | None, int | None, str]


class _ReplayRow(NamedTuple):
    depth: int
    turn_id: str
    memory_id: str | None
    version: int | None
    content: str | None
    answer: str | None


@dataclass(frozen=True)
class ReplaySources:
    """Depth 1 is the newest turn. Never send this snapshot to the model."""

    rows: tuple[_ReplayRow, ...] = field(default=(), repr=False)

    summaries: tuple[tuple[int, int, str], ...] = field(default=(), repr=False)

    def summary_quotes(self, count: int) -> list[tuple[int, str]]:
        return [(key, text) for depth, key, text in self.summaries if depth <= count]

    def inputs(self, count: int) -> list[Source]:
        sources = (
            (row.memory_id, row.version, row.content or row.answer or "")
            for row in self.rows
            if row.depth <= count
        )
        return list(dict.fromkeys(sources))

    def repeated_answers(self, count: int, *texts: str) -> list[str]:
        """Recheck a verbatim answer if its original source disappears mid-turn."""
        return sorted(
            {
                row.turn_id
                for row in self.rows
                if row.depth <= count and row.memory_id and _quoted(row.answer, texts)
            }
        )


def _quoted(content: str | None, texts: tuple[str, ...]) -> bool:
    return bool(content and len(content) >= 8 and any(content in t for t in texts))


def capture_replay(
    db: sqlite3.Connection, session_id: str, workspace: Path | None, limit: int
) -> ReplaySources:
    """Count unscoped legacy turns for budget alignment, never as project evidence."""
    if workspace is None or limit <= 0:
        return ReplaySources()
    # CROSS JOIN keeps the bounded inputs first. SQLite can then look up
    # each answer by turn_id instead of scanning the entire turns table.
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
           SELECT i.depth,i.turn_id,v.memory_id,v.version,v.content,
                  json_extract(t.messages,'$[#-1].content')
           FROM inputs i CROSS JOIN turns t ON t.turn_id=i.turn_id
           LEFT JOIN memory_versions v ON v.id=i.version_id
           WHERE t.workspace=?""",
        (session_id, str(workspace), limit, str(workspace)),
    )
    versions = tuple(_ReplayRow(*row) for row in rows)
    if schema_version(db) < 68:
        return ReplaySources(versions)
    quotes = db.execute(
        """WITH recent AS (
            SELECT turn_id,workspace,row_number() OVER (ORDER BY id DESC) AS depth,
                   json_extract(messages,'$[#-1].content') AS answer
            FROM turns WHERE session_id=? AND (workspace=? OR workspace IS NULL)
            ORDER BY id DESC LIMIT ?
        )
        SELECT r.depth,d.id,r.answer,d.summary,d.takeaway
        FROM recent r JOIN learning_summary_quotes q ON q.turn_id=r.turn_id
        JOIN memory_digests d ON d.id=q.digest_id AND d.workspace=r.workspace
        WHERE r.workspace=?""",
        (session_id, str(workspace), limit, str(workspace)),
    )
    # Carry forward only text the prior answer actually repeated.
    return ReplaySources(
        versions,
        tuple(
            (depth, key, text)
            for depth, key, answer, summary, takeaway in quotes
            for text in (summary, takeaway)
            if answer and _quoted(text, (answer,))
        ),
    )


def cited_versions(
    *texts: str, retrieved: Iterable[Source], replay: Iterable[Source]
) -> list[Citation]:
    """Only explicit version IDs or complete quotes establish a dependency."""
    refs = {ref for text in texts for ref in re.findall(r"[a-f0-9]{32} v[0-9]+", text)}
    matches: dict[Citation, None] = {}
    for key, version, content in chain(retrieved, replay):
        quoted = _quoted(content, texts)
        if key is None or version is None:
            # Only the prior final answer remains after a previous erasure.
            if quoted:
                matches[None, None] = None
        elif quoted or content in texts or f"{key} v{version}" in refs:
            matches[key, version] = None
    return list(matches)


def invalid_skill_turns(db: sqlite3.Connection) -> str:
    """The pre-V18 observation ledger only knew about explicit erasures."""
    return "skill_invalid_turns" if schema_version(db) >= 18 else "memory_forgotten"


def bind_citations(
    db: sqlite3.Connection,
    turn_id: str,
    citations: Sequence[Citation],
    repeated_turn_ids: Sequence[str] = (),
) -> None:
    """Resolve stable IDs at commit. A deleted version leaves a NULL barrier."""
    if citations:
        db.executemany(
            """INSERT INTO skill_memory_inputs(turn_id,version_id)
               VALUES(?,(SELECT id FROM memory_versions WHERE memory_id=? AND version=?))""",
            ((turn_id, key, version) for key, version in dict.fromkeys(citations)),
        )
    if repeated_turn_ids:
        db.execute(
            """INSERT INTO skill_memory_inputs(turn_id,version_id)
               SELECT :turn,NULL WHERE EXISTS (
                   SELECT 1 FROM skill_invalid_turns
                   WHERE reason='forgotten' AND turn_id IN (SELECT value FROM json_each(:ids))
               ) AND NOT EXISTS (
                   SELECT 1 FROM skill_memory_inputs WHERE turn_id=:turn AND version_id IS NULL
               )""",
            {"turn": turn_id, "ids": json.dumps(list(repeated_turn_ids))},
        )


def quoted_summaries(quotes: Iterable[tuple[int, str]], answer: str) -> tuple[int, ...]:
    """Only literal, substantial quotations are attributable to a specific revision."""
    return tuple(sorted({key for key, text in quotes if _quoted(text, (answer,))}))


def bind_summary_quotes(
    db: sqlite3.Connection, turn_id: str, revisions: Sequence[int]
) -> None:
    for revision in set(revisions):
        inserted = db.execute(
            """INSERT INTO learning_summary_quotes(turn_id,digest_id)
            SELECT ?,d.id FROM memory_digests d JOIN turns t ON t.workspace=d.workspace
            WHERE t.turn_id=? AND d.id=?""",
            (turn_id, turn_id, revision),
        )
        if not inserted.rowcount:
            # The source was changed while the model was answering.
            db.execute(
                "INSERT INTO skill_memory_inputs(turn_id,version_id) VALUES(?,NULL)",
                (turn_id,),
            )


def rejected_demonstrations(
    db: sqlite3.Connection, workspace: str
) -> set[tuple[str, str]]:
    """A retry shares the same observed task. Never infer a rating for its skill."""
    version = schema_version(db)
    if version < 73:
        return set()
    source = "learning_rejected_tasks"
    if version >= 77:
        source = "skill_observed_turns JOIN learning_held_turns USING(turn_id)"
    return set(
        db.execute(
            f"SELECT session_id,task_id FROM {source} WHERE workspace=?", (workspace,)
        )
    )
