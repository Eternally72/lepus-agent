"""Retrieve a bounded set of editable events using only same-session quotes."""

from collections import defaultdict

from lepus_agent.learning.sources import UserSource
from lepus_agent.shared.lexical import match_query, query_terms

from .cards import Turn
from .events import TERMINAL
from .privacy import declined
from .provenance import approved_spans
from .store import COLUMNS, TABLES, AtomicStore


def candidates(store: AtomicStore, turns: list[Turn]):
    first = turns[0]
    terms = " ".join(t.quote[:250] for t in turns)
    match = match_query(terms)
    if not match:
        return
    where, params = store.view().predicate()
    rows = store.db.execute(
        f"""SELECT {COLUMNS},c.title,c.state FROM {TABLES}
        JOIN memory_cards c ON c.version_id=v.id JOIN memory_auto_saves a ON a.version_id=v.id
        JOIN memory_fts ON memory_fts.rowid=v.id
        WHERE {where} AND m.workspace=? AND c.session_id=? AND memory_fts MATCH ?
        AND m.kind IN ('plan','event','experience') AND v.closed_by IS NULL
        AND NOT EXISTS (SELECT 1 FROM memory_spans s WHERE s.version_id=v.id AND s.stated_at>=?)
        ORDER BY memory_fts.rank,v.id DESC LIMIT 12""",
        (*params, store.workspace, first.source.session_id, match, first.stated_at),
    )
    found = [(store.memory(r[:-2]), *r[-2:]) for r in rows if r[-1] not in TERMINAL]
    spans = defaultdict(list)
    for s in approved_spans(store, (m for m, _, _ in found)):
        if s.session_id == first.source.session_id and s.role != "hypothesis":
            spans[s.memory_id].append(s)
    keys = set(query_terms(terms))
    for m, title, state in found:
        quotes = spans[m.id]
        if not quotes:
            continue
        span = max(
            quotes,
            key=lambda s: (len(keys.intersection(query_terms(s.quote))), s.stated_at),
        )
        source = UserSource.load(
            store.db, store.workspace, span.turn_id, session_id=span.session_id
        )
        if source and not declined(source.text):
            yield (
                Turn(source, span.stated_at, "", m.rowid, span.quote, role=span.role),
                title,
                state,
            )
