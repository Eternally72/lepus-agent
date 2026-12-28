"""Versioned, approved spans in user turns. Do not duplicate the transcript."""

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from lepus_agent.learning.sources import UserSource, locate_quote
from lepus_agent.shared.lexical import normalize

from .claims import assignment, sentences
from .store import AtomicStore, Memory
from .taxonomy import supported_entities

ROLES = ("context", "fact", "plan", "hypothesis", "preference", "result", "correction")
_CONDITIONAL = re.compile(
    r"^(?:如果|假如|假设|倘若|if\b)[^。！？!?]*(?:可能|也许|或许|might|maybe)[^。！？!?]*[。.!！?？]?$",
    re.IGNORECASE,
)


def evidence_role(text: str, proposed: object) -> str:
    """A model label cannot turn a purely conditional statement into a fact."""
    if _CONDITIONAL.fullmatch(text.strip()):
        return "hypothesis"
    return proposed if proposed in ROLES else "context"


@dataclass(frozen=True)
class Supplement:
    anchor: Memory
    item: Memory
    quote: str
    kind: str = "adjacent"
    label: str = "同一会话相邻发言，需核实是否指同一对象"


@dataclass(frozen=True)
class Evidence:
    memory_id: str
    version: int
    turn_id: str
    session_id: str
    stated_at: float
    quote: str = field(repr=False)
    previous_turn: str | None = field(default=None, repr=False, compare=False)
    role: str = "context"
    entities: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    relation: tuple[str, str, str] | None = field(default=None, repr=False)

    def statements(self) -> Iterable[Evidence]:
        """Narrow to complete sentences, retaining the source and its qualification."""
        for text in sentences(self.quote):
            tags = supported_entities(text, self.role, self.entities)
            yield replace(self, quote=text, entities=tags)


def _relation(quote, role, tags):
    """Index an explicit assignment by offsets. Never invent a type for its value."""
    if not tags or role not in {"context", "fact"}:
        return None, None
    if not (claim := assignment(quote)):
        return None, None
    subject = normalize(claim.entity)
    if not any(
        subject == name
        or (kind == "project" and subject in (f"{name}项目", f"project {name}"))
        for kind, name in tags
    ):
        return None, None
    relation = (claim.entity, claim.attribute, claim.value)
    positions = []
    cursor = 0
    for part in relation:
        start = quote.find(part, cursor)
        if start < 0:
            return None, None
        positions.append((start, start + len(part)))
        cursor = start + len(part)
    # An unresolved qualifier or another statement can change the assignment.
    verb = normalize(quote[positions[1][1] : positions[2][0]])
    if positions[0][0] or quote[cursor:].strip(" 。.!！"):
        return None, None
    types = {k for k, name in tags if name == normalize(claim.value)}
    if verb in {"在", "is at", "is in"}:
        if types != {"place"}:
            return None, None
    elif verb not in {"是", "为", "叫", "is", ":", "设在", "定在"}:
        return None, None
    return relation, json.dumps({"relation": positions, "named": bool(types)})


def bind_span(
    store: AtomicStore,
    item: Memory,
    source: UserSource,
    quote: str,
    stated_at: float,
    *,
    offset: int = 0,
    role: str = "context",
    entities=(),
    prior: int | None = None,
) -> None:
    start, stop = locate_quote(source.text[offset:], quote)
    start += offset
    stop += offset
    tags = supported_entities(quote, role, entities)
    _, parts = _relation(quote, role, tags)
    if prior is not None and tags:
        # Recheck at publication: the user can detach a name during review.
        retained = set(
            store.db.execute(
                """SELECT kind,name FROM memory_mentions
                   WHERE version_id=? AND turn_id=? AND start<=? AND stop>=?""",
                (prior, source.turn_id, start, stop),
            )
        )
        tags = tuple(tag for tag in tags if tag in retained)
        if (
            parts
            and not store.db.execute(
                """SELECT 1 FROM memory_spans
               WHERE version_id=? AND turn_id=? AND start=? AND stop=? AND parts=?""",
                (prior, source.turn_id, start, stop, parts),
            ).fetchone()
        ):
            parts = None
    store.db.execute(
        """INSERT OR IGNORE INTO memory_spans
        (version_id,turn_id,start,stop,digest,stated_at,role,parts) VALUES(?,?,?,?,?,?,?,?)""",
        (
            item.rowid,
            source.turn_id,
            start,
            stop,
            hashlib.sha256(quote.encode()).hexdigest(),
            stated_at,
            role,
            parts,
        ),
    )
    if tags:
        store.db.executemany(
            "INSERT OR IGNORE INTO memory_entities VALUES(?,?,?)",
            ((item.rowid, *tag) for tag in tags),
        )
        store.db.executemany(
            "INSERT OR IGNORE INTO memory_mentions VALUES(?,?,?,?,?,?)",
            ((item.rowid, source.turn_id, start, stop, *tag) for tag in tags),
        )


def matches_digest(quote: str | None, digest: str) -> bool:
    return (
        isinstance(quote, str) and hashlib.sha256(quote.encode()).hexdigest() == digest
    )


