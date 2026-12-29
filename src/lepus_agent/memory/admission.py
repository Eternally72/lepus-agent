"""Recheck sources and spend a fresh budget for a single model request."""

from collections.abc import Iterable
from datetime import date

from lepus_agent.shared.lexical import normalize, terms
from lepus_agent.shared.references import MemoryReference

from .choices import inference_signal
from .mentions import MentionScope, scope_mentions
from .profiles import profiles
from .provenance import approved_spans, statement_times, unverified_automatic
from .read_plan import ReadPlan, versions
from .retention import still_shelved
from .retrieval import Hit
from .selection import disputed_versions, previous_states
from .store import AtomicStore, Memory


class Admission:
    """A provisional result. Publish its sources only after the whole read succeeds."""

    def __init__(self, store: AtomicStore, plan: ReadPlan, user: str, info: dict):
        self.store = store
        self.plan = plan
        self.info = info
        self.config = plan.policy.retrieval
        self.adaptive = plan.policy.graph_mode == "auto"
        self.graph_limit = (
            self.config.graph_max_sources if self.adaptive else self.config.max_sources
        )
        self.graph_selected = 0
        self.references: list[MemoryReference] = []
        self.sources: set[str] = set()
        # Two adjacent versions of one memory count as two evidence sources.
        self.items: dict[int, Memory] = {}
        self.raw_count = 0
        self.excluded: dict[str, str] = {}
        self.candidates = plan.candidates()
        self.invalid: set[int] = set()
        self.disputed: set[tuple[str, int]] = set()
        self.check_sources((*self.candidates, *plan.previous.values()))
        if plan.previous:
            # The endpoints may be intact after a corrected intermediate
            # version was archived. Revalidate the entire link before reuse.
            current = previous_states(
                store, (m for m in self.candidates if m.id in plan.previous)
            )
            for key, prior in plan.previous.items():
                if current.get(key) != prior:
                    self.invalid.add(prior.rowid)
        if self.disputed:
            self.references.append(
                MemoryReference(
                    "部分相关事实存在尚未核实的冲突。不要猜测冲突项的值，缺少依据时请说明无法确定。",
                    "fixed",
                    key="pending_conflict",
                )
            )
        # Rejections and conflicts still apply when profile injection is disabled.
        self.profiles = profiles(store, user, discover=False)
        self.blocked = {
            (p.workspace, normalize(p.signal))
            for p in self.profiles
            if p.conflict or p.status == "rejected"
        }
        self.verbatim: set[tuple[str, int, str]] = set()
        if plan.focus.choice:
            self.verbatim = {
                (s.memory_id, s.version, s.quote)
                for s in approved_spans(store, self.candidates)
            }
        self.verified: set[str] = set()
        self.uncovered = plan.words.copy()
        self.statements: dict[tuple[str, int], float] = {}
        self.quotes: dict[int, str] = {}
        self.mentions = MentionScope()

    @property
    def room(self) -> int:
        return self.config.max_sources - len(self.items) - self.raw_count

    def check_sources(self, items: Iterable[Memory]) -> None:
        """Check planned sources and later supplements in the same read snapshot."""
        batch = tuple(items)
        self.invalid.update(unverified_automatic(self.store, batch))
        self.disputed.update(disputed_versions(self.store, batch))

    def drop(
        self, level: str, reason: str, items: Iterable[Memory] = (), key: str = ""
    ) -> None:
        if self.store.trace:
            self.info.setdefault("dropped", []).append(
                {
                    "level": level,
                    "reason": reason,
                    "sources": versions(items),
                    "key": key,
                }
            )

    def add(
        self,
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
        self.sources.update(m.id for m in items)
        self.items.update((m.rowid, m) for m in items)
        self.references.append(
            MemoryReference(
                text,
                level,
                versions(items),
                key,
                compact=compact,
                background=background,
                requires=requires,
                requires_all=requires_all,
            )
        )

    def add_raw(self, reference: MemoryReference, *, over_rank: bool = False) -> bool:
        if self.room and not over_rank and not self.disputed:
            self.references.append(reference)
            self.raw_count += 1
            return True
        if self.store.trace:
            reason = "pending_conflict" if self.disputed else "max_sources"
            self.info.setdefault("dropped", []).append(
                reference.metadata() | {"reason": "rank_limit" if over_rank else reason}
            )
        return False

    def add_profiles(self) -> None:
        active = {p.id: p for p in self.profiles if p.active}
        level = "L2"
        for key in self.plan.profile_ids:
            if not (p := active.get(key)):
                self.drop(level, "inactive", key=key)
            elif len({m.id for m in p.sources} - self.sources) > self.room:
                # A profile cannot lose one of its two supporting versions.
                self.drop(level, "max_sources", p.sources, key)
            else:
                self.add(
                    p.reference(),
                    level,
                    p.sources,
                    key,
                    background=key in self.plan.background_profiles,
                )

    def eligible(
        self, item: Memory, level: str = "L0", *, adjacent_field: bool = False
    ) -> bool:
        reason = self._exclusion(item, adjacent_field)
        if reason:
            self.drop(level, reason, (item,))
            return False
        return True

    def _exclusion(self, m: Memory, adjacent: bool) -> str | None:
        if m.id in self.sources:
            return "duplicate"
        if m.rowid in self.invalid:
            return "invalidated"
        if m.id in self.excluded:
            return self.excluded[m.id]
        if (m.id, m.version) in self.disputed:
            return "pending_conflict"
        # A known participant can interrupt the literal subject ("X 由 Y 负责").
        # Keep that partial evidence without relaxing requests for exact quotes.
        detail = self.plan.focus.detail
        if reason := self.plan.focus.exclusion(
            m,
            linked=adjacent
            or m.id in self.mentions.joint
            or m.id in self.mentions.activity_match
            or (
                m.id in self.mentions.specific
                and detail is not None
                and detail.matches_action(m)
            )
            or m.rowid in self.plan.snapshot.relation_rows,
            verbatim=(m.id, m.version, m.content) in self.verbatim,
        ):
            return reason
        if m.declared:
            return "declaration"
        if m.signal and (m.workspace, normalize(inference_signal(m))) in self.blocked:
            return "conflict_or_rejected"
        return self.plan.lookup.exclusion(m) if self.plan.lookup else None

    def _unchanged(self, item: Memory) -> bool:
        try:
            return self.store.get(item.id, at=self.plan.snapshot.at) == item
        except ValueError:
            return False

    def current_hits(self) -> list[Hit]:
        if not self.plan.focus.state and not self.plan.previous:
            # Speaker time and approval time may fall on different days.
            self.statements = statement_times(self.store, self.candidates)
        if not (
            self.plan.dialogue
            or self.plan.focus.state
            or self.plan.focus.events
            or self.plan.focus.choice
            or self.plan.previous
            or self.plan.lookup
            or self.plan.recommend
            or self.disputed
        ):
            self.mentions = scope_mentions(
                self.store, self.plan.query, self.candidates, include_peers=True
            )
            for key in self.mentions.excluded:
                self.excluded[key] = "name_only"
        hits = []
        for hit in self.plan.snapshot.hits:
            if not self.eligible(hit.memory):
                continue
            if self._unchanged(hit.memory):
                hits.append(hit)
            else:
                self.drop("L0", "invalidated", (hit.memory,))
        for m in self.plan.cold:
            if self.room and self.eligible(m) and still_shelved(self.store, m):
                self.add(
                    f"[{m.id} v{m.version} 已归档的历史事件，{date.fromtimestamp(m.valid_from)} 记录，需核对后续变更] {m.content}",
                    "L0",
                    (m,),
                )
        return hits

    def verify_links(self, hits: list[Hit]) -> None:
        self.verified = self.sources | {hit.memory.id for hit in hits}
        for bridge in self.plan.snapshot.bridges:
            if self.eligible(bridge) and self._unchanged(bridge):
                self.verified.add(bridge.id)
        if detail := self.plan.focus.detail:
            self.quotes = detail.supplement(
                self.store, [h.memory for h in hits if h.direct]
            )
            if self.quotes:
                hits.sort(key=lambda h: h.memory.rowid not in self.quotes)
        if self.store.trace:
            self.info["approved_quotes"] = len(self.quotes)

    def add_hit(self, hit: Hit) -> None:
        item = hit.memory
        if item.id in self.sources:
            self.drop("L0", "duplicate", (item,))
            return
        if self.room <= 0:
            self.drop("L0", "max_sources", (item,))
            return
        if not hit.direct:
            # A path alternates memory IDs and relations. Recheck every bridge.
            if (self.adaptive or self.plan.dialogue) and not self.verified.issuperset(
                hit.path[:-1:2]
            ):
                self.excluded[item.id] = "invalid_path"
            elif self.graph_selected >= self.graph_limit:
                self.excluded[item.id] = "graph_max_sources"
            if item.id in self.excluded:
                self.drop("L0", self.excluded[item.id], (item,))
                return
            self.graph_selected += 1
        if state := self.plan.focus.state:
            self.add(
                f"[{item.id} v{item.version} {date.fromtimestamp(state.as_of)} 有效] {item.content}",
                "L0",
                (item,),
            )
        elif prior := self.plan.previous.get(item.id):
            self._add_previous(prior, item)
        else:
            self._add_content(hit)

    def _add_previous(self, prior: Memory, latest: Memory) -> None:
        if prior.rowid in self.invalid:
            self.drop("L0", "invalidated", (prior,))
            return
        before = f"[{prior.id} v{prior.version} 历史记录，变更前有效] {prior.content}"
        if self.plan.period == "change":
            if self.room < 2:
                self.drop("L0", "max_sources", (prior, latest))
                return
            after = f"[{latest.id} v{latest.version} 变更后有效] {latest.content}"
            self.add(f"{before}\n{after}", "L0", (prior, latest), "state_change")
        else:
            self.add(before, "L0", (prior,))

    def _add_content(self, hit: Hit) -> None:
        item = hit.memory
        if spans := self.mentions.qualified.get(item.id):
            lines = [hit.reference(quote=s.quote, stated_at=s.stated_at) for s in spans]
            self.add(
                "[用户原话。逐句核对人物，只回答原文明确说明的内容，不要把他人的角色归给用户。]\n"
                + "\n".join(lines),
                "L0",
                (item,),
                "qualified_mentions",
            )
            return
        stamp = self.statements.get((item.id, item.version))
        quote = self.quotes.get(item.rowid)
        compact = None
        # Preserve a short form only if it covers a new part of the question.
        if hit.direct and self.uncovered:
            matched = self.uncovered.intersection(
                terms(quote if quote is not None else item.content)
            )
            if matched:
                self.uncovered.difference_update(matched)
                compact = hit.reference(show_id=False, quote=quote, stated_at=stamp)
        self.add(
            hit.reference(quote=quote, stated_at=stamp), "L0", (item,), compact=compact
        )
