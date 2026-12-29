"""Resolve eligible sources from the stored conversation and its forget records."""

import json
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field

_SENSITIVE = re.compile(
    r"(?i)(?:api[_ -]?key|password|secret|token|密钥|密码|口令|令牌)\s*[:=：是]|"
    r"-----BEGIN .*PRIVATE KEY|Bearer\s+\S+|sk-[a-zA-Z0-9_-]{12,}"
)


def sensitive(text: str) -> bool:
    return bool(_SENSITIVE.search(text))


def summary_turns(
    db: sqlite3.Connection, workspace: str, session_id: str, after: int, through: int
) -> Iterator[tuple[int, str, str | None]]:
    """Only completed, attributed turns may enter a summary after a rebuild."""
    return db.execute(
        """SELECT t.id, json_extract(messages,'$[0].content'),
            json_extract(messages,'$[#-1].content') FROM turns t
        WHERE workspace=? AND session_id=? AND id>? AND id<=?
        AND json_extract(messages,'$[0].role')='user'
        AND json_extract(messages,'$[#-1].role')='assistant'
        AND NOT EXISTS (SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)
        ORDER BY t.id""",
        (workspace, session_id, after, through),
    )


@dataclass(frozen=True)
class UserSource:
    workspace: str
    session_id: str
    turn_id: str
    text: str = field(repr=False)
    original: str | None = field(default=None, repr=False)
    offset: int = 0

    @classmethod
    def load(
        cls,
        db: sqlite3.Connection,
        workspace: str,
        turn_id: str,
        *,
        session_id: str | None = None,
    ) -> UserSource | None:
        row = db.execute(
            """SELECT session_id,json_extract(messages,'$[0].content')
               FROM turns t WHERE t.workspace=? AND t.turn_id=?
                 AND (? IS NULL OR session_id=?) AND json_extract(messages,'$[0].role')='user'
                 AND NOT EXISTS(SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)""",
            (workspace, turn_id, session_id, session_id),
        ).fetchone()
        if not row or not isinstance(row[1], str) or not row[1] or sensitive(row[1]):
            return None
        return cls(workspace, row[0], turn_id, row[1])

    def current(self, db: sqlite3.Connection) -> bool:
        current = UserSource.load(
            db, self.workspace, self.turn_id, session_id=self.session_id
        )
        return (
            current is not None
            and current.text == (self.original or self.text)
            and (current.text[self.offset : self.offset + len(self.text)] == self.text)
        )


def locate_quote(prompt: str, quote: str, *, unique: bool = False) -> tuple[int, int]:
    """Anchor a verbatim excerpt. Narrowing to offsets requires one unique occurrence."""
    start = prompt.find(quote)
    if (
        not quote
        or start < 0
        or sensitive(quote)
        or (unique and start != prompt.rfind(quote))
    ):
        raise ValueError("引用无法对应有效的用户原话")
    return start, start + len(quote)


def source_locations(
    db: sqlite3.Connection, workspace: str, turn_ids: list[str]
) -> dict[str, str]:
    """Return only the session and its project-local turn ordinal, never its messages."""
    if not turn_ids:
        return {}
    rows = db.execute(
        """SELECT t.turn_id,t.session_id,(
               SELECT count(*) FROM turns p WHERE p.workspace=t.workspace
                 AND p.session_id=t.session_id AND p.id<=t.id)
           FROM turns t WHERE t.workspace=? AND t.turn_id IN (SELECT value FROM json_each(?))
           AND NOT EXISTS(SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)""",
        (workspace, json.dumps(turn_ids)),
    )
    return {
        turn: f"{' '.join(session.split())[:80]} · 第 {number} 轮"
        for turn, session, number in rows
    }
