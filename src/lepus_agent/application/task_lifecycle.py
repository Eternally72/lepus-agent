"""End stopped long tasks without publishing incomplete messages or learning."""

import sqlite3
from pathlib import Path
from time import time

from lepus_agent.events import RunEvent
from lepus_agent.sessions.events import append_event
from lepus_agent.sessions.locks import session_lock
from lepus_agent.skills.usage import record_usage
from lepus_agent.storage.locks import lock_held
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction
from lepus_agent.tasks.snapshots import Journal, task_target

from .migrations import open_state


def _close(
    db: sqlite3.Connection, session: str, workspace: str, turn: str, status: str
):
    event = RunEvent("turn.cancelled", session, turn, detail=status)
    event_id = append_event(db, event, Path(workspace))
    record_usage(db, workspace, event)
    db.execute("DELETE FROM task_snapshots WHERE turn_id=?", (turn,))
    db.execute(
        "UPDATE task_checkpoints SET status=?,last_event=? WHERE turn_id=?",
        (status, event_id, turn),
    )


def discard_task(
    number: int, *, home: Path, workspace: Path, expected_event: int | None = None
) -> None:
    """Discard only the replay data, keeping existing effects and their receipts."""
    session, _ = task_target(number, home=home, workspace=workspace)
    with (
        session_lock(home, session, workspace),
        open_state(home) as db,
        new_transaction(db, write=True),
    ):
        journal = Journal.restore(
            db, workspace, session, number, expected_event=expected_event
        )
        _close(db, session, str(workspace.resolve()), journal.turn_id, "discarded")


def expire_tasks(
    db: sqlite3.Connection, home: Path, *, workspace: str | None = None
) -> None:
    if schema_version(db) < 33:
        return
    cutoff = time()
    if not db.execute(
        """SELECT 1 FROM task_snapshots s JOIN task_checkpoints t USING(turn_id)
        WHERE s.expires<=? AND (? IS NULL OR t.workspace=?) LIMIT 1""",
        (cutoff, workspace, workspace),
    ).fetchone():
        return
    with new_transaction(db, write=True):
        rows = db.execute(
            """SELECT t.workspace,t.lock_name,t.status,t.turn_id,e.session_id
               FROM task_snapshots s JOIN task_checkpoints t USING(turn_id)
               JOIN run_events e ON e.id=t.last_event WHERE s.expires<=?
               AND (? IS NULL OR t.workspace=?)""",
            (cutoff, workspace, workspace),
        ).fetchall()
        for project, lock, status, turn, session in rows:
            if status in {"running", "waiting"} and lock_held(home, lock):
                continue
            _close(db, session, project, turn, "expired")
