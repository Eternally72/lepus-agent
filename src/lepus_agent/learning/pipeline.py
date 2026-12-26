"""One post-turn route. Storage failures must not send a statement to another domain."""

import logging
import sqlite3
from pathlib import Path

from lepus_agent.core.context import ContextBudget
from lepus_agent.events import RunEvents
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.privacy import declined
from lepus_agent.memory.withdrawal import target
from lepus_agent.provider.base import ModelProvider
from lepus_agent.provider.observed import observed as observed_provider
from lepus_agent.skills.monitoring import monitor_turn
from lepus_agent.skills.observations import observe_turn
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.tools import ToolPolicy
from lepus_agent.tracing import Trace

from .observation import Observation

logger = logging.getLogger(__name__)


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
    memory: MemoryPolicy, skills: SkillPolicy, tools: ToolPolicy | None, prompt: str
) -> bool:
    """Gate the durable queue before the turn commits. Never backfill older sessions."""
    return (
        memory.collects_sessions
        and memory.can_extract(tools.overrides if tools else {})
        and not declined(prompt)
        and (
            not skills.observing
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
    if db.in_transaction or not (skills.observing or extract):
        return
    try:
        if skills.observing:
            observed = Observation.read(prompt)
            await observe_turn(
                db,
                workspace,
                events,
                observed,
                observed_provider(provider, trace, "skill_observation"),
                skills,
                budget,
            )
            monitor_turn(db, home, workspace, events, skills)
        if extract:
            queued = db.execute(
                "SELECT 1 FROM memory_inbox WHERE turn_id=?", (events.turn_id,)
            ).fetchone()
            info["extraction"] = "queued" if queued else "ineligible"
    except Exception as exc:  # noqa: BLE001 - never replay a committed turn or mask its failure
        info["failure"] = type(exc).__name__
        logger.warning("学习处理失败（%s）", type(exc).__name__)
