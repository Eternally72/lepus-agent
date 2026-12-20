"""Persist one run event in the caller's transaction."""

import sqlite3
from dataclasses import asdict
from pathlib import Path

from lepus_agent.events import RunEvent
from lepus_agent.storage.migration import schema_version


def insert_event(
    db: sqlite3.Connection, event: RunEvent, workspace: Path | None
) -> bool:
    """Return False on duplicate delivery, including repeated tool results."""
    return append_event(db, event, workspace) is not None


def append_event(
    db: sqlite3.Connection, event: RunEvent, workspace: Path | None
) -> int | None:
    """Return the new event's durable position or None for duplicate delivery."""
    inserted = db.execute(
        """
        INSERT INTO run_events(session_id,turn_id,kind,timestamp,step,tool_name,
                               tool_call_id,detail,skill_id,skill_version,skill_trigger)
        SELECT :session_id,:turn_id,:kind,:timestamp,:step,:tool_name,
               :tool_call_id,:detail,:skill_id,:skill_version,:skill_trigger
        WHERE :kind IN ('task.paused','task.resumed') OR NOT EXISTS (
            SELECT 1 FROM run_events WHERE turn_id=:turn_id AND kind=:kind
            AND (:kind LIKE 'skill.%' OR (step IS :step AND tool_call_id IS :tool_call_id))
            AND (:kind NOT IN ('model.started','tool.approval_requested','tool.cancelled')
                OR id > coalesce((SELECT max(id) FROM run_events
                                  WHERE turn_id=:turn_id AND kind='task.resumed'),0))
        )
    """,
        asdict(event),
    )
    if not inserted.rowcount:
        return None
    if (
        workspace is not None
        and event.kind in ("turn.completed", "turn.failed", "turn.cancelled")
        and schema_version(db) >= 27
    ):
        db.execute(
            "UPDATE run_events SET workspace=? WHERE id=?",
            (str(workspace), inserted.lastrowid),
        )
    return inserted.lastrowid
