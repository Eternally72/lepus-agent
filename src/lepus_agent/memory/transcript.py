"""User-initiated full-text search. The model has no access to this API."""

import sqlite3
from dataclasses import dataclass, field

from lepus_agent.learning.sources import UserSource, sensitive
from lepus_agent.shared.lexical import normalize, query_terms, terms

from .privacy import declined
from .search_terms import history_tokens, match


def available(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_summary_inputs'"
        ).fetchone()
        is not None
    )


def _answer(text: str | None) -> str:
    return text if isinstance(text, str) and not sensitive(text) else ""


def register(
    db: sqlite3.Connection,
    source: UserSource,
    stated_at: float,
    *,
    searchable: bool,
    include_answer: bool,
) -> None:
    """Record consent at commit time. Only the two attributed endpoints are indexed."""
    row = db.execute(
        """SELECT id,json_extract(messages,'$[#-1].content') FROM turns
        WHERE workspace=? AND session_id=? AND turn_id=?
        AND json_extract(messages,'$[#-1].role')='assistant'""",
        (source.workspace, source.session_id, source.turn_id),
    ).fetchone()
    if not row:
        raise ValueError("会话缺少完整回答")
    key, answer = row
    include_answer = include_answer and bool(_answer(answer))
    db.execute(
        """INSERT INTO memory_summary_inputs
           (id,turn_id,workspace,session_id,stated_at,searchable,include_answer) VALUES(?,?,?,?,?,?,?)""",
        (
            key,
            source.turn_id,
            source.workspace,
            source.session_id,
            stated_at,
            searchable,
            include_answer,
        ),
    )
    if searchable:
        db.execute(
            "INSERT INTO memory_history_fts(rowid,question,answer) VALUES(?,?,?)",
            (
                key,
                history_tokens(source.text),
                history_tokens(answer if include_answer else ""),
            ),
        )


@dataclass(frozen=True)
class Passage:
    turn_id: str
    number: int
    stated_at: float
    user: str = field(repr=False)
    assistant: str = field(repr=False)


@dataclass(frozen=True)
class HistoryHit:
    session_id: str
    match: Passage
    previous: Passage | None = None
    following: Passage | None = None


def _passage(
    db: sqlite3.Connection, workspace: str, session: str, key: int
) -> Passage | None:
    row = db.execute(
        """SELECT t.turn_id,a.stated_at,CASE WHEN a.include_answer THEN json_extract(t.messages,'$[#-1].content') END,
            (SELECT count(*) FROM turns p WHERE p.workspace=t.workspace
             AND p.session_id=t.session_id AND p.id<=t.id)
           FROM turns t JOIN memory_summary_inputs a ON t.id=a.id AND t.turn_id=a.turn_id
           WHERE t.id=? AND t.workspace=? AND t.session_id=? AND a.searchable=1
           AND json_extract(t.messages,'$[#-1].role')='assistant'""",
        (key, workspace, session),
    ).fetchone()
    if not row:
        return None
    source = UserSource.load(db, workspace, row[0], session_id=session)
    if not source or declined(source.text):
        return None
    return Passage(row[0], row[3], row[1], source.text, _answer(row[2]))


def search(
    db: sqlite3.Connection, workspace: str, query: str, *, limit: int
) -> tuple[HistoryHit, ...]:
    """Run in one read snapshot. Never jump over excluded turns to find neighbors."""
    if not (pattern := match(query, literal=True)):
        return ()
    rows = db.execute(
        """SELECT a.id,a.session_id FROM memory_history_fts
           JOIN memory_summary_inputs a ON a.id=memory_history_fts.rowid
           WHERE memory_history_fts MATCH ? AND a.workspace=? AND a.searchable=1
           ORDER BY bm25(memory_history_fts, 3.0, 1.0),a.id DESC LIMIT ?""",
        (pattern, workspace, limit),
    )
    hits = []
    for key, sid in rows:
        current = _passage(db, workspace, sid, key)
        if not current:
            continue
        neighbors = db.execute(
            """SELECT max(id) FROM turns WHERE workspace=? AND session_id=? AND id<?
               UNION ALL
               SELECT min(id) FROM turns WHERE workspace=? AND session_id=? AND id>?""",
            (workspace, sid, key, workspace, sid, key),
        )
        previous, following = (
            _passage(db, workspace, sid, n) if n is not None else None
            for (n,) in neighbors
        )
        hits.append(HistoryHit(sid, current, previous, following))
    return tuple(hits)


def excerpt(text: str, query: str, size: int = 180) -> str:
    """Keep a matching token in view when it occurs late in a long turn."""
    flat = "".join(c for c in " ".join(text.split()) if c.isprintable())
    if len(flat) <= size:
        return flat
    folded = normalize(flat)
    keys = query_terms(query) or terms(query)[:64]
    at = min((i for word in keys if (i := folded.find(word)) >= 0), default=0)
    start = min(len(flat) - size, max(at - size // 3, 0))
    return (
        ("…" if start else "")
        + flat[start : start + size]
        + ("…" if start + size < len(flat) else "")
    )
