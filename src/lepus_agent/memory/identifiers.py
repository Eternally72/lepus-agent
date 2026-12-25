"""Bounded, read-only lookup of explicit cross-references in numbered records."""

import re
from collections.abc import Iterator
from time import monotonic

from lepus_agent.shared.lexical import normalize, terms

from .store import COLUMNS, TABLES, AtomicStore, Memory, View

IDENTIFIER = re.compile(
    r"(?<![a-z0-9_-])(?:[a-z]{2,12}[-_]?[0-9]{2,10}|"
    # Require both transitions in interleaved codes to avoid units such as 100kg.
    r"(?=[a-z0-9]{0,22}[0-9][a-z])(?=[a-z0-9]{0,22}[a-z][0-9])"
    r"[a-z0-9]{5,24})(?![a-z0-9_-])"
)
# Short prefixes and bare numbers are ambiguous in general queries. Recognize
# them only within a record link, never as global filters on direct hits.
_LINK_CODE = re.compile(
    rf"{IDENTIFIER.pattern}|"
    r"(?<![a-z0-9_-])(?:[a-z][-_]?[0-9]{5,12}|[a-z]{4,12}[0-9]|[0-9]{6,12})(?![a-z0-9_-])"
)
_REFERENCE = re.compile(
    r"依赖|依照|参照|引用|根据|(?:详|参|请|另|可|原因)见|(?<!\w)见|"
    r"需要|须|先办|依据|佐证|参考|指向|源于|基于|"
    r"\b(?:see|requires?|depends on|references?|based on|supported by)\b"
)
_UNCERTAIN = re.compile(
    r"不|未|无|没|别|假如|如果|可能|是否|[?？]|n['’]t\b|"
    r"\b(?:not|no|never|might|if|may|whether|without)\b"
)


def _target(text: str, anchor: str) -> str | None:
    text = normalize(text)
    codes = list(_LINK_CODE.finditer(text))
    if len(codes) != 2 or codes[0][0] != anchor or _UNCERTAIN.search(text):
        return None
    first, second = codes
    between = text[first.end() : second.start()]
    if (
        len(between) <= 80
        and not second[0].isdigit()
        and not re.search(r"[。.!！;；\n]", between)
        and _REFERENCE.search(between)
    ):
        return second[0]
    return None


_ASSET = re.compile(r"(?<![a-z0-9_-])[a-z]{1,8}-?\d{2,}(?![a-z0-9_-])")
_REPAIR = re.compile(
    r"维修|检修|修好|故障|设备编号|\b(?:repair\w*|fixed|serviced)\b", re.IGNORECASE
)


def asset_numbers(text: str) -> set[str]:
    """Short equipment numbers are ambiguous outside a maintenance record."""
    return set(_ASSET.findall(normalize(text)))


def repair_target(query: str) -> str | None:
    if _REPAIR.search(query) and len(numbers := asset_numbers(query)) == 1:
        return numbers.pop()
    return None


def single_identifier(query: str) -> str | None:
    """Scope direct evidence only when a normalized query names one strong ID."""
    codes = set(IDENTIFIER.findall(query))
    return next(iter(codes)) if len(codes) == 1 else None


def record_text(item: Memory) -> str:
    """Match record IDs against the same fields in lexical hits and summaries."""
    return normalize(" ".join((item.content, *item.aliases)))


def reference_anchor(query: str) -> str | None:
    """Only one unambiguous code may start a reference walk."""
    codes = set(_LINK_CODE.findall(query))
    return next(iter(codes)) if len(codes) == 1 else None


def references(
    store: AtomicStore,
    view: View,
    seeds: tuple[Memory, ...],
    anchor: str,
    hops: int,
    deadline: float,
) -> Iterator[tuple[Memory, Memory, int]]:
    """Each step must resolve to a unique visible document in the same scope."""
    where, params = view.predicate()
    # A lexical seed may itself be the next record in the chain. Only
    # records starting this walk count as visited before the first hop.
    frontier = [(m, anchor) for m in seeds if _target(m.content, anchor)]
    seen = {m.rowid for m, _ in frontier}
    for depth in range(1, hops + 1):
        following = []
        for source, code in frontier:
            if monotonic() >= deadline:
                raise TimeoutError
            target = _target(source.content, code)
            if not target or target == code:
                continue
            # Read a second row only to reject ambiguous references. FTS
            # tokenization loses punctuation, so verify the original code too.
            match = 'terms : "' + " ".join(terms(target)) + '"'
            rows = store.db.execute(
                f"""SELECT {COLUMNS} FROM {TABLES}
                    JOIN memory_fts ON memory_fts.rowid=v.id
                    WHERE {where} AND m.workspace=? AND v.id!=?
                      AND memory_fts MATCH ? LIMIT 2""",
                (*params, source.workspace, source.rowid, match),
            ).fetchall()
            if len(rows) != 1 or rows[0][0] in seen:
                continue
            item = store.memory(rows[0])
            primary = _LINK_CODE.search(normalize(item.content))
            if not primary or primary[0] != target:
                continue
            seen.add(item.rowid)
            following.append((item, target))
            yield source, item, depth
        frontier = following
        if not frontier:
            break
