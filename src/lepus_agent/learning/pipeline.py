"""One post-turn route. Storage failures must not send a statement to another domain."""

import logging
import sqlite3
from pathlib import Path

from lepus_agent.core.context import ContextBudget
from lepus_agent.events import RunEvents
from lepus_agent.memory.candidates import extract_candidates
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.store import AtomicStore, Clock, system_time
from lepus_agent.provider.base import ModelProvider
from lepus_agent.provider.observed import observed as observed_provider
from lepus_agent.skills.monitoring import monitor_turn
from lepus_agent.skills.observations import observe_turn
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.tools import ToolPolicy
from lepus_agent.tracing import Trace

from .observation import Observation
from .sources import UserSource

logger = logging.getLogger(__name__)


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
    now: Clock = system_time,
    trace: Trace | None = None,
    diagnostics: dict | None = None,
) -> None:
    """Run optional work only after the main turn has reached its terminal state."""
    trace = trace if trace is not None else Trace(None)
    info = diagnostics if diagnostics is not None else {}
    extract = completed and memory.can_extract(tools.overrides if tools else {})
    if not completed:
        info["extraction"] = "not_committed"
    elif memory.write != "review":
        info["extraction"] = "disabled"
    elif not extract:
        info["extraction"] = "permission_denied"
    elif db.in_transaction:
        info["extraction"] = "transaction"
    if db.in_transaction or not (skills.observing or extract):
        return
    try:
        source = UserSource(
            str(workspace.resolve()), events.session_id, events.turn_id, prompt
        )
        if skills.observing:
            observed = Observation.read(prompt)
            # Only a direct statement can narrow memory extraction. Classify
            # before writing the skill ledger, independent of tool outcomes.
            extract = extract and observed.user.route in {None, "memory"}
            if not extract:
                info.setdefault("extraction", "ineligible")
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
            info["extraction"] = "attempted"
            await extract_candidates(
                AtomicStore(db, workspace, events.turn_id, now=now, on_trace=trace),
                observed_provider(provider, trace, "memory_extraction"),
                events,
                budget.window - budget.output,
                expected=source,
                config=memory.extraction,
                match_existing=memory.read == "auto",
            )
    except Exception as exc:  # noqa: BLE001 - never replay a committed turn or mask its failure
        info["failure"] = type(exc).__name__
        logger.warning("学习处理失败（%s）", type(exc).__name__)
