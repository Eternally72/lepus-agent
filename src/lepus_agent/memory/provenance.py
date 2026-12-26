"""Versioned, approved spans in user turns. Do not duplicate the transcript."""

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from lepus_agent.learning.sources import UserSource, locate_quote

from .store import AtomicStore, Memory

ROLES = ("context", "fact", "plan", "hypothesis", "preference", "result", "correction")
_CONDITIONAL = re.compile(
    r"^(?:如果|假如|假设|倘若|if\b)[^。！？!?]*(?:可能|也许|或许|might|maybe)[^。！？!?]*[。.!！?？]?$",
    re.IGNORECASE,
)


def evidence_role(text: str, proposed: object) -> str:
    """A model label cannot turn a purely conditional statement into a fact."""
    if _CONDITIONAL.fullmatch(text.strip()):
        return "hypothesis"
    return proposed if proposed in ROLES else "context"


@dataclass(frozen=True)
class Supplement:
    anchor: Memory
    item: Memory
    quote: str
    kind: str = "adjacent"
    label: str = "同一会话相邻发言，需核实是否指同一对象"


@dataclass(frozen=True)
class Evidence:
    memory_id: str
    version: int
    turn_id: str
    session_id: str
    stated_at: float
    quote: str = field(repr=False)
    previous_turn: str | None = field(default=None, repr=False, compare=False)
    role: str = "context"


def bind_span(
    store: AtomicStore,
    item: Memory,
    source: UserSource,
    quote: str,
    stated_at: float,
    *,
    offset: int = 0,
    role: str = "context",
) -> None:
    start, stop = locate_quote(source.text[offset:], quote)
    start += offset
    stop += offset
    store.db.execute(
        """INSERT OR IGNORE INTO memory_spans
        (version_id,turn_id,start,stop,digest,stated_at,role) VALUES(?,?,?,?,?,?,?)""",
        (
            item.rowid,
            source.turn_id,
            start,
            stop,
            hashlib.sha256(quote.encode()).hexdigest(),
            stated_at,
            role,
        ),
    )


def statement_times(
    store: AtomicStore, items: Iterable[Memory]
) -> dict[tuple[str, int], float]:
    """Get the first statement time per version without loading conversation text."""
    ids = {m.rowid for m in items if m.workspace == store.workspace}
    if (
        not ids
        or not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_spans'"
        ).fetchone()
    ):
        return {}
    where, params = store.view().predicate()
    rows = store.db.execute(
        f"""SELECT m.id,v.version,min(s.stated_at)
            FROM memory_spans s JOIN memory_versions v ON v.id=s.version_id
            JOIN memories m ON m.id=v.memory_id JOIN turns t ON t.turn_id=s.turn_id
            WHERE {where} AND t.workspace=? AND t.workspace=m.workspace
              AND s.version_id IN (SELECT value FROM json_each(?))
              AND NOT EXISTS(SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)
            GROUP BY v.id""",
        (*params, store.workspace, json.dumps(sorted(ids))),
    )
    return {(key, version): when for key, version, when in rows}


def approved_spans(store: AtomicStore, items: Iterable[Memory]) -> tuple[Evidence, ...]:
    """Only active versions from this workspace can supply their cited span."""
    ids = [m.rowid for m in items if m.workspace == store.workspace]
    if (
        not ids
        or not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_spans'"
        ).fetchone()
    ):
        return ()
    where, params = store.view().predicate()
    # A read-only viewer may open a profile before its first migration.
    role = (
        "s.role"
        if any(
            r[1] == "role" for r in store.db.execute("PRAGMA table_info(memory_spans)")
        )
        else "'context'"
    )
    rows = store.db.execute(
        f"""SELECT m.id,v.version,s.turn_id,t.session_id,s.stated_at,
           substr(json_extract(t.messages,'$[0].content'),s.start+1,s.stop-s.start),s.digest,
           (SELECT p.turn_id FROM turns p WHERE p.session_id=t.session_id AND p.workspace=t.workspace
            AND p.id<t.id ORDER BY p.id DESC LIMIT 1),{role}
        FROM memory_spans s JOIN memory_versions v ON v.id=s.version_id
        JOIN memories m ON m.id=v.memory_id JOIN turns t ON t.turn_id=s.turn_id
        WHERE {where} AND t.workspace=? AND t.workspace=m.workspace
          AND json_extract(t.messages,'$[0].role')='user'
          AND s.version_id IN (SELECT value FROM json_each(?))
          AND NOT EXISTS(SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)
        ORDER BY s.stated_at,t.id,s.start,v.id""",
        (*params, store.workspace, json.dumps(ids)),
    )
    return tuple(
        Evidence(*row[:6], row[7], row[8])
        for row in rows
        if row[5] and hashlib.sha256(row[5].encode()).hexdigest() == row[6]
    )
