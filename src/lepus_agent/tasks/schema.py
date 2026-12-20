"""Progress for every turn. Only opt-in tasks retain temporary replay data."""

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

SNAPSHOTS = (
    """CREATE TABLE task_snapshots (
        turn_id TEXT PRIMARY KEY REFERENCES task_checkpoints(turn_id),
        prompt TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}',
        expires REAL NOT NULL,
        pause_requested INTEGER NOT NULL DEFAULT 0,
        spent INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX snapshots_expiration ON task_snapshots(expires)",
)
