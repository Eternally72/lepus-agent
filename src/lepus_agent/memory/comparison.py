"""A single follow-up lookup for changes across dated, first-person statements."""

import re
from collections import Counter
from datetime import date
from itertools import pairwise

from lepus_agent.shared.lexical import match_query, terms

from .identifiers import asset_numbers
from .lexical import content_words
from .provenance import Evidence, Supplement, approved_spans
from .store import COLUMNS, TABLES, AtomicStore, Memory

_CHANGE = re.compile(
    r"变化|变过|改变|变迁|前后对比|\b(?:changed?|changes|evolved?|difference)\b"
)
_SELF = re.compile(
    r"我(?:的|有|现在|后来|买|用|还|又|最|目前|在|已经|当时)|\bi\b", re.IGNORECASE
)


def _features(text):
    parts = terms(text)
    words = content_words({t for t in parts if len(t) > 1})
    pairs = {(x, y) for x, y in pairwise(parts) if x in words and y in words}
    return Counter(t for t in parts if t in words), pairs


def _valid(span: Evidence):
    return (
        span.role not in {"hypothesis", "plan"}
        and _SELF.search(span.quote)
        and not asset_numbers(span.quote)
    )


def follow_up(
    store: AtomicStore, query: str, seeds: list[Memory], limit: int, info: dict
) -> Supplement | None:
    """Use repeated terms from one anchored quote. Never feed a result back in."""
    if not _CHANGE.search(query) or asset_numbers(query):
        return None
    _, requested = _features(query)
    if not requested:
        return None
    # A very common word can dominate the first few lexical ranks. Prefer
    # original query phrases when choosing the bounded set to inspect.
    seeds = sorted(
        seeds, key=lambda m: len(requested & _features(m.content)[1]), reverse=True
    )
    allowed = {
        (m.id, m.version): m
        for m in seeds[:5]
        if not m.signal and m.kind not in ("plan", "preference")
    }
    best = None
    for span in approved_spans(store, allowed.values()):
        if not _valid(span):
            continue
        counts, phrases = _features(span.quote)
        overlap = len(requested & phrases)
        keys = [
            w
            for w, n in counts.most_common()
            if n > 1 and len(w) >= (3 if w.isascii() else 2)
        ]
        if overlap and keys and (best is None or overlap > best[0]):
            best = overlap, span, keys[:4], phrases
    if not best:
        return None
    _, source, keys, phrases = best
    anchor = allowed[source.memory_id, source.version]
    where, params = store.view().predicate()
    cards = store.db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES}
           JOIN memory_fts ON memory_fts.rowid=v.id
           JOIN memory_cards c ON c.version_id=v.id
           WHERE {where} AND m.workspace=? AND v.signal='' AND v.declared=0
             AND v.version=m.version AND v.closed_by IS NULL
             AND m.kind NOT IN ('plan','preference') AND c.session_id<>?
             AND memory_fts MATCH ?
           ORDER BY bm25(memory_fts),v.id DESC LIMIT ?""",
        (
            *params,
            store.workspace,
            source.session_id,
            match_query(" ".join(keys)),
            min(limit, 12),
        ),
    )
    items = {(r[1], r[3]): store.memory(r) for r in cards}
    info["comparison_candidates"] = len(items)
    ranked = []
    for span in approved_spans(store, items.values()):
        if (
            span.stated_at <= source.stated_at
            or not _valid(span)
            or span.quote == source.quote
        ):
            continue
        words, pairs = _features(span.quote)
        shared = pairs & phrases
        if not words.keys().isdisjoint(keys) and len(shared) >= 2:
            ranked.append((len(shared), span.stated_at, span))
    if not ranked:
        return None
    ranked.sort(key=lambda r: r[:2], reverse=True)
    if len(ranked) > 1 and ranked[0][:2] == ranked[1][:2]:
        return None
    _, at, winner = ranked[0]
    item = items[winner.memory_id, winner.version]
    return Supplement(
        anchor,
        item,
        winner.quote,
        "comparison",
        f"{date.fromtimestamp(at)} 跨会话补查，核对时间和主体后再比较",
    )
