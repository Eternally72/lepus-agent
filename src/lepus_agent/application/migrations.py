"""The single, append-only state.db version history shared by all profiles."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from lepus_agent.learning import schema as lineage
from lepus_agent.memory import schema as memory
from lepus_agent.sessions import schema as sessions
from lepus_agent.skills import schema as skills
from lepus_agent.storage.database import open_database
from lepus_agent.storage.migration import apply_migrations

from .lifecycle import ProfileConnection

_SUMMARIES = (
    sessions.SUMMARY_TABLE,
    """CREATE TRIGGER forget_session_digest AFTER INSERT ON memory_forgotten
        BEGIN DELETE FROM session_summaries WHERE (workspace,session_id) IN (
          SELECT workspace,session_id FROM turns WHERE turn_id=new.turn_id
        ); END""",
    sessions.WORKSPACE_INDEX,
)

_EVENT_WORKSPACES = (
    sessions.EVENT_SCOPE,
    # Keep unattributable legacy events as boundaries between observations.
    """UPDATE run_events AS e SET workspace=coalesce(
          (SELECT t.workspace FROM turns t WHERE t.turn_id=e.turn_id),
          (SELECT o.workspace FROM skill_observed_turns o WHERE o.event_id=e.id))
       WHERE kind IN ('turn.completed','turn.failed','turn.cancelled')""",
)

MIGRATIONS = (
    sessions.TURN_SCOPE + memory.MEMORY_SCHEMA,
    _SUMMARIES,
    memory.MEMORY_CANDIDATES,
    memory.MEMORY_PROFILES,
    memory.MEMORY_IMPORT_BLOCKS,
    memory.MEMORY_RATINGS,
    skills.SKILL_SCHEMA,
    skills.SKILL_ALIASES,
    sessions.EVENT_SKILLS + skills.SKILL_USAGE,
    skills.SKILL_INSTALLS,
    skills.SKILL_UPDATES,
    skills.SKILL_CANDIDATES,
    skills.SKILL_PATCHES,
    skills.SKILL_RELEASES,
    skills.SKILL_OBSERVATIONS,
    skills.SKILL_CLASSIFICATIONS,
    skills.SKILL_ADMISSION,
    (
        skills.SKILL_REVIEWS
        + lineage.MEMORY_INPUTS
        + skills.SKILL_DRAFT_SOURCES
        + lineage.INVALID_TURNS
        + skills.SKILL_WITHDRAWALS
        + lineage.DRAFT_INVALIDATION
    ),
    skills.SKILL_GENERATIONS,
    skills.SKILL_EVALUATIONS,
    skills.SKILL_DECISIONS,
    skills.SKILL_ROLLOUTS + lineage.ROLLOUT_INVALIDATION,
    skills.SKILL_LIBRARY,
    skills.SKILL_AUDIT,
    memory.MEMORY_REVIEWS,
    skills.SKILL_REVOCATIONS,
    _EVENT_WORKSPACES,
)


def migrate(db: sqlite3.Connection) -> None:
    apply_migrations(db, MIGRATIONS, bootstrap=sessions.LEGACY)


@contextmanager
def open_state(home: Path | None) -> Iterator[ProfileConnection]:
    """Initialize the shared schema without opening a session or running jobs."""
    with open_database(home, factory=ProfileConnection) as db:
        migrate(db)
        yield db
