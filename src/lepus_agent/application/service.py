"""Drive durable project work independently of the lifetime of either terminal."""

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from time import time
from uuid import uuid4

from lepus_agent.provider.base import ModelProvider, ProviderError
from lepus_agent.schedules.runtime import instruction, register, report, worker_lock
from lepus_agent.storage.locks import exclusive_lock

from .migrations import open_state, validate_home
from .schedule_history import has_work
from .scheduling import _timestamp, run_due_schedules

logger = logging.getLogger(__name__)
type Dispatch = Callable[[str], Awaitable[None]]


async def serve_runtime(
    provider: ModelProvider | None = None,
    *,
    home: Path,
    workspace: Path,
    now: Callable[[], float] = time,
    wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
    **options,
) -> None:
    """Run until stop/cancellation. Caller owns the provider and the event loop."""
    home, workspace = home.absolute(), workspace.resolve()

    async def dispatch(instance: str) -> None:
        await run_due_schedules(
            provider,
            home=home,
            workspace=workspace,
            now=now,
            runtime_id=instance,
            **options,
        )

    await serve(home, workspace, dispatch, now=now, wait=wait)


async def serve(
    home: Path,
    workspace: Path,
    dispatch: Dispatch,
    *,
    now: Callable[[], float] = time,
    wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
    instance: str | None = None,
) -> None:
    """Never hold a transaction across a wait or create a provider during an idle tick."""
    home, workspace = home.absolute(), workspace.resolve()
    validate_home(home)
    project = str(workspace)
    instance = instance or uuid4().hex
    with (
        exclusive_lock(home, worker_lock(workspace), busy="当前项目的助理已在运行"),
        open_state(home) as db,
    ):
        last = _timestamp(now)
        register(db, project, instance, last)
        phase = "idle"
        retry_at = None

        def mark(state: str, stamp: float) -> None:
            nonlocal phase, last
            if state != phase or abs(stamp - last) >= 60:
                report(db, project, instance, state, stamp)
                phase, last = state, stamp

        try:
            while True:
                stamp = _timestamp(now)
                desired, wake = instruction(db, project, instance, stamp)
                if desired == "stop":
                    break
                if desired == "sleep":
                    retry_at = None
                    mark("sleeping", stamp)
                    await wait(min(5.0, wake - stamp) if wake is not None else 5.0)
                    continue
                if retry_at is not None and stamp < retry_at:
                    mark("unavailable", stamp)
                elif has_work(home, workspace, stamp):
                    mark("busy", stamp)
                    try:
                        await dispatch(instance)
                    except (ValueError, ProviderError, OSError, sqlite3.Error) as exc:
                        # Claims are durable. Never retry an individual model action here.
                        logger.warning("暂时无法调度（%s）", type(exc).__name__)
                        retry_at = _timestamp(now) + 60
                        mark("unavailable", _timestamp(now))
                    else:
                        retry_at = None
                        mark("idle", _timestamp(now))
                    if instruction(db, project, instance, _timestamp(now))[0] != "run":
                        continue
                else:
                    mark("idle", stamp)
                await wait(5.0)
        finally:
            mark("stopped", last)
