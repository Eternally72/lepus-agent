"""Per-turn memory snapshot. No model calls or database transactions across awaits."""

import logging
import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path

from lepus_agent.learning.lineage import Citation, Source, cited_versions
from lepus_agent.shared.lexical import normalize, query_terms, terms
from lepus_agent.shared.references import MemoryReference
from lepus_agent.tracing import Observer, Trace

from .dialogue import asks_for_suggestions
from .dialogue_index import DialogueIndex
from .domains import Domain, domains
from .grounding import NamedLookup, PropertyLookup, detail_warning, requested_details
from .identifiers import IDENTIFIER, record_text, single_identifier
from .notes import MemoryStore
from .policy import MemoryPolicy
from .profiles import profiles
from .retrieval import Hit, Recall, recall
from .selection import disputed_versions, previous_states
from .store import AtomicStore, Clock, Memory, system_time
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
        *,
        now: Clock = system_time,
        on_trace: Observer | Trace | None = None,
    ):
        self.policy = policy
        self.store = AtomicStore(db, workspace, turn_id, now=now, on_trace=on_trace)
        self.trace = self.store.trace
        self.planned: list[dict] = []
        self.notes = MemoryStore(home / "memories")
        self.fixed: dict[str, str] = {}
        self.snapshot = Recall(())
        self._dialogue = False
        self._recommend = False
        self.previous: dict[str, Memory] = {}
        self.group: Topic | None = None
        self._group_mismatches: set[str] = set()
        self._property: PropertyLookup | NamedLookup | None = None
        self._details: frozenset[str] = frozenset()
        self._searched = False
        self._search_mismatch = False
        self.profile_ids: list[str] = []
        self._background_profiles: set[str] = set()
        self._query_terms: set[str] = set()
        self._retrieved: dict[tuple[str, int], tuple[Memory, bool]] = {}

    def track(self, items: Iterable[Memory], *, search: bool = False) -> None:
        """Keep retrieval provenance in this turn only, including explicit searches."""
        for item in items:
            key = item.id, item.version
            self._retrieved[key] = (
                item,
                search or self._retrieved.get(key, (None, False))[1],
            )
            if search:
                # Keep the tool output intact. Check it against the user's
                # original question, not a possibly much broader tool query.
                self._searched = True
                if self._property and self._property.exclusion(item):
                    self._search_mismatch = True
                if self._details:
                    self._details = self._details.difference(terms(item.content))

    def source_versions(self) -> list[tuple[str, int, int, str, bool]]:
        """References only. A task must reload the original versions before reuse."""
        return [
            (item.id, item.version, item.latest, item.status(), searched)
            for item, searched in self._retrieved.values()
        ]

    def restore_sources(self, versions) -> None:
        for key, version, latest, status, searched in versions:
            item = self.store.get(key, version=version, history=True)
            if item.latest != latest or item.status() != status:
                raise ValueError("引用的记忆已变化，不能继续原任务")
            self.track([item], search=searched)

    def citations(self, *texts: str, replay: Iterable[Source] = ()) -> list[Citation]:
        retrieved = (
            (item.id, item.version, item.content)
            for item, _ in self._retrieved.values()
        )
        return cited_versions(*texts, retrieved=retrieved, replay=replay)

    def prepare(
        self,
        prompt: str,
        *,
        source_sessions: Mapping[str, str] | None = None,
        dialogue: DialogueIndex | None = None,
    ) -> None:
        self.invalidate()
        self.fixed.clear()
        if self.policy.read != "auto":
            return
        with self.trace.span("memory.fixed"):
            for target in ("user", "memory"):
                text = self.notes.read(target, bounded=True)
                if text:
                    self.fixed[target] = text
        query = normalize(prompt[:4000])
        try:
            if len(prompt) <= 4000:
                self._query_terms = set(query_terms(query))
            searchable = bool(self._query_terms)
            if searchable:
                transcript = (
                    dialogue.recall(self.store, prompt, self.policy)
                    if dialogue
                    else None
                )
                self._dialogue = transcript is not None
                self._recommend = self._dialogue and asks_for_suggestions(prompt)
                self.snapshot = transcript or recall(
                    self.store,
                    prompt,
                    graph=self.policy.graph,
                    lifecycle=self.policy.lifecycle,
                    automatic=True,
                    config=self.policy.retrieval,
                    source_sessions=source_sessions,
                )
                self.previous = previous_states(
                    self.store,
                    query,
                    (h.memory for h in self.snapshot.hits if h.direct),
                )
                if not self.previous and all(h.direct for h in self.snapshot.hits):
                    self._property = (
                        PropertyLookup.from_query(query) or self.snapshot.lookup
                    )
                self._details = requested_details(prompt)
            with self.trace.span("memory.upper") as info:
                selected = []
                if self.policy.profiles:
                    claims = profiles(self.store, self.fixed.get("user", ""))
                    selected = [p for p in claims if p.active]
                    if self.trace:
                        info.update(
                            conflicts=sum(bool(p.conflict) for p in claims),
                            rejected=sum(p.status == "rejected" for p in claims),
                        )
                    selected.sort(
                        key=lambda p: (
                            p.key not in query,
                            p.status != "declared",
                            -p.sources[0].rowid,
                        )
                    )
                    self.profile_ids = [p.id for p in selected[:4]]
                    if not self._recommend:
                        self._background_profiles = {
                            p.id for p in selected[:4] if p.key not in query
                        }
                if (
                    searchable
                    and not self.previous
                    and not (
                        isinstance(self._property, NamedLookup)
                        and self._property.bridges
                    )
                ):
                    self.group = self._group(query)
                    if (
                        self.group
                        and self.policy.graph_mode == "auto"
                        and self.policy.retrieval.graph_weight
                        and (identifier := single_identifier(query))
                    ):
                        # Summaries are direct evidence. Explicit paths are
                        # verified independently and can cross record IDs.
                        self._group_mismatches = {
                            m.id
                            for m in self.group.members
                            if identifier not in IDENTIFIER.findall(record_text(m))
                        }
                if self.trace:
                    self.planned = [
                        MemoryReference("", "L3", _ids(p.sources), p.id).metadata()
                        for p in selected[:4]
                    ]
                    self.planned.extend(
                        MemoryReference(
                            "", "L0", _ids((self.previous.get(h.memory.id, h.memory),))
                        ).metadata()
                        for h in self.snapshot.hits
                    )
                    if self.group:
                        self.planned.append(
                            MemoryReference(
                                "",
                                self._level,
                                _ids(self.group.members),
                                self.group.revision,
                            ).metadata()
                        )
                    info.update(
                        planned=tuple(p.copy() for p in self.planned),
                        searchable=searchable,
                        previous_versions=len(self.previous),
                        profile_overflow=len(selected[4:]),
                        topics=self.policy.topics,
                        domains=self.policy.domains,
                        profiles=self.policy.profiles,
                    )
        except sqlite3.OperationalError:
            logger.warning("记忆检索暂不可用，跳过本轮自动召回")
            self.invalidate()

    @property
    def _level(self) -> str:
        return "L2" if isinstance(self.group, Domain) else "L1"

    def _group(self, query: str) -> Topic | None:
        # An explicit domain can match even if its name is absent from L0 text.
        if self.policy.domains and (
            matches := domains(self.store, query=query, limit=1)
        ):
            return matches[0]
        if not self.policy.topics:
            return None
        labels = {
            label
            for hit in self.snapshot.hits
            if hit.direct
            for label in hit.memory.aliases
            if len(label) >= 2 and label in query
        }
        if labels:
            name = min(labels, key=lambda label: (-len(label), label))
            if matches := topics(self.store, name, limit=1):
                return matches[0]
        return None

    def invalidate(self) -> None:
        self.snapshot = Recall(())
        self._dialogue = False
        self._recommend = False
        self.previous.clear()
        self.group = None
        self._group_mismatches.clear()
        self._property = None
        self._details = frozenset()
        self._searched = False
        self._search_mismatch = False
        self.profile_ids = []
        self._background_profiles.clear()
        self._query_terms.clear()
        self.planned.clear()

    def references(self) -> list[str]:
        """Legacy plain-text interface."""
        return [ref.content for ref in self.context_references()]

    def context_references(self) -> list[MemoryReference]:
        if self.policy.read != "auto":
            return []
        with self.trace.span("memory.references") as info:
            user = self.notes.read("user", bounded=True)
            result = [
                MemoryReference(
                    f"## {self.notes.targets[key][0]}\n{text}", "fixed", key=key
                )
                for key, text in self.fixed.items()
                if key != "user" or text == user
            ]
            if self.profile_ids or self.snapshot.hits or self.group:
                try:
                    result.extend(self._current(user, info))
                except sqlite3.OperationalError:
                    info["fallback"] = "unavailable"
                    logger.warning("记忆复核失败，跳过本轮结构化记忆")
            if self._search_mismatch:
                result.append(
                    MemoryReference(
                        "本轮搜索包含其他主体、编号或属性的记录。记录仍有效不代表它能证明所问属性。"
                        "没有其他依据时，直接说明无法确认该属性，不重复搜索，勿将无关值列为答案。",
                        "fixed",
                        key="search_mismatch",
                    )
                )
            if self._recommend and any(ref.sources for ref in result):
                result.append(
                    MemoryReference(
                        "推荐时优先依据用户本人的偏好、限制和经历，勿把助手以前的建议当作用户偏好。"
                        "可据此提出新的建议并说明理由，区分建议与历史事实，缺失的个人情况不要臆测。",
                        "fixed",
                        key="recommendation",
                    )
                )
            if warning := detail_warning(
                self._details, result, searched=self._searched
            ):
                result.append(warning)
            if self.trace:
                info["selected"] = [ref.metadata() for ref in result]
            return result

    def _current(self, user: str, info: dict) -> list[MemoryReference]:
        # Re-check exact versions and review decisions, even when L3 injection is off.
        result = []
        covered: set[str] = set()
        config = self.policy.retrieval
        limit = config.max_sources
        adaptive = self.policy.graph_mode == "auto"
        graph_limit = config.graph_max_sources if adaptive else limit
        graph_selected = 0
        excluded: dict[str, str] = {}
        candidates = [h.memory for h in self.snapshot.hits]
        candidates.extend(self.snapshot.bridges)
        if self.group:
            candidates.extend(
                m for m in self.group.members if m.id not in self._group_mismatches
            )
        disputed = disputed_versions(self.store, candidates)
        if disputed:
            result.append(
                MemoryReference(
                    "部分相关事实存在尚未核实的冲突。不要猜测冲突项的值，缺少依据时请说明无法确定。",
                    "fixed",
                    key="pending_conflict",
                )
            )
        current = profiles(self.store, user)
        active = {p.id: p for p in current if p.active}
        blocked = {
            (p.workspace, normalize(p.signal))
            for p in current
            if p.conflict or p.status == "rejected"
        }

        def drop(level: str, reason: str, items=(), key: str = "") -> None:
            if self.trace:
                info.setdefault("dropped", []).append(
                    {
                        "level": level,
                        "reason": reason,
                        "sources": _ids(items),
                        "key": key,
                    }
                )

        def add(
            text: str,
            level: str,
            items: tuple[Memory, ...],
            key: str = "",
            *,
            compact: str | None = None,
            background: bool = False,
        ) -> None:
            self.track(items)
            covered.update(m.id for m in items)
            result.append(
                MemoryReference(
                    text,
                    level,
                    _ids(items),
                    key,
                    compact=compact,
                    background=background,
                )
            )

        for key in self.profile_ids:
            if not (p := active.get(key)):
                drop("L3", "inactive", key=key)
            elif len(covered | {m.id for m in p.sources}) > limit:
                # A confirmed claim cannot lose one of its two supporting versions.
                drop("L3", "max_sources", p.sources, key)
            else:
                add(
                    p.reference(),
                    "L3",
                    p.sources,
                    key,
                    background=key in self._background_profiles,
                )

        def eligible(m: Memory, level: str) -> bool:
            if m.id in covered:
                drop(level, "duplicate", (m,))
            elif m.id in excluded:
                drop(level, excluded[m.id], (m,))
            elif level in ("L1", "L2") and m.id in self._group_mismatches:
                drop(level, "identifier_mismatch", (m,))
            elif (m.id, m.version) in disputed:
                drop(level, "pending_conflict", (m,))
            elif m.declared:
                drop(level, "declaration", (m,))
            elif (m.workspace, normalize(m.signal)) in blocked:
                drop(level, "conflict_or_rejected", (m,))
            elif self._property and (reason := self._property.exclusion(m)):
                drop(level, reason, (m,))
            else:
                return True
            return False

        hits = []
        for hit in self.snapshot.hits:
            if not eligible(hit.memory, "L0"):
                continue
            try:
                item = self.store.get(hit.memory.id)
            except ValueError:
                item = None
            if item == hit.memory:
                hits.append(hit)
            else:
                drop("L0", "invalidated", (hit.memory,))

        if isinstance(self._property, NamedLookup) and self._property.bridges:
            # A value about an intermediate entity is not evidence on its own.
            # Revalidate every link above, then budget their text as one unit.
            chain = (*self._property.bridges, self._property.target)
            evidence = hits[: len(chain)]
            if self.trace:
                info.update(graph_selected=0, graph_max_sources=graph_limit)
            if not chain[-1] or tuple(h.memory for h in evidence) != chain:
                drop("L0", "invalid_path", (m for m in chain if m))
            elif len(covered) + len(chain) > limit:
                drop("L0", "max_sources", chain)
            else:
                add(
                    "\n".join(h.reference() for h in evidence),
                    "L0",
                    chain,
                    "property_link",
                    compact="\n".join(h.reference(show_id=False) for h in evidence),
                )
            return result

        verified = covered | {hit.memory.id for hit in hits}
        for bridge in self.snapshot.bridges:
            if not eligible(bridge, "L0"):
                continue
            try:
                if self.store.get(bridge.id) == bridge:
                    verified.add(bridge.id)
            except ValueError:
                pass
        uncovered = self._query_terms.copy()

        def add_hit(hit: Hit) -> None:
            nonlocal graph_selected
            item = hit.memory
            if item.id in covered:
                drop("L0", "duplicate", (item,))
                return
            if len(covered) >= limit:
                drop("L0", "max_sources", (item,))
                return
            if not hit.direct:
                # Paths alternate memory IDs and relations. A bridge may have
                # been corrected or forgotten since the snapshot was taken.
                if (adaptive or self._dialogue) and not verified.issuperset(
                    hit.path[:-1:2]
                ):
                    excluded[item.id] = "invalid_path"
                elif graph_selected >= graph_limit:
                    excluded[item.id] = "graph_max_sources"
                if item.id in excluded:
                    drop("L0", excluded[item.id], (item,))
                    return
                graph_selected += 1
            prior = self.previous.get(item.id)
            if prior:
                add(
                    f"[{prior.id} v{prior.version} 历史记录，变更前有效] {prior.content}",
                    "L0",
                    (prior,),
                )
            else:
                # More hits on the same subject need not answer a new part
                # of the question. Only offer a shorter form for new evidence.
                compact = None
                if hit.direct and uncovered:
                    matched = uncovered.intersection(terms(item.content))
                    if matched:
                        uncovered.difference_update(matched)
                        compact = hit.reference(show_id=False)
                add(hit.reference(), "L0", (item,), compact=compact)

        # Fixed retrieval keeps its original first-hit/summary order.
        route = adaptive and any(not h.direct for h in hits)
        split = len(hits) if route or config.diversity_enabled else 1
        for hit in hits[:split]:
            add_hit(hit)
        if self.group:
            group = self.group
            level = self._level
            lookup = domains if isinstance(group, Domain) else topics
            if len(covered) >= limit:
                drop(level, "max_sources", group.members)
            elif (
                not (matches := lookup(self.store, group.label, limit=1))
                or matches[0].revision != group.revision
            ):
                drop(level, "invalidated", group.members)
            else:
                available = [m for m in group.members if eligible(m, level)]
                room = limit - len(covered)
                members = tuple(available[:room])
                if len(available) > room:
                    drop(level, "max_sources", available[room:])
                if members:
                    text = matches[0].describe(
                        exclude=tuple(m.id for m in group.members if m not in members),
                        limit=len(members),
                        lifecycle=self.policy.lifecycle,
                        config=self.policy.retrieval,
                    )
                    add(text, level, members, group.revision)
        for hit in hits[split:]:
            add_hit(hit)
        if self.trace:
            info.update(graph_selected=graph_selected, graph_max_sources=graph_limit)
        return result


def _ids(items: Iterable[Memory]) -> tuple[tuple[str, int], ...]:
    return tuple((m.id, m.version) for m in items)
