"""A read-only, point-in-time inspection of the local memory layers."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.memory.domains import Domain, domain_views
from lepus_agent.memory.episodes import Episode, episode_views
from lepus_agent.memory.notes import MemoryStore
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.memory.profiles import Profile, resolve_profiles
from lepus_agent.memory.provenance import Evidence, approved_spans
from lepus_agent.memory.snapshot import Edge, edges_for
from lepus_agent.memory.store import (
    COLUMNS,
    TABLES,
    AtomicStore,
    Clock,
    Memory,
    system_time,
)
from lepus_agent.memory.topics import Topic, compact_topics, topic_views
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.transaction import new_transaction

from .migrations import validate_home


@dataclass(frozen=True)
class MemoryLayers:
    as_of: float
    atoms: tuple[Memory, ...] = ()
    topics: tuple[Topic, ...] = ()
    domains: tuple[Domain, ...] = ()
    profiles: tuple[Profile, ...] = ()
    evidence: tuple[Evidence, ...] = ()
    episodes: tuple[Episode, ...] = ()
    links: tuple[Edge, ...] = ()


def _read(
    home: Path, workspace: Path, instant: float, include_links: bool
) -> MemoryLayers:
    validate_home(home)
    with open_readonly(home) as db:
        if db is None:
            return MemoryLayers(instant)
        user = MemoryStore(home / "memories").read("user", bounded=True)
        store = AtomicStore(db, workspace, "inspect", now=lambda: instant)
        with new_transaction(db, write=False):
            where, params = store.view().predicate()
            rows = db.execute(
                f"SELECT {COLUMNS} FROM {TABLES} WHERE {where} ORDER BY m.workspace DESC,v.id DESC",
                params,
            )
            atoms = tuple(store.memory(row) for row in rows)
            subjects = tuple(compact_topics(topic_views(atoms)))
            spans = approved_spans(store, atoms)
            areas = tuple(domain_views(store, atoms=atoms, spans=spans))
            claims = tuple(resolve_profiles(store, user))
            return MemoryLayers(
                instant,
                atoms,
                subjects,
                areas,
                claims,
                spans,
                episode_views(store, atoms, spans),
                tuple(edges_for(store, {m.rowid: f"{m.id}/{m.version}" for m in atoms}))
                if include_links
                else (),
            )


async def memory_layers(
    *,
    home: Path,
    workspace: Path,
    policy: MemoryPolicy = DEFAULT_POLICY,
    now: Clock = system_time,
    include_links: bool = False,
) -> MemoryLayers:
    """Recompute the views in a worker with its own connection and a single clock."""
    if policy.read == "off":
        raise ValueError("已关闭长期记忆读取")
    return await asyncio.to_thread(
        _read, home.absolute(), workspace.resolve(), now(), include_links
    )
