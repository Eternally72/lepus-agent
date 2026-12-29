"""Assemble revalidated evidence in wire order, keeping dependent sources together."""

from dataclasses import dataclass, field
from time import monotonic

from lepus_agent.shared.references import MemoryReference

from . import raw, rerank
from .admission import Admission
from .behavior import Prediction, suggestion
from .contextual import adjacent, plan_context
from .evidence_order import field_chain, note_references
from .grounding import NamedLookup
from .identifiers import IDENTIFIER
from .provenance import Supplement, statement_times
from .read_plan import ReadPlan, versions
from .retrieval import Hit
from .selection import needs_predecessor
from .store import AtomicStore


def assemble(
    store: AtomicStore, plan: ReadPlan, user: str, session_id: str | None, info: dict
) -> Admission:
    """Always start fresh. A tool may have changed the database since the last step."""
    out = Admission(store, plan, user, info)
    out.add_profiles()
    if plan.paths:
        _selected_path(out)
        return out
    if timeline := plan.timeline:
        items = timeline.sources
        if len(items) > out.room:
            out.drop("L0", "max_sources", items)
        elif plan.current_timeline(store) != timeline:
            out.drop("L0", "invalidated", items)
        elif all(out.eligible(m) for m in items):
            out.add(timeline.render(), "L0", items, "timeline")
        return out
    if (
        plan.period == "previous"
        and not plan.previous
        and needs_predecessor(plan.query, out.candidates)
    ):
        out.drop("L0", "missing_previous", out.candidates)
        out.references.append(
            MemoryReference(
                "没有查到能核实上一任的记录。不要拿现任代替上一任。",
                "fixed",
                key="missing_previous",
            )
        )
        return out
    if _field_chain(out):
        return out
    hits = out.current_hits()
    if isinstance(plan.lookup, NamedLookup) and plan.lookup.bridges:
        _property_chain(out, plan.lookup, hits)
        return out

    out.verify_links(hits)
    order = _order(out, user, session_id, hits)
    _primary(out, order, session_id)
    _route(out)
    for hit in order.tail:
        out.add_hit(hit)
    _supplement(out, order)
    for hit in order.deferred:
        out.add_hit(hit)
    if order.prediction:
        _prediction(out, order.prediction)
    if store.trace:
        info.update(
            graph_selected=out.graph_selected, graph_max_sources=out.graph_limit
        )
    for ref in order.raw_refs:
        out.add_raw(ref)
    return out


def _selected_path(out: Admission) -> None:
    # An unresolved terminal must not leak back as an independent lexical hit.
    plan = out.plan
    path = plan.path
    unchanged = plan.current_paths(out.store) == plan.paths
    if (
        path
        and unchanged
        and len(path.members) <= out.room
        and not any(m.rowid in out.invalid for m in path.members)
        and not out.disputed.intersection(versions(path.members))
    ):
        text = path.render(
            path.members, statements=statement_times(out.store, path.members)
        )
        if plan.period == "previous" and (plan.timeline or plan.previous):
            text = "首条只证明变更前的任职，后续信息按各自日期核对。\n" + text
        out.add(text, path.level, path.members, path.revision)
    else:
        if unchanged and not path and out.room:
            first = plan.paths[0]
            root = first.members[0]
            if all(
                choice.evidence[0] == first.evidence[0] for choice in plan.paths
            ) and out.eligible(root, adjacent_field=True):
                out.add(first.excerpts[0], "L0", (root,), "chain_root")
        out.references.append(
            MemoryReference(
                "记忆线索无法唯一核实，请说明缺少的证据，勿猜测。",
                "fixed",
                key="unresolved_chain",
            )
        )


