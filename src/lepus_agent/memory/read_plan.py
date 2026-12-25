"""Choose candidates once per question. No rendered text or consumed source budget."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

from lepus_agent.shared.lexical import normalize, query_terms
from lepus_agent.shared.references import MemoryReference

from .dialogue import asks_for_suggestions
from .dialogue_index import DialogueIndex
from .domains import domains
from .grounding import NamedLookup, PropertyLookup
from .identifiers import IDENTIFIER, record_text, single_identifier
from .policy import MemoryPolicy
from .probes import probe
from .profiles import Profile, profiles
from .retention import historical
from .retrieval import Recall, recall
from .routes import Connection, routes
from .routing import ReadFocus
from .selection import previous_states
from .store import AtomicStore, Memory
from .taxonomy import suggested_domain
from .topics import Topic, topics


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
    previous: dict[str, Memory] = field(default_factory=dict)
    cold: tuple[Memory, ...] = ()
    group: Topic | None = None
    group_mismatches: set[str] = field(default_factory=set)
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
            or self.snapshot.hits
            or self.group
            or self.route
            or self.cold
            or self.recommend
            or (
                self.words
                and self.policy.architecture == "session"
                and self.policy.retrieval.raw_recall
            )
        )

    def current_paths(self, store: AtomicStore) -> tuple[Connection, ...]:
        return probe(store, self.query, self.snapshot.hits, self.policy.retrieval)

    def select_path(self, path: Connection, *, trace: bool) -> None:
        if path not in self.paths:
            raise ValueError("只能选择本轮的跨会话线索")
        if self.path == path:
            return
        if trace:
            if self.path:
                self.planned[:] = [
                    ref
                    for ref in self.planned
                    if ref["level"] != "L1" or ref["key"] != self.path.revision
                ]
            self.planned.append(
                MemoryReference(
                    "", "L1", versions(path.members), path.revision
                ).metadata()
            )
        self.path = path

    def current_route(self, store: AtomicStore) -> Connection | None:
        cfg = self.policy.retrieval
        limit = min(cfg.max_sources, cfg.graph_max_sources)
        return next(iter(routes(store, self.query, limit=limit)), None)

    def candidates(self) -> list[Memory]:
        items = [hit.memory for hit in self.snapshot.hits]
        items.extend(self.snapshot.bridges)
        items.extend(self.cold)
        for link in (self.path, self.route):
            if link:
                items.extend(link.members)
        if self.group:
            items.extend(
                m for m in self.group.members if m.id not in self.group_mismatches
            )
        return items

    def metadata(self, selected: list[Profile]) -> list[dict]:
        planned = [
            MemoryReference("", self.policy.profile_level, versions(p.sources), p.id)
            for p in selected[:4]
        ]
        for hit in self.snapshot.hits:
            source = self.previous.get(hit.memory.id, hit.memory)
            planned.append(MemoryReference("", "L0", versions((source,))))
        for link in (self.path, self.route, self.group):
            if link:
                level = link.level if isinstance(link, Topic) else "L1"
                planned.append(
                    MemoryReference("", level, versions(link.members), link.revision)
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
        _connections(store, plan, query, info)
        if store.trace:
            plan.planned = plan.metadata(selected)
            info.update(
                planned=tuple(p.copy() for p in plan.planned),
                searchable=bool(plan.words),
                previous_versions=len(plan.previous),
                profile_overflow=len(selected[4:]),
                topics=policy.topics and policy.architecture == "legacy",
                domains=policy.domains and policy.architecture == "legacy",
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
    session = policy.architecture == "session"
    transcript = dialogue.recall(store, prompt, policy) if dialogue else None
    plan.dialogue = transcript is not None
    plan.recommend = (
        plan.dialogue or (session and policy.profiles)
    ) and asks_for_suggestions(prompt)
    if not plan.dialogue:
        plan.focus = ReadFocus.parse(plan.query, store.now())
        if session and plan.focus.events:
            plan.focus = replace(
                plan.focus, events=plan.focus.events.include_ranges(store)
            )
    state = plan.focus.state
    query = state.question if state else plan.query
    search = state.question if state else prompt
    if plan.focus.choice and session:
        # Search for the named project and value, not the alternatives in the question.
        search = " ".join(plan.focus.choice)
    plan.snapshot = transcript or recall(
        store,
        search,
        at=state.as_of if state else None,
        graph=policy.retrieval_graph,
        lifecycle=policy.lifecycle,
        automatic=True,
        architecture=policy.architecture,
        dense=dense,
        reranked=plan.reranked,
        events=plan.focus.events,
        config=policy.retrieval,
        source_sessions=source_sessions,
    )
    direct = [h.memory for h in plan.snapshot.hits if h.direct]
    plan.previous = previous_states(store, query, direct)
    if not plan.previous and len(direct) == len(plan.snapshot.hits):
        plan.lookup = PropertyLookup.from_query(query) or plan.snapshot.lookup
    if plan.focus.detail and (plan.previous or plan.named_chain):
        plan.focus = ReadFocus()
    if session and policy.lifecycle and not plan.dialogue and not state:
        plan.cold = historical(store, query, plan.focus.events, direct)


def _profiles(
    store: AtomicStore, plan: ReadPlan, query: str, user: str, info: dict
) -> list[Profile]:
    claims = profiles(store, user, discover=False)
    narrow = (
        plan.focus.focused
        or plan.snapshot.personal_intent
        or (plan.lookup and not plan.dialogue)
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


def _connections(store: AtomicStore, plan: ReadPlan, query: str, info: dict) -> None:
    policy = plan.policy
    if plan.snapshot.personal_intent or plan.previous:
        return
    group_allowed = bool(plan.words) and not plan.focus.focused and not plan.named_chain
    if policy.architecture == "legacy":
        if group_allowed:
            plan.group = _group(store, plan, query)
        if (
            plan.group
            and policy.graph_mode == "auto"
            and policy.retrieval.graph_weight
            and (identifier := single_identifier(query))
        ):
            plan.group_mismatches = {
                m.id
                for m in plan.group.members
                if identifier not in IDENTIFIER.findall(record_text(m))
            }
        return
    if not (policy.graph and policy.retrieval.graph_weight) or plan.dialogue:
        return
    if group_allowed:
        plan.route = plan.current_route(store)
    if plan.focus.state or plan.focus.events or plan.focus.choice or plan.lookup:
        return
    plan.paths = plan.current_paths(store)
    if plan.paths:
        plan.route = None
        if len(plan.paths) == 1:
            plan.path = plan.paths[0]
        info.update(
            probe_paths=len(plan.paths), probe_depth=len(plan.paths[0].members) - 1
        )


def _group(store: AtomicStore, plan: ReadPlan, query: str) -> Topic | None:
    # Use the same taxonomy as admission before falling back to a substring.
    if plan.policy.domains:
        label = suggested_domain("", query)
        if label and label not in query and (matches := domains(store, label, limit=1)):
            return matches[0]
        if matches := domains(store, query=query, limit=1):
            return matches[0]
    if plan.policy.topics:
        labels = {
            label
            for hit in plan.snapshot.hits
            if hit.direct
            for label in hit.memory.aliases
            if len(label) >= 2 and label in query
        }
        if labels:
            name = min(labels, key=lambda label: (-len(label), label))
            if matches := topics(store, name, limit=1):
                return matches[0]
    return None
