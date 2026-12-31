"""Queue authorized turns by session and commit progress with the resulting paragraph."""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from lepus_agent.learning.sources import UserSource, sensitive
from lepus_agent.storage.transaction import write_transaction

from . import transcript
from .privacy import declined
from .withdrawal import withdraw


@dataclass(frozen=True)
class Turn:
    source: UserSource
    stated_at: float
    answer: str
    excerpt: str = ""
    segment: tuple[int, int] | None = None
    resume_at: int = 0
    overlap: int = 96

    @property
    def quote(self) -> str:
        return self.excerpt or self.source.text

    def render(self, index: int) -> dict:
        detail = {}
        if self.segment:
            start, stop = self.segment
            detail = {
                "range": [start, stop],
                "before": self.source.text[max(0, start - self.overlap) : start],
                "after": self.source.text[stop : stop + self.overlap],
            }
        return {
            **detail,
            "id": index,
            "time": datetime.fromtimestamp(self.stated_at).isoformat(),
            "user": self.quote,
            "assistant": self.answer,
        }


def _fragments(source: UserSource, exclusion: str | None) -> list[UserSource]:
    """Never join two sides of an excluded instruction into a single quotation."""
    if exclusion is None:
        return [source]
    text = source.text
    try:
        digest, start, stop = json.loads(exclusion)
        if (
            type(start) is not int
            or type(stop) is not int
            or not 0 <= start < stop <= len(text)
            or hashlib.sha256(text.encode()).hexdigest() != digest
        ):
            return []
    except ValueError, TypeError, RecursionError:
        return []
    return [
        replace(source, original=text, text=part, offset=offset)
        for offset, part in ((0, text[:start]), (stop, text[stop:]))
        if part.strip()
    ]


def enqueue(
    db: sqlite3.Connection,
    workspace: str,
    turn_id: str,
    stated_at: float,
    *,
    raw_allowed: bool = False,
    quoted_answer: bool = False,
    exclusion: tuple[int, int] | None = None,
) -> None:
    with write_transaction(db):
        source = UserSource.load(db, workspace, turn_id)
        if not source:
            return
        if declined(source.text):
            withdraw(db, source)
            return
        if db.execute(
            "SELECT 1 FROM memory_summary_inputs WHERE turn_id=?", (turn_id,)
        ).fetchone():
            return
        mask = None
        if exclusion is not None:
            mask = json.dumps(
                [hashlib.sha256(source.text.encode()).hexdigest(), *exclusion]
            )
            if not _fragments(source, mask):
                return
        searchable = raw_allowed and mask is None
        inserted = db.execute(
            """INSERT OR IGNORE INTO memory_inbox(turn_id,stated_at,automatic,raw_allowed,exclusion)
               VALUES(?,?,1,?,?)""",
            (turn_id, stated_at, searchable, mask),
        )
        if inserted.rowcount:
            transcript.register(
                db,
                source,
                stated_at,
                searchable=searchable,
                include_answer=not quoted_answer and not mask,
            )


def _size(turn: Turn) -> int:
    return len(json.dumps(turn.render(99), ensure_ascii=False).encode()) + 4


