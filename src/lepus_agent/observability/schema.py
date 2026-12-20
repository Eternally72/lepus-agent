TOKEN_BALANCES = (
    """CREATE TABLE token_balances (
        workspace_key TEXT NOT NULL,
        session_key TEXT NOT NULL,
        charged INTEGER NOT NULL CHECK(charged >= 0),
        pending INTEGER NOT NULL CHECK(pending >= 0),
        PRIMARY KEY(workspace_key, session_key)
    ) WITHOUT ROWID""",
)

HISTORY = (
    """CREATE TABLE diagnostic_runs (
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace_key TEXT NOT NULL,
        session_key TEXT NOT NULL,
        run_id TEXT NOT NULL UNIQUE,
        turn_id TEXT NOT NULL,
        started_at REAL NOT NULL,
        status TEXT NOT NULL,
        committed INTEGER NOT NULL,
        elapsed_ms REAL NOT NULL,
        answer_latency_ms REAL
    )""",
    "CREATE INDEX recent_runs ON diagnostic_runs(workspace_key, number)",
    """CREATE TABLE diagnostic_spans (
        run_id TEXT NOT NULL REFERENCES diagnostic_runs(run_id) ON DELETE CASCADE,
        span_id INTEGER NOT NULL,
        parent_id INTEGER,
        step INTEGER,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        elapsed_ms REAL NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY(run_id, span_id)
    ) WITHOUT ROWID""",
)