def _field_chain(out: Admission) -> bool:
    """A compound field can use a complete chain of titled notes in one session."""
    plan = out.plan
    focus = plan.focus
    if not (
        out.adaptive
        and focus.detail
        and not (focus.choice or focus.asset or plan.lookup or out.disputed)
        and out.room >= 3
    ):
        return False
    chain = field_chain(
        out.store, plan.snapshot.hits, plan.query, focus.detail, out.config
    )
    if not chain:
        return False
    out.check_sources(chain)
    if not all(out.eligible(m, adjacent_field=True) for m in chain):
        return False
    out.add(
        "[同会话笔记线索，须核对主体和所问属性，缺少依据时勿猜测]\n"
        + "\n".join(m.content for m in chain),
        "L0",
        chain,
        "note_chain",
    )
    out.info.update(graph_selected=2, graph_max_sources=out.graph_limit)
    return True


def _property_chain(out: Admission, lookup: NamedLookup, hits: list[Hit]) -> None:
    chain = (*lookup.bridges, lookup.target)
    evidence = hits[: len(chain)]
    if out.store.trace:
        out.info.update(graph_selected=0, graph_max_sources=out.graph_limit)
    if not lookup.target or tuple(h.memory for h in evidence) != chain:
        out.drop("L0", "invalid_path", (m for m in chain if m))
    elif len(chain) > out.room:
        out.drop("L0", "max_sources", chain)
    else:
        out.add(
            "\n".join(h.reference() for h in evidence),
            "L0",
            chain,
            "property_link",
            compact="\n".join(h.reference(show_id=False) for h in evidence),
        )


@dataclass
class _Order:
    primary: list[Hit]
    tail: list[Hit] = field(default_factory=list)
    deferred: list[Hit] = field(default_factory=list)
    supplement: Supplement | None = None
    prediction: Prediction | None = None
    compare: bool = False
    joint: list[Hit | raw.Question] | None = None
    raw_refs: list[MemoryReference] = field(default_factory=list)


def _order(
    out: Admission, user: str, session_id: str | None, hits: list[Hit]
) -> _Order:
    plan, config = out.plan, out.config
    indirect = any(not hit.direct for hit in hits)
    contextual = (
        not plan.dialogue
        and not plan.focus.focused
        and not plan.focus.asset
        and not plan.previous
        and not plan.lookup
        and not config.diversity_enabled
        and not indirect
    )
    if not contextual:
        # Fixed retrieval puts the summary just after the first hit.
        if (out.adaptive and indirect) or config.diversity_enabled:
            return _Order(hits)
        return _Order(hits[:1], hits[1:])

    order = _Order(hits)
    if plan.policy.profiles and plan.recommend:
        need = suggestion(
            out.store,
            plan.query,
            user,
            (p.signal for p in out.profiles),
            out.candidates,
        )
        if need and need.dismissed:
            out.drop("L0", "user_feedback", need.sources, "behavior_pair")
            out.excluded.update((m.id, "user_feedback") for m in need.sources)
            hits = [h for h in hits if h.memory.id not in out.excluded]
        else:
            order.prediction = need
    order.compare = bool(
        plan.policy.graph
        and config.graph_weight
        and config.graph_max_sources
        and not plan.route
    )
    if plan.snapshot.standalone:
        order.primary = hits
    else:
        order.primary, order.deferred, order.supplement = plan_context(
            out.store,
            hits,
            plan.query,
            plan.words,
            out.room,
            config.candidate_limit if order.compare else 0,
            out.info,
        )
    if config.raw_recall and not (
        out.disputed
        or plan.route
        or plan.path
        or plan.cold
        or order.supplement
        or IDENTIFIER.search(plan.query)
    ):
        _include_questions(out, order, session_id)
    return order


def _include_questions(out: Admission, order: _Order, session_id: str | None) -> None:
    plan = out.plan
    scored = any(isinstance(key, str) for key in plan.reranked)
    questions = raw.shortlist(
        out.store,
        plan.query,
        session_id,
        out.config,
        plan.raw_scores,
        plan.words,
        joint=scored,
        audit=out.info.setdefault("raw", {}) if out.store.trace else None,
    )
    hits = order.primary
    if scored:
        order.joint = rerank.merge(hits, questions, plan.reranked, plan.query)
        return
    order.raw_refs = [q.reference() for q in questions]
    limit = out.config.max_sources
    displaced = raw.displace(
        () if out.sources else hits, plan.query, plan.words, limit, len(order.raw_refs)
    )
    if displaced:
        for i, hit in enumerate(hits):
            if i >= limit:
                out.drop("L0", "max_sources", (hit.memory,))
            elif hit.memory.id in displaced:
                out.drop("L0", "raw_context", (hit.memory,))
        order.primary = [h for h in hits[:limit] if h.memory.id not in displaced]


