"""Terminal review queue shared by the local commands, CLI and TUI."""

import sqlite3
from pathlib import Path

from .candidates import Candidate, decide, pending
from .display import describe
from .links import LinkProposal, decide_link, pending_links
from .policy import MemoryPolicy
from .store import AtomicStore, Clock, system_time

type ReviewItem = Candidate | LinkProposal


def pending_reviews(
    db: sqlite3.Connection,
    workspace: Path,
    policy: MemoryPolicy,
    *,
    now: Clock = system_time,
) -> list[ReviewItem]:
    return [
        *pending(db, workspace, policy, now=now),
        *pending_links(db, workspace, policy, now=now),
    ]


def review(
    store: AtomicStore,
    policy: MemoryPolicy,
    candidate_id: str,
    *,
    approve: bool,
    action: str | None = None,
    target_memory_id: str | None = None,
    target_version: int | None = None,
    verbose: bool = False,
) -> str:
    workspace = Path(store.workspace)
    if candidate_id.startswith("link-"):
        if any(v is not None for v in (action, target_memory_id, target_version)):
            raise ValueError("审核关系只能批准或拒绝，不能替换目标")
        decide_link(
            store.db, workspace, policy, candidate_id, approve=approve, now=store.now
        )
        return "已关联两条记忆" if approve else "已拒绝关联，保留两条记忆"
    item = decide(
        store.db,
        workspace,
        policy,
        candidate_id,
        approve=approve,
        action=action,
        target_memory_id=target_memory_id,
        target_version=target_version,
        now=store.now,
    )
    if not item:
        return "已拒绝候选"
    return describe(item) if verbose else f"已保存记忆 {item.id} v{item.version}"
