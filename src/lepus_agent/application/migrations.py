"""The single, append-only state.db version history shared by all profiles."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from lepus_agent.learning import schema as lineage
from lepus_agent.memory import schema as memory
from lepus_agent.observability import schema as observability
from lepus_agent.schedules import schema as schedules
from lepus_agent.sessions import schema as sessions
from lepus_agent.skills import schema as skills
from lepus_agent.storage.database import STATE_FILE, open_database
from lepus_agent.storage.migration import apply_migrations
from lepus_agent.tasks import schema as tasks
from lepus_agent.tools.plugins import schema as plugins
from lepus_agent.tools.sandbox import schema as sandbox
from lepus_agent.tools.workflows import schema as workflows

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
    memory.MEMORY_DECISIONS,
    observability.HISTORY,
    observability.TOKEN_BALANCES,
    sandbox.CHANGES,
    tasks.CHECKPOINTS + sandbox.RECEIPTS,
    tasks.SNAPSHOTS,
    schedules.SCHEDULES,
    plugins.PLUGINS,
    workflows.CANDIDATES,
    workflows.EVALUATIONS + workflows.RELEASES,
    memory.MEMORY_CONTENT_LOOKUP,
    memory.MEMORY_SPANS,
    memory.MEMORY_LINK_PROPOSALS,
    memory.SESSION_MEMORY,
    sessions.ACTIVE_SESSIONS,
    memory.CARD_INPUTS,
    memory.COLLECTION,
    memory.CARD_CHANGES,
    memory.BATCH_LIMITS,
    memory.CHANGE_INDEX,
    memory.AUTOMATIC,
    memory.INBOX_PAGING,
    sessions.EXECUTION
    + (
        """CREATE TRIGGER forget_execution AFTER INSERT ON memory_forgotten
        BEGIN DELETE FROM execution_evidence WHERE turn_id=new.turn_id; END""",
    ),
    memory.EVENTS,
    memory.EMBEDDINGS,
    memory.RETENTION,
    memory.EVENT_RANGES,
    memory.EVIDENCE_ROLES,
    memory.BEHAVIOR,
    memory.RAW_RECALL,
    memory.PREDICTION_FEEDBACK,
    memory.SESSION_EVIDENCE,
    memory.ENTITY_MENTIONS,
    memory.INBOX_EXCLUSION,
    workflows.DEMONSTRATIONS,
    workflows.LOOKUP + lineage.WORKFLOW_INVALIDATION,
    skills.TEACHING_SELECTION,
    schedules.NOTICES,
    schedules.FOLLOWUPS,
    memory.SESSION_INDEX,
    lineage.SUMMARY_INPUTS,
    schedules.RUNTIME,
    schedules.LOCAL_DELIVERY,
    schedules.WATCHES,
    schedules.REVIEWS,
    tasks.FEEDBACK + lineage.TASK_FEEDBACK,
    schedules.RUN_LIMITS,
    schedules.ALERTS,
    schedules.EVENTS,
    lineage.FEEDBACK_HOLDS,
    sessions.DATA_ONLY
    + (
        """UPDATE turns SET data_only=1 WHERE (session_id,workspace) IN (
              SELECT i.session_id,s.workspace FROM incoming_events i
              JOIN schedules s ON s.number=i.schedule_number
              WHERE i.session_id IS NOT NULL AND s.kind='event_task')""",
        """DELETE FROM active_sessions WHERE EXISTS (
              SELECT 1 FROM turns t WHERE t.session_id=active_sessions.session_id
              AND t.workspace=active_sessions.workspace AND t.data_only=1)""",
    ),
    schedules.ISOLATE_FILE_REPORTS,
    skills.SKILL_DESCRIPTION_INDEX,
)


def migrate(db: sqlite3.Connection) -> None:
    apply_migrations(db, MIGRATIONS, bootstrap=sessions.LEGACY)


def validate_home(home: Path) -> None:
    """Protect explicit profiles as well as profiles resolved by the CLI."""
    for name in (
        ".",
        STATE_FILE,
        "locks",
        "memories",
        "skills",
        "SOUL.md",
        "memories/USER.md",
        "memories/MEMORY.md",
    ):
        path = home / name
        if path.is_symlink():
            raise ValueError(f"资料路径不能使用符号链接：{path.name}")


@contextmanager
def open_state(home: Path | None) -> Iterator[ProfileConnection]:
    """Initialize the shared schema without opening a session or running jobs."""
    if home is not None:
        validate_home(home)
    with open_database(home, factory=ProfileConnection) as db:
        migrate(db)
        yield db
