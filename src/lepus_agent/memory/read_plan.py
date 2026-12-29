"""Choose candidates once per question. No rendered text or consumed source budget."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

from lepus_agent.shared.lexical import normalize, query_terms
from lepus_agent.shared.references import MemoryReference

from .dialogue import asks_for_suggestions
from .dialogue_index import DialogueIndex
from .grounding import NamedLookup, PropertyLookup
from .policy import MemoryPolicy
from .probes import probe
from .profiles import Profile, profiles
from .retention import historical
from .retrieval import Recall, recall
from .routes import Connection, routes
from .routing import ReadFocus
from .selection import Period, asks_predecessor, period, previous_states
from .store import AtomicStore, Memory
from .timeline import Timeline, history_scope, previous_origin, resolve


def versions(items: Iterable[Memory]) -> tuple[tuple[str, int], ...]:
    return tuple((m.id, m.version) for m in items)


@dataclass(slots=True, repr=False)
class ReadPlan:
    """A question's snapshot. Replacing it must not reset turn-wide citations."""

    policy: MemoryPolicy
    query: str = ""
    words: set[str] = field(default_factory=set)
    snapshot: Recall = field(default_factory=lambda: Recall(()))
    focus: ReadFocus = field(default_factory=ReadFocus)
    dialogue: bool = False
    recommend: bool = False
    lookup: PropertyLookup | NamedLookup | None = None
    period: Period = "current"
    timeline: Timeline | None = None
    previous: dict[str, Memory] = field(default_factory=dict)
    cold: tuple[Memory, ...] = ()
    route: Connection | None = None
    paths: tuple[Connection, ...] = ()
    path: Connection | None = None
    profile_ids: list[str] = field(default_factory=list)
    background_profiles: set[str] = field(default_factory=set)
    raw_scores: dict[str, float] = field(default_factory=dict)
    reranked: dict[int | str, float] = field(default_factory=dict)
    planned: list[dict] = field(default_factory=list)

    @property
    def named_chain(self) -> bool:
        return isinstance(self.lookup, NamedLookup) and bool(self.lookup.bridges)

    @property
    def needs_review(self) -> bool:
        return bool(
            self.profile_ids
            or self.timeline
            or self.snapshot.hits
            or self.route
            or self.cold
            or self.recommend
            or (self.words and self.policy.retrieval.raw_recall)
        )

    def current_paths(self, store: AtomicStore) -> tuple[Connection, ...]:
        origin = None
        if self.period == "previous" and asks_predecessor(self.query):
            if self.timeline:
                old = self.current_timeline(store)
                if old != self.timeline or len(old.observations) != 1:
                    return ()
                origin = old.observations[0]
            else:
                origin = previous_origin(
                    store, (h.memory for h in self.snapshot.hits), self.previous
                )
            if origin is None:
                return ()
        return probe(
            store, self.query, self.snapshot, self.policy.retrieval, origin=origin
        )

    def current_timeline(self, store: AtomicStore) -> Timeline | None:
        state = self.focus.state
        return resolve(
            store,
            state.question if state else self.query,
            self.period,
            self.snapshot.pool + self.cold,
            at=self.snapshot.at,
        )

    def select_path(self, path: Connection, *, trace: bool) -> None:
        if path not in self.paths:
            raise ValueError("只能选择本轮的记忆线索")
        if self.path == path:
            return
        if trace:
            if self.path:
                self.planned[:] = [
                    ref for ref in self.planned if ref["key"] != self.path.revision
                ]
            self.planned.append(
                MemoryReference(
                    "", path.level, versions(path.members), path.revision
                ).metadata()
            )
        self.path = path

    def current_route(self, store: AtomicStore) -> Connection | None:
        cfg = self.policy.retrieval
        limit = min(cfg.max_sources, cfg.graph_max_sources)
        return next(iter(routes(store, self.query, limit=limit)), None)

    def candidates(self) -> list[Memory]:
        if self.timeline and not self.paths:
            return list(self.timeline.sources)
        items = [hit.memory for hit in self.snapshot.hits]
        items.extend(self.snapshot.bridges)
        items.extend(self.cold)
        for link in (self.path, self.route):
            if link:
                items.extend(link.members)
        return items

    def metadata(self, selected: list[Profile]) -> list[dict]:
        planned = [
            MemoryReference("", "L2", versions(p.sources), p.id) for p in selected[:4]
        ]
        if self.timeline and not self.paths:
            planned.append(
                MemoryReference("", "L0", versions(self.timeline.sources), "timeline")
            )
            return [r.metadata() for r in planned]
        for hit in self.snapshot.hits:
            prior = self.previous.get(hit.memory.id)
            items = (prior or hit.memory,)
            if prior and self.period == "change":
                items = (prior, hit.memory)
            planned.append(MemoryReference("", "L0", versions(items)))
        for link in (self.path, self.route):
            if link:
                planned.append(
                    MemoryReference(
                        "", link.level, versions(link.members), link.revision
                    )
                )
        return [r.metadata() for r in planned]


