"""Per-turn memory snapshot. No model calls or database transactions across awaits."""

import logging
import sqlite3
from pathlib import Path

from .lexical import match_query, normalize
from .notes import MemoryStore
from .policy import MemoryPolicy
from .retrieval import Recall, recall
from .store import AtomicStore
from .topics import Topic, topics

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
        self.topic: Topic | None = None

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
            query = normalize(prompt)
            labels = {
                label
                for hit in self.snapshot.hits
                if hit.lexical_rank
                for label in hit.memory.aliases
                if len(label) >= 2 and label in query
            }
            if labels:
                matches = topics(
                    self.store,
                    min(labels, key=lambda name: (-len(name), name)),
                    limit=1,
                )
                self.topic = matches[0] if matches else None
        except sqlite3.OperationalError:
            logger.warning("记忆检索暂不可用，跳过本轮自动召回")

    def invalidate(self) -> None:
        self.snapshot = Recall(())
        self.topic = None

    def references(self) -> list[str]:
        # The candidate set is frozen. Never put a superseded version back
        # into the prompt after a tool call or another session's edit.
        result = self.fixed.copy()
        covered: set[str] = set()
        for hit in self.snapshot.hits:
            if hit.memory.id in covered or len(covered) >= 8:
                continue
            try:
                item = self.store.get(hit.memory.id)
            except ValueError:
                continue
            if item.version != hit.memory.version:
                continue
            result.append(hit.reference())
            covered.add(item.id)
            # Keep the strongest direct hit intact, then compact the rest
            # of its topic without repeating sources in subsequent hits.
            if len(covered) == 1 and self.topic:
                current = topics(self.store, self.topic.label, limit=1)
                if current and current[0].revision == self.topic.revision:
                    result.append(self.topic.describe(exclude=(item.id,), limit=7))
                    covered.update(
                        [m.id for m in self.topic.members if m.id != item.id][:7]
                    )
        return result
