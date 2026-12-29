"""Resolve a changing property at the granularity of cited statements."""

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import date

from lepus_agent.shared.lexical import normalize

from .choices import attribution
from .claims import sentences, tentative_quote
from .mentions import query_anchor, question_type
from .provenance import (
    Evidence,
    approved_spans,
    bound_relation,
    may_change_property,
    unverified_automatic,
)
from .selection import Period, asks_predecessor, previous_states
from .store import AtomicStore, Memory

_TOTAL = re.compile(
    r"(?:请问|还记得)?我(?:现在|目前|当前|原先|之前|以前|原来)?"
    r"(?:(?:和|与)(?:现在|目前)(?:分别)?)?"
    r"(?:总共|一共|总计|还|手上|手头)?(?:拥?有|持有)(?:多少|几)([\w-]{2,24}?)(?:呢|吗)?[?。]?"
)
_NUMBER = r"(?:[零一二三四五六七八九十百千万两]+|\d+)"
_UNIT_LAST = re.compile(
    r"(?:请问|还记得)?我(?:现在|目前|当前|原先|之前|以前|原来)?(?:拥有|持有)?的"
    r"([\w-]{1,24}?)(?:一共|总共|总计)?有(?:多少|几)([\u3400-\u9fff]{1,2})[?。]?"
)
_EN_TOTAL = re.compile(
    r"how many ([\w -]{2,48}?) (?:do|did) i (?:currently |previously |still |now )?"
    r"(?:have|own)(?: now| before| at present)?\??"
)
_EN_NUMBER = (
    r"(?:\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"(?:thir|four|fif|six|seven|eigh|nine)teen|(?:twen|thir|for|fif|six|seven|eigh|nine)ty"
    r"(?:[ -](?:one|two|three|four|five|six|seven|eight|nine))?)"
)
_LOCATION = re.compile(
    r"(?:请问|还记得)?([\w·-]{1,40}的[\w·-]{1,30}?)(?:现在|目前|原来|以前|之前)?"
    r"(?:[放存收摆藏]?[在到]?|搬到|挪到|改到|迁到)(?:哪[里儿]?|什么地方)(?:了|呢)?[?。]?"
)


@dataclass(frozen=True)
class Observation:
    memory: Memory
    evidence: Evidence
    changed: bool = False


@dataclass(frozen=True)
class Timeline:
    observations: tuple[Observation, ...]
    period: Period

    @property
    def sources(self) -> tuple[Memory, ...]:
        return tuple(dict.fromkeys(o.memory for o in self.observations))

    def render(self) -> str:
        if not self.observations:
            return "先前的记录已被纠正，缺少能核实变更前状态的证据。"
        lines = [
            "下面只列出变更前的旧记录。回答当时的情况即可，这些信息已过时。"
            if self.period == "previous"
            else "按发言时间核对原话，记录只证明当时的情况。"
        ]
        for observation in self.observations:
            m, s = observation.memory, observation.evidence
            label = "变更前" if self.period == "previous" else "当时记录"
            if m.kind == "plan":
                label += " · 计划，未证明已发生"
            lines.append(
                f"[{m.id} v{m.version} {label} · {date.fromtimestamp(s.stated_at)}] {s.quote}"
            )
        return "\n".join(lines)


def property_changes(candidates: Iterable[Memory]) -> Iterator[Memory]:
    for m in candidates:
        if m.kind in {"fact", "plan"} and any(
            may_change_property(line) for line in sentences(m.content)
        ):
            yield m


@dataclass(frozen=True)
class Transition:
    states: tuple[Observation, ...]
    outdated: frozenset[Evidence]


