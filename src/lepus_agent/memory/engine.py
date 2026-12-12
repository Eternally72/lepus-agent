"""Per-turn memory snapshot. No model calls or database transactions across awaits."""

import logging
import sqlite3
from pathlib import Path

from .lexical import match_query
from .notes import MemoryStore
from .policy import MemoryPolicy
from .retrieval import Recall, recall
from .store import AtomicStore

logger = logging.getLogger(__name__)


class MemoryEngine:
    def __init__(
        self,
        db: sqlite3.Connection,
        home: Path,
        workspace: Path,
        turn_id: str,
        policy: MemoryPolicy,
    ):
        self.policy = policy
        self.store = AtomicStore(db, workspace, turn_id)
        self.notes = MemoryStore(home / "memories")
        self.fixed: list[str] = []
        self.snapshot = Recall(())

    def prepare(self, prompt: str) -> None:
        if self.policy.read != "auto":
            return
        for target in ("user", "memory"):
            text = self.notes.read(target, bounded=True)
            if text:
                self.fixed.append(f"## {self.notes.targets[target][0]}\n{text}")
        if len(prompt) > 4000 or not match_query(prompt):
            return
        try:
            self.snapshot = recall(self.store, prompt, graph=self.policy.graph)
        except sqlite3.OperationalError:
            logger.warning("记忆检索暂不可用，跳过本轮自动召回")

    def references(self) -> list[str]:
        # The candidate set is frozen. Never put a superseded version back
        # into the prompt after a tool call or another session's edit.
        result = self.fixed.copy()
        for hit in self.snapshot.hits:
            try:
                item = self.store.get(hit.memory.id)
            except ValueError:
                continue
            if item.version == hit.memory.version:
                result.append(hit.reference())
        return result
