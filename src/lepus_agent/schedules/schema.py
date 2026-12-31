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

# One delivery per occurrence. Only references live here. Existing completed
# occurrences remain in schedule history without flooding the new inbox.
NOTICES = (
    """CREATE TABLE schedule_notices (
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace TEXT NOT NULL,
        session_id TEXT NOT NULL UNIQUE REFERENCES schedule_runs(session_id) ON DELETE CASCADE,
        unread INTEGER NOT NULL DEFAULT 1 CHECK (unread IN (0,1))
    )""",
    "CREATE INDEX schedule_inbox ON schedule_notices(workspace, number)",
    "CREATE INDEX schedule_unread ON schedule_notices(workspace, number) WHERE unread=1",
    """INSERT INTO schedule_notices(workspace,session_id)
       SELECT s.workspace,r.session_id FROM schedule_runs r JOIN schedules s
       ON s.number=r.schedule_number WHERE r.status='running'""",
)

FOLLOWUPS = (
    "ALTER TABLE schedules ADD COLUMN followup_turn TEXT",
    "ALTER TABLE schedules ADD COLUMN followup_key TEXT",
    """ALTER TABLE schedules ADD COLUMN followup_access TEXT
       CHECK ((followup_key IS NULL) = (followup_access IS NULL)
              AND (followup_key IS NULL) = (followup_turn IS NULL)
              AND (followup_key IS NULL OR interval_seconds IS NULL))""",
    """CREATE UNIQUE INDEX schedule_followup ON schedules(workspace,followup_turn,followup_key)
       WHERE followup_turn IS NOT NULL""",
)

# Ownership comes from the process lock. The row carries commands and progress,
# never a PID to kill, a model credential, a prompt, or a serialized callback.
RUNTIME = (
    """CREATE TABLE schedule_runtime (
        workspace TEXT PRIMARY KEY,
        instance TEXT NOT NULL,
        desired TEXT NOT NULL CHECK(desired IN ('run','sleep','stop')),
        wake_at REAL,
        phase TEXT NOT NULL,
        heartbeat REAL NOT NULL
    )""",
)

LOCAL_DELIVERY = (
    "ALTER TABLE schedules ADD COLUMN kind TEXT NOT NULL DEFAULT 'agent'",
    "ALTER TABLE schedules ADD COLUMN calendar TEXT",
    """CREATE TABLE schedule_deliveries (
        session_id TEXT PRIMARY KEY REFERENCES schedule_runs(session_id) ON DELETE CASCADE,
        body TEXT NOT NULL
    )""",
)

WATCHES = (
    """CREATE TABLE schedule_files (
        number INTEGER PRIMARY KEY REFERENCES schedules(number) ON DELETE CASCADE,
        path TEXT NOT NULL, root TEXT NOT NULL, digest TEXT NOT NULL,
        pending TEXT, pending_session TEXT
    )""",
)

# This is a ceiling on available tools, never a confirmation. Only the original
# checkpoint may resolve the occurrence, even if its chat is later reopened.
REVIEWS = (
    "ALTER TABLE schedule_runs ADD COLUMN review_access TEXT",
    """CREATE TRIGGER close_schedule_review AFTER UPDATE OF status ON task_checkpoints
    WHEN new.status IN ('completed','discarded','expired') AND new.status != old.status
    BEGIN
        UPDATE schedule_runs SET status=new.status,review_access=NULL
        WHERE session_id=(SELECT session_id FROM run_events WHERE id=new.last_event)
        AND review_access IS NOT NULL AND new.turn_id=(
            SELECT turn_id FROM run_events e WHERE e.session_id=schedule_runs.session_id
              AND kind='turn.started' ORDER BY id LIMIT 1
        );
    END""",
)


RUN_LIMITS = (
    "ALTER TABLE schedules ADD COLUMN max_runs INTEGER CHECK(max_runs BETWEEN 1 AND 10000)",
    """ALTER TABLE schedules ADD COLUMN remaining INTEGER
       CHECK((remaining IS NULL)=(max_runs IS NULL) AND remaining BETWEEN 0 AND max_runs)""",
)


# Desktop delivery is optional. Opening a notice and announcing it are independent.
ALERTS = (
    "ALTER TABLE schedule_notices ADD COLUMN announced INTEGER NOT NULL DEFAULT 0",
    """CREATE INDEX unseen_alerts ON schedule_notices(workspace,number)
       WHERE unread=1 AND announced=0""",
    """CREATE TABLE notification_settings(
        workspace TEXT PRIMARY KEY,
        enabled INTEGER NOT NULL DEFAULT 0,
        since INTEGER NOT NULL DEFAULT 0,
        quiet_from TEXT, quiet_until TEXT, zone TEXT,
        failures INTEGER NOT NULL DEFAULT 0,
        retry_at REAL, last_result TEXT
    )""",
)


# External programs can submit data for an existing local trigger. They never
# select a model, create a new schedule or modify an existing instruction.
EVENTS = (
    "ALTER TABLE schedules ADD COLUMN topic TEXT",
    """CREATE UNIQUE INDEX event_topic ON schedules(workspace,topic)
       WHERE topic IS NOT NULL AND status IN ('active','paused')""",
    """CREATE TABLE incoming_events(
         number INTEGER PRIMARY KEY AUTOINCREMENT,
         schedule_number INTEGER NOT NULL REFERENCES schedules(number),
         event_key TEXT UNIQUE NOT NULL,
         digest TEXT NOT NULL,
         received_at REAL NOT NULL,
         body TEXT,
         session_id TEXT UNIQUE REFERENCES schedule_runs(session_id)
    )""",
    """CREATE INDEX event_backlog ON incoming_events(schedule_number,number)
       WHERE body IS NOT NULL""",
)


# A watch used to be an ordinary selectable session. Leave any subsequent
# user conversation intact, including its original turn numbering.
ISOLATE_FILE_REPORTS = (
    """UPDATE turns AS t SET data_only=1 WHERE (t.workspace,t.session_id,t.turn_id) IN (
          SELECT s.workspace,r.session_id,(SELECT e.turn_id FROM run_events e
             WHERE e.session_id=r.session_id
               AND e.kind='turn.started' ORDER BY e.id LIMIT 1)
          FROM schedule_runs r JOIN schedules s ON s.number=r.schedule_number
          WHERE s.kind='file_task')
        AND NOT EXISTS (SELECT 1 FROM turns p WHERE p.session_id=t.session_id
             AND (p.workspace=t.workspace OR p.workspace IS NULL) AND p.id!=t.id)""",
    """DELETE FROM active_sessions WHERE EXISTS (
          SELECT 1 FROM turns t WHERE t.session_id=active_sessions.session_id
          AND t.workspace=active_sessions.workspace AND t.data_only=1)""",
)
