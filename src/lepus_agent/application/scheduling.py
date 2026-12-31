"""Explicit dispatch. Release all SQLite transactions before awaiting the Agent."""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import time

from lepus_agent.application.agent import run_agent
from lepus_agent.application.migrations import open_state
from lepus_agent.core.context import DEFAULT_BUDGET, ContextBudget
from lepus_agent.core.loop import StepLimitExceeded
from lepus_agent.events import RunEvent
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.observability.limits import TokenLimitExceeded, TokenLimits
from lepus_agent.observability.pricing import ModelPrice
from lepus_agent.provider.base import ModelProvider, ProviderError
from lepus_agent.schedules.dispatch import WorkMode, claim, due_plans
from lepus_agent.schedules.watch import inspect_change
from lepus_agent.skills.policy import DEFAULT_SKILL_POLICY, SkillPolicy
from lepus_agent.storage.locks import try_exclusive_lock
from lepus_agent.tools import Permission, ToolPolicy

from .deferred import ReviewRequired, ceiling
from .followups import restrict_followup
from .schedule_history import (
    ScheduleRun,
    claimed_run,
    dispatch_lock,
    finish,
    recover,
)


def _timestamp(now: Callable[[], float]) -> float:
    value = now()
    if type(value) not in (int, float):
        raise ValueError("调度时钟须返回 Unix 时间戳")
    try:
        datetime.fromtimestamp(value, UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("调度时钟超出时间范围") from exc
    return value


async def run_due_schedules(
    provider: ModelProvider | None = None,
    *,
    home: Path,
    workspace: Path,
    now: Callable[[], float] = time,
    policy: ToolPolicy | None = None,
    limits: TokenLimits | None = None,
    record_runs: bool = False,
    on_event: Callable[[RunEvent], None] | None = None,
    budget: ContextBudget = DEFAULT_BUDGET,
    max_steps: int = 3,
    detect_loops: bool = True,
    memory_policy: MemoryPolicy = DEFAULT_POLICY,
    skill_policy: SkillPolicy = DEFAULT_SKILL_POLICY,
    price: ModelPrice | None = None,
    runtime_id: str | None = None,
    include_local: bool = True,
) -> list[ScheduleRun]:
    """Claim each due task once and local events in small batches. Never prompt."""
    if (
        type(max_steps) is not int
        or max_steps < 1
        or type(detect_loops) is not bool
        or type(record_runs) is not bool
        or type(include_local) is not bool
        or (not include_local and provider is None)
    ):
        raise ValueError("调度执行参数无效")
    host = policy or ToolPolicy()
    unattended = replace(
        host,
        confirm=None,
        review_install=None,
        overrides={
            **host.overrides,
            "memory": Permission.DENY,
            "memory_write": Permission.DENY,
        },
    )
    # A tick replays a standing instruction. It isn't a new statement from the
    # user, a profile edit, a correction, or another independent demonstration.
    memory_policy = replace(memory_policy, write="off")
    skill_policy = replace(skill_policy, learning="off")
    # Bind both paths before the first await. A provider may change the host cwd.
    home = home.absolute()
    workspace = workspace.resolve()
    project = str(workspace)
    cutoff = _timestamp(now)
    with (
        open_state(home) as db,
        try_exclusive_lock(home, dispatch_lock(workspace)) as acquired,
    ):
        if not acquired:
            return []
        recover(db, project)
        results = []
        mode: WorkMode = "all" if include_local else "model"
        if provider is None:
            mode = "local"
        for number, kind in due_plans(db, project, cutoff, mode):
            change = (
                inspect_change(db, number, workspace, home, unattended)
                if kind in ("file_task", "file_notice")
                else None
            )
            item = claim(
                db,
                project,
                number,
                _timestamp(now),
                runtime_id=runtime_id,
                local_only=provider is None,
                change=change,
                review_access=ceiling(unattended) if kind == "review" else None,
            )
            if item is None:
                continue
            prompt, session, access = item.prompt, item.session, item.access
            if prompt is None:
                results.append(claimed_run(db, home, workspace, session))
                continue
            status = "failed"
            try:
                policies = unattended, memory_policy, skill_policy
                if item.data_only:
                    policies = ToolPolicy(data_only=True), memory_policy, skill_policy
                elif item.file:
                    policies = (
                        ToolPolicy(file_scope=item.file),
                        replace(memory_policy, read="off"),
                        replace(skill_policy, activation="off"),
                    )
                elif access is not None:
                    policies = restrict_followup(access, workspace, *policies)
                active_tools, active_memory, active_skills = policies
                await run_agent(
                    prompt,
                    provider,
                    home=home,
                    workspace=workspace,
                    session_id=session,
                    resumable=kind == "review",
                    now=now,
                    policy=active_tools,
                    limits=limits,
                    record_runs=record_runs,
                    on_event=on_event,
                    budget=budget,
                    max_steps=max_steps,
                    detect_loops=detect_loops,
                    memory_policy=active_memory,
                    skill_policy=active_skills,
                    price=price,
                )
            except ReviewRequired:
                status = "review"
            except TokenLimitExceeded:
                status = "blocked"
            except asyncio.CancelledError, KeyboardInterrupt:
                status = "cancelled"
                raise
            except ProviderError, StepLimitExceeded, ValueError, OSError:
                status = "failed"
            else:
                status = "completed"
            finally:
                finish(db, number, session, status)
            results.append(claimed_run(db, home, workspace, session))
        return results
