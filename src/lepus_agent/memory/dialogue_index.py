"""Bind a transcript to the exact visible L0 versions used to build it."""

from collections.abc import Iterable
from dataclasses import replace

from lepus_agent.shared.lexical import normalize

from .dialogue import DialogueRanker, DialogueTurn, Similarity
from .identifiers import IDENTIFIER
from .lifecycle import assess
from .policy import MemoryPolicy
from .retrieval import Hit, Recall, focus_property
from .store import COLUMNS, TABLES, AtomicStore, Memory


class DialogueIndex:
    """An optional accelerator for a complete, ordered, read-only import.

    The local scorer maps a question to cosine similarities by zero-based
    turn position. No scores or content from the scorer enter the prompt.
    """

    def __init__(
        self,
        entries: Iterable[tuple[Memory, DialogueTurn]],
        *,
        similarity: Similarity | None = None,
    ):
        items, turns = [], []
        for item, turn in entries:
            if not (
                turn.session
                and turn.speaker.strip()
                and turn.text.strip()
                and item.content.endswith(turn.text.rstrip())
            ):
                raise ValueError("对话来源缺少会话、发言人或匹配的原文")
            items.append(item)
            turns.append(turn)
        if not items or len({m.id for m in items}) != len(items):
            raise ValueError("请提供非空且不重复的对话来源")
        self._items = tuple(items)
        self._snapshot = {m.rowid: m for m in items}
        self._ranker = DialogueRanker(turns)
        self._similarity = similarity

    def _matches(self, store: AtomicStore, now: float) -> bool:
        where, params = store.view(at=now).predicate()
        rows = store.db.execute(
            f"SELECT {COLUMNS} FROM {TABLES} WHERE {where} LIMIT ?",
            (*params, len(self._items) + 1),
        ).fetchall()
        return len(rows) == len(self._items) and all(
            self._snapshot.get(row[0]) == store.memory(row) for row in rows
        )

    def recall(
        self, store: AtomicStore, query: str, policy: MemoryPolicy
    ) -> Recall | None:
        # The normal retriever owns explicit identifiers and alias lookups.
        exact = normalize(query)
        if (
            policy.read != "auto"
            or IDENTIFIER.search(exact)
            or any(exact in m.aliases for m in self._items if m.aliases_json != "[]")
        ):
            return None
        now = store.now()
        with store.trace.span("memory.dialogue") as info:
            if not self._matches(store, now):
                info["fallback"] = "snapshot_changed"
                return None
            scores = self._similarity(query) if self._similarity else None
            config = policy.retrieval
            adaptive = policy.graph_mode == "auto" and bool(
                config.graph_weight and config.graph_max_sources
            )
            plan = self._ranker.plan(query) if adaptive else None
            if plan and plan.historical:
                config = replace(config, freshness_weight=0.0)
            signals = [
                assess(m, now, config=config) if policy.lifecycle else None
                for m in self._items
            ]
            stages = {} if store.trace else None
            picks = self._ranker.select(
                query,
                config,
                graph=policy.graph_mode != "off",
                plan=plan,
                refine=self._similarity,
                similarities=scores,
                weights=[s.multiplier if s else 1.0 for s in signals],
                stages=stages,
            )
            hits = []
            for pick in picks:
                i = pick.index
                path = tuple(
                    self._items[k].id if isinstance(k, int) else k for k in pick.path
                )
                signal = signals[i]
                base = (
                    pick.score / signal.multiplier
                    if signal and signal.multiplier
                    else pick.score
                )
                hits.append(
                    Hit(self._items[i], path, pick.lexical_rank, None, base, signal)
                )
            similarities = {
                h.memory.id: p.similarity for h, p in zip(hits, picks, strict=True)
            }
            hits, lookup = focus_property(
                store,
                store.view(at=now),
                query,
                hits,
                config,
                policy.lifecycle,
                now,
                info,
                adaptive=adaptive,
            )
            hits = hits[: config.recall_limit]
            if any(self._snapshot.get(h.memory.rowid) != h.memory for h in hits):
                info["fallback"] = "snapshot_changed"
                return None
            if stages is not None:
                for name, positions in stages.items():
                    info[name] = [
                        (self._items[i].id, self._items[i].version)
                        for i in sorted(positions)
                    ]
                info.update(
                    records=len(self._items),
                    multihop=plan is not None,
                    freshness_weight=config.freshness_weight,
                    semantic_count=len(scores) if scores else 0,
                    selected=[
                        {
                            "id": h.memory.id,
                            "version": h.memory.version,
                            "path": h.path,
                            "lexical_rank": h.lexical_rank,
                            "similarity": similarities.get(h.memory.id),
                            "score": h.score,
                        }
                        for h in hits
                    ],
                )
            selected = {h.memory.id for h in hits}
            bridges = tuple(
                self._items[i]
                for i in dict.fromkeys(k for p in picks for k in p.path[:-1:2])
                if self._items[i].id not in selected
            )
            return Recall(tuple(hits), lookup=lookup, bridges=bridges)
