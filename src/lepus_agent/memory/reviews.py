"""Terminal review queue shared by the local commands, CLI and TUI."""

from pathlib import Path

from .candidates import decide
from .display import describe
from .policy import MemoryPolicy
from .store import AtomicStore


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
