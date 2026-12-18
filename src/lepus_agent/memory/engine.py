"""Per-turn memory snapshot. No model calls or database transactions across awaits."""

import logging
import re
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from lepus_agent.shared.lexical import match_query, normalize

from .domains import Domain, domains
from .notes import MemoryStore
from .policy import MemoryPolicy
from .profiles import profiles
from .retrieval import Recall, recall
from .store import AtomicStore, Memory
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
        self.fixed: dict[str, str] = {}
        self.snapshot = Recall(())
        self.group: Topic | None = None
        self.profile_ids: list[str] = []
        self._retrieved: dict[tuple[str, int], Memory] = {}

    def track(self, items: Iterable[Memory]) -> None:
        """Keep retrieval provenance in this turn only, including explicit searches."""
        for item in items:
            self._retrieved[item.id, item.version] = item

    def citations(
        self, *texts: str, replay: Iterable[tuple[str | None, int | None, str]] = ()
    ) -> list[tuple[str | None, int | None]]:
        """An incidental search hit or a shared keyword is insufficient attribution."""
        cited = {
            ref for text in texts for ref in re.findall(r"[a-f0-9]{32} v[0-9]+", text)
        }

        def quoted(key: str, version: int, content: str) -> bool:
            return f"{key} v{version}" in cited or any(
                content == text or (len(content) >= 8 and content in text)
                for text in texts
            )

        matches: dict[tuple[str | None, int | None], None] = {}
        for item in self._retrieved.values():
            if quoted(item.id, item.version, item.content):
                matches[item.id, item.version] = None
        for key, version, content in replay:
            if key is None or version is None:
                # The structured text is gone. Preserve the existing NULL
                # barrier for a verbatim repeat of the prior final answer.
                if (
                    content
                    and len(content) >= 8
                    and any(content in text for text in texts)
                ):
                    matches[None, None] = None
            elif quoted(key, version, content):
                matches[key, version] = None
        return list(matches)

    def prepare(self, prompt: str) -> None:
        if self.policy.read != "auto":
            return
        for target in ("user", "memory"):
            text = self.notes.read(target, bounded=True)
            if text:
                self.fixed[target] = text
        query = normalize(prompt[:4000])
        try:
            selected = [
                p for p in profiles(self.store, self.fixed.get("user", "")) if p.active
            ]
            selected.sort(
                key=lambda p: (
                    p.key not in query,
                    p.status != "declared",
                    -p.sources[0].rowid,
                )
            )
            self.profile_ids = [p.id for p in selected[:4]]
            if len(prompt) > 4000 or not match_query(prompt):
                return
            self.snapshot = recall(
                self.store,
                prompt,
                graph=self.policy.graph,
                lifecycle=self.policy.lifecycle,
                automatic=True,
            )
            # An explicit domain can match even if its name is absent from L0 text.
            if matches := domains(self.store, query=query, limit=1):
                self.group = matches[0]
                return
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
                self.group = matches[0] if matches else None
        except sqlite3.OperationalError:
            logger.warning("记忆检索暂不可用，跳过本轮自动召回")
            self.invalidate()

    def invalidate(self) -> None:
        self.snapshot = Recall(())
        self.group = None
        self.profile_ids = []

    def references(self) -> list[str]:
        if self.policy.read != "auto":
            return []
        user = self.notes.read("user", bounded=True)
        result = [
            f"## {self.notes.targets[key][0]}\n{text}"
            for key, text in self.fixed.items()
            if key != "user" or text == user
        ]
        if not (self.profile_ids or self.snapshot.hits or self.group):
            return result
        try:
            return result + self._current(user)
        except sqlite3.OperationalError:
            logger.warning("记忆复核失败，跳过本轮结构化记忆")
            return result

    def _current(self, user: str) -> list[str]:
        # Re-check exact versions and review decisions. New data waits until
        # the next turn; invalidated evidence disappears on the next model step.
        result = []
        covered: set[str] = set()
        current = profiles(self.store, user)
        active = {p.id: p for p in current if p.active}
        blocked = {
            (p.workspace, normalize(p.signal))
            for p in current
            if p.conflict or p.status == "rejected"
        }
        for key in self.profile_ids:
            if p := active.get(key):
                result.append(p.reference())
                self.track(p.sources)
                covered.update(m.id for m in p.sources)

        def eligible(m: Memory) -> bool:
            return (
                not m.declared
                and m.id not in covered
                and (m.workspace, normalize(m.signal)) not in blocked
            )

        hits = []
        for hit in self.snapshot.hits:
            if not eligible(hit.memory):
                continue
            try:
                item = self.store.get(hit.memory.id)
            except ValueError:
                continue
            if item == hit.memory:
                hits.append(hit)

        # Keep the strongest direct hit, then compact the other evidence.
        if hits and len(covered) < 8:
            first = hits.pop(0)
            result.append(first.reference())
            self.track([first.memory])
            covered.add(first.memory.id)
        if self.group and len(covered) < 8:
            lookup = domains if isinstance(self.group, Domain) else topics
            matches = lookup(self.store, self.group.label, limit=1)
            if matches and matches[0].revision == self.group.revision:
                excluded = tuple(m.id for m in self.group.members if not eligible(m))
                members = [m for m in self.group.members if m.id not in excluded][
                    : 8 - len(covered)
                ]
                if members:
                    self.track(members)
                    result.append(
                        matches[0].describe(
                            exclude=excluded,
                            limit=len(members),
                            lifecycle=self.policy.lifecycle,
                        )
                    )
                    covered.update(m.id for m in members)
        for hit in hits:
            if hit.memory.id not in covered and len(covered) < 8:
                result.append(hit.reference())
                self.track([hit.memory])
                covered.add(hit.memory.id)
        return result
