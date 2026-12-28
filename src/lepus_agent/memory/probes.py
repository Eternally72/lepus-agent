"""Complete a missing field with a small, ephemeral path over named L0 mentions."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from time import monotonic

from lepus_agent.shared.lexical import match_query, normalize, query_terms

from .claims import tentative_quote
from .lexical import stem
from .mentions import query_anchor, topic_terms
from .provenance import Evidence, approved_spans
from .routes import Connection
from .selection import disputed_versions
from .store import COLUMNS, TABLES, Memory
from .taxonomy import mentions
from .temporal import quoted_day

_QUESTIONS = {
    "place": r"在哪|哪里|哪儿|哪座城市|什么地方|\bwhere\b",
    "organization": r"哪[家个所]?(?:公司|组织|机构|学校)|\b(?:which|what) (?:company|organi[sz]ation|school)\b",
    "person": r"谁|哪位|\bwho\b",
    "time": r"何时|什么时候|哪天|哪一年|几号|\bwhen\b",
    "result": r"结果如何|结果是什么|成功了吗|\boutcome\b",
}
_UNSAFE = re.compile(
    r"那边|那里|可能|假如|如果|大概|不确定|未确认|曾经|以前|\b(?:there|maybe|if|previously)\b",
    re.IGNORECASE,
)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_ACTIVITY = re.compile(
    r"(?:(?:哪儿|哪里|什么地方)([\u3400-\u9fff]{2,8})|\bwhere (?:do|does|did) .+ ([a-z]{4,}))\??$"
)


@dataclass(frozen=True)
class Node:
    item: Memory
    evidence: Evidence
    details: dict

    def supplies(self, field, query):
        text = self.evidence.quote
        if field == "time":
            return ("start" in self.details and self.details["start"] in text) or (
                self.item.occurred_at is not None
                and quoted_day(text, text, self.item.kind, self.evidence.stated_at)
                == self.item.occurred_at
            )
        if field == "result":
            return "result" in self.details and self.details["result"] in text
        return any(
            k == field and name not in query for k, name in self.evidence.entities
        )


def _nodes(store, *, ids=(), pivot=None, words=(), limit=64):
    where, params = store.view().predicate()
    if pivot:
        cond = (
            "v.id IN (SELECT version_id FROM memory_entities WHERE kind=? AND name=?)"
        )
        args = pivot
    else:
        cond = "v.id IN (SELECT value FROM json_each(?))"
        args = (json.dumps(ids),)
    base = f"""SELECT {COLUMNS},c.session_id,c.details
               FROM {TABLES} JOIN memory_cards c ON c.version_id=v.id"""
    scope = f"""WHERE {where} AND m.workspace=? AND v.declared=0 AND v.signal=''
                AND {cond}"""
    params = (*params, store.workspace, *args)
    rows = store.db.execute(
        f"{base} {scope} ORDER BY v.id DESC LIMIT ?", (*params, limit + 1)
    ).fetchall()
    if len(rows) > limit and pivot:
        # A frequent name is a poor discriminator. Search *within* its active
        # versions using the rest of the question, including older matches.
        match = match_query(" ".join(sorted(words)))
        if not match:
            return []
        rows = store.db.execute(
            f"""{base} JOIN memory_fts ON memory_fts.rowid=v.id
                {scope} AND memory_fts MATCH ?
                ORDER BY bm25(memory_fts),v.id DESC LIMIT ?""",
            (*params, match, limit + 1),
        ).fetchall()
        if len(rows) > limit:
            return []  # A truncated tie is not a unique answer.
    cards = {r[1]: (store.memory(r[:-2]), r[-2], json.loads(r[-1])) for r in rows}
    items = [card[0] for card in cards.values()]
    conflicts = disputed_versions(store, items)
    nodes = []
    for span in approved_spans(store, items):
        item, sid, details = cards[span.memory_id]
        if sid != span.session_id or (item.id, item.version) in conflicts:
            continue
        for statement in span.statements():
            if not statement.entities or (pivot and pivot not in statement.entities):
                continue
            text = statement.quote
            if _UNSAFE.search(text) or tentative_quote(text, text):
                continue
            nodes.append(Node(item, statement, details))
    return nodes


def _resolved_value(store, value):
    """An untyped literal can borrow a search key only from an independent mention."""
    where, params = store.view().predicate()
    kinds = store.db.execute(
        f"""SELECT DISTINCT e.kind FROM memory_entities e
        JOIN memory_versions v ON v.id=e.version_id JOIN memories m ON m.id=v.memory_id
        WHERE {where} AND m.workspace=? AND e.name=? LIMIT 2""",
        (*params, store.workspace, value),
    ).fetchall()
    return (kinds[0][0], value) if len(kinds) == 1 else None


def _pivots(store, paths, seen, words, field, query):
    """Compare roles across statements, even when they come from different cards."""
    candidates = []
    for path in paths:
        statement = path[-1].evidence
        clauses = normalize(statement.quote).split(",")
        tags = statement.entities
        if statement.relation:
            _, attribute, value = map(normalize, statement.relation)
            if (
                attribute in query
                and not any(name == value for _, name in tags)
                and (resolved := _resolved_value(store, value))
            ):
                tags = (*tags, resolved)
        for key in tags:
            if key in seen or key[0] == field:
                continue
            local = " ".join(c for c in clauses if mentions(c, key[1]))
            clues = words.intersection(topic_terms(local, key[1]))
            candidates.append((key, path, clues))
    options = defaultdict(list)
    for key, path, clues in candidates:
        if not any(clues < other for _, _, other in candidates):
            options[key].append(path)
    return options


def _supported_paths(paths, words, direct, subjects, activity):
    """A matching terminal beats a type alone. Extra words cannot resolve conflicts."""
    candidates = []
    specific = []
    for path in dict.fromkeys(paths):
        prefix = words.intersection(
            stem(word) for e in path.evidence[:-1] for word in query_terms(e.quote)
        )
        terminal = words.intersection(map(stem, query_terms(path.evidence[-1].quote)))
        # A trip destination alone cannot establish where someone works.
        if (
            activity
            and activity.isdisjoint(prefix | terminal)
            and not terminal - prefix
        ):
            continue
        # A typed destination cannot replace a direct match for the actual
        # subject of the question, even when the latter has no field label.
        if any(clues > (prefix | terminal) for clues in subjects):
            continue
        if direct is not None and not (prefix | terminal) > direct:
            continue
        candidates.append(path)
        if terminal - prefix:
            specific.append(path)
    return tuple((specific or candidates)[:4])


def probe(store, query, hits, config):
    depth = min(
        2, config.graph_hops, config.graph_max_sources - 1, config.max_sources - 1
    )
    fields = [k for k, r in _QUESTIONS.items() if re.search(r, query)]
    if depth < 1 or len(fields) != 1 or not hits:
        return ()
    deadline = monotonic() + config.graph_timeout_ms / 1000
    field = fields[0]
    roots = _nodes(store, ids=[h.memory.rowid for h in hits[: config.graph_seeds]])
    anchor = query_anchor(query, (tag for n in roots for tag in n.evidence.entities))
    if not anchor:
        return ()
    words = topic_terms(query, anchor[1])
    action = _ACTIVITY.search(query) if field == "place" else None
    # Generic terms like "工作" carry meaning as the verb of a location question.
    activity = set(map(stem, query_terms(action[1] or action[2]))) if action else set()
    words.update(activity)
    roots = [n for n in roots if anchor in n.evidence.entities]
    subjects = [
        words.intersection(map(stem, query_terms(h.memory.content)))
        for h in hits
        if h.direct and mentions(normalize(h.memory.content), anchor[1])
    ]
    direct = [n for n in roots if n.supplies(field, query)]
    covered = (
        words.intersection(
            stem(word) for n in direct for word in query_terms(n.evidence.quote)
        )
        if direct
        else None
    )
    if covered == words:
        return ()
    paths = [(n,) for n in roots]
    limit = min(config.candidate_limit, 64)
    seen = {anchor}
    for _ in range(depth):
        if len(paths) > 64 or monotonic() >= deadline:
            return ()
        options = _pivots(store, paths, seen, words, field, query)
        if not options or len(options) > min(5, config.graph_neighbors):
            break
        seen.update(options)
        paths = []
        answers = []
        for pivot, parents in options.items():
            for n in _nodes(store, pivot=pivot, words=words, limit=limit):
                if monotonic() >= deadline:
                    return ()
                for parent in parents:
                    if any(p.item.id == n.item.id for p in parent):
                        continue
                    path = (*parent, n)
                    years = set(_YEAR.findall(query))
                    for p in path:
                        years.update(_YEAR.findall(p.evidence.quote))
                    if len(years) > 1:
                        continue
                    if n.supplies(field, query):
                        answers.append(
                            Connection(
                                "chain",
                                anchor[1],
                                tuple(p.evidence.session_id for p in path),
                                tuple(p.item for p in path),
                                tuple(p.evidence for p in path),
                            )
                        )
                    elif len(paths) <= limit:
                        paths.append(path)
        if answers:
            eligible = _supported_paths(answers, words, covered, subjects, activity)
            return eligible if monotonic() < deadline else ()
        if len(paths) > limit:
            break
    return ()
