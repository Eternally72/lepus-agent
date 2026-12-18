"""The single, append-only state.db version history shared by all profiles."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from lepus_agent.memory import schema as memory
from lepus_agent.skills import schema as skills
from lepus_agent.storage.database import open_database
from lepus_agent.storage.migration import apply_migrations

# Version zero can contain turns and predate the event stream.
_LEGACY = (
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

_EVENT_WORKSPACES = (
    "ALTER TABLE run_events ADD COLUMN workspace TEXT",
    # Keep unattributable legacy events as boundaries between observations.
    """UPDATE run_events AS e SET workspace=coalesce(
          (SELECT t.workspace FROM turns t WHERE t.turn_id=e.turn_id),
          (SELECT o.workspace FROM skill_observed_turns o WHERE o.event_id=e.id))
       WHERE kind IN ('turn.completed','turn.failed','turn.cancelled')""",
)

MIGRATIONS = (
    memory.MEMORY_SCHEMA,
    memory.SESSION_SUMMARIES,
    memory.MEMORY_CANDIDATES,
    memory.MEMORY_PROFILES,
    memory.MEMORY_IMPORT_BLOCKS,
    memory.MEMORY_RATINGS,
    skills.SKILL_SCHEMA,
    skills.SKILL_ALIASES,
    skills.SKILL_USAGE,
    skills.SKILL_INSTALLS,
    skills.SKILL_UPDATES,
    skills.SKILL_CANDIDATES,
    skills.SKILL_PATCHES,
    skills.SKILL_RELEASES,
    skills.SKILL_OBSERVATIONS,
    skills.SKILL_CLASSIFICATIONS,
    skills.SKILL_ADMISSION,
    skills.SKILL_REVIEWS,
    skills.SKILL_GENERATIONS,
    skills.SKILL_EVALUATIONS,
    skills.SKILL_DECISIONS,
    skills.SKILL_ROLLOUTS,
    skills.SKILL_LIBRARY,
    skills.SKILL_AUDIT,
    memory.MEMORY_REVIEWS,
    skills.SKILL_REVOCATIONS,
    _EVENT_WORKSPACES,
)


def migrate(db: sqlite3.Connection) -> None:
    apply_migrations(db, MIGRATIONS, bootstrap=_LEGACY)


@contextmanager
def open_state(home: Path | None) -> Iterator[sqlite3.Connection]:
    """Initialize the shared schema without opening a session or running jobs."""
    with open_database(home) as db:
        migrate(db)
        yield db
