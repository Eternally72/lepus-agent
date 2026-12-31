"""Acquire a profile, recover pending erasures and release resources on exit."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from lepus_agent.memory.store import AtomicStore, Clock, system_time
from lepus_agent.sessions.locks import session_lock
from lepus_agent.skills.store import SkillRegistry
from lepus_agent.storage.locks import exclusive_lock
from lepus_agent.tracing import Observer

from .migrations import open_state, validate_home
from .session import AgentSession
from .task_lifecycle import expire_tasks


class Operation(StrEnum):
    """Independent profile-wide locks for local jobs, separate from chat writers."""

    MEMORY = "memory"
    SKILLS = "skills"
    INSTALL = "install"
    LEARNING = "learning"
    IDLE = "idle"


@contextmanager
def open_runtime(
    home: Path, *, operation: Operation | None = None
) -> Iterator[sqlite3.Connection]:
    """Open one initialized connection for a turn or a local operation."""
    if operation is not None:
        validate_home(home)
    guard = (
        exclusive_lock(
            home,
            f"operation-{operation.value}",
            busy="同类本地操作正在运行，请稍后重试",
        )
        if operation is not None
        else nullcontext()
    )
    with guard, open_state(home) as db:
        db.finish_forget()
        expire_tasks(db, home)
        yield db


@contextmanager
def open_session(
    home: Path, session_id: str, workspace: Path | None = None
) -> Iterator[AgentSession]:
    with open_turn_session(home, session_id, workspace) as (session, _):
        yield session


@contextmanager
def open_turn_session(
    home: Path, session_id: str, workspace: Path | None
) -> Iterator[tuple[AgentSession, Callable[[], None]]]:
    """A committed turn may release its writer before optional analysis ends."""
    validate_home(home)
    with ExitStack() as writer:
        writer.enter_context(session_lock(home, session_id, workspace))
        with open_runtime(home) as db:
            yield AgentSession(db, session_id, workspace), writer.close


@contextmanager
def open_local_memory(
    home: Path,
    *,
    workspace: Path | None = None,
    now: Clock = system_time,
    on_trace: Observer | None = None,
) -> Iterator[AtomicStore]:
    with open_runtime(home, operation=Operation.MEMORY) as db:
        yield AtomicStore(
            db,
            workspace or Path.cwd(),
            f"local-{uuid4().hex}",
            now=now,
            on_trace=on_trace,
        )


@contextmanager
def open_registry(
    home: Path,
    *,
    workspace: Path | None = None,
    operation: Operation = Operation.SKILLS,
) -> Iterator[SkillRegistry]:
    with open_runtime(home, operation=operation) as db:
        yield SkillRegistry(db, home, workspace or Path.cwd())
