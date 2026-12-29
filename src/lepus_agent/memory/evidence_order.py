"""Group already retrieved, titled notes. A co-mention is not a stored fact."""

import re
from collections import Counter
from time import monotonic
from typing import TYPE_CHECKING

from lepus_agent.shared.lexical import normalize, terms

from .lexical import stem, topic_words
from .policy import RetrievalConfig
from .store import COLUMNS, TABLES, AtomicStore, Memory

if TYPE_CHECKING:
    from .retrieval import Hit

_NAME = re.compile(
    r"(?<!\w)[A-Z][A-Za-z]+(?: (?:[A-Z][A-Za-z]+|of|and|the))*|[《「“]([^》」”\n]{2,40})[》」”]"
)
_COMMON = frozenset(
    [
        "this",
        "that",
        "there",
        "with",
        "after",
        "when",
        "which",
        "from",
        "they",
        "were",
        "before",
        "their",
        "also",
    ]
)


def _names(text: str, query: str) -> set[str]:
    names = set()
    for match in _NAME.finditer(text):
        name = normalize(match[1] or match[0]).removeprefix("the ")
        if (len(name) >= 4 or match[1]) and name not in query and name not in _COMMON:
            names.add(name)
    return names


def _mentions(text: str, title: str) -> bool:
    if title not in text:
        return False
    if re.search(r"[\u3400-\u9fff]", title):
        return len(title) >= 3
    return len(title) >= 4 and bool(
        re.search(r"(?<!\w)" + re.escape(title) + r"(?!\w)", text)
    )


def prioritize_titles(query: str, hits: list[Hit]) -> None:
    """Preserve a question's named starting point ahead of incidental matches."""

    def named(hit: Hit) -> bool:
        item = hit.memory
        if item.aliases_json == "[]":
            return False
        heading, sep, _ = item.content.partition("\n")
        title = normalize(heading)
        if not sep or title not in item.aliases:
            return False
        if title.isascii() and " " not in title and len(title) < 6:
            return False
        return _mentions(query, title)

    hits.sort(key=named, reverse=True)


def _topics(text: str) -> set[str]:
    return {stem(w) for w in topic_words(set(terms(text))) if len(w) > 1}