def plan_read(
    store: AtomicStore,
    policy: MemoryPolicy,
    prompt: str,
    *,
    user: str,
    source_sessions: Mapping[str, str] | None,
    dense: dict[int | str, float] | None,
    reranked: dict[int | str, float] | None,
    dialogue: DialogueIndex | None,
) -> ReadPlan:
    query = normalize(prompt[:4000])
    plan = ReadPlan(policy, query)
    if len(prompt) <= 4000:
        plan.words = set(query_terms(query))
    if plan.words:
        cards = None
        if dense is not None:
            plan.raw_scores = {k: v for k, v in dense.items() if isinstance(k, str)}
            cards = {k: v for k, v in dense.items() if isinstance(k, int)}
        if reranked:
            plan.reranked = reranked.copy()
        _retrieve(store, plan, prompt, dialogue, source_sessions, cards)
        if plan.focus.state:
            query = plan.focus.state.question

    with store.trace.span("memory.upper") as info:
        selected = _profiles(store, plan, query, user, info) if policy.profiles else []
        _connections(store, plan, info)
        if store.trace:
            plan.planned = plan.metadata(selected)
            info.update(
                planned=tuple(p.copy() for p in plan.planned),
                searchable=bool(plan.words),
                previous_versions=len(plan.previous),
                profile_overflow=len(selected[4:]),
                profiles=policy.profiles,
            )
    return plan


def _retrieve(
    store: AtomicStore,
    plan: ReadPlan,
    prompt: str,
    dialogue: DialogueIndex | None,
    source_sessions: Mapping[str, str] | None,
    dense: dict[int, float] | None,
) -> None:
    policy = plan.policy
    transcript = dialogue.recall(store, prompt, policy) if dialogue else None
    plan.dialogue = transcript is not None
    plan.recommend = (plan.dialogue or policy.profiles) and asks_for_suggestions(prompt)
    if not plan.dialogue:
        plan.focus = ReadFocus.parse(plan.query, store.now())
        if plan.focus.events:
            plan.focus = replace(
                plan.focus, events=plan.focus.events.include_ranges(store)
            )
    state = plan.focus.state
    query = state.question if state else plan.query
    search = state.question if state else prompt
    if plan.focus.choice:
        # Search for the named project and value, not the alternatives in the question.
        search = " ".join(plan.focus.choice)
    plan.snapshot = transcript or recall(
        store,
        search,
        at=state.as_of if state else None,
        graph=policy.graph,
        lifecycle=policy.lifecycle,
        automatic=True,
        dense=dense,
        reranked=plan.reranked,
        events=plan.focus.events,
        config=policy.retrieval,
        source_sessions=source_sessions,
    )
    direct = [h.memory for h in plan.snapshot.hits if h.direct]
    if not (state or plan.focus.events or plan.dialogue):
        plan.period = period(query)
        if plan.period != "current":
            if scope := history_scope(store, query, direct):
                direct = [m for m in direct if m.id in scope]
                plan.snapshot = replace(
                    plan.snapshot,
                    hits=tuple(h for h in plan.snapshot.hits if h.memory.id in scope),
                )
            if scope or not asks_predecessor(query) or plan.snapshot.standalone:
                plan.previous = previous_states(store, direct)
    if not plan.previous and len(direct) == len(plan.snapshot.hits):
        plan.lookup = PropertyLookup.from_query(query) or plan.snapshot.lookup
    if plan.focus.detail and (plan.previous or plan.named_chain):
        plan.focus = ReadFocus()
    if policy.lifecycle and not plan.dialogue and not state:
        plan.cold = historical(store, query, plan.focus.events, direct)
    if not (plan.focus.events or plan.dialogue or plan.previous or plan.named_chain):
        plan.timeline = plan.current_timeline(store)
        if plan.timeline:
            # A complete state question takes priority over a partial match
            # like "X 的 Y 改到哪里了" being interpreted as one field name.
            plan.focus = ReadFocus(state=state)
            plan.lookup = None


def _profiles(
    store: AtomicStore, plan: ReadPlan, query: str, user: str, info: dict
) -> list[Profile]:
    claims = profiles(store, user, discover=False)
    narrow = plan.timeline or plan.focus.focused or (plan.lookup and not plan.dialogue)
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
        and (p.response_style or (not narrow and p.applies(query, personal=personal)))
    ]
    if store.trace:
        info.update(
            conflicts=sum(bool(p.conflict) for p in claims),
            rejected=sum(p.status == "rejected" for p in claims),
        )
    selected.sort(
        key=lambda p: (p.key not in query, p.status != "declared", -p.sources[0].rowid)
    )
    plan.profile_ids = [p.id for p in selected[:4]]
    if not plan.recommend:
        plan.background_profiles = {p.id for p in selected[:4] if p.key not in query}
    return selected


def _connections(store: AtomicStore, plan: ReadPlan, info: dict) -> None:
    policy = plan.policy
    prior_role = plan.period == "previous" and asks_predecessor(plan.query)
    if (plan.previous or plan.timeline) and not prior_role:
        return
    route_allowed = bool(plan.words) and not plan.focus.focused and not plan.named_chain
    if not (policy.graph and policy.retrieval.graph_weight) or plan.dialogue:
        return
    if route_allowed and not prior_role:
        plan.route = plan.current_route(store)
    unresolved = isinstance(plan.lookup, NamedLookup) and (
        plan.lookup.missing_link or (plan.lookup.bridges and not plan.lookup.target)
    )
    if (
        plan.focus.state
        or plan.focus.events
        or plan.focus.choice
        or (plan.lookup and not unresolved)
    ):
        return
    plan.paths = plan.current_paths(store)
    if plan.paths:
        plan.route = None
        if len(plan.paths) == 1:
            plan.path = plan.paths[0]
        info.update(
            probe_paths=len(plan.paths), probe_depth=len(plan.paths[0].members) - 1
        )
