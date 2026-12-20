"""Advance the task in the event publisher's transaction."""

import sqlite3
from pathlib import Path

from lepus_agent.events import RunEvent
from lepus_agent.sessions.locks import session_lock_name
from lepus_agent.storage.migration import schema_version

_TERMINAL = {
    "turn.failed": "failed",
    "turn.cancelled": "cancelled",
    "turn.completed": "completed",
    "task.paused": "paused",
}

RETENTION = 24 * 60 * 60


def record_checkpoint(
    db: sqlite3.Connection,
    workspace: Path,
    event: RunEvent,
    event_id: int,
    *,
    initial_prompt: str | None = None,
) -> None:
    if (
        not event.kind.startswith(("turn.", "model.", "tool.", "task."))
        or schema_version(db) < 32
    ):
        return
    if event.kind == "turn.started":
        name = session_lock_name(event.session_id, workspace)
        # This writer already owns the session. A prior open turn lost the lock.
        db.execute(
            """UPDATE task_checkpoints SET status='interrupted'
               WHERE lock_name=? AND status IN ('running','waiting')""",
            (name,),
        )
        db.execute(
            """INSERT INTO task_checkpoints(workspace,lock_name,turn_id,last_event,status)
               VALUES(?,?,?,?,'running')""",
            (str(workspace), name, event.turn_id, event_id),
        )
        if initial_prompt is not None:
            db.execute(
                "INSERT INTO task_snapshots(turn_id,prompt,expires) VALUES(?,?,?)",
                (event.turn_id, initial_prompt, event.timestamp + RETENTION),
            )
        return
    if event.kind == "task.resumed":
        db.execute(
            """UPDATE task_checkpoints SET last_event=?,status='running'
               WHERE turn_id=? AND workspace=? AND status IN ('paused','interrupted','running','waiting')""",
            (event_id, event.turn_id, str(workspace)),
        )
        db.execute(
            "UPDATE task_snapshots SET pause_requested=0 WHERE turn_id=?",
            (event.turn_id,),
        )
        return
    if event.kind.startswith("turn.") and schema_version(db) >= 33:
        db.execute("DELETE FROM task_snapshots WHERE turn_id=?", (event.turn_id,))
    status = _TERMINAL.get(
        event.kind, "waiting" if event.kind == "tool.approval_requested" else "running"
    )
    db.execute(
        """UPDATE task_checkpoints SET last_event=?, status=?, step=coalesce(?,step)
           WHERE turn_id=? AND workspace=? AND status IN ('running','waiting')""",
        (event_id, status, event.step, event.turn_id, str(workspace)),
    )
