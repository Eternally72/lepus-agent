"""Resolve the named subject from actual utterances in a bounded shortlist."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field

from lepus_agent.shared.lexical import normalize, query_terms

from .claims import assignment, replacement, sentences, tentative_quote
from .lexical import stem, topic_words
from .provenance import Evidence, approved_spans
from .selection import asks_predecessor
from .store import AtomicStore, Memory
from .taxonomy import matches_type, mentions
from .temporal import mentions_day, scheduled_subject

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


def requested_field(query: str, anchor: tuple[str, str], span: Evidence) -> str | None:
    """Use the same grounded subject and property for current and past lookups."""
    if not span.relation or anchor not in span.entities:
        return None
    owner, field, value = map(normalize, span.relation)
    name = anchor[1]
    if owner != name and not (
        anchor[0] == "project" and owner in (f"{name}项目", f"project {name}")
    ):
        return None
    # A named role may be the first hop, not the requested answer.
    target = "person" if asks_predecessor(query) else question_type(query)
    if target and any(k != target and v == value for k, v in span.entities):
        return None
    if field in query:
        return field
    if target == "place":
        activity = re.sub(r"(?:地点|地址|场所|室)$", "", field)
        if len(activity) >= 2 and activity in query:
            return field
    return None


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
    activity_match: set[str] = field(default_factory=set)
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


def _activity(
    card: list[Evidence], actor: str, target: str | None, words: set[str]
) -> tuple[str, str, str, str] | None:
    """Compare only complete single statements with two distinct typed endpoints."""
    if len(card) != 1:
        return None
    (span,) = card
    if (
        len(span.entities) != 2
        or span.relation
        or span.role in {"hypothesis", "plan"}
        or len(sentences(span.quote)) != 1
        or tentative_quote(span.quote, span.quote)
    ):
        return None
    tags = dict(span.entities)
    if len(tags) != 2 or actor not in tags:
        return None
    who = tags.pop(actor)
    kind, value = tags.popitem()
    if target and kind != target:
        return None
    text = normalize(span.quote)
    if not text.startswith(who) or text.count(who) != 1:
        return None
    rest = text[len(who) :]
    if rest.count(value) != 1 or words.isdisjoint(topic_terms(rest, value)):
        return None
    before, _, after = rest.partition(value)
    return span.role, kind, before, after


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


def _exclude_parallel(store, scope, query, anchor, cards, items):
    """Compare other owners only after finding evidence for the requested one."""
    fields = set()
    for key in scope.specific:
        for span in cards[key]:
            for statement in span.statements():
                if name := requested_field(query, anchor, statement):
                    fields.add(name)
                    # A split activity (“去培训的地点” for “培训地点”)
                    # explains the subject gap. A generic “地址” alone cannot.
                    if name not in query:
                        scope.activity_match.add(key)
    others = [
        m
        for m in items
        if m.id not in cards
        and anchor[1] not in m.aliases
        and not mentions(normalize(m.content), anchor[1])
    ]
    if fields:
        for item in others:
            claim = replacement(item.content) or assignment(item.content)
            if (
                claim
                and normalize(claim.attribute) in fields
                and not mentions(query, normalize(claim.entity))
            ):
                scope.excluded.add(item.id)
        return

    # “A works at B” has no property key. Require the same verbatim activity
    # around both typed endpoints. This does not create any persistent links.
    target = question_type(query)
    if target == anchor[0]:
        return
    words = topic_terms(query, anchor[1])
    activities = {
        _activity(cards[key], anchor[0], target, words) for key in scope.specific
    } - {None}
    if activities:
        peers = defaultdict(list)
        for span in approved_spans(store, others):
            peers[span.memory_id].append(span)
        for key, card in peers.items():
            if _activity(card, anchor[0], target, words) in activities:
                scope.excluded.add(key)


def _parallel_dates(store: AtomicStore, query: str, items: list[Memory]) -> set[str]:
    """Resolve an untagged schedule only against other complete, cited schedules."""
    if re.search(r"和|与|或|分别|、|\b(?:and|or|both)\b", query):
        return set()
    dated = {m.id: m for m in items if mentions_day(m.content)}
    if len(dated) < 2:
        return set()
    titles = {
        s.memory_id: title
        for s in approved_spans(store, dated.values())
        if s.role in {"context", "fact"}
        and s.quote == dated[s.memory_id].content
        and (title := scheduled_subject(normalize(s.quote), s.stated_at))
        and not tentative_quote(s.quote, s.quote)
    }
    named = {name for name in titles.values() if mentions(query, name)}
    if len(named) != 1:
        return set()
    subject = named.pop()
    return {
        key
        for key, name in titles.items()
        if subject not in name and name not in subject
    }


def scope_mentions(
    store: AtomicStore, query: str, items: list[Memory], *, include_peers: bool = False
) -> MentionScope:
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
        if include_peers and question_type(query) == "time":
            scope.excluded.update(_parallel_dates(store, query, items))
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
        anchor = tags.pop()
        _single(scope, query, anchor, cards, items)
        if include_peers and scope.specific:
            _exclude_parallel(store, scope, query, anchor, cards, items)
    return scope
