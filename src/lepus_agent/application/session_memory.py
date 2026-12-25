"""Inspect session memory without running models, opening a session or writing data."""

import asyncio
from pathlib import Path

from lepus_agent.memory import inbox, retention, semantic
from lepus_agent.memory.network import SessionMemory, inspect_sessions
from lepus_agent.memory.notes import MemoryStore
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.memory.store import AtomicStore, Clock, system_time
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.transaction import new_transaction

from .migrations import validate_home


def maintenance_due(
    home: Path,
    workspace: Path,
    policy: MemoryPolicy,
    *,
    min_age: float,
    queue_only: bool = False,
    now: Clock = system_time,
) -> bool:
    """Probe before opening a provider. Only queued conversations justify another batch."""
    if not policy.collects_sessions:
        return False
    validate_home(home)
    with open_readonly(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='memory_inbox'"
            ).fetchone()
        ):
            return False
        instant = now()
        if inbox.has_ready_session(db, str(workspace), instant, min_age):
            return True
        if queue_only or policy.read != "auto":
            return False
        if (
            policy.write == "auto"
            and policy.lifecycle
            and retention.due(db, workspace, instant)
        ):
            return True
        return policy.retrieval.semantic and semantic.needs_index(
            db, workspace, home, instant, raw_recall=policy.retrieval.raw_recall
        )


def read_sessions(home: Path, workspace: Path, instant: float) -> SessionMemory:
    validate_home(home)
    user = MemoryStore(home / "memories").read("user", bounded=True)
    with open_readonly(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='memory_spans'"
            ).fetchone()
        ):
            return SessionMemory(instant, user=user)
        with new_transaction(db, write=False):
            return inspect_sessions(
                AtomicStore(db, workspace, "inspect", now=lambda: instant),
                instant,
                user,
            )


async def session_memory(
    *,
    home: Path,
    workspace: Path,
    policy: MemoryPolicy = DEFAULT_POLICY,
    now: Clock = system_time,
) -> SessionMemory:
    if policy.read == "off":
        raise ValueError("已关闭长期记忆读取")
    return await asyncio.to_thread(
        read_sessions, home.absolute(), workspace.resolve(), now()
    )
