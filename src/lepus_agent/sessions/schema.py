"""Session-owned parts of the historical state.db migrations."""

# Version zero can contain turns and predate the event stream.
LEGACY = (
    """CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, messages TEXT NOT NULL
            )""",
    "CREATE INDEX IF NOT EXISTS turns_by_session ON turns(session_id, id)",
    """CREATE TABLE IF NOT EXISTS run_events (
            id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
            kind TEXT NOT NULL, timestamp REAL NOT NULL, step INTEGER,
            tool_name TEXT, tool_call_id TEXT, detail TEXT
        )""",
    "CREATE INDEX IF NOT EXISTS events_by_session ON run_events(session_id, id)",
)

TURN_SCOPE = (
    "ALTER TABLE turns ADD COLUMN turn_id TEXT",
    "ALTER TABLE turns ADD COLUMN workspace TEXT",
    "CREATE UNIQUE INDEX turns_by_run ON turns(turn_id)",
)

SUMMARY_TABLE = """CREATE TABLE session_summaries (
        workspace TEXT NOT NULL, session_id TEXT NOT NULL,
        first_id INTEGER NOT NULL, through_id INTEGER NOT NULL,
        turn_count INTEGER NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(workspace, session_id)
    )"""

WORKSPACE_INDEX = "CREATE INDEX turns_by_workspace ON turns(session_id,workspace,id)"

EVENT_SKILLS = (
    "ALTER TABLE run_events ADD COLUMN skill_id INTEGER",
    "ALTER TABLE run_events ADD COLUMN skill_version INTEGER",
    "ALTER TABLE run_events ADD COLUMN skill_trigger TEXT",
    "CREATE INDEX events_by_turn ON run_events(turn_id,kind,step,tool_call_id)",
)

EVENT_SCOPE = "ALTER TABLE run_events ADD COLUMN workspace TEXT"

# A terminal selection is explicit. Schedules, imports and SDK calls never own it.
ACTIVE_SESSIONS = (
    """CREATE TABLE active_sessions (
        workspace TEXT PRIMARY KEY, session_id TEXT NOT NULL
    )""",
)

EXECUTION = (
    """CREATE TABLE execution_evidence(
        id INTEGER PRIMARY KEY,workspace TEXT NOT NULL,session_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,parent_call TEXT NOT NULL,attempt INTEGER NOT NULL,
        step INTEGER,recorded_at REAL NOT NULL,role TEXT NOT NULL,status TEXT,
        tool TEXT,call_id TEXT,arguments TEXT,content TEXT,redacted INTEGER NOT NULL
    )""",
    "CREATE INDEX execution_by_turn ON execution_evidence(turn_id,id)",
)

# A data-only turn is a receipt, never the start of a human conversation.
DATA_ONLY = (
    "ALTER TABLE turns ADD COLUMN data_only INTEGER NOT NULL DEFAULT 0 CHECK(data_only IN (0,1))",
    "CREATE INDEX isolated_turns ON turns(session_id,workspace) WHERE data_only=1",
)