def note_references(
    store: AtomicStore,
    anchor: Memory,
    query: str,
    config: RetrievalConfig,
    deadline: float,
    *,
    unique: bool = False,
) -> list[tuple[Memory, ...]]:
    """Read one complete library. Only explicit forward titles can extend a path."""
    heading, sep, _ = anchor.content.partition("\n")
    if (
        not sep
        or anchor.workspace != store.workspace
        or normalize(heading) not in anchor.aliases
        or not store.supports_cards
        or monotonic() >= deadline
    ):
        return []
    where, params = store.view().predicate()
    limit = min(64, config.candidate_limit)
    rows = store.db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES}
        JOIN memory_cards c ON v.id=c.version_id
        JOIN memory_auto_saves a ON a.version_id=v.id
        WHERE {where} AND m.workspace=? AND m.version=v.version AND v.aliases!='[]'
          AND c.session_id=(SELECT session_id FROM memory_cards WHERE version_id=?)
        ORDER BY v.id DESC LIMIT ?""",
        (*params, store.workspace, anchor.rowid, limit + 1),
    ).fetchall()
    if len(rows) > limit:
        return []  # Cannot disambiguate titles from a partial library.
    notes = {}
    for row in rows:
        item = store.memory(row)
        title, sep, body = item.content.partition("\n")
        if sep and normalize(title) in item.aliases:
            notes[item] = (normalize(title), normalize(body), _names(body, query))
    if anchor not in notes:
        return []
    counts = Counter(title for title, _, _ in notes.values())
    frequency = Counter(n for _, _, names in notes.values() for n in names)
    root, text, shared = notes[anchor]
    if counts[root] != 1:
        return []
    ranked = []
    for item, (title, body, names) in notes.items():
        if item == anchor:
            continue
        if counts[title] != 1:
            if unique and _mentions(text, title):
                return []
            continue
        if _mentions(text, title):
            strength = 0
        elif unique:
            continue
        elif _mentions(body, root):
            strength = 1
        elif any(frequency[n] == 2 and len(n) >= 4 for n in names & shared):
            strength = 2
        else:
            continue
        ranked.append((strength, item.rowid, item))
    if unique and len(ranked) != 1:
        return []
    if len(ranked) > 1:
        topics = _topics(query)
        missing = topics - _topics(anchor.content)

        def priority(entry):
            strength, rowid, candidate = entry
            words = _topics(candidate.content)
            return -len(words & missing), strength, -len(words & topics), rowid

        ranked.sort(key=priority)
    direct = ranked[: min(config.graph_neighbors, config.graph_max_sources)]
    paths = [(anchor, m) for _, _, m in direct]
    if monotonic() >= deadline:
        return []
    if config.graph_hops < 2 or len(paths) >= config.graph_max_sources:
        return paths
    seen = {anchor, *(path[-1] for path in paths)}
    for strength, _, bridge in direct:
        if strength or monotonic() >= deadline:
            break
        body = notes[bridge][1]
        # Avoid a cycle, an ambiguous title, or guessing between divergent branches.
        targets = [
            m
            for m, (title, _, _) in notes.items()
            if m not in seen and _mentions(body, title)
        ]
        if len(targets) == 1 and counts[notes[targets[0]][0]] == 1:
            paths.append((anchor, bridge, targets[0]))
            seen.add(targets[0])
            if len(paths) >= config.graph_max_sources:
                break
    return paths


def field_chain(store, hits, query, detail, config):
    """A compound subject can start with a note title. Only offer a whole, unique chain."""
    if (
        not detail.fields
        or len(hits) != 1
        or not hits[0].direct
        or config.graph_hops < 2
        or config.graph_max_sources < 2
        or not config.graph_weight
        or config.diversity_enabled
    ):
        return ()
    root = hits[0].memory
    title, sep, body = root.content.partition("\n")
    title = normalize(title)
    if (
        not sep
        or len(title) < 3
        or not detail.subject.startswith(title)
        or any(field in normalize(body) for field in detail.fields)
    ):
        return ()
    paths = note_references(
        store,
        root,
        query,
        config,
        monotonic() + config.graph_timeout_ms / 1000,
        unique=True,
    )
    return paths[-1] if paths and len(paths[-1]) == 3 else ()


def group_notes(
    query: str, hits: list[Hit], config: RetrievalConfig, info: dict
) -> list[Hit]:
    """Prefer short, unambiguous links. Leave the first hit and the tail intact."""
    notes = {}
    for i, hit in enumerate(hits[:64]):
        item = hit.memory
        if item.aliases_json == "[]":
            continue
        title, separator, _ = item.content.partition("\n")
        if separator and normalize(title) in item.aliases:
            notes[i] = normalize(title)
    if len(notes) < 2:
        return hits

    counts = Counter(notes.values())
    text = {i: normalize(hits[i].memory.content) for i in notes}
    names = {i: _names(hits[i].memory.content, query) for i in notes}
    frequency = Counter(name for group in names.values() for name in group)
    titles = {i: t for i, t in notes.items() if counts[t] == 1 and t not in query}

    def strength(i, j):
        if hits[i].memory.workspace != hits[j].memory.workspace:
            return None
        if j in titles and _mentions(text[i], titles[j]):
            return 0
        if i in titles and _mentions(text[j], titles[i]):
            return 1
        rare = min(
            (frequency[n] for n in names[i] & names[j] if counts[n] <= 1), default=4
        )
        return rare if rare <= 3 else None

    # At most graph_seeds lexical roots. Shorter paths go first, then explicit
    # references, then uncommon names. Original rank breaks all remaining ties.
    remaining = dict.fromkeys(range(len(hits)))
    pending = {}
    ordered = []
    pairs = []
    roots = 0
    while remaining and len(pairs) < config.graph_max_sources:
        if pending:
            i = min(pending, key=pending.get)
            depth, _, _, parent = pending.pop(i)
            pairs.append((hits[parent].memory.id, hits[i].memory.id))
        elif roots < config.graph_seeds:
            i = next(iter(remaining))
            roots += 1
            depth = 0
        else:
            break
        del remaining[i]
        ordered.append(hits[i])
        if i not in notes or depth >= config.graph_hops:
            continue
        links = sorted(
            (s, j)
            for j in notes
            if j in remaining and (s := strength(i, j)) is not None
        )
        for s, j in links[: config.graph_neighbors]:
            path = (depth + 1, s, j, i)
            if j not in pending or path < pending[j]:
                pending[j] = path
    if pairs:
        info["note_pairs"] = pairs
    return ordered + [hits[i] for i in remaining]