def transitions(observations: Iterable[Observation]) -> Iterator[Transition]:
    """An update affects only the exact typed field in its original statement.

    Inputs come from approved_spans in speech order. A second assignment
    without an explicit transition is an ambiguity, not a new version.
    """
    groups = defaultdict(dict)
    for obs in observations:
        m, span = obs.memory, obs.evidence
        if m.kind not in {"fact", "plan"} or not span.relation:
            continue
        proof = bound_relation(span.quote, span.role, span.entities)
        if not proof or not proof.value_kind:
            continue
        owner, field, _ = map(normalize, proof.triple)
        # Rescheduling an activity does not change a standing fact or the
        # meeting point of another occurrence of the same activity.
        occurrence = m.occurred_at if m.kind == "plan" else None
        key = (proof.subject, owner, field, proof.value_kind, m.kind, occurrence)
        groups[key][span.turn_id, span.quote] = (obs, proof.action)
    for group in groups.values():
        if len(group) < 2:
            continue
        prior = []
        for obs, action in group.values():
            if prior and (
                action == "add"
                or prior[-1].evidence.stated_at >= obs.evidence.stated_at
                or prior[-1].memory.rated
                or prior[-1].evidence.relation == obs.evidence.relation
            ):
                break
            if prior and action == "correct":
                prior.pop()
            prior.append(obs)
        else:
            outdated = frozenset(
                o.evidence for o, _ in group.values() if o != prior[-1]
            )
            yield Transition(tuple(prior), outdated)


def _asked_field(query, anchor, span):
    if not span.relation or anchor not in span.entities:
        return False
    owner, field, value = map(normalize, span.relation)
    # A named role may be the first hop, not the requested answer.
    target = "person" if asks_predecessor(query) else question_type(query)
    if target and any(k != target and v == value for k, v in span.entities):
        return False
    name = anchor[1]
    if owner != name and not (
        anchor[0] == "project" and owner in (f"{name}项目", f"project {name}")
    ):
        return False
    if field in query:
        return True
    if target == "place":
        activity = re.sub(r"(?:地点|地址|场所|室)$", "", field)
        return len(activity) >= 2 and activity in query
    return False


def history_scope(store, query, candidates):
    """Resolve the requested property before looking up earlier versions."""
    spans = approved_spans(store, candidates)
    anchor = query_anchor(query, (tag for s in spans for tag in s.entities))
    if not anchor:
        return set()
    return {
        s.memory_id
        for span in spans
        for s in span.statements()
        if _asked_field(query, anchor, s)
    }


def previous_origin(store, items, previous) -> Observation | None:
    """Use a closed version only if it is still the immediate, valid predecessor."""
    if len(previous) != 1:
        return None
    key, prior = next(iter(previous.items()))
    current = [m for m in items if m.id == key]
    if (
        prior.valid_until is None
        or previous_states(store, current) != previous
        or unverified_automatic(store, [prior, *current])
    ):
        return None
    end = math.nextafter(prior.valid_until, -math.inf)
    before = approved_spans(store, [prior], at=end)
    after = approved_spans(store, current)
    if len(before) != 1 or len(after) != 1:
        return None
    old, new = before[0], after[0]
    if (
        old.quote == prior.content
        and old.relation
        and new.relation
        and tuple(map(normalize, old.relation[:2]))
        == tuple(map(normalize, new.relation[:2]))
        and normalize(old.relation[2]) != normalize(new.relation[2])
    ):
        return Observation(prior, old)
    return None


def _property(
    query: str, observations: list[Observation], *, dated: bool
) -> tuple[Observation, ...]:
    anchor = query_anchor(
        query, (tag for o in observations for tag in o.evidence.entities)
    )
    if not anchor:
        return ()
    # An update can repeat the full subject and omit its label. Use the
    # question's single verified anchor only for this comparison. Indexed
    # relations that lost an endpoint must not be reconstructed.
    for i, obs in enumerate(observations):
        span = obs.evidence
        if span.relation or not span.unindexed or anchor in span.entities:
            continue
        if any(n == anchor[1] for _, n in span.entities):
            continue
        tags = (*span.entities, anchor)
        proof = bound_relation(span.quote, span.role, tags)
        if proof and proof.subject == anchor and proof.action == "update":
            linked = replace(span, relation=proof.triple, entities=tags)
            observations[i] = Observation(obs.memory, linked)
    if dated:
        # The first version may be one statement in a larger card. Its
        # neighbours should not become answers just because they share a date.
        exact = [o for o in observations if _asked_field(query, anchor, o.evidence)]
        if len(exact) == 1:
            return (exact[0],)
    matches = []
    for chain in transitions(observations):
        span = chain.states[-1].evidence
        if _asked_field(query, anchor, span):
            matches.append(chain.states)
    return matches[0] if len(matches) == 1 else ()


