"""A project index over one published paragraph per session.

Reading this module never resolves a turn or searches the conversation archive.
A plan pins the small set of revisions visible when a question was asked.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from lepus_agent.shared.references import MemoryReference
from lepus_agent.storage.transaction import write_transaction

from .search_terms import match

INDEX_LIMIT = 8
PREFERENCE_LIMIT = 3
SUMMARY_LIMIT = 3


@dataclass(frozen=True)
class SessionSummary:
    id: int
    session_id: str
    stated_at: float
    title: str = field(repr=False)
    summary: str = field(repr=False)
    takeaway: str = field(repr=False)

    @property
    def heading(self) -> str:
        date = datetime.fromtimestamp(self.stated_at).date()
        return f"#{self.id} · {date} · {self.title}"

    def render(self) -> str:
        return f"{self.heading}\n{self.summary}"


def outline(items: tuple[SessionSummary, ...], *, profiles: bool = True) -> str:
    """Render the short Markdown index from live revisions, never a stale copy."""
    if not items:
        return ""
    lines = ["## 当前项目的长期索引"]
    for item in items:
        detail = f" — {item.takeaway}" if profiles and item.takeaway else ""
        lines.append(f"- {item.heading}{detail}")
    return "\n".join(lines)


_COLUMNS = "d.id,d.session_id,d.stated_at,d.title,d.summary,d.takeaway"


def current(db: sqlite3.Connection, workspace: str, sid: str) -> SessionSummary | None:
    row = db.execute(
        f"SELECT {_COLUMNS} FROM memory_digests d WHERE d.workspace=? AND d.session_id=?",
        (workspace, sid),
    ).fetchone()
    return SessionSummary(*row) if row else None


def recent(
    db: sqlite3.Connection, workspace: str, *, limit: int = INDEX_LIMIT
) -> tuple[SessionSummary, ...]:
    return tuple(
        SessionSummary(*row)
        for row in db.execute(
            f"""SELECT {_COLUMNS} FROM memory_digests d
            WHERE d.workspace=? ORDER BY d.stated_at DESC,d.id DESC LIMIT ?""",
            (workspace, limit),
        )
    )


def headings(
    db: sqlite3.Connection,
    workspace: str,
    *,
    profiles: bool,
    exclude: str | None = None,
) -> tuple[SessionSummary, ...]:
    """Reserve part of the short index for durable preferences, then fill by date."""
    result = {}
    for condition, limit in (
        ("AND takeaway<>''", PREFERENCE_LIMIT if profiles else 0),
        ("", INDEX_LIMIT),
    ):
        if not limit:
            continue
        rows = db.execute(
            f"""SELECT id,session_id,stated_at,title,'',takeaway
                FROM memory_digests WHERE workspace=? {condition}
                AND (? IS NULL OR session_id<>?)
                ORDER BY stated_at DESC,id DESC LIMIT ?""",
            (workspace, exclude, exclude, limit),
        )
        for row in rows:
            result.setdefault(row[0], SessionSummary(*row))
            if len(result) == INDEX_LIMIT:
                break
    return tuple(result.values())


def related(
    db: sqlite3.Connection,
    workspace: str,
    query: str,
    *,
    limit: int,
    exclude: str | None = None,
) -> tuple[SessionSummary, ...]:
    if not 0 < len(query) <= 4000:
        return ()
    number = query.strip().removeprefix("#")
    if (
        query.startswith("#")
        and number.isascii()
        and number.isdigit()
        and len(number) <= 18
    ):
        rows = db.execute(
            f"""SELECT {_COLUMNS} FROM memory_digests d WHERE d.workspace=? AND d.id=?
                AND (? IS NULL OR d.session_id<>?)""",
            (workspace, int(number), exclude, exclude),
        )
    elif pattern := match(query):
        rows = db.execute(
            f"""SELECT {_COLUMNS} FROM memory_digests_fts
            JOIN memory_digests d ON d.id=memory_digests_fts.rowid
            WHERE memory_digests_fts MATCH ? AND d.workspace=? AND (? IS NULL OR d.session_id<>?)
            ORDER BY bm25(memory_digests_fts, 3.0, 1.0),d.stated_at DESC,d.id DESC LIMIT ?""",
            (pattern, workspace, exclude, exclude, limit),
        )
    else:
        return ()
    return tuple(SessionSummary(*row) for row in rows)


@dataclass(frozen=True)
class IndexPlan:
    headings: tuple[int, ...] = ()
    details: tuple[int, ...] = ()

    @classmethod
    def prepare(
        cls,
        db: sqlite3.Connection,
        workspace: str,
        query: str,
        session: str | None,
        limit: int,
        *,
        profiles: bool,
    ) -> IndexPlan:
        items = headings(db, workspace, profiles=profiles, exclude=session)
        found = related(
            db, workspace, query, limit=min(limit, SUMMARY_LIMIT), exclude=session
        )
        return cls(tuple(item.id for item in items), tuple(item.id for item in found))

    def references(
        self, db: sqlite3.Connection, workspace: str, *, profiles: bool
    ) -> list[MemoryReference]:
        if not self.headings and not self.details:
            return []
        rows = db.execute(
            """SELECT id,session_id,stated_at,title,
                CASE WHEN id IN (SELECT value FROM json_each(?)) THEN summary ELSE '' END,
                takeaway FROM memory_digests WHERE workspace=?
                AND id IN (SELECT value FROM json_each(?))""",
            (
                json.dumps(self.details),
                workspace,
                json.dumps(self.headings + self.details),
            ),
        )
        live = {row[0]: SessionSummary(*row) for row in rows}
        refs = []
        items = tuple(live[k] for k in self.headings if k in live)
        if items:
            refs.append(
                MemoryReference(
                    outline(items, profiles=profiles),
                    "index",
                    key="memory_summary",
                    compact=outline(items[:2], profiles=profiles),
                    background=True,
                )
            )
        for k in self.details:
            if k in live:
                refs.append(
                    MemoryReference(
                        "## 相关会话摘要 " + live[k].render(), "summary", key=str(k)
                    )
                )
        return refs


def forget(db: sqlite3.Connection, workspace: str, number: int) -> int:
    """Revoke the indexed inputs of this revision. Keep normal chat history."""
    with write_transaction(db):
        row = db.execute(
            "SELECT session_id,through_id FROM memory_digests WHERE workspace=? AND id=?",
            (workspace, number),
        ).fetchone()
        if not row:
            raise ValueError("摘要不存在或已更新，请重新查看 /memory index")
        return db.execute(
            "DELETE FROM memory_summary_inputs WHERE workspace=? AND session_id=? AND id<=?",
            (workspace, *row),
        ).rowcount
