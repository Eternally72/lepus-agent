"""Resolve the named subject from actual utterances in a bounded shortlist."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field

from lepus_agent.shared.lexical import normalize, query_terms

from .claims import assignment, replacement
from .lexical import stem, topic_words
from .provenance import Evidence, approved_spans
from .store import AtomicStore, Memory
from .taxonomy import matches_type, mentions

_QUESTIONS = {
    "place": r"在哪|哪里|哪儿|哪座城市|什么地方|\bwhere\b",
    "organization": r"哪[家个所]?(?:公司|组织|机构|学校)|\b(?:which|what) (?:company|organi[sz]ation|school)\b",
    "person": r"谁|哪位|\bwho\b",
    "time": r"何时|什么时候|哪天|哪一年|几号|\bwhen\b",
    "result": r"结果如何|结果是什么|成功了吗|\boutcome\b",
}


def question_type(query: str) -> str | None:
    fields = [kind for kind, pattern in _QUESTIONS.items() if re.search(pattern, query)]
    return fields[0] if len(fields) == 1 else None


def _named(query: str, tags) -> set[tuple[str, str]]:
    return {
        (kind, name)
        for kind, name in tags
        if mentions(query, name) and matches_type(query, kind, name)
    }


def query_anchor(query: str, tags) -> tuple[str, str] | None:
    named = _named(query, tags)
    return named.pop() if len(named) == 1 else None


def topic_terms(query: str, name: str) -> set[str]:
    # Removing the name *before* tokenization also removes CJK bigrams
    # straddling its boundary. "林舟的" alone is not a shared subject.
    text = query.replace(f"{name}项目", " ").replace(f"project {name}", " ")
    words = topic_words(set(query_terms(text.replace(name, " "))))
    return {stem(word) for word in words - {"get", "got", "her", "him", "them"}}


_NAMESAKES = re.compile(
    r"同名|重名|都叫|也叫|\b(?:both named|same name|namesake)\b", re.IGNORECASE
)


@dataclass
class MentionScope:
    mismatched: set[int] = field(default_factory=set)
    joint: set[str] = field(default_factory=set)
    specific: set[str] = field(default_factory=set)
    excluded: set[str] = field(default_factory=set)
    qualified: dict[str, tuple[Evidence, ...]] = field(default_factory=dict)


def _joint(scope, query, named, cards):
    """One sentence naming both parties outranks partial matches, even if older."""
    people = [tag for tag in named if tag[0] == "person"]
    for key, card in cards.items():
        statements = [s for span in card for s in span.statements()]
        joint = [s for s in statements if named.issubset(s.entities)]
        if not joint:
            continue
        scope.joint.add(key)
        if len(people) != 1 or not any(_NAMESAKES.search(s.quote) for s in statements):
            continue
        # A later qualification ("I don't know where the designer lives")
        # can repeat the role without repeating the project.
        person = people[0]
        clues = topic_terms(query, person[1]).intersection(
            word for s in joint for word in topic_terms(normalize(s.quote), person[1])
        )
        keep = tuple(
            s
            for s in statements
            if s in joint
            or (
                person in s.entities
                and clues.intersection(topic_terms(normalize(s.quote), person[1]))
            )
        )
        if len(keep) < len(statements):
            scope.qualified[key] = keep


def _single(scope, query, anchor, cards, items):
    """For parallel claims about different subjects, keep the requested one."""
    words = topic_terms(query, anchor[1])
    named = set()
    adjacent = {}
    for key, card in cards.items():
        if not any(anchor in s.entities for s in card):
            continue
        named.add(key)
        # A speaker label may apply to several sentences in one utterance.
        # Keep that context intact unless another subject makes a parallel claim.
        clues = words.intersection(
            word
            for s in card
            if anchor in s.entities
            for word in topic_terms(normalize(s.quote), anchor[1])
        )
        if clues:
            scope.specific.add(key)
        elif len(card) > 1:
            # A user can name an activity in one message and describe their
            # part in the next. Rank the intact card, never tag the second turn.
            origins = {s.turn_id for s in card if anchor in s.entities}
            overlap = words.intersection(
                word
                for s in card
                if s.previous_turn in origins
                and not any(k == anchor[0] and n != anchor[1] for k, n in s.entities)
                for word in topic_terms(normalize(s.quote), anchor[1])
            )
            if overlap:
                adjacent[key] = overlap
        if not any(
            (k, n) != anchor and (k == anchor[0] or n == anchor[1])
            for s in card
            for k, n in s.entities
        ):
            continue
        statements = [s for span in card for s in span.statements()]
        peers = {
            s
            for s in statements
            if anchor not in s.entities
            for kind, name in s.entities
            if name == anchor[1]
            or (
                kind == anchor[0]
                and clues.intersection(topic_terms(normalize(s.quote), name))
            )
        }
        if peers:
            scope.qualified[key] = tuple(s for s in statements if s not in peers)
    if not scope.specific and len(adjacent) == 1:
        key, details = next(iter(adjacent.items()))
        scope.specific.add(key)
        scope.qualified.setdefault(key, tuple(cards[key]))
        scope.excluded.update(
            m.id
            for m in items
            if m.id != key
            and details.isdisjoint(topic_terms(normalize(m.content), anchor[1]))
        )
    if scope.specific:
        scope.excluded.update(named - scope.specific)
        # Once the queried subject supplies a field, a parallel statement
        # about a different owner cannot supply that same field. Keep mixed
        # utterances and multi-person questions available for comparison.
        fields = {
            normalize(s.relation[1])
            for key in scope.specific
            for span in cards[key]
            for s in span.statements()
            if s.relation
            and normalize(s.relation[0]) == anchor[1]
            and normalize(s.relation[1]) in query
        }
        if fields:
            for item in items:
                if item.id in named or anchor[1] in item.aliases:
                    continue
                claim = replacement(item.content) or assignment(item.content)
                if (
                    claim
                    and normalize(claim.attribute) in fields
                    and not mentions(query, normalize(claim.entity))
                    and not mentions(normalize(item.content), anchor[1])
                ):
                    scope.excluded.add(item.id)


def scope_mentions(store: AtomicStore, query: str, items: list[Memory]) -> MentionScope:
    """Use the name index to shortlist cards, then check their active evidence."""
    scope = MentionScope()
    if not items or not store.supports_cards:
        return scope
    rows = store.db.execute(
        """SELECT DISTINCT version_id FROM memory_entities
           WHERE version_id IN (SELECT value FROM json_each(?)) AND instr(?,name)>0""",
        (json.dumps([m.rowid for m in items]), query),
    )
    candidates = {row[0] for row in rows}
    if not candidates:
        return scope
    ids = {m.id: m.rowid for m in items if m.rowid in candidates}
    spans = approved_spans(store, (m for m in items if m.id in ids))
    tags = _named(query, (tag for s in spans for tag in s.entities))
    cards = defaultdict(list)
    for span in spans:
        cards[span.memory_id].append(span)
    for key, card in cards.items():
        labels = {tag for s in card for tag in s.entities}
        wrong = {name for _, name in labels - tags if mentions(query, name)}
        if wrong - {name for _, name in labels & tags}:
            scope.mismatched.add(ids[key])
    # A comparison can need one source per person or per project. Co-occurrence
    # is useful when one identifier qualifies another, not for peer entities.
    if len({kind for kind, _ in tags}) > 1:
        _joint(scope, query, tags, cards)
        if scope.qualified:
            # Explicit namesakes need both identifiers. Generic word matches
            # from other sessions cannot disambiguate a person.
            scope.excluded = {
                m.id
                for m in items
                if m.id not in scope.joint
                and not all(mentions(normalize(m.content), name) for _, name in tags)
            }
    elif len(tags) == 1:
        _single(scope, query, tags.pop(), cards, items)
    return scope
