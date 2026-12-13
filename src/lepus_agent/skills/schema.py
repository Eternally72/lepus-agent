"""Skill tables installed by the shared state.db migration sequence."""

SKILL_USAGE = (
    "ALTER TABLE run_events ADD COLUMN skill_id INTEGER",
    "ALTER TABLE run_events ADD COLUMN skill_version INTEGER",
    "ALTER TABLE run_events ADD COLUMN skill_trigger TEXT",
    "CREATE INDEX events_by_turn ON run_events(turn_id,kind,step,tool_call_id)",
    # A turn may end without a committed conversation (timeout or cancellation).
    """CREATE TABLE skill_usage (
        turn_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, session_id TEXT NOT NULL,
        skill_id INTEGER NOT NULL, skill_version INTEGER NOT NULL,
        trigger TEXT NOT NULL CHECK(trigger IN ('explicit','auto','skill_view')),
        selection_reason TEXT, selected_step INTEGER, loaded_step INTEGER, skip_reason TEXT,
        turn_status TEXT NOT NULL DEFAULT 'unknown'
            CHECK(turn_status IN ('unknown','completed','failed','timeout','cancelled')),
        created_at REAL NOT NULL, finished_at REAL,
        feedback TEXT CHECK(feedback IN ('helpful','unhelpful')), feedback_at REAL,
        CHECK(loaded_step IS NULL OR (selected_step IS NOT NULL AND skip_reason IS NULL)),
        CHECK(feedback IS NULL OR (loaded_step IS NOT NULL AND turn_status='completed')),
        FOREIGN KEY(skill_id,skill_version) REFERENCES skill_versions(skill_id,version)
    )""",
    "CREATE INDEX usage_by_workspace ON skill_usage(workspace,created_at DESC)",
)

SKILL_ALIASES = (
    "ALTER TABLE skills ADD COLUMN local_aliases TEXT NOT NULL DEFAULT '[]'",
)

SKILL_SCHEMA = (
    """CREATE TABLE skills (
        id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, name TEXT NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('bundled','user','imported','learned')),
        owner TEXT NOT NULL CHECK(owner IN ('system','user','external','agent')),
        version INTEGER NOT NULL CHECK(version > 0),
        status TEXT NOT NULL CHECK(status IN ('ready','missing','invalid','conflict')),
        enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
        CHECK(enabled=0 OR status='ready'), UNIQUE(workspace, name),
        FOREIGN KEY(id, version) REFERENCES skill_versions(skill_id, version)
            DEFERRABLE INITIALLY DEFERRED
    )""",
    """CREATE TABLE skill_versions (
        skill_id INTEGER NOT NULL REFERENCES skills(id), version INTEGER NOT NULL,
        parent_version INTEGER, source TEXT NOT NULL, content_hash TEXT NOT NULL,
        description TEXT NOT NULL, aliases TEXT NOT NULL, categories TEXT NOT NULL,
        rule_map TEXT NOT NULL, author TEXT NOT NULL, reason TEXT NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY(skill_id, version),
        FOREIGN KEY(skill_id, parent_version) REFERENCES skill_versions(skill_id, version)
    )""",
    """CREATE VIRTUAL TABLE skill_fts USING fts5(
        name, aliases, description, conditions, categories, body, tokenize='unicode61'
    )""",
    """CREATE TRIGGER skill_remove_index AFTER UPDATE OF enabled,version ON skills
       WHEN new.enabled=0 OR new.version!=old.version
       BEGIN DELETE FROM skill_fts WHERE rowid=old.id; END""",
)
