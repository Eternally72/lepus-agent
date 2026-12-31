"""Local session memory operations with no model calls or conversation side effects."""

import asyncio
from pathlib import Path

from lepus_agent.memory import inbox, session_index, transcript
from lepus_agent.memory.notes import MemoryStore
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.memory.session_index import SessionMemory
from lepus_agent.memory.store import Clock, system_time
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.transaction import new_transaction

from .migrations import validate_home


def maintenance_due(
    home: Path,
    workspace: Path,
    policy: MemoryPolicy,
    *,
    min_age: float,
    now: Clock = system_time,
) -> bool:
    """Probe before opening a provider. Only queued conversations justify another batch."""
    if not policy.collects_sessions:
        return False
    validate_home(home)
    with open_readonly(home) as db:
        return db is not None and inbox.has_ready_session(
            db, str(workspace.resolve()), now(), min_age
        )


def read_sessions(
    home: Path, workspace: Path, instant: float, policy: MemoryPolicy = DEFAULT_POLICY
) -> SessionMemory:
    if policy.read == "off":
        raise ValueError("已关闭长期记忆读取")
    validate_home(home)
    workspace = workspace.resolve()
    notes = MemoryStore(home / "memories")
    user = notes.read("user", bounded=True)
    with open_readonly(home) as db:
        items, pending, index = (), 0, ""
        if db is not None and transcript.available(db):
            with new_transaction(db, write=False):
                items = session_index.recent(db, str(workspace), limit=50)
                index = session_index.outline(
                    session_index.headings(
                        db, str(workspace), profiles=policy.profiles
                    ),
                    profiles=policy.profiles,
                )
                pending = db.execute(
                    """SELECT count(*) FROM memory_summary_inputs a
                       JOIN memory_inbox i USING(turn_id) WHERE a.workspace=?""",
                    (str(workspace),),
                ).fetchone()[0]
        return SessionMemory(
            instant,
            unprocessed=pending,
            user=user,
            summaries=items,
            index=index,
            memory=notes.read("memory", bounded=True),
        )


def forget_summary(
    number: int, *, home: Path, workspace: Path, policy: MemoryPolicy = DEFAULT_POLICY
) -> int:
    """Withdraw one revision and its approved inputs, retaining ordinary chat history."""
    from .runtime import Operation, open_runtime

    if policy.read == "off" or policy.write == "off":
        raise ValueError("移除摘要需要开启记忆读写")
    if type(number) is not int or not 1 <= number < 2**63:
        raise ValueError("请输入有效的摘要编号")
    validate_home(home)
    with open_runtime(home, operation=Operation.MEMORY) as db:
        count = session_index.forget(db, str(workspace.resolve()), number)
        db.finish_forget()
        return count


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
        read_sessions, home.absolute(), workspace.resolve(), now(), policy
    )


def read_history_matches(
    query: str, *, home: Path, workspace: Path, policy: MemoryPolicy, limit: int
) -> tuple[transcript.HistoryHit, ...]:
    if policy.read == "off" or not policy.retrieval.raw_recall:
        raise ValueError("已关闭历史原文检索")
    if not isinstance(query, str) or not 0 < len(query.strip()) <= 4000:
        raise ValueError("请输入 1～4000 字的检索词")
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("检索数量应为 1～20")
    validate_home(home)
    with open_readonly(home) as db:
        if db is None or not transcript.available(db):
            return ()
        with new_transaction(db, write=False):
            return transcript.search(db, str(workspace.resolve()), query, limit=limit)


async def search_history(
    query: str,
    *,
    home: Path,
    workspace: Path,
    policy: MemoryPolicy = DEFAULT_POLICY,
    limit: int = 8,
) -> tuple[transcript.HistoryHit, ...]:
    """Explicit, local-only search. Never called by the agent or its tools."""
    return await asyncio.to_thread(
        read_history_matches,
        query,
        home=home.absolute(),
        workspace=workspace.resolve(),
        policy=policy,
        limit=limit,
    )


def read_summary(
    home: Path,
    workspace: Path,
    session_id: str,
    policy: MemoryPolicy,
    number: int | None = None,
) -> session_index.SessionSummary | None:
    if policy.read == "off":
        raise ValueError("已关闭长期记忆读取")
    validate_home(home)
    with open_readonly(home) as db:
        if db is None or not transcript.available(db):
            return None
        root = str(workspace.resolve())
        if number is None:
            return session_index.current(db, root, session_id)
        items = session_index.related(db, root, f"#{number}", limit=1)
        return next(iter(items), None)
