"""Lexical seeding, bounded graph traversal and evidence ranking."""

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from math import isfinite
from time import monotonic, perf_counter_ns

from lepus_agent.shared.lexical import match_query, normalize, query_terms
from lepus_agent.storage.transaction import new_transaction
from lepus_agent.tracing import Observer, trace_for

from .dialogue import exploratory
from .diversity import session_order
from .evidence_order import group_notes
from .graph import pagerank
from .grounding import DetailRequest, NamedLookup, destination
from .identifiers import IDENTIFIER, references
from .lexical import card_ranks, prioritize_subjects, topic_words, weak_overlap
from .lifecycle import Signals, assess
from .personal import PersonalLookup
from .policy import DEFAULT_POLICY, RetrievalConfig, graph_mode
from .query import GraphPlan, is_relational, plan_graph
from .routes import mismatched_types
from .semantic import fuse
from .store import COLUMNS, TABLES, AtomicStore, Memory, View
from .temporal import EventWindow, time_label


@dataclass(frozen=True)
class Hit:
    memory: Memory
    path: tuple[str, ...]
    lexical_rank: int | None
    probability: float | None
    base_score: float
    signals: Signals | None

    @property
    def direct(self) -> bool:
        return len(self.path) == 1

    @property
    def score(self) -> float:
        return self.base_score * (self.signals.multiplier if self.signals else 1.0)

    def reference(
        self,
        *,
        show_id: bool = True,
        quote: str | None = None,
        stated_at: float | None = None,
    ) -> str:
        item = self.memory
        identity = f"{item.id} " if show_id else ""
        warning = self.signals.warning if self.signals else ""
        via = " 编号引用" if "identifier_reference" in self.path[1::2] else ""
        dates = time_label(item.kind, item.occurred_at, stated_at)
        stamp = f" · {dates}" if dates else ""
        body = f"已批准原话「{quote}」" if quote else item.content
        return f"[{identity}v{item.version} {item.kind}{warning}{via}{stamp}] {body}"


@dataclass(frozen=True)
class Recall:
    hits: tuple[Hit, ...]
    fallback: str | None = None
    at: float | None = None
    lookup: NamedLookup | None = None
    # Search-only predecessors must still be visible when context is assembled.
    bridges: tuple[Memory, ...] = ()
    personal_intent: str | None = None
    relation_rows: frozenset[int] = frozenset()


def focus_property(
    store: AtomicStore,
    view: View,
    query: str,
    hits: list[Hit],
    config: RetrievalConfig,
    lifecycle: bool,
    now: float,
    info: dict,
    *,
    adaptive: bool,
) -> tuple[list[Hit], NamedLookup | None]:
    """Resolve explicit possessives with bounded, same-scope phrase lookups."""
    if not hits or any(not h.direct for h in hits):
        return hits, None
    question = normalize(query)
    lookup = NamedLookup.resolve(question, (h.memory for h in hits))
    if not lookup and adaptive and config.graph_weight and config.graph_max_sources:
        route = destination(question, (h.memory for h in hits))
        if route is not None:
            trips, lookup = route
            trip_ids = {item.id for item in trips}
            hits = [h for h in hits if h.memory.id in trip_ids]
    if not lookup or not lookup.bridges:
        return hits, lookup
    if lookup.next_fields:
        if (
            not adaptive
            or not config.graph_weight
            or min(config.graph_hops, config.graph_max_sources) < 2
        ):
            return hits, lookup
        middle = lookup.linked_fact(store, view, config.candidate_limit)
        if not middle or not (advanced := lookup.advance(middle)):
            return hits, lookup
        lookup = advanced
    target = lookup.linked_fact(store, view, config.candidate_limit)
    if not target:
        return hits, lookup

    def evidence(item):
        if existing := next((h for h in hits if h.memory == item), None):
            return existing
        return Hit(
            item,
            (item.id,),
            1,
            None,
            1 / 21,
            assess(item, now, config=config) if lifecycle else None,
        )

    chain = (*lookup.bridges, target)
    info["property_link"] = [(m.id, m.version) for m in chain]
    ordered = [
        *(evidence(m) for m in chain),
        *(h for h in hits if h.memory not in chain),
    ]
    return ordered[: config.candidate_limit], replace(lookup, target=target)