def _total(subject: str) -> re.Pattern:
    # The unit and object travel together. A purchase alone is not a total.
    return re.compile(
        r"^我(?:(?:刚刚?|今天|昨天|又|新|已经|最近){0,3}[买添增][^,。?!]{0,32},我?)?"
        r"(?:现在|目前|当前)?(?:总共|一共|总计|还|手上|手头)?(?:拥有|有|持有)"
        + _NUMBER
        + re.escape(subject)
        + r"(?=[,。.!]|了|$)"
    )


def _place(subject: str) -> re.Pattern:
    # Two different places alone are not enough to establish a move.
    return re.compile(
        "^"
        + re.escape(subject)
        + r"(?:平时|一直|原来|原定|原本|现在|目前)?(?:已经|已|现已)?"
        r"(?:[放存收摆藏设定]?在|(?P<change>(?:从[^,。?!]{1,48})?[搬挪迁移改转][至到]了?))"
        r"[\w·-]{2,60}(?=[,。.!]|$)"
    )


def literal_pattern(query: str) -> re.Pattern | None:
    """Recognize explicit totals and placements even without an entity label."""
    if request := _TOTAL.fullmatch(query):
        return _total(request[1])
    if request := _UNIT_LAST.fullmatch(query):
        return _total(request[2] + request[1])
    if request := _EN_TOTAL.fullmatch(query):
        return re.compile(
            r"^(?:by the way, )?i (?:now |currently )?(?:own|have) "
            + _EN_NUMBER
            + " "
            + re.escape(request[1])
            + r"(?=[.,!]|$)"
        )
    if request := _LOCATION.fullmatch(query):
        return _place(request[1])
    return None


def resolve(
    store: AtomicStore,
    query: str,
    period: Period,
    candidates: tuple[Memory, ...],
    *,
    at: float | None = None,
) -> Timeline | None:
    """Compare only the same explicit property, before the final Top K cut."""
    if not candidates:
        return None
    choice = attribution(query) if period == "current" and at is None else None
    pattern = literal_pattern(query) if not choice and at is None else None
    if not (choice or pattern or at is not None or any(property_changes(candidates))):
        return None
    items = {
        m.id: m
        for m in candidates
        if m.workspace == store.workspace and not m.signal and not m.declared
    }
    invalid = unverified_automatic(store, items.values())
    spans = approved_spans(store, items.values(), include_shelved=True, at=at)
    if choice:
        selected = choice(
            part
            for s in spans
            if s.role not in ("plan", "hypothesis")
            and items[s.memory_id].kind != "plan"
            and items[s.memory_id].rowid not in invalid
            for part in s.statements()
        )
        if not selected or any(items[s.memory_id].archived for s in selected):
            return None
        return Timeline(
            tuple(Observation(items[s.memory_id], s) for s in selected), period
        )
    observations = {}
    facts = []
    for span in spans:
        m = items[span.memory_id]
        if m.rowid in invalid:
            continue
        for part in span.statements():
            if part.relation or (
                part.unindexed and part.entities and may_change_property(part.quote)
            ):
                facts.append(Observation(m, part))
            if (
                not pattern
                or m.kind == "plan"
                or part.role not in {"context", "fact", "result"}
            ):
                continue
            if (match := pattern.match(normalize(part.quote))) and not tentative_quote(
                span.quote, part.quote
            ):
                changed = bool(match.groupdict().get("change"))
                observations[(part.turn_id, part.quote)] = Observation(m, part, changed)
    if facts and (states := _property(query, facts, dated=at is not None)):
        if period == "current":
            return Timeline(states[-1:], period)
        if len(states) < 2:
            return Timeline((), period)
        return Timeline(states[-2:] if period == "change" else states[-2:-1], period)
    ordered = list(observations.values())
    if (
        len(ordered) < 2
        or any(o.memory.rated for o in ordered[:-1])
        or ordered[-1].evidence.stated_at == ordered[-2].evidence.stated_at
    ):
        return None
    if pattern and "change" in pattern.groupindex and not ordered[-1].changed:
        return None
    if period == "change":
        return Timeline(tuple(ordered[-2:]), period)
    return Timeline((ordered[-2 if period == "previous" else -1],), period)
