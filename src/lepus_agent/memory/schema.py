"""Versioned additions to the original Lepus session database."""

import sqlite3

from lepus_agent.skills.schema import (
    SKILL_ADMISSION,
    SKILL_ALIASES,
    SKILL_AUDIT,
    SKILL_CANDIDATES,
    SKILL_CLASSIFICATIONS,
    SKILL_DECISIONS,
    SKILL_EVALUATIONS,
    SKILL_GENERATIONS,
    SKILL_INSTALLS,
    SKILL_LIBRARY,
    SKILL_OBSERVATIONS,
    SKILL_PATCHES,
    SKILL_RELEASES,
    SKILL_REVIEWS,
    SKILL_REVOCATIONS,
    SKILL_ROLLOUTS,
    SKILL_SCHEMA,
    SKILL_UPDATES,
    SKILL_USAGE,
)

_V1 = (
    "ALTER TABLE turns ADD COLUMN turn_id TEXT",
    "ALTER TABLE turns ADD COLUMN workspace TEXT",
    "CREATE UNIQUE INDEX turns_by_run ON turns(turn_id)",
    """CREATE TABLE memories (
        id TEXT PRIMARY KEY, workspace TEXT NOT NULL, kind TEXT NOT NULL,
        version INTEGER NOT NULL, archived INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX memories_by_workspace ON memories(workspace, archived)",
    """CREATE TABLE memory_versions (
        id INTEGER PRIMARY KEY, memory_id TEXT NOT NULL REFERENCES memories ON DELETE CASCADE,
        version INTEGER NOT NULL, content TEXT NOT NULL, aliases TEXT NOT NULL,
        recorded_at REAL NOT NULL, occurred_at REAL, valid_from REAL NOT NULL,
        valid_until REAL, closed_by TEXT, UNIQUE(memory_id, version)
    )""",
    """CREATE VIRTUAL TABLE memory_fts USING fts5(terms, aliases, tokenize='unicode61')""",
    """CREATE TABLE memory_aliases (
        alias TEXT NOT NULL, version_id INTEGER NOT NULL REFERENCES memory_versions ON DELETE CASCADE,
        PRIMARY KEY(alias, version_id)
    )""",
    "CREATE INDEX aliases_by_version ON memory_aliases(version_id)",
    """CREATE TRIGGER memory_remove_index AFTER DELETE ON memory_versions
       BEGIN DELETE FROM memory_fts WHERE rowid=old.id; END""",
    """CREATE TABLE memory_sources (
        version_id INTEGER NOT NULL REFERENCES memory_versions ON DELETE CASCADE,
        turn_id TEXT NOT NULL, operation_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
        PRIMARY KEY(turn_id, operation_id)
    )""",
    """CREATE TABLE memory_edges (
        src INTEGER NOT NULL REFERENCES memory_versions ON DELETE CASCADE,
        dst INTEGER NOT NULL REFERENCES memory_versions ON DELETE CASCADE,
        relation TEXT NOT NULL, weight REAL NOT NULL CHECK(weight > 0 AND weight <= 1),
        PRIMARY KEY(src, dst, relation), CHECK(src != dst)
    )""",
    "CREATE INDEX memory_incoming ON memory_edges(dst)",
    """CREATE TABLE memory_forgotten (
        turn_id TEXT NOT NULL, operation_id TEXT NOT NULL,
        PRIMARY KEY(turn_id,operation_id)
    )""",
)


_V2 = (
    """CREATE TABLE session_summaries (
        workspace TEXT NOT NULL, session_id TEXT NOT NULL,
        first_id INTEGER NOT NULL, through_id INTEGER NOT NULL,
        turn_count INTEGER NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(workspace, session_id)
    )""",
    """CREATE TRIGGER forget_session_digest AFTER INSERT ON memory_forgotten
        BEGIN DELETE FROM session_summaries WHERE (workspace,session_id) IN (
          SELECT workspace,session_id FROM turns WHERE turn_id=new.turn_id
        ); END""",
    "CREATE INDEX turns_by_workspace ON turns(session_id,workspace,id)",
)

_V3 = (
    """CREATE TABLE memory_candidates (
        id TEXT PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','approved','rejected')),
        content TEXT, evidence TEXT, kind TEXT, topics TEXT, created_at REAL NOT NULL,
        UNIQUE(turn_id, fingerprint)
    )""",
    "CREATE INDEX candidates_pending ON memory_candidates(status,created_at)",
    """CREATE TRIGGER forget_candidates AFTER INSERT ON memory_forgotten
        BEGIN DELETE FROM memory_candidates WHERE turn_id=new.turn_id; END""",
)

_V4 = (
    "ALTER TABLE memory_versions ADD COLUMN domain TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE memory_versions ADD COLUMN signal TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE memory_versions ADD COLUMN declared INTEGER NOT NULL DEFAULT 0",
    "CREATE INDEX versions_by_domain ON memory_versions(domain) WHERE domain!=''",
    "CREATE INDEX versions_by_signal ON memory_versions(signal) WHERE signal!=''",
    "ALTER TABLE memory_candidates ADD COLUMN domain TEXT",
    "ALTER TABLE memory_candidates ADD COLUMN signal TEXT",
    # A confirmation belongs to two exact source versions. A rejection is
    # scoped to the claim, without retaining copies of the rejected text.
    """CREATE TABLE profile_reviews (
        workspace TEXT NOT NULL, claim TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('confirmed','rejected')),
        first_version INTEGER REFERENCES memory_versions ON DELETE CASCADE,
        second_version INTEGER REFERENCES memory_versions ON DELETE CASCADE,
        PRIMARY KEY(workspace,claim),
        CHECK((status='rejected' AND first_version IS NULL AND second_version IS NULL)
           OR (status='confirmed' AND first_version IS NOT NULL AND second_version IS NOT NULL
               AND first_version != second_version))
    )""",
)

_V5 = (
    """CREATE TABLE memory_import_blocks (
        workspace TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(workspace, digest)
    )""",
    "CREATE INDEX sources_by_version ON memory_sources(version_id)",
)

_V6 = (
    "ALTER TABLE memory_versions ADD COLUMN importance REAL CHECK(importance BETWEEN 0 AND 1)",
    "ALTER TABLE memory_versions ADD COLUMN confidence REAL CHECK(confidence BETWEEN 0 AND 1)",
    "ALTER TABLE memory_versions ADD COLUMN confirmed_at REAL",
)

_V25 = ("ALTER TABLE memory_candidates ADD COLUMN review_digest TEXT",)

_V27 = (
    "ALTER TABLE run_events ADD COLUMN workspace TEXT",
    # Keep unattributable legacy events as boundaries between observations.
    """UPDATE run_events AS e SET workspace=coalesce(
          (SELECT t.workspace FROM turns t WHERE t.turn_id=e.turn_id),
          (SELECT o.workspace FROM skill_observed_turns o WHERE o.event_id=e.id))
       WHERE kind IN ('turn.completed','turn.failed','turn.cancelled')""",
)

_MIGRATIONS = (
    _V1,
    _V2,
    _V3,
    _V4,
    _V5,
    _V6,
    SKILL_SCHEMA,
    SKILL_ALIASES,
    SKILL_USAGE,
    SKILL_INSTALLS,
    SKILL_UPDATES,
    SKILL_CANDIDATES,
    SKILL_PATCHES,
    SKILL_RELEASES,
    SKILL_OBSERVATIONS,
    SKILL_CLASSIFICATIONS,
    SKILL_ADMISSION,
    SKILL_REVIEWS,
    SKILL_GENERATIONS,
    SKILL_EVALUATIONS,
    SKILL_DECISIONS,
    SKILL_ROLLOUTS,
    SKILL_LIBRARY,
    SKILL_AUDIT,
    _V25,
    SKILL_REVOCATIONS,
    _V27,
)


def migrate(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA foreign_keys=ON")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > len(_MIGRATIONS):
        raise ValueError("资料库版本较新，请先升级 Lepus")
    # Legacy profiles can predate the event stream, even with existing turns.
    db.execute("""
        CREATE TABLE IF NOT EXISTS run_events (
            id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
            kind TEXT NOT NULL, timestamp REAL NOT NULL, step INTEGER,
            tool_name TEXT, tool_call_id TEXT, detail TEXT
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS events_by_session ON run_events(session_id, id)"
    )
    if version < len(_MIGRATIONS):
        with db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            for migration in _MIGRATIONS[version:]:
                for statement in migration:
                    db.execute(statement)
                version += 1
                db.execute(f"PRAGMA user_version={version}")