def _primary(out: Admission, order: _Order, session_id: str | None) -> None:
    config = out.config
    deadline = monotonic() + config.graph_timeout_ms / 1000
    ranked = order.joint if order.joint is not None else order.primary
    for rank, hit in enumerate(ranked):
        if isinstance(hit, raw.Question):
            accepted = out.add_raw(
                hit.reference(background=False),
                over_rank=out.room <= 0 or rank >= config.recall_limit,
            )
            if (
                accepted
                and out.room
                and (extra := raw.follow_up(out.store, hit.source, session_id))
            ):
                order.raw_refs.append(extra.reference())
            continue
        if order.joint is not None and rank >= config.recall_limit:
            out.drop("L0", "rank_limit", (hit.memory,))
            continue
        before = out.room
        out.add_hit(hit)
        if (
            order.compare
            and out.adaptive
            and rank < config.graph_seeds
            and out.graph_selected < out.graph_limit
            and hit.memory.aliases_json != "[]"
            and 0 < out.room < before
        ):
            _notes(out, hit, deadline)


def _notes(out: Admission, anchor: Hit, deadline: float) -> None:
    linked = note_references(
        out.store, anchor.memory, out.plan.query, out.config, deadline
    )
    out.check_sources(p[-1] for p in linked)
    for path in linked:
        if out.room <= 0 or out.graph_selected >= out.graph_limit:
            break
        note = path[-1]
        if all(m.id in out.sources for m in path[:-1]) and out.eligible(note):
            out.add(
                f"[同会话相关笔记，需核对关联] {note.content}",
                "L0",
                (note,),
                "note_reference",
                requires_all=versions(path[:-1]),
            )
            out.graph_selected += 1


def _route(out: Admission) -> None:
    route = out.plan.route
    if not route:
        return
    if out.plan.current_route(out.store) != route:
        out.drop("L1", "invalidated", route.members)
        return
    extra = tuple(m for m in route.members if out.eligible(m, "L1"))[: out.room]
    if extra:
        out.add(
            route.render(extra, out.statements, qualified=out.mentions.qualified),
            "L1",
            extra,
            route.revision,
        )
        out.graph_selected += len(extra)


def _supplement(out: Admission, order: _Order) -> None:
    plan = out.plan
    supplement = order.supplement
    if (
        not plan.dialogue
        and not plan.lookup
        and not plan.previous
        and plan.focus.detail
        and not out.quotes
        and out.room
    ):
        direct = (h.memory for h in (*order.primary, *order.tail) if h.direct)
        anchors = [m for m in (*plan.cold, *direct) if m.id in out.sources]
        supplement = adjacent(out.store, anchors, plan.focus.detail, plan.words)
    if supplement and supplement.anchor.id in out.sources and out.room:
        anchor, item = supplement.anchor, supplement.item
        out.check_sources((item,))
        if out.eligible(item, adjacent_field=True):
            out.add(
                f"[{supplement.label}] {supplement.quote}",
                "L0",
                (item,),
                supplement.kind,
                background=True,
                requires=(anchor.id, anchor.version),
            )


def _prediction(out: Admission, need: Prediction) -> None:
    pair = need.sources
    missing = tuple(m for m in pair if m.id not in out.sources)
    out.check_sources(missing)
    if len(missing) <= out.room and all(out.eligible(m) for m in missing):
        if out.store.trace:
            out.info["prediction"] = {"basis": need.basis, "sources": versions(pair)}
        out.add(
            need.render(missing),
            "L0",
            missing,
            "behavior_pair",
            background=True,
            requires_all=versions(m for m in pair if m.id in out.sources),
        )
