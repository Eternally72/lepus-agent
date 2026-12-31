"""Drive durable project work independently of the lifetime of either terminal."""

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from time import time
from uuid import uuid4

from lepus_agent.provider.base import ModelProvider, ProviderError
from lepus_agent.schedules.alerts import Alerts, NotificationSink
from lepus_agent.schedules.dispatch import deliver_local
from lepus_agent.schedules.runtime import instruction, register, report, worker_lock
from lepus_agent.storage.database import read_timeout
from lepus_agent.storage.locks import exclusive_lock

from .migrations import open_state, validate_home
from .schedule_history import has_work
from .scheduling import _timestamp, run_due_schedules
from .task_lifecycle import expire_tasks

logger = logging.getLogger(__name__)
POLL_SECONDS = 5.0
type Dispatch = Callable[[str], Awaitable[None]]


@contextmanager
def _skip_busy_check() -> Iterator[None]:
    """An unavailable control row must never be interpreted as permission to run."""
    try:
        yield
    except sqlite3.OperationalError as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise
        logger.warning("资料库正在使用，跳过本次调度检查")


async def _dispatch(
    dispatch: Dispatch, instance: str, pulse: Callable[[], None]
) -> None:
    """Run a single batch. Keep timers responsive while waiting for remote I/O."""
    batch = asyncio.ensure_future(dispatch(instance))
    try:
        while not batch.done():
            await asyncio.wait({batch}, timeout=POLL_SECONDS)
            if not batch.done():
                pulse()
        await batch
    finally:
        if not batch.done():
            batch.cancel()
            await asyncio.gather(batch, return_exceptions=True)


async def serve_runtime(
    provider: ModelProvider | None = None,
    *,
    home: Path,
    workspace: Path,
    now: Callable[[], float] = time,
    wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
    notify: NotificationSink | None = None,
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

    await serve(
        home,
        workspace,
        dispatch,
        now=now,
        wait=wait,
        local_only=provider is None,
        notify=notify,
    )


async def serve(
    home: Path,
    workspace: Path,
    dispatch: Dispatch,
    *,
    now: Callable[[], float] = time,
    wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
    instance: str | None = None,
    local_only: bool = False,
    notify: NotificationSink | None = None,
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
        # Keep this control connection responsive during a concurrent writer.
        db.execute("PRAGMA busy_timeout=100")
        alerts = Alerts(db, project, instance, notify)
        phase = "idle"
        retry_at = None

        def mark(state: str, stamp: float) -> None:
            nonlocal phase, last
            if state != phase or abs(stamp - last) >= 60:
                report(db, project, instance, state, stamp)
                phase, last = state, stamp

        def update_inbox(stamp: float) -> None:
            # Expiry uses the snapshot's real retention clock, even when an
            # embedded host uses a synthetic calendar for dispatch. Never touch
            # another workspace's approval or send a stale approval count.
            expire_tasks(db, home, workspace=project)
            alerts.tick(stamp)

        def pulse() -> None:
            stamp = _timestamp(now)
            try:
                mark(phase, stamp)
                if instruction(db, project, instance, stamp)[0] == "run":
                    deliver_local(db, project, instance, stamp)
                    update_inbox(stamp)
            except sqlite3.Error as exc:
                # A busy database must not cancel or retry a running agent.
                logger.warning("稍后再检查本地提醒（%s）", type(exc).__name__)

        def due(stamp: float) -> bool:
            with read_timeout.set(0.1):
                return has_work(
                    home, workspace, stamp, mode="local" if local_only else "all"
                )

        try:
            while True:
                stamp = _timestamp(now)
                delay = POLL_SECONDS
                with _skip_busy_check():
                    desired, wake = instruction(db, project, instance, stamp)
                    if desired == "stop":
                        break
                    if desired == "sleep":
                        retry_at = None
                        mark("sleeping", stamp)
                        if wake is not None:
                            delay = min(delay, wake - stamp)
                    elif retry_at is not None and stamp < retry_at:
                        mark("unavailable", stamp)
                        pulse()
                    elif due(stamp):
                        mark("busy", stamp)
                        try:
                            await _dispatch(dispatch, instance, pulse)
                        except (ValueError, ProviderError, OSError) as exc:
                            # Claims are durable. Never replay an individual model action.
                            logger.warning("暂时无法调度（%s）", type(exc).__name__)
                            retry_at = _timestamp(now) + 60
                            mark("unavailable", _timestamp(now))
                        else:
                            retry_at = None
                            mark("idle", _timestamp(now))
                        if (
                            instruction(db, project, instance, _timestamp(now))[0]
                            != "run"
                        ):
                            continue
                    else:
                        mark("idle", stamp)
                    if desired == "run":
                        update_inbox(_timestamp(now))
                await wait(delay)
        finally:
            with _skip_busy_check():
                mark("stopped", last)
            await alerts.finish()
