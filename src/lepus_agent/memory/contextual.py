"""Bounded evidence from neighboring user turns in a session."""

import json
import re
from collections import defaultdict

from lepus_agent.shared.lexical import normalize, query_terms

from .comparison import follow_up
from .grounding import DetailRequest
from .identifiers import asset_numbers
from .lexical import content_words
from .provenance import Supplement, approved_spans
from .retrieval import Hit
from .store import COLUMNS, TABLES, AtomicStore, Memory


def adjacent(
    store: AtomicStore,
    anchors: list[Memory],
    detail: DetailRequest | None,
    words: set[str],
) -> Supplement | None:
    """A neighboring statement can supply the requested field, never its subject."""
    if detail:
        words = set(query_terms(" ".join(detail.fields)))
        for anchor in anchors:
            words.difference_update(query_terms(anchor.content))
    if not words:
        return None
    by_id = {m.rowid: m for m in anchors[:5] if m.workspace == store.workspace}
    if not by_id:
        return None
    # Count every actual turn, even if it was never selected for memory.
    # An archived anchor has already passed the historical lookup. The
    # supplementary card must independently pass the active view.
    where, params = store.view().predicate()
    rows = store.db.execute(
        f"""WITH origin AS (
            SELECT DISTINCT s.version_id AS anchor, t.session_id,
              (SELECT p.turn_id FROM turns p WHERE p.session_id=t.session_id
                AND p.workspace=t.workspace AND p.id<t.id ORDER BY p.id DESC LIMIT 1) AS prev,
              (SELECT n.turn_id FROM turns n WHERE n.session_id=t.session_id
                AND n.workspace=t.workspace AND n.id>t.id ORDER BY n.id LIMIT 1) AS next
            FROM memory_spans s JOIN turns t ON s.turn_id=t.turn_id
            JOIN memory_cards c ON c.version_id=s.version_id AND c.session_id=t.session_id
            WHERE s.version_id IN (SELECT value FROM json_each(?))
              AND t.workspace=? AND s.role!='hypothesis'
              AND NOT EXISTS (SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)
            ORDER BY s.version_id,t.id LIMIT 40
        )
        SELECT {COLUMNS}, o.anchor, neighbor.turn_id FROM origin o
        JOIN memory_spans neighbor ON neighbor.turn_id IN (o.prev,o.next)
        JOIN memory_cards c ON c.version_id=neighbor.version_id AND c.session_id=o.session_id
        JOIN ({TABLES}) ON v.id=c.version_id
        WHERE {where} AND v.version=m.version AND v.closed_by IS NULL
          AND m.workspace=? AND v.id!=o.anchor AND v.declared=0
          AND neighbor.role!='hypothesis'
        ORDER BY o.anchor, v.id LIMIT 40""",
        (json.dumps(list(by_id)), store.workspace, *params, store.workspace),
    ).fetchall()
    links = {
        (row[1], row[3], row[-1]): (by_id[row[-2]], store.memory(row[:-2]))
        for row in rows
    }
    found = []
    for span in approved_spans(store, [item for _, item in links.values()]):
        pair = links.get((span.memory_id, span.version, span.turn_id))
        if not pair or span.role == "hypothesis":
            continue
        anchor, item = pair
        if detail and detail.subject not in normalize(anchor.content):
            continue
        if not detail and (item.signal or anchor.signal):
            continue
        missing = words.difference(query_terms(anchor.content))
        if not missing.intersection(query_terms(span.quote)):
            continue
        if asset_numbers(span.quote) - asset_numbers(anchor.content):
            continue
        found.append(Supplement(anchor, item, span.quote))
    # Do not choose between multiple plausible speakers or unrelated values.
    return found[0] if len(found) == 1 else None


def _weight_sessions(store: AtomicStore, hits: list[Hit], query: set[str]) -> list[Hit]:
    """Use up to five distinct matching turns per session to break close ties."""
    if len(hits) < 3 or not (words := content_words(query)):
        return hits
    scores = {(h.memory.id, h.memory.version): h.score for h in hits}
    turns = defaultdict(dict)
    origins = defaultdict(set)
    for s in approved_spans(store, (h.memory for h in hits)):
        if s.role == "hypothesis" or not words.intersection(query_terms(s.quote)):
            continue
        key = (s.memory_id, s.version)
        by_turn = turns[s.session_id]
        by_turn[s.turn_id] = max(by_turn.get(s.turn_id, 0), scores[key])
        origins[key].add((s.session_id, s.turn_id))
    if not origins:
        return hits
    top = {
        sid: sorted(t.items(), key=lambda pair: -pair[1])[:5]
        for sid, t in turns.items()
    }

    def weight(hit: Hit):
        # Only *other* turns vote. Multiple cards from a single answer
        # and long multi-span cards cannot manufacture supporting votes.
        own = origins[hit.memory.id, hit.memory.version]
        support = 0.0
        for sid in {s for s, _ in own}:
            extra = [score for turn, score in top[sid] if (sid, turn) not in own]
            support = max(support, sum(score / (2**i) for i, score in enumerate(extra)))
        return hit.score + min(0.12 * hit.score, 0.065 * support)

    return hits[:1] + sorted(hits[1:], key=weight, reverse=True)


def plan_context(
    store: AtomicStore,
    direct: list[Hit],
    question: str,
    query: set[str],
    room: int,
    follow_up_limit: int,
    info: dict,
) -> tuple[list[Hit], list[Hit], Supplement | None]:
    """Protect direct matches, then offer one dependent quote before weaker ties."""
    hits = _weight_sessions(store, direct, query)
    info["session_reordered"] = hits != direct
    if re.search(r"和|以及|、|对比|比较|\b(?:and|versus|compare)\b", question):
        ordered = _complementary(hits, query)
        info["complementary_reordered"] = ordered != hits
        hits = ordered
    words = content_words(query)
    if not hits or room < 2 or len(words) < 3:
        return hits, [], None
    comparison = (
        follow_up(store, question, [h.memory for h in hits], follow_up_limit, info)
        if follow_up_limit
        else None
    )
    matches = [
        h for h in hits if len(words.intersection(query_terms(h.memory.content))) >= 2
    ]
    if comparison:
        matches = [
            h
            for h in hits
            if h == hits[0] or h in matches or h.memory == comparison.anchor
        ]
    if not matches or hits[0] != matches[0] or len(matches) >= room:
        return hits, [], None
    extra = comparison or adjacent(store, [matches[0].memory], None, words)
    if not extra or any(h.memory == extra.item for h in hits):
        return hits, [], None
    return matches, [h for h in hits if h not in matches], extra


def _complementary(hits: list[Hit], query: set[str]) -> list[Hit]:
    """Reward a missing part of a compound question before repeated evidence."""
    missing = content_words(query)
    selected = []
    remaining = hits.copy()
    by_id = {
        h.memory.rowid: missing.intersection(query_terms(h.memory.content))
        for h in hits
    }
    while remaining and missing:
        index = 0
        if selected:
            # Only compare near peers. Preserve session ordering between ties.
            floor = remaining[0].score * 0.8
            index = max(
                range(min(6, len(remaining))),
                key=lambda i: (
                    len(missing & by_id[remaining[i].memory.rowid])
                    if remaining[i].score >= floor
                    else -1
                ),
            )
        chosen = remaining.pop(index)
        selected.append(chosen)
        missing.difference_update(by_id[chosen.memory.rowid])
    return selected + remaining
