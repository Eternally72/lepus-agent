"""Versioned, approved spans in user turns. Do not duplicate the transcript."""

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from lepus_agent.learning.sources import UserSource, locate_quote
from lepus_agent.shared.lexical import normalize

from .claims import assignment, replacement, statements
from .store import AtomicStore, Memory
from .taxonomy import supported_entities

ROLES = ("context", "fact", "plan", "hypothesis", "preference", "result", "correction")
type Relation = tuple[str, str, str]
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
    relation: Relation | None = field(default=None, repr=False)
    statement_relations: tuple[Relation | None, ...] = field(default=(), repr=False)
    unindexed: bool = field(default=False, repr=False, compare=False)

    def statements(self) -> Iterable[Evidence]:
        """Narrow to complete sentences, retaining the source and its qualification."""
        for index, text in enumerate(statements(self.quote)):
            tags = supported_entities(text, self.role, self.entities)
            relation = (
                self.statement_relations[index]
                if self.statement_relations
                else self.relation
            )
            yield replace(
                self,
                quote=text,
                entities=tags,
                relation=relation,
                statement_relations=(),
            )


@dataclass(frozen=True)
class BoundRelation:
    subject: tuple[str, str]
    value_kind: str | None
    triple: Relation
    parts: dict
    action: str


_CORRECTION = re.compile(
    r"^(?:更正|纠正|correction)(?:一下)?[，,:：]\s*", re.IGNORECASE
)


def may_change_property(quote: str) -> bool:
    return bool(_CORRECTION.match(quote) or replacement(quote))


def bound_relation(quote, role, tags, *, offset_in_span=0) -> BoundRelation | None:
    """The same verbatim proof governs indexing, replacement and later reads."""
    if not tags or role not in {"context", "fact", "correction"}:
        return None
    prefix = _CORRECTION.match(quote)
    if role == "correction" and not prefix:
        return None
    offset = prefix.end() if prefix else 0
    body = quote[offset:]
    change = replacement(body)
    claim = change or assignment(body)
    if not claim or (prefix and change):
        return None
    subject = normalize(claim.entity)
    owners = [
        (kind, name)
        for kind, name in tags
        if subject == name
        or (kind == "project" and subject in (f"{name}项目", f"project {name}"))
    ]
    if len(owners) != 1:
        return None
    triple = (claim.entity, claim.attribute, claim.value)
    positions = []
    cursor = offset
    for part in triple:
        start = quote.find(part, cursor)
        if start < 0:
            return None
        positions.append((start, start + len(part)))
        cursor = start + len(part)
    verb = normalize(quote[positions[1][1] : positions[2][0]])
    if positions[0][0] != offset or quote[cursor:].strip(" 。.!！"):
        return None
    kinds = {k for k, name in tags if name == normalize(claim.value)}
    if verb in {"在", "is at", "is in"} or (
        change and re.search(r"搬|迁|移|moved", verb)
    ):
        if kinds != {"place"}:
            return None
    elif not change and verb not in {"是", "为", "叫", "is", ":", "设在", "定在"}:
        return None
    action = "correct" if prefix else "update" if change else "add"
    if action != "add" and len(kinds) != 1:
        return None
    parts = {
        "relation": [
            [start + offset_in_span, stop + offset_in_span] for start, stop in positions
        ],
        "named": bool(kinds),
    }
    return BoundRelation(owners[0], next(iter(kinds), None), triple, parts, action)


def _bindings(quote: str, role: str, tags) -> list[BoundRelation | None]:
    """Each endpoint must occur in its own sentence. Offsets address the full span."""
    if not tags:
        return []
    parts = statements(quote)
    if len(parts) == 1:
        return [bound_relation(quote, role, tags)]
    result = []
    cursor = 0
    for text in parts:
        start = quote.index(text, cursor)
        local = supported_entities(text, role, tags)
        result.append(bound_relation(text, role, local, offset_in_span=start))
        cursor = start + len(text)
    return result


def _index(quote, role, tags):
    bindings = _bindings(quote, role, tags)
    if not any(bindings):
        return None
    entries = [b.parts if b else None for b in bindings]
    return json.dumps(entries[0] if len(entries) == 1 else {"statements": entries})


def _relations(quote, role, tags, parts, *, indexed):
    """Validate each stored position independently after an endpoint is detached."""
    if not tags:
        return ()
    if parts is None:
        # Earlier indices omitted moves and multi-sentence relations. Require
        # both original mention rows. Never regenerate a missing endpoint.
        if not indexed or len(tags) < 2:
            return ()
        return tuple(
            b.triple if b and b.value_kind else None
            for b in _bindings(quote, role, tags)
        )
    stored = json.loads(parts)
    if not isinstance(stored, dict):
        return ()
    entries = stored.get("statements", [stored])
    bindings = _bindings(quote, role, tags)
    if not isinstance(entries, list) or len(entries) != len(bindings):
        return ()
    return tuple(
        b.triple if b and b.parts == entry else None
        for b, entry in zip(bindings, entries, strict=True)
    )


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
    parts = _index(quote, role, tags)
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


def approved_spans(
    store: AtomicStore,
    items: Iterable[Memory],
    *,
    include_shelved: bool = False,
    at: float | None = None,
) -> tuple[Evidence, ...]:
    """Check the same visible versions as retrieval, even in a dated snapshot."""
    local = {m.rowid: m for m in items if m.workspace == store.workspace}
    ids = list(local)
    if (
        not ids
        or not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_spans'"
        ).fetchone()
    ):
        return ()
    where, params = store.view(at=at).predicate()
    if at is None and include_shelved and any(m.archived for m in local.values()):
        where = f"""({where} OR (m.workspace=? AND m.archived=1
            AND v.version=m.version AND v.closed_by IS NULL
            AND v.valid_from<=? AND v.valid_until IS NULL
            AND EXISTS (SELECT 1 FROM memory_cards c JOIN memory_auto_saves a USING(version_id)
                        WHERE c.version_id=v.id AND c.shelved_at IS NOT NULL)))"""
        params = (*params, store.workspace, store.now())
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
        relations = _relations(quote, purpose, tags, parts, indexed=bool(indexed))
        single = relations[0] if len(relations) == 1 else None
        result.append(
            Evidence(
                *row[:6],
                previous,
                purpose,
                tags,
                single,
                relations if len(relations) > 1 else (),
                unindexed=bool(indexed) and parts is None,
            )
        )
    return tuple(result)