def unverified_automatic(store: AtomicStore, items: Iterable[Memory]) -> set[int]:
    """An automatic card is the original ordered quotes, including qualifications.

    Check the whole version before using its text or a derived preference. Manual
    revisions have their own authority. The caller decides historical visibility.
    """
    content = {m.rowid: m.content for m in items}
    if (
        not content
        or not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_auto_saves'"
        ).fetchone()
    ):
        return set()
    rows = store.db.execute(
        """SELECT a.version_id,s.digest,
               substr(json_extract(t.messages,'$[0].content'),s.start+1,s.stop-s.start)
           FROM memory_auto_saves a JOIN memory_cards c ON c.version_id=a.version_id
           LEFT JOIN memory_spans s ON s.version_id=a.version_id
           LEFT JOIN turns t ON t.turn_id=s.turn_id AND t.workspace=?
             AND t.session_id=c.session_id AND json_extract(t.messages,'$[0].role')='user'
             AND NOT EXISTS(SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)
           WHERE a.version_id IN (SELECT value FROM json_each(?))
           ORDER BY a.version_id,s.rowid""",
        (store.workspace, json.dumps(list(content))),
    )
    quotes = defaultdict(list)
    invalid = set()
    for version, digest, quote in rows:
        if not matches_digest(quote, digest):
            invalid.add(version)
        else:
            quotes[version].append(quote)
    invalid.update(
        key for key, parts in quotes.items() if "\n".join(parts).strip() != content[key]
    )
    return invalid


def statement_times(
    store: AtomicStore, items: Iterable[Memory]
) -> dict[tuple[str, int], float]:
    """Get the first statement time per version without loading conversation text."""
    ids = {m.rowid for m in items if m.workspace == store.workspace}
    if (
        not ids
        or not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_spans'"
        ).fetchone()
    ):
        return {}
    where, params = store.view().predicate()
    rows = store.db.execute(
        f"""SELECT m.id,v.version,min(s.stated_at)
            FROM memory_spans s JOIN memory_versions v ON v.id=s.version_id
            JOIN memories m ON m.id=v.memory_id JOIN turns t ON t.turn_id=s.turn_id
            WHERE {where} AND t.workspace=? AND t.workspace=m.workspace
              AND NOT EXISTS (SELECT 1 FROM {store.card_sources} c
                  WHERE c.version_id=v.id AND c.session_id<>t.session_id)
              AND s.version_id IN (SELECT value FROM json_each(?))
              AND NOT EXISTS(SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)
            GROUP BY v.id""",
        (*params, store.workspace, json.dumps(sorted(ids))),
    )
    return {(key, version): when for key, version, when in rows}


def approved_spans(store: AtomicStore, items: Iterable[Memory]) -> tuple[Evidence, ...]:
    """Only active versions from this workspace can supply their cited span."""
    ids = [m.rowid for m in items if m.workspace == store.workspace]
    if (
        not ids
        or not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_spans'"
        ).fetchone()
    ):
        return ()
    where, params = store.view().predicate()
    # A read-only viewer may open a profile before its first migration.
    role = (
        "s.role"
        if any(
            r[1] == "role" for r in store.db.execute("PRAGMA table_info(memory_spans)")
        )
        else "'context'"
    )
    indexed = store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='memory_mentions'"
    ).fetchone()
    names = (
        """SELECT json_group_array(json_array(kind,name)) FROM memory_mentions e
           WHERE e.version_id=s.version_id AND e.turn_id=s.turn_id
             AND e.start=s.start AND e.stop=s.stop"""
        if indexed
        else """SELECT json_group_array(json_array(kind,name)) FROM memory_entities e
                WHERE e.version_id=s.version_id"""
        if store.supports_cards
        else "SELECT '[]'"
    )
    rows = store.db.execute(
        f"""SELECT m.id,v.version,s.turn_id,t.session_id,s.stated_at,
           substr(json_extract(t.messages,'$[0].content'),s.start+1,s.stop-s.start),s.digest,
           (SELECT p.turn_id FROM turns p WHERE p.session_id=t.session_id AND p.workspace=t.workspace
            AND p.id<t.id ORDER BY p.id DESC LIMIT 1),{role},({names}),s.parts
        FROM memory_spans s JOIN memory_versions v ON v.id=s.version_id
        JOIN memories m ON m.id=v.memory_id JOIN turns t ON t.turn_id=s.turn_id
        WHERE {where} AND t.workspace=? AND t.workspace=m.workspace
          AND NOT EXISTS (SELECT 1 FROM {store.card_sources} c
              WHERE c.version_id=v.id AND c.session_id<>t.session_id)
          AND json_extract(t.messages,'$[0].role')='user'
          AND s.version_id IN (SELECT value FROM json_each(?))
          AND NOT EXISTS(SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)
        ORDER BY s.stated_at,t.id,s.start,v.id""",
        (*params, store.workspace, json.dumps(ids)),
    )
    result = []
    for row in rows:
        quote, digest, previous, purpose, raw_names, parts = row[5:]
        if not matches_digest(quote, digest):
            continue
        tags = supported_entities(quote, purpose, json.loads(raw_names))
        relation = None
        if parts:
            claim, checked = _relation(quote, purpose, tags)
            # Losing an endpoint must not create an apparently unlabelled value.
            if parts == checked:
                relation = claim
        result.append(Evidence(*row[:6], previous, purpose, tags, relation))
    return tuple(result)