def _page(turn: Turn, position: int, available: int) -> Turn:
    """Pack source offsets plus a small context overlap. Commit offsets with the paragraph."""
    text = turn.source.text

    def part(stop):
        return replace(turn, excerpt=text[position:stop], segment=(position, stop))

    # The neighbors are optional. A narrow byte window can otherwise stall forever
    # on the same offset, especially with multibyte text on both sides.
    while turn.overlap and _size(part(position + 1)) > available * 2 // 3:
        turn = replace(turn, overlap=turn.overlap // 2)

    lo = position
    hi = min(len(text), position + available)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _size(part(mid)) <= available:
            lo = mid
        else:
            hi = mid - 1
    if lo == position:
        raise ValueError("整理窗口不足以容纳一个来源片段")
    if lo < len(text):
        # Allow for escaping in the short look-ahead if the end moves.
        for end in range(lo, max(position, lo - 512), -1):
            if text[end - 1] in "。！？!?\n." and _size(part(end)) <= available:
                return part(end)
    return part(lo)


# Preview and claim must agree on the *whole* session, including leases,
# backoff and the latest message. An old row alone cannot start an idle job.
_READY_SESSION = """
    FROM memory_inbox i JOIN memory_summary_inputs t USING(turn_id)
    WHERE t.workspace=? GROUP BY t.session_id
    HAVING max(i.ready_at)<=? AND (?=0 OR max(i.stated_at)<=?)
    ORDER BY min(t.id) LIMIT 1"""


def has_ready_session(
    db: sqlite3.Connection,
    workspace: str,
    now: float,
    min_age: float,
) -> bool:
    return (
        transcript.available(db)
        and db.execute(
            f"SELECT 1 {_READY_SESSION}",
            (workspace, now, min_age, now - min_age),
        ).fetchone()
        is not None
    )


def claim(
    db: sqlite3.Connection,
    workspace: str,
    now: float,
    lease: str,
    timeout: float,
    max_bytes: int,
    *,
    min_age: float,
    reserve: Callable[[str], int],
) -> list[Turn]:
    with write_transaction(db):
        first = db.execute(
            f"SELECT t.session_id,min(i.batch_limit) {_READY_SESSION}",
            (workspace, now, min_age, now - min_age),
        ).fetchone()
        if not first:
            return []
        max_bytes -= reserve(first[0])
        batch = []
        answers = []
        for turn_id, stamp, pos, answer, exclusion in db.execute(
            """SELECT t.turn_id,i.stated_at,i.position,
                CASE WHEN a.include_answer THEN json_extract(t.messages,'$[#-1].content') END, i.exclusion
                FROM memory_inbox i JOIN turns t USING(turn_id)
                JOIN memory_summary_inputs a ON a.id=t.id AND a.turn_id=t.turn_id
                WHERE t.workspace=? AND t.session_id=? AND i.ready_at<=?
                ORDER BY t.id LIMIT ?""",
            (workspace, first[0], now, first[1]),
        ).fetchall():
            source = UserSource.load(db, workspace, turn_id, session_id=first[0])
            if not source or declined(source.text):
                db.execute("DELETE FROM memory_inbox WHERE turn_id=?", (turn_id,))
                continue
            # A mixed reply may repeat the entire original instruction.
            answer = (
                answer
                if not exclusion and isinstance(answer, str) and not sensitive(answer)
                else ""
            )
            parts = [
                Turn(fragment, stamp, "")
                for fragment in _fragments(source, exclusion)
                if fragment.offset + len(fragment.text) > pos
            ]
            if not parts:
                db.execute("DELETE FROM memory_inbox WHERE turn_id=?", (turn_id,))
                continue
            size = sum(map(_size, parts))
            if pos or size > max_bytes:
                if batch:
                    break
                first_part = parts[0]
                turn = _page(
                    first_part, max(0, pos - first_part.source.offset), max_bytes
                )
                if len(parts) > 1:
                    turn = replace(turn, resume_at=parts[1].source.offset)
                parts = [turn]
                size = _size(turn)
            max_bytes -= size
            batch.extend(parts)
            answers.extend([answer] * len(parts))
            if parts[-1].segment:
                break
        db.executemany(
            """UPDATE memory_inbox SET lease=?,ready_at=? WHERE turn_id=?""",
            ((lease, now + timeout + 60, t.source.turn_id) for t in batch),
        )
        for i in reversed(range(len(batch))):
            cost = len(json.dumps(answers[i], ensure_ascii=False).encode()) - 2
            if cost <= max_bytes:
                max_bytes -= cost
                batch[i] = replace(batch[i], answer=answers[i])
        return batch


def release(
    db: sqlite3.Connection, lease: str, now: float, *, shrink: bool = False
) -> None:
    with write_transaction(db):
        if shrink:
            count = db.execute(
                "SELECT count(*) FROM memory_inbox WHERE lease=?", (lease,)
            ).fetchone()[0]
            db.execute(
                "UPDATE memory_inbox SET batch_limit=? WHERE lease=?",
                (max(1, count // 2), lease),
            )
        db.execute(
            """UPDATE memory_inbox SET lease=NULL,
            ready_at=?+min(7200,60*(1 << min(attempts,7))),attempts=attempts+1
            WHERE lease=?""",
            (now, lease),
        )


def advance(db: sqlite3.Connection, lease: str, turns: list[Turn]) -> None:
    """Advance offsets in the same transaction as the published revision."""
    for t in turns:
        position = t.resume_at
        if t.segment and t.segment[1] < len(t.source.text):
            position = t.source.offset + t.segment[1]
        if position:
            db.execute(
                """UPDATE memory_inbox SET position=?, lease=NULL,ready_at=0,attempts=0
                WHERE turn_id=? AND lease=?""",
                (position, t.source.turn_id, lease),
            )
    db.execute("DELETE FROM memory_inbox WHERE lease=?", (lease,))
