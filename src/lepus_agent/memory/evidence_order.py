"""Group already retrieved, titled notes. A co-mention is not a stored fact."""

import re
from collections import Counter
from typing import TYPE_CHECKING

from lepus_agent.shared.lexical import normalize

from .policy import RetrievalConfig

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
