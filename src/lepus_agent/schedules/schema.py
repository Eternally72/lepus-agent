SCHEDULES = (
    """CREATE TABLE schedules (
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace TEXT NOT NULL,
        prompt TEXT,
        status TEXT NOT NULL CHECK(status IN ('active','paused','cancelled','finished')),
        next_at REAL,
        interval_seconds INTEGER CHECK(interval_seconds >= 60)
    )""",
    "CREATE INDEX schedules_due ON schedules(workspace,status,next_at)",
    """CREATE TABLE schedule_runs (
        schedule_number INTEGER NOT NULL REFERENCES schedules(number),
        due_at REAL NOT NULL,
        session_id TEXT UNIQUE NOT NULL,
        status TEXT NOT NULL,
        PRIMARY KEY(schedule_number,due_at)
    )""",
    "CREATE INDEX schedule_running ON schedule_runs(schedule_number) WHERE status='running'",
)
