"""Local, reversible feedback about a delivered inference, never a user's facts."""

import sqlite3
from collections.abc import Sequence

from lepus_agent.storage.transaction import new_transaction

from .policy import MemoryPolicy
from .store import AtomicStore


def record_prediction(
    db: sqlite3.Connection, turn_id: str, pair: Sequence[tuple[str, int]]
) -> None:
    """Bind both versions in the turn transaction, even if one arrived as an anchor."""
    if len(set(pair)) != 2 or len(pair) != 2:
        return
    db.execute(
        """WITH pair AS (
            SELECT v.id FROM memory_versions v JOIN memories m ON m.id=v.memory_id
            JOIN turns t ON t.workspace=m.workspace AND t.turn_id=?
            WHERE (v.memory_id,v.version) IN ((?,?),(?,?))
              AND m.version=v.version AND NOT m.archived AND v.closed_by IS NULL
        )
        INSERT INTO memory_feedback(turn_id,version_id,previous)
        SELECT ?,b.version_id,b.previous FROM memory_behavior b
        WHERE b.version_id IN pair AND b.previous IN pair""",
        (turn_id, *pair[0], *pair[1], turn_id),
    )


def prediction_feedback(
    store: AtomicStore, policy: MemoryPolicy, session_id: str, *, restore: bool = False
) -> str:
    """Dismiss only the last completed turn or undo this session's last dismissal."""
    if (
        policy.architecture != "session"
        or policy.read == "off"
        or policy.write == "off"
    ):
        raise ValueError("请先启用会话记忆读写")
    with new_transaction(store.db, write=True):
        # A later unrelated answer must never redirect a dismissal to an older one.
        row = store.db.execute(
            """SELECT t.turn_id,f.version_id FROM turns t
            LEFT JOIN memory_feedback f ON f.turn_id=t.turn_id
            WHERE t.workspace=? AND t.session_id=? AND (?=0 OR f.dismissed=1)
            ORDER BY t.id DESC LIMIT 1""",
            (store.workspace, session_id, int(restore)),
        ).fetchone()
        if not row or row[1] is None:
            return "本会话没有可恢复的推断" if restore else "上一轮没有可纠正的需求推断"
        if (
            not restore
            and store.db.execute(
                "SELECT 1 FROM memory_feedback WHERE version_id=? AND dismissed=1",
                (row[1],),
            ).fetchone()
        ):
            return "这组需求推断已停用"
        store.db.execute(
            "UPDATE memory_feedback SET dismissed=? WHERE turn_id=?",
            (int(not restore), row[0]),
        )
        return (
            "已恢复这组证据的推断资格，仍会检查有效性。"
            if restore
            else "已停用这组证据的需求推断，原始记忆保留。可用 /memory restore 撤回。"
        )
