"""Inspect session memory without running models, opening a session or writing data."""

import asyncio
from pathlib import Path

from lepus_agent.memory.network import SessionMemory, inspect_sessions
from lepus_agent.memory.notes import MemoryStore
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.memory.store import AtomicStore, Clock, system_time
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.transaction import new_transaction

from .migrations import validate_home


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
