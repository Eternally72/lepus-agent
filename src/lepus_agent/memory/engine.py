"""Per-turn memory snapshot. No model calls or database transactions across awaits."""

import logging
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import date
from pathlib import Path
from time import monotonic

from lepus_agent.learning.lineage import Citation, Source, cited_versions
from lepus_agent.shared.lexical import normalize, query_terms, terms
from lepus_agent.shared.references import MemoryReference
from lepus_agent.tracing import Observer, Trace

from . import raw, rerank
from .behavior import suggestion
from .choices import inference_signal
from .contextual import adjacent, plan_context
from .dialogue import asks_for_suggestions
from .dialogue_index import DialogueIndex
from .domains import Domain, domains
from .evidence_order import field_chain, note_references
from .grounding import (
    NamedLookup,
    PropertyLookup,
    detail_warning,
    requested_details,
)
from .identifiers import IDENTIFIER, record_text, single_identifier
from .notes import MemoryStore
from .policy import MemoryPolicy
from .probes import probe
from .profiles import profiles
from .provenance import approved_spans, statement_times
from .retention import historical
from .retrieval import Hit, Recall, recall
from .routes import Connection, routes
from .routing import ReadFocus
from .selection import disputed_versions, previous_states
from .semantic import build, candidates
from .store import AtomicStore, Clock, Memory, system_time
from .taxonomy import suggested_domain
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
        session_id: str | None = None,
        now: Clock = system_time,
        on_trace: Observer | Trace | None = None,
    ):
        self.policy = policy
        self.session_id = session_id
        self.home = home
        self.store = AtomicStore(db, workspace, turn_id, now=now, on_trace=on_trace)
        self.trace = self.store.trace
        self.planned: list[dict] = []
        self.notes = MemoryStore(home / "memories")
        self.fixed: dict[str, str] = {}
        self.snapshot = Recall(())
        self._focus = ReadFocus()
        self._dialogue = False
        self._recommend = False
        self.previous: dict[str, Memory] = {}
        self.group: Topic | None = None
        self._route: Connection | None = None
        self.paths: tuple[Connection, ...] = ()
        self._path: Connection | None = None
        self._cold = ()
        self._route_query = ""
        self._group_mismatches: set[str] = set()
        self._property: PropertyLookup | NamedLookup | None = None
        self._details: frozenset[str] = frozenset()
        self._searched = False
        self._search_mismatch = False
        self.profile_ids: list[str] = []
        self._background_profiles: set[str] = set()
        self._query_terms: set[str] = set()
        self._raw_scores: dict[str, float] = {}
        self._reranked: dict[int | str, float] = {}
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

    async def build_index(self, *, limit: int = 64) -> int:
        return await build(self.store, self.home, self.policy, limit=limit)

    async def semantic_scores(self, query, *, include_raw=False):
        return await candidates(
            self.store, self.home, query, self.policy, include_raw=include_raw
        )

    async def prepare_turn(
        self, prompt: str, *, dialogue: DialogueIndex | None = None
    ) -> None:
        dense = {}
        scores = {}
        if self.policy.read == "auto" and not dialogue:
            dense = await self.semantic_scores(prompt, include_raw=True)
            config = self.policy.retrieval
            if (
                self.policy.architecture == "session"
                and config.rerank
                and 1 < len(prompt) <= 4000
                and not self.store.db.in_transaction
            ):
                try:
                    scores = await rerank.rank(
                        self.store,
                        self.home,
                        prompt,
                        dense,
                        config,
                        session_id=self.session_id,
                    )
                except sqlite3.OperationalError as exc:
                    logger.warning(
                        "本地重排不可用，保留原排序（%s）", type(exc).__name__
                    )
        self.prepare(prompt, dialogue=dialogue, dense=dense, reranked=scores)

    def prepare(
        self,
        prompt: str,
        *,
        source_sessions: Mapping[str, str] | None = None,
        dense: dict[int | str, float] | None = None,
        reranked: dict[int | str, float] | None = None,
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
        self._route_query = query
        if reranked:
            self._reranked.update(reranked)
        if dense:
            self._raw_scores = {k: v for k, v in dense.items() if isinstance(k, str)}
            dense = {k: v for k, v in dense.items() if isinstance(k, int)}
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
                self._recommend = (
                    self._dialogue
                    or (self.policy.architecture == "session" and self.policy.profiles)
                ) and asks_for_suggestions(prompt)
                if not self._dialogue:
                    self._focus = ReadFocus.parse(query, self.store.now())
                    if self._focus.events and self.policy.architecture == "session":
                        self._focus = replace(
                            self._focus,
                            events=self._focus.events.include_ranges(self.store),
                        )
                    if self._focus.state:
                        query = self._focus.state.question
                search = query if self._focus.state else prompt
                if self._focus.choice and self.policy.architecture == "session":
                    # Search for the named project and value, not the alternatives in the question.
                    search = " ".join(self._focus.choice)
                self.snapshot = transcript or recall(
                    self.store,
                    search,
                    at=self._focus.state.as_of if self._focus.state else None,
                    graph=self.policy.retrieval_graph,
                    lifecycle=self.policy.lifecycle,
                    automatic=True,
                    architecture=self.policy.architecture,
                    dense=dense,
                    reranked=reranked,
                    events=self._focus.events,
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
                if self._focus.detail and (
                    self.previous
                    or (
                        isinstance(self._property, NamedLookup)
                        and self._property.bridges
                    )
                ):
                    self._focus = ReadFocus()
                self._details = requested_details(prompt)
                if (
                    self.policy.architecture == "session"
                    and self.policy.lifecycle
                    and not self._dialogue
                    and not self._focus.state
                ):
                    self._cold = historical(
                        self.store,
                        query,
                        self._focus.events,
                        (h.memory for h in self.snapshot.hits if h.direct),
                    )
            with self.trace.span("memory.upper") as info:
                selected = []
                if self.policy.profiles:
                    claims = profiles(
                        self.store, self.fixed.get("user", ""), discover=False
                    )
                    narrow = (
                        self._focus.focused
                        or self.snapshot.personal_intent
                        or (self._property and not self._dialogue)
                    )
                    personal = asks_for_suggestions(query) or bool(
                        re.search(
                            r"偏好|习惯|喜欢|兴趣|爱好|怎么[做选]|首选|选什么|\b(?:prefer\w*|favou?rite|choose|my (?:interests?|hobbies|passions?))\b",
                            query,
                        )
                    )
                    selected = [
                        p
                        for p in claims
                        if p.active
                        and (
                            p.response_style
                            or (not narrow and p.applies(query, personal=personal))
                        )
                    ]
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
                    and not self._focus.focused
                    and not self.snapshot.personal_intent
                    and not self.previous
                    and not (
                        isinstance(self._property, NamedLookup)
                        and self._property.bridges
                    )
                ):
                    if self.policy.architecture == "session":
                        if (
                            self.policy.graph
                            and self.policy.retrieval.graph_weight
                            and not self._dialogue
                        ):
                            self._route = self._route_for_query()
                    else:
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
                if (
                    self.policy.architecture == "session"
                    and self.policy.graph
                    and self.policy.retrieval.graph_weight
                    and not (
                        self._dialogue
                        or self._focus.state
                        or self._focus.events
                        or self._focus.choice
                        or self.snapshot.personal_intent
                        or self.previous
                        or self._property
                    )
                ):
                    self.paths = self.current_paths()
                    if self.paths:
                        self._route = None
                        if len(self.paths) == 1:
                            self.select_path(self.paths[0])
                        info.update(
                            probe_paths=len(self.paths),
                            probe_depth=len(self.paths[0].members) - 1,
                        )
                if self.trace:
                    self.planned = [
                        MemoryReference(
                            "", self.policy.profile_level, _ids(p.sources), p.id
                        ).metadata()
                        for p in selected[:4]
                    ]
                    self.planned.extend(
                        MemoryReference(
                            "", "L0", _ids((self.previous.get(h.memory.id, h.memory),))
                        ).metadata()
                        for h in self.snapshot.hits
                    )
                    if self._path:
                        self.select_path(self._path)
                    if self._route:
                        self.planned.append(
                            MemoryReference(
                                "",
                                "L1",
                                _ids(self._route.members),
                                self._route.revision,
                            ).metadata()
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
                        topics=self.policy.topics
                        and self.policy.architecture == "legacy",
                        domains=self.policy.domains
                        and self.policy.architecture == "legacy",
                        profiles=self.policy.profiles,
                    )
        except sqlite3.OperationalError:
            logger.warning("记忆检索暂不可用，跳过本轮自动召回")
            self.invalidate()

    @property
    def _level(self) -> str:
        return "L2" if isinstance(self.group, Domain) else "L1"

    def current_paths(self):
        return probe(
            self.store, self._route_query, self.snapshot.hits, self.policy.retrieval
        )

    def select_path(self, path: Connection):
        self._path = path
        if self.trace:
            self.planned.append(
                MemoryReference("", "L1", _ids(path.members), path.revision).metadata()
            )

    def _route_for_query(self) -> Connection | None:
        config = self.policy.retrieval
        return next(
            iter(
                routes(
                    self.store,
                    self._route_query,
                    limit=min(config.max_sources, config.graph_max_sources),
                )
            ),
            None,
        )

    def _group(self, query: str) -> Topic | None:
        # An explicit domain can match even if its name is absent from L0 text.
        if self.policy.domains:
            # Apply the same unambiguous taxonomy used at admission before
            # falling back to a broader substring such as "software".
            label = suggested_domain("", query)
            if (
                label
                and label not in query
                and (matches := domains(self.store, label, limit=1))
            ):
                return matches[0]
            if matches := domains(self.store, query=query, limit=1):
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
        self._focus = ReadFocus()
        self.group = None
        self._route = None
        self._path = None
        self._cold = ()
        self.paths = ()
        self._route_query = ""
        self._group_mismatches.clear()
        self._property = None
        self._details = frozenset()
        self._searched = False
        self._search_mismatch = False
        self.profile_ids = []
        self._background_profiles.clear()
        self._query_terms.clear()
        self._raw_scores.clear()
        self._reranked.clear()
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
            if (
                self.profile_ids
                or self.snapshot.hits
                or self.group
                or self._route
                or self._cold
                or self._recommend
                or (
                    self._query_terms
                    and self.policy.architecture == "session"
                    and self.policy.retrieval.raw_recall
                )
            ):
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
                if self.policy.architecture == "session" and "raw" not in info:
                    reason = "protected_context" if self._query_terms else "no_terms"
                    if not self.policy.retrieval.raw_recall:
                        reason = "disabled"
                    info["raw"] = {
                        "skipped": info.get("fallback", reason),
                        "candidates": [],
                    }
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
        candidates.extend(self._cold)
        if self._path:
            candidates.extend(self._path.members)
        if self._route:
            candidates.extend(self._route.members)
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
        current = profiles(self.store, user, discover=False)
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
            requires: tuple[str, int] | None = None,
            requires_all: tuple[tuple[str, int], ...] = (),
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
                    requires=requires,
                    requires_all=requires_all,
                )
            )

        for key in self.profile_ids:
            if not (p := active.get(key)):
                drop(self.policy.profile_level, "inactive", key=key)
            elif len(covered | {m.id for m in p.sources}) > limit:
                # A confirmed claim cannot lose one of its two supporting versions.
                drop(self.policy.profile_level, "max_sources", p.sources, key)
            else:
                add(
                    p.reference(level=self.policy.profile_level),
                    self.policy.profile_level,
                    p.sources,
                    key,
                    background=key in self._background_profiles,
                )

        if self.paths:
            # Never let an unselected terminal leak back in as a standalone lexical match.
            selected = self._path
            if (
                selected
                and self.current_paths() == self.paths
                and len(covered) + len(selected.members) <= limit
                and all((m.id, m.version) not in disputed for m in selected.members)
            ):
                add(
                    selected.render(
                        selected.members,
                        statements=statement_times(self.store, selected.members),
                    ),
                    "L1",
                    selected.members,
                    selected.revision,
                )
            else:
                result.append(
                    MemoryReference(
                        "跨会话线索无法唯一核实，请说明缺少的证据，勿猜测。",
                        "fixed",
                        key="unresolved_chain",
                    )
                )
            return result

        quotes = set()
        if self._focus.choice and self.policy.architecture == "session":
            quotes = {
                (s.memory_id, s.version, s.quote)
                for s in approved_spans(self.store, candidates)
            }

        def eligible(m: Memory, level: str, *, adjacent_field: bool = False) -> bool:
            if m.id in covered:
                drop(level, "duplicate", (m,))
            elif m.id in excluded:
                drop(level, excluded[m.id], (m,))
            elif level in ("L1", "L2") and m.id in self._group_mismatches:
                drop(level, "identifier_mismatch", (m,))
            elif (m.id, m.version) in disputed:
                drop(level, "pending_conflict", (m,))
            elif reason := self._focus.exclusion(
                m,
                linked=adjacent_field or m.rowid in self.snapshot.relation_rows,
                verbatim=(m.id, m.version, m.content) in quotes,
            ):
                drop(level, reason, (m,))
            elif m.declared:
                drop(level, "declaration", (m,))
            elif m.signal and (m.workspace, normalize(inference_signal(m))) in blocked:
                drop(level, "conflict_or_rejected", (m,))
            elif self._property and (reason := self._property.exclusion(m)):
                drop(level, reason, (m,))
            else:
                return True
            return False

        # A compound field may be parsed as one long entity. Keep this fallback
        # atomic and local to titled notes, without opening general raw recall.
        if (
            self.policy.architecture == "session"
            and adaptive
            and self._focus.detail
            and not (
                self._focus.choice or self._focus.asset or self._property or disputed
            )
            and len(covered) + 3 <= limit
            and (
                chain := field_chain(
                    self.store,
                    self.snapshot.hits,
                    self._route_query,
                    self._focus.detail,
                    config,
                )
            )
        ):
            disputed.update(disputed_versions(self.store, chain))
            if all(eligible(m, "L0", adjacent_field=True) for m in chain):
                add(
                    "[同会话笔记线索，须核对主体和所问属性，缺少依据时勿猜测]\n"
                    + "\n".join(m.content for m in chain),
                    "L0",
                    chain,
                    "note_chain",
                )
                info.update(graph_selected=2, graph_max_sources=graph_limit)
                return result

        # Use only the original speaker's time for the exact version. Approval
        # may have taken place on a different day. No transcript is injected.
        statements = {}
        if not self._focus.state and not self.previous:
            statements = statement_times(self.store, candidates)
        hits = []
        for hit in self.snapshot.hits:
            if not eligible(hit.memory, "L0"):
                continue
            try:
                item = self.store.get(hit.memory.id, at=self.snapshot.at)
            except ValueError:
                item = None
            if item == hit.memory:
                hits.append(hit)
            else:
                drop("L0", "invalidated", (hit.memory,))

        for m in self._cold:
            if len(covered) >= limit or not eligible(m, "L0"):
                continue
            if (
                self.store.db.execute(
                    """SELECT 1 FROM memory_cards WHERE version_id=? AND shelved_at IS NOT NULL""",
                    (m.rowid,),
                ).fetchone()
                and self.store.get(m.id, history=True) == m
            ):
                add(
                    f"[{m.id} v{m.version} 已归档的历史事件，{date.fromtimestamp(m.valid_from)} 记录，需核对后续变更] {m.content}",
                    "L0",
                    (m,),
                )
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
                if self.store.get(bridge.id, at=self.snapshot.at) == bridge:
                    verified.add(bridge.id)
            except ValueError:
                pass
        quotes = (
            self._focus.detail.supplement(
                self.store, [h.memory for h in hits if h.direct]
            )
            if self._focus.detail
            else {}
        )
        if quotes:
            hits.sort(key=lambda h: h.memory.rowid not in quotes)
        if self.trace:
            info["approved_quotes"] = len(quotes)
        contextual = (
            self.policy.architecture == "session"
            and not self._dialogue
            and not self._focus.focused
            and not self._focus.asset
            and not self.previous
            and not self._property
            and not self.snapshot.personal_intent
            and not config.diversity_enabled
            and all(h.direct for h in hits)
        )
        deferred = []
        supplement = None
        raw_refs = []
        joint = None
        compare = False
        need = None
        if contextual and self.policy.profiles and self._recommend:
            need = suggestion(
                self.store,
                self._route_query,
                user,
                (p.signal for p in current),
                candidates,
            )
            if need and need.dismissed:
                # Do not reintroduce the same inference via ordinary advice hits.
                drop("L0", "user_feedback", need.sources, "behavior_pair")
                excluded.update((m.id, "user_feedback") for m in need.sources)
                hits = [hit for hit in hits if hit.memory.id not in excluded]
                need = None
        if contextual:
            compare = (
                self.policy.graph
                and config.graph_weight
                and config.graph_max_sources
                and not self._route
            )
            hits, deferred, supplement = plan_context(
                self.store,
                hits,
                self._route_query,
                self._query_terms,
                limit - len(covered),
                config.candidate_limit if compare else 0,
                info,
            )
            if config.raw_recall and not (
                disputed
                or self._route
                or self._path
                or self._cold
                or supplement
                or IDENTIFIER.search(self._route_query)
            ):
                scored = any(isinstance(k, str) for k in self._reranked)
                questions = raw.shortlist(
                    self.store,
                    self._route_query,
                    self.session_id,
                    config,
                    self._raw_scores,
                    self._query_terms,
                    joint=scored,
                    audit=info.setdefault("raw", {}) if self.trace else None,
                )
                if scored:
                    joint = rerank.merge(
                        hits, questions, self._reranked, self._route_query
                    )
                else:
                    raw_refs = [q.reference() for q in questions]
                if displaced := raw.displace(
                    () if covered else hits,
                    self._route_query,
                    self._query_terms,
                    limit,
                    len(raw_refs),
                ):
                    for i, hit in enumerate(hits):
                        if i >= limit:
                            drop("L0", "max_sources", (hit.memory,))
                        elif hit.memory.id in displaced:
                            drop("L0", "raw_context", (hit.memory,))
                    hits = [h for h in hits[:limit] if h.memory.id not in displaced]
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
            if self._focus.state:
                add(
                    f"[{item.id} v{item.version} {date.fromtimestamp(self._focus.state.as_of)} 有效] {item.content}",
                    "L0",
                    (item,),
                )
            elif prior:
                try:
                    current = self.store.get(
                        prior.id, version=prior.version, history=True
                    )
                except ValueError:
                    current = None
                if current != prior or prior.closed_by != "superseded":
                    drop("L0", "invalidated", (prior,))
                    return
                add(
                    f"[{prior.id} v{prior.version} 历史记录，变更前有效] {prior.content}",
                    "L0",
                    (prior,),
                )
            else:
                # More hits on the same subject need not answer a new part
                # of the question. Only offer a shorter form for new evidence.
                stated_at = statements.get((item.id, item.version))
                compact = None
                if hit.direct and uncovered:
                    matched = uncovered.intersection(
                        terms(quotes.get(item.rowid, item.content))
                    )
                    if matched:
                        uncovered.difference_update(matched)
                        compact = hit.reference(
                            show_id=False,
                            quote=quotes.get(item.rowid),
                            stated_at=stated_at,
                        )
                add(
                    hit.reference(quote=quotes.get(item.rowid), stated_at=stated_at),
                    "L0",
                    (item,),
                    compact=compact,
                )

        # Fixed retrieval keeps its original first-hit/summary order.
        route = adaptive and any(not h.direct for h in hits)
        split = len(hits) if route or config.diversity_enabled or contextual else 1
        deadline = monotonic() + config.graph_timeout_ms / 1000
        for rank, hit in enumerate(joint if joint is not None else hits[:split]):
            if isinstance(hit, raw.Question):
                ref = hit.reference(background=False)
                if len(covered) >= limit or rank >= config.recall_limit:
                    if self.trace:
                        info.setdefault("dropped", []).append(
                            ref.metadata() | {"reason": "rank_limit"}
                        )
                    continue
                result.append(ref)
                limit -= 1
                if len(covered) < limit and (
                    extra := raw.follow_up(self.store, hit.source, self.session_id)
                ):
                    raw_refs.append(extra.reference())
                continue
            if joint is not None and rank >= config.recall_limit:
                drop("L0", "rank_limit", (hit.memory,))
                continue
            before = len(covered)
            add_hit(hit)
            # Only newly included direct notes can anchor a local chain.
            # All anchors share the existing graph and source budgets.
            if (
                compare
                and adaptive
                and rank < config.graph_seeds
                and graph_selected < graph_limit
                and hit.memory.aliases_json != "[]"
                and before < len(covered) < limit
            ):
                linked = note_references(
                    self.store, hit.memory, self._route_query, config, deadline
                )
                disputed.update(disputed_versions(self.store, (p[-1] for p in linked)))
                for path in linked:
                    if len(covered) >= limit or graph_selected >= graph_limit:
                        break
                    note = path[-1]
                    if all(m.id in covered for m in path[:-1]) and eligible(note, "L0"):
                        add(
                            f"[同会话相关笔记，需核对关联] {note.content}",
                            "L0",
                            (note,),
                            "note_reference",
                            requires_all=_ids(path[:-1]),
                        )
                        graph_selected += 1
        if self._route:
            group_route = self._route
            if self._route_for_query() != group_route:
                drop("L1", "invalidated", group_route.members)
            else:
                extra = tuple(m for m in group_route.members if eligible(m, "L1"))[
                    : limit - len(covered)
                ]
                if extra:
                    add(
                        group_route.render(extra, statements),
                        "L1",
                        extra,
                        group_route.revision,
                    )
                    graph_selected += len(extra)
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
                # Keep room for independent direct matches. Return unused places
                # to the group when no such evidence exists.
                group_ids = {m.id for m in available}
                outside = sum(
                    h.direct
                    and h.memory.id not in group_ids
                    and h.memory.id not in covered
                    for h in hits[split:]
                )
                room -= min(room // 2, outside)
                members = tuple(available[:room])
                if len(available) > room:
                    drop(level, "max_sources", available[room:])
                if members:
                    text = matches[0].describe(
                        exclude=tuple(m.id for m in group.members if m not in members),
                        limit=len(members),
                        expand_index=True,
                        statements=statements,
                        lifecycle=self.policy.lifecycle,
                        config=self.policy.retrieval,
                    )
                    add(text, level, members, group.revision)
        for hit in hits[split:]:
            add_hit(hit)
        if (
            self.policy.architecture == "session"
            and not self._dialogue
            and not self._property
            and not self.previous
            and self._focus.detail
            and not quotes
            and len(covered) < limit
        ):
            anchors = [
                m
                for m in (*self._cold, *(h.memory for h in hits if h.direct))
                if m.id in covered
            ]
            supplement = adjacent(
                self.store, anchors, self._focus.detail, self._query_terms
            )
        if supplement and supplement.anchor.id in covered and len(covered) < limit:
            anchor, item = supplement.anchor, supplement.item
            disputed.update(disputed_versions(self.store, [item]))
            if eligible(item, "L0", adjacent_field=True):
                add(
                    f"[{supplement.label}] {supplement.quote}",
                    "L0",
                    (item,),
                    supplement.kind,
                    background=True,
                    requires=(anchor.id, anchor.version),
                )
        for hit in deferred:
            add_hit(hit)
        if need:
            pair = need.sources
            missing = tuple(m for m in pair if m.id not in covered)
            if (
                len(covered) + len(missing) <= limit
                and not disputed_versions(self.store, pair)
                and all(eligible(m, "L0") for m in missing)
            ):
                if self.trace:
                    info["prediction"] = {"basis": need.basis, "sources": _ids(pair)}
                add(
                    need.render(missing),
                    "L0",
                    missing,
                    "behavior_pair",
                    background=True,
                    requires_all=_ids(m for m in pair if m.id in covered),
                )
        if self.trace:
            info.update(graph_selected=graph_selected, graph_max_sources=graph_limit)
        if raw_refs:
            free = 0 if disputed else max(0, limit - len(covered))
            result.extend(raw_refs[:free])
            if self.trace:
                for ref in raw_refs[free:]:
                    reason = "pending_conflict" if disputed else "max_sources"
                    info.setdefault("dropped", []).append(
                        ref.metadata() | {"reason": reason}
                    )
        return result


def _ids(items: Iterable[Memory]) -> tuple[tuple[str, int], ...]:
    return tuple((m.id, m.version) for m in items)