def _lexical(
    store: AtomicStore,
    query: str,
    view: View,
    limit: int,
    personal: PersonalLookup | None = None,
    topic: set[str] | None = None,
) -> list[Memory]:
    where, params = view.predicate()
    db = store.db
    if view.events:
        query = view.events.subject
        if not query_terms(query):
            return [
                store.memory(row)
                for row in db.execute(
                    f"SELECT {COLUMNS} FROM {TABLES} WHERE {where} ORDER BY v.occurred_at DESC,v.id DESC LIMIT ?",
                    (*params, limit),
                )
            ]
    match = (
        personal.match
        if personal
        else match_query(" ".join(sorted(topic)) if topic else query)
    )
    # Exact aliases also cover identifiers with punctuation, e.g. CI-17.
    rows = db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES}
        JOIN memory_aliases a ON a.version_id=v.id
        WHERE {where} AND a.alias=? ORDER BY v.id DESC LIMIT ?""",
        (*params, normalize(query), limit),
    ).fetchall()
    if match:
        rows.extend(
            db.execute(
                f"""SELECT {COLUMNS} FROM {TABLES}
            JOIN memory_fts ON memory_fts.rowid=v.id
            WHERE {where} AND memory_fts MATCH ?
            ORDER BY bm25(memory_fts,1.0,2.0),v.id DESC LIMIT ?""",
                (*params, match, limit),
            )
        )
    elif len(query) <= 2:
        rows.extend(
            db.execute(
                f"""SELECT {COLUMNS} FROM {TABLES}
            WHERE {where} AND instr(lower(v.content),?)>0 ORDER BY v.id DESC LIMIT ?""",
                (*params, normalize(query), limit),
            )
        )
    return list({row[0]: store.memory(row) for row in rows}.values())[:limit]


def card_pool(
    store, query, view, config, dense, *, advice, personal=None, details=None
):
    """Use the same visible shortlist before scoring and at the final read."""
    topic = topic_words(set(query_terms(query))) if advice else None
    direct = _lexical(
        store, query.strip(), view, config.candidate_limit, personal, topic
    )
    lexical = {m.rowid: i for i, m in enumerate(direct, 1)}
    if details is not None:
        details["pruned"] = []
        if topic:
            details["topic_term_count"] = len(topic)
    semantic = {}
    if config.semantic and dense:
        direct, semantic = fuse(
            store,
            view,
            direct,
            lexical,
            dense,
            config,
            details,
            advice=advice,
        )
    return direct, lexical, semantic


def _cause_seeds(
    store: AtomicStore, view: View, lookup: PersonalLookup, limit: int
) -> list[Memory]:
    """An explicit cause edge may carry the reason instead of the action's text."""
    where, params = view.predicate()
    rows = store.db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES}
        JOIN memory_fts ON memory_fts.rowid=v.id
        WHERE {where} AND memory_fts MATCH ?
          AND EXISTS(SELECT 1 FROM memory_edges e WHERE e.src=v.id AND e.relation='caused_by')
        ORDER BY bm25(memory_fts),v.id DESC LIMIT ?""",
        (*params, lookup.subject_match, limit),
    )
    return [store.memory(row) for row in rows]


def _expand(
    store: AtomicStore,
    view: View,
    plan: GraphPlan,
    deadline: float,
    config: RetrievalConfig,
    stats: dict | None,
):
    db = store.db
    where, params = view.predicate()
    records = {item.rowid: item for item in plan.seeds}
    paths = {item.rowid: (item.id,) for item in plan.seeds}
    # An unnumbered lexical hit can break ties between visible graph neighbors.
    # It still needs a valid edge and consumes the same graph budget.
    tie_break = ""
    hint_params = ()
    if plan.neighbor_hints:
        tie_break = "(e.dst IN (SELECT value FROM json_each(?))) DESC,"
        hint_params = (json.dumps(plan.neighbor_hints),)

    def neighbors(src: int, relations: tuple[str, ...], limit: int):
        if monotonic() >= deadline:
            raise TimeoutError
        relation_filter = ""
        if relations:
            placeholders = ",".join("?" for _ in relations)
            relation_filter = f"AND e.relation IN ({placeholders})"
        return db.execute(
            f"""SELECT {COLUMNS}, e.relation, e.weight FROM {TABLES}
            JOIN memory_edges e ON e.dst=v.id
            WHERE {where} AND e.src=? {relation_filter}
            ORDER BY e.weight DESC, {tie_break} v.id DESC, e.relation LIMIT ?""",
            (*params, src, *relations, *hint_params, limit),
        )

    def mixed_neighbors(src: int, relations: tuple[str, ...], depth: int):
        # Prefer addressing both relations directly. If one is still missing,
        # try the next visible bridge only when the previous one is a dead end.
        rows = []
        for relation in relations:
            rows.extend(neighbors(src, (relation,), 1))
            if len(rows) == config.graph_neighbors:
                break
        follow = tuple(r for r in relations if all(row[-2] != r for row in rows))
        if (
            len(rows) == 1
            and follow
            and depth < plan.hops
            and config.graph_neighbors > 1
        ):
            for offset, bridge in enumerate(
                neighbors(src, (rows[0][-2],), config.graph_neighbors)
            ):
                if bridge[0] in records:
                    continue
                if offset and stats is not None:
                    stats["supplemental_probes"] += 1
                end = next(neighbors(bridge[0], follow, 1), None)
                if end and end[0] not in records:
                    return [bridge], follow
        return rows, follow

    edges: dict[int, dict[int, float]] = {}
    frontier = [(src, plan.relations) for src in records]
    for hop in range(1, plan.hops + 1):
        if not frontier:
            break
        if stats is not None:
            stats["hops"] = hop
        pending = []
        for src, relations in frontier:
            if plan.intent == "mixed":
                rows, follow = mixed_neighbors(src, relations, hop)
            else:
                rows = neighbors(src, relations, config.graph_neighbors)
                follow = plan.continuation or relations
            for row in rows:
                item = store.memory(row[:-2])
                relation, weight = row[-2:]
                dst = item.rowid
                edges.setdefault(src, {}).setdefault(dst, weight)
                if stats is not None:
                    stats["edges"] += 1
                if dst not in records:
                    if stats is not None:
                        stats["nodes"] += 1
                    records[dst] = item
                    paths[dst] = (*paths[src], relation, item.id)
                    if plan.intent != "mixed" or follow:
                        pending.append((dst, follow))
        frontier = pending
    # A text-only import may have explicit references but no typed edges.
    # Never use these hints to extend or replace an existing typed path.
    if not edges and plan.reference_anchor:
        for source, item, depth in references(
            store, view, plan.seeds, plan.reference_anchor, plan.hops, deadline
        ):
            records[item.rowid] = item
            paths[item.rowid] = (*paths[source.rowid], "identifier_reference", item.id)
            edges[source.rowid] = {item.rowid: 1.0}
            if stats is not None:
                stats["reference_edges"] += 1
                stats["edges"] += 1
                stats["nodes"] = len(records)
                stats["hops"] = depth
    return records, paths, edges


def recall(
    store: AtomicStore,
    query: str,
    *,
    history: bool = False,
    at: float | None = None,
    graph: bool | str = True,
    lifecycle: bool = True,
    automatic: bool = False,
    architecture: str = "legacy",
    limit: int | None = None,
    graph_timeout: float | None = None,
    config: RetrievalConfig = DEFAULT_POLICY.retrieval,
    source_sessions: Mapping[str, str] | None = None,
    on_trace: Observer | None = None,
    events: EventWindow | None = None,
    dense: dict[int, float] | None = None,
    reranked: Mapping[int, float] | None = None,
) -> Recall:
    """One consistent read, including visibility filtering before both Top-K steps."""
    if not isinstance(query, str) or not 0 < len(query.strip()) <= 4000:
        raise ValueError("检索词须为 1～4000 个字符")
    if type(history) is not bool or (history and at is not None):
        raise ValueError("history 和 at 不能同时指定")
    if architecture not in ("session", "legacy"):
        raise ValueError("未知记忆架构")
    mode = graph_mode(graph)
    limit = config.recall_limit if limit is None else limit
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit 必须为 1～100")
    graph_timeout = (
        config.graph_timeout_ms / 1000 if graph_timeout is None else graph_timeout
    )
    # Zero is the original API's immediate timeout, useful for fallback tests.
    if (
        type(graph_timeout) not in (int, float)
        or not isfinite(graph_timeout)
        or graph_timeout < 0
    ):
        raise ValueError("graph_timeout 必须为非负有限秒数")
    now = store.now()
    view = store.view(history, now if at is None and not history else at)
    current_prompt = automatic and not history and at is None
    if events:
        if not current_prompt:
            raise ValueError("活动时间窗口限自动召回当前事件")
        view = replace(view, events=events)
    trace = store.trace if on_trace is None else trace_for(on_trace, store.turn_id)
    if store.db.in_transaction:
        trace = trace_for(None)
    with trace.span("memory.recall") as details, new_transaction(store.db, write=False):
        if trace:
            start = perf_counter_ns()
        # Only the legacy atom index relies on fixed sentence templates.
        # Session cards contain the speaker's own wording.
        personal = (
            PersonalLookup.parse(normalize(query))
            if architecture == "legacy" and current_prompt and not events
            else None
        )
        advice = (
            current_prompt
            and not personal
            and not events
            and not IDENTIFIER.search(query)
            and exploratory(query)
        )
        direct, lexical_ranks, semantic_ranks = card_pool(
            store,
            query,
            view,
            config,
            dense if not history and at is None else None,
            advice=advice,
            personal=personal,
            details=details if trace else None,
        )
        initial = direct
        if personal:
            direct = [m for m in direct if personal.accepts(m)]
            details["personal_intent"] = personal.intent
            if (
                not direct
                and personal.intent == "reason"
                and mode != "off"
                and config.graph_weight
                and config.graph_max_sources
                and graph_timeout
            ):
                if trace:
                    details["pruned"].extend(
                        card_ranks(
                            m,
                            lexical_ranks,
                            semantic_ranks.get(m.rowid),
                            "personal_mismatch",
                        )
                        for m in initial
                    )
                initial = _cause_seeds(store, view, personal, config.candidate_limit)
                direct = [m for m in initial if personal.accepts(m, linked=True)]
                details["cause_probe"] = True
        elif current_prompt:
            words = set(query_terms(query))
            direct = [
                m
                for m in direct
                if m.rowid in semantic_ranks
                or not weak_overlap(words, m.content, m.aliases)
            ]
            if not events:
                prioritize_subjects(normalize(query), direct)
        mismatches = (
            mismatched_types(store, normalize(query), direct)
            if automatic and not history
            else set()
        )
        if mismatches:
            direct = [m for m in direct if m.rowid not in mismatches]
        if trace:
            plan_start = perf_counter_ns()
            lexical_ms = (plan_start - start) / 1e6
            weak_filtered = len(initial) - len(direct) - len(mismatches)
        if personal and personal.intent != "reason":
            plan = GraphPlan(skipped="personal_lookup")
        else:
            plan = plan_graph(query, direct, mode, history, config)
            if personal and plan.seeds:
                plan = replace(plan, relations=("caused_by",))
        relation_detail = False
        if (
            automatic
            and mode == "auto"
            and plan.intent in {"cause", "dependency", "evidence"}
            and plan.seeds
            and (detail := DetailRequest.parse(normalize(query)))
            and any(is_relational(field) for field in detail.fields)
        ):
            # Validate the action before allowing its linked evidence to omit it.
            matched = tuple(m for m in plan.seeds if detail.matches_action(m))
            plan = replace(
                plan, seeds=matched, skipped=None if matched else "weak_seeds"
            )
            relation_detail = True
        if plan.ignored:
            direct = [m for m in direct if m.rowid not in plan.ignored]
        ranks = {item.rowid: rank for rank, item in enumerate(direct, 1)}
        if trace:
            planning_ms = (perf_counter_ns() - plan_start) / 1e6

            def exclusion(rowid):
                if rowid in mismatches:
                    return "entity_type"
                if rowid in plan.mismatched:
                    return "identifier_mismatch"
                if rowid in plan.ignored:
                    return "intent_only"
                if rowid not in ranks:
                    return "personal_mismatch" if personal else "weak_overlap"
                return None

            normalized = normalize(query)
            details.update(
                automatic=automatic,
                history=history,
                at=at,
                now=now,
                candidate_count=len(initial),
                weak_filtered=weak_filtered,
                intent_filtered=len(plan.ignored),
                identifier_filtered=len(plan.mismatched),
                lexical_search_ms=lexical_ms,
                candidate_limit=config.candidate_limit,
                terms=[sha256(t.encode()).hexdigest() for t in query_terms(query)],
                candidates=[
                    {
                        **card_ranks(
                            m,
                            lexical_ranks,
                            semantic_ranks.get(m.rowid),
                            exclusion(m.rowid),
                        ),
                        "rank": i,
                        "alias": normalized in m.aliases,
                    }
                    for i, m in enumerate(initial, 1)
                ],
            )
        records = {item.rowid: item for item in direct}
        paths = {item.rowid: (item.id,) for item in direct}
        probabilities = {}
        connected = set()
        fallback = None

        # Unbounded history can span incompatible time periods. Traverse only
        # a current or explicitly dated snapshot.
        seeds = plan.seeds
        stats = None
        if trace:
            expansion_start = perf_counter_ns()
            stats = {
                "mode": mode,
                "enabled": mode != "off",
                "intent": plan.intent,
                "planning_ms": planning_ms,
                "relations": list(plan.relations),
                "continuation": list(plan.continuation),
                "planned_hops": plan.hops,
                "skipped": plan.skipped,
                "seeds": [(m.id, m.version) for m in seeds],
                "hops": 0,
                "nodes": len(seeds),
                "edges": 0,
                "reference_edges": 0,
                "supplemental_probes": 0,
            }
        if seeds:
            deadline = monotonic() + graph_timeout
            try:
                neighbors, routes, edges = _expand(
                    store, view, plan, deadline, config, stats
                )
                if not edges:
                    fallback = "no_edges"
                else:
                    result = pagerank(
                        {m.rowid: 1 / ranks[m.rowid] for m in seeds}, edges
                    )
                    if monotonic() >= deadline:
                        fallback = "graph_timeout"
                    elif result is None:
                        fallback = "not_converged"
                    else:
                        probabilities = result
                        records = neighbors | records
                        paths = routes | paths
                        if mode == "auto" and plan.intent != "topic":
                            # Prefer connected paths over dangling seeds. An
                            # inferred cross-reference keeps its own path label.
                            connected.update(edges)
                            for destinations in edges.values():
                                connected.update(destinations)
            except TimeoutError:
                fallback = "graph_timeout"
            except sqlite3.OperationalError:
                fallback = "graph_unavailable"

        if stats is not None:
            stats.update(
                fallback=fallback,
                connected_nodes=len(connected),
                added=len(records) - len(direct),
                elapsed_ms=(perf_counter_ns() - expansion_start) / 1e6,
            )
            details["graph"] = stats
            rank_start = perf_counter_ns()
        scores = {n: 1 / (20 + r) for n, r in ranks.items()}
        for r, n in enumerate(
            sorted(probabilities, key=probabilities.get, reverse=True), 1
        ):
            scores[n] = scores.get(n, 0) + config.graph_weight / (20 + r)
        # A historical request should never be reranked by a later assessment.
        adjust = lifecycle and not history and at is None
        hits = [
            Hit(
                item,
                paths[n],
                ranks.get(n),
                probabilities.get(n),
                scores[n],
                assess(item, now, config=config) if adjust else None,
            )
            for n, item in records.items()
        ]

        # Keep the strongest direct evidence ahead of graph-only candidates.
        # An exact alias always wins over a fuzzy match.
        exact = normalize(query)

        def priority(hit: Hit) -> tuple[bool, float]:
            weight = hit.signals.multiplier if hit.signals else 1.0
            return exact in hit.memory.aliases, weight / (20 + ranks[hit.memory.rowid])

        best = max((h for h in hits if h.lexical_rank), key=priority, default=None)
        # A mixed two-hop route has matched both requested relations. Keep its
        # bridge and endpoint next to the protected subject, in that order.
        chains = {}
        if plan.intent == "mixed":
            for hit in hits:
                if len(hit.path) == 5:
                    root, _, bridge, _, end = hit.path
                    chains[root] = {bridge: 1, end: 2}

        def ranking_key(hit: Hit, first: Hit | None, score: float) -> tuple:
            chain = chains.get(first.memory.id) if first else None
            return (
                hit is not first,
                chain.get(hit.memory.id, 3) if chain else 3,
                hit.memory.rowid not in connected,
                -score,
                hit.memory.rowid,
            )

        hits.sort(key=lambda hit: ranking_key(hit, best, hit.score))
        # Reserve one slot for the leading semantic match if age alone
        # would leave the window entirely to more recent lexical matches.
        if (
            automatic
            and semantic_ranks
            and limit > 1
            and not (personal or events or connected or config.diversity_enabled)
        ):
            strongest = next(iter(semantic_ranks))
            for i, hit in enumerate(hits[limit:], limit):
                if (
                    hit.direct
                    and hit.memory.rowid == strongest
                    and hit.memory.confidence is None
                ):
                    hits.insert(limit - 1, hits.pop(i))
                    details["semantic_rescued"] = True
                    break
        if trace:
            rank_ms = (perf_counter_ns() - rank_start) / 1e6
            lifecycle_ranks = {h.memory.rowid: i for i, h in enumerate(hits, 1)}
            diversity = {
                "enabled": config.diversity_enabled,
                "changed": False,
                "max_per_session": config.max_per_session,
                "keep_top": config.diversity_keep_top,
            }
            details["diversity"] = diversity
        if config.diversity_enabled and not history and at is None and len(direct) > 1:
            if trace:
                diversity_start = perf_counter_ns()
            # Leave graph-only hops in their original positions.
            lexical = {h.memory.rowid: h for h in hits if h.lexical_rank}
            order = iter(
                session_order(
                    store,
                    list(lexical),
                    source_sessions=source_sessions,
                    max_per_session=config.max_per_session,
                    keep_top=config.diversity_keep_top,
                    limit=sum(h.lexical_rank is not None for h in hits[:limit]),
                    stats=diversity if trace else None,
                )
            )
            hits = [lexical[next(order)] if h.lexical_rank else h for h in hits]
            if trace:
                diversity["elapsed_ms"] = (perf_counter_ns() - diversity_start) / 1e6
        if (
            reranked
            and current_prompt
            and architecture == "session"
            and all(h.direct for h in hits)
        ):
            hits.sort(
                key=lambda hit: (
                    exact not in hit.memory.aliases,
                    -reranked.get(hit.memory.rowid, float("-inf")),
                )
            )
            details["reranked"] = sum(h.memory.rowid in reranked for h in hits)
        lookup = None
        if automatic and not history and at is None:
            hits, lookup = focus_property(
                store,
                view,
                query,
                hits,
                config,
                adjust,
                now,
                details,
                adaptive=mode == "auto",
            )
            if (
                mode == "auto"
                and config.graph_weight
                and config.graph_max_sources
                and graph_timeout
                and not fallback
                and not connected
                and not lookup
                and not config.diversity_enabled
                and len(hits) > 1
                and exact not in hits[0].memory.aliases
                and all(h.direct for h in hits)
            ):
                hits = group_notes(exact, hits, config, details)
        if trace:
            # Compare the same fused candidates without lifecycle adjustment.
            direct_hits = [h for h in hits if h.lexical_rank]
            first = min(
                direct_hits,
                key=lambda h: (exact not in h.memory.aliases, h.lexical_rank),
                default=None,
            )
            before = sorted(hits, key=lambda h: ranking_key(h, first, h.base_score))
            base_ranks = {h.memory.rowid: i for i, h in enumerate(before, 1)}
            details.update(
                lifecycle_rank_ms=rank_ms,
                lifecycle=adjust,
                lifecycle_weights={
                    "freshness": config.freshness_weight,
                    "importance": config.importance_weight,
                    "confidence": config.confidence_weight,
                }
                if adjust
                else None,
                limit=limit,
                ranked=[
                    _rank_detail(
                        hit,
                        i,
                        limit,
                        hit is best,
                        base_ranks[hit.memory.rowid],
                        lifecycle_ranks.get(hit.memory.rowid, i),
                    )
                    for i, hit in enumerate(hits, 1)
                ],
                returned=[(h.memory.id, h.memory.version) for h in hits[:limit]],
            )
        return Recall(
            tuple(hits[:limit]),
            fallback,
            at,
            lookup,
            personal_intent=personal.intent if personal else None,
            # Both ends can be direct lexical hits, with no hop in either path.
            relation_rows=frozenset(connected) if relation_detail else frozenset(),
        )


def _rank_detail(
    hit: Hit,
    rank: int,
    limit: int,
    protected: bool,
    base_rank: int,
    lifecycle_rank: int,
) -> dict:
    signals = hit.signals
    return {
        "id": hit.memory.id,
        "version": hit.memory.version,
        "path": hit.path,
        "lexical_rank": hit.lexical_rank,
        "rank": rank,
        "protected": protected,
        "base_rank": base_rank,
        "lifecycle_rank": lifecycle_rank,
        "rank_delta": base_rank - rank,
        "origin": "lexical" if hit.lexical_rank else "graph",
        "probability": hit.probability,
        "base_score": hit.base_score,
        "score": hit.score,
        "freshness": signals.freshness if signals else None,
        "confidence": signals.confidence if signals else None,
        "importance": signals.importance if signals else None,
        "multiplier": signals.multiplier if signals else 1.0,
        "filtered": "recall_limit" if rank > limit else None,
    }
