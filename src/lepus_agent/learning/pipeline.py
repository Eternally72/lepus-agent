"""One post-turn route. Storage failures must not send a statement to another domain."""

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.core.context import ContextBudget
from lepus_agent.events import RunEvents
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.privacy import declined, session_collection
from lepus_agent.memory.withdrawal import target
from lepus_agent.provider.base import ModelProvider
from lepus_agent.provider.observed import observed as observed_provider
from lepus_agent.skills.monitoring import monitor_turn
from lepus_agent.skills.observations import observe_turn
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.tools import Permission, ToolPolicy
from lepus_agent.tools.workflows.discovery import observe as observe_workflow
from lepus_agent.tracing import Trace

from . import teaching
from .observation import Observation
from .sources import sensitive

logger = logging.getLogger(__name__)


def _can_observe(
    db: sqlite3.Connection, workspace: Path, session_id: str, prompt: str
) -> bool:
    return (
        not declined(prompt)
        and not sensitive(prompt)
        and session_collection(db, workspace, session_id) == "on"
    )


@dataclass(frozen=True)
class ObservationScope:
    active: bool = False
    workflows: bool = False


def _can_observe_workflows(tools: ToolPolicy | None) -> bool:
    return (
        tools is not None
        and tools.confirm is not None
        and tools.optional_permission("workflow_run") == Permission.ASK
        and tools.overrides.get("workflow_propose") != Permission.DENY
    )


def observation_scope(
    db: sqlite3.Connection,
    workspace: Path,
    session_id: str,
    prompt: str,
    skills: SkillPolicy,
    tools: ToolPolicy | None,
    *,
    checkpoint: dict | None,
    resuming: bool,
) -> ObservationScope:
    """Freeze grants before the model runs. A resume may only narrow them."""
    active = skills.observing and _can_observe(db, workspace, session_id, prompt)
    workflows = active and skills.learning == "auto" and _can_observe_workflows(tools)
    if checkpoint is not None:
        if resuming:
            active = active and checkpoint.get("observation") == skills.learning
            workflows = (
                active and workflows and checkpoint.get("workflow_learning") is True
            )
        checkpoint["observation"] = skills.learning if active else "off"
        checkpoint["workflow_learning"] = workflows
    return ObservationScope(active, workflows)


def withdrawal_allowed(
    memory: MemoryPolicy, tools: ToolPolicy | None, prompt: str
) -> bool:
    overrides = tools.overrides if tools else {}
    return (
        memory.read == "auto"
        and memory.write == "auto"
        and all(
            overrides.get(k, "allow") == "allow"
            for k in ("memory", "memory_write", "memory_search")
        )
        and bool(target(prompt))
    )


def queue_allowed(
    memory: MemoryPolicy,
    skills: SkillPolicy,
    tools: ToolPolicy | None,
    prompt: str,
    *,
    divided: bool = False,
) -> bool:
    """Gate the durable queue before the turn commits. Never backfill older sessions."""
    return (
        memory.collects_sessions
        and memory.can_extract(tools.overrides if tools else {})
        and not declined(prompt)
        and (
            not skills.observing
            or divided
            or Observation.read(prompt).user.route in {None, "memory"}
        )
    )


async def after_turn(
    db: sqlite3.Connection,
    home: Path,
    workspace: Path,
    events: RunEvents,
    prompt: str,
    provider: ModelProvider,
    *,
    completed: bool,
    memory: MemoryPolicy,
    skills: SkillPolicy,
    tools: ToolPolicy | None,
    budget: ContextBudget,
    scope: ObservationScope,
    lesson_mode: teaching.LessonMode | None = None,
    trace: Trace | None = None,
    diagnostics: dict | None = None,
) -> None:
    """Run optional work only after the main turn has reached its terminal state."""
    trace = trace if trace is not None else Trace(None)
    info = diagnostics if diagnostics is not None else {}
    extract = (
        completed
        and memory.collects_sessions
        and memory.can_extract(tools.overrides if tools else {})
    )
    if not completed:
        info["extraction"] = "not_committed"
    elif not memory.collects_sessions:
        info["extraction"] = "disabled"
    elif not extract:
        info["extraction"] = "permission_denied"
    elif db.in_transaction:
        info["extraction"] = "transaction"
    if db.in_transaction or not (scope.active or extract):
        return

    def collecting() -> bool:
        return _can_observe(db, workspace, events.session_id, prompt)

    try:
        if (
            scope.active
            and collecting()
            and not db.execute(
                "SELECT 1 FROM run_events WHERE turn_id=? AND tool_name=? AND kind='tool.denied'",
                (events.turn_id, teaching.TOOL),
            ).fetchone()
        ):
            observed = Observation.read(prompt)

            def can_review() -> bool:
                return collecting() and (
                    tools is None
                    or tools.overrides.get("learn_procedure", Permission.ALLOW)
                    == Permission.ALLOW
                )

            await observe_turn(
                db,
                workspace,
                events,
                observed,
                observed_provider(provider, trace, "skill_observation"),
                skills,
                budget,
                collecting=collecting,
                can_review=can_review if completed and lesson_mode else None,
                can_link=(lambda: scope.workflows and _can_observe_workflows(tools))
                if lesson_mode == "deferred"
                else None,
            )
            if collecting():
                monitor_turn(db, home, workspace, events, skills)
                if completed and scope.workflows and _can_observe_workflows(tools):
                    observe_workflow(db, workspace, events.turn_id)
        if extract:
            queued = db.execute(
                "SELECT 1 FROM memory_inbox WHERE turn_id=?", (events.turn_id,)
            ).fetchone()
            info["extraction"] = "queued" if queued else "ineligible"
    except Exception as exc:  # noqa: BLE001 - never replay a committed turn or mask its failure
        info["failure"] = type(exc).__name__
        logger.warning("学习处理失败（%s）", type(exc).__name__)
