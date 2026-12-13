"""Skill tables installed by the shared state.db migration sequence."""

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
