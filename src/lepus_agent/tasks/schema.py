"""Keep pointers to the existing event log, never a second copy of messages."""

CHECKPOINTS = (
    """CREATE TABLE task_checkpoints (
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace TEXT NOT NULL,
        lock_name TEXT NOT NULL,
        turn_id TEXT NOT NULL UNIQUE,
        last_event INTEGER NOT NULL REFERENCES run_events(id),
        status TEXT NOT NULL,
        step INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX tasks_by_project ON task_checkpoints(workspace, number)",
    "CREATE INDEX tasks_active ON task_checkpoints(lock_name) WHERE status IN ('running','waiting')",
    "CREATE INDEX diagnostic_turn ON diagnostic_runs(workspace_key,turn_id)",
)
