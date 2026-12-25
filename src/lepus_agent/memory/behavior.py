"""Index recurring choices for suggestions without publishing an inferred profile."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

from lepus_agent.learning.sources import sensitive
from lepus_agent.shared.lexical import normalize, terms

from .claims import qualified_choice, tentative_quote
from .lexical import topic_words
from .privacy import declined
from .provenance import approved_spans
from .store import COLUMNS, TABLES, AtomicStore, Memory
from .taxonomy import mentions

INSTRUCTION = """
用户本人实际做出的自主选择可另填 behavior，例“我在书店点了无糖拿铁”给 {"topic":"饮品","cue":"无糖"}。
topic 是这类建议所用的简短通用类别，cue 是用户原话中所选对象的具体特征，逐字摘取。仅一次选择也可标注，不推断性格或长期喜好。
仅标注单轮明确行为。替别人选、临时或强制要求、计划、假设、否定、敏感内容、已有 signal 时省略或将两个字段置空。"""

_PERSONAL = re.compile(
    r"(?:^|[，,。.!！\s])我(?:上次(?:出差|旅行)?)?"
    r"(?:在|又|还|也|最后|自己|每次|平时|特意|点|买|挑|选|用|把|订|拿|常|给自己|换|穿|带|找|做|去)|\bi\b",
    re.IGNORECASE,
)
_OTHER = re.compile(
    r"替|帮|为(?:了)?(?:他|她|朋友|家人)|给(?!自己)|同事|朋友|团队|别人|公司|看到|听说|有人|将来|想要|(?:他|她)的|"
    r"\b(?:i (?:saw|heard|watched|might|plan|want)|on behalf|my (?:wife|partner|friend|husband|colleague|team)|for (?!myself\b)(?:my|him|her|them))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Behavior:
    topic: str
    cue: str


@dataclass(frozen=True)
class Prediction:
    sources: tuple[Memory, ...]
    cue: str
    basis: str
    dismissed: bool

    def render(self, missing):
        return (
            f"[跨会话选择 · 本轮可能需要「{self.cue}」。只作备选，优先遵守本轮要求。"
            "两次选择不能证明长期偏好、体验或满意度，必要时先询问。]\n"
            + "\n".join(m.content for m in missing)
        ).rstrip()


def parse(value: object, text: str) -> Behavior | None:
    if not isinstance(value, dict):
        return None
    labels = [value.get(k) for k in ("topic", "cue")]
    if any(
        not isinstance(s, str)
        or not re.fullmatch(r"[\w -]{2,32}", s.strip())
        or sensitive(s)
        for s in labels
    ):
        return None
    topic, cue = map(normalize, labels)
    if (
        not topic[0].isalnum()
        or not cue[0].isalnum()
        or cue == topic
        or cue not in normalize(text)
    ):
        return None
    if (
        not _PERSONAL.search(text)
        or _OTHER.search(text)
        or qualified_choice(text)
        or tentative_quote(text, text)
    ):
        return None
    return Behavior(topic, cue)


def index(store: AtomicStore, item: Memory, sid: str, hint: Behavior):
    """Retain one preceding independent version. A different choice breaks the chain."""
    where, params = store.view().predicate()
    prior = store.db.execute(
        f"""SELECT v.id,b.cue,v.content FROM memory_behavior b
        JOIN memory_cards c ON c.version_id=b.version_id
        JOIN ({TABLES}) ON v.id=b.version_id
        WHERE {where} AND b.topic=? AND m.workspace=? AND c.session_id<>?
          AND v.valid_from<=? AND v.version=m.version
        ORDER BY v.valid_from DESC,v.id DESC LIMIT 1""",
        (*params, hint.topic, store.workspace, sid, item.valid_from),
    ).fetchone()
    previous = (
        prior[0]
        if prior
        and prior[1] == hint.cue
        and normalize(prior[2]) != normalize(item.content)
        else None
    )
    store.db.execute(
        "INSERT INTO memory_behavior(version_id,topic,cue,previous) VALUES(?,?,?,?)",
        (item.rowid, hint.topic, hint.cue, previous),
    )


def suggestion(
    store: AtomicStore,
    query: str,
    user: str,
    signals: Iterable[str],
    candidates: list[Memory],
) -> Prediction | None:
    """Revalidate both direct quotes. Topic labels never become model input."""
    if declined(query) or re.search(
        r"替|(?:给|帮|为)(?:我)?(?:同事|家人|朋友|他|她)|\bfor (?:my|his|her|someone|a friend)\b",
        query,
        re.IGNORECASE,
    ):
        return None
    ids = {m.rowid for m in candidates}
    where, params = store.view().predicate()
    row = store.db.execute(
        f"""SELECT b.version_id,b.previous,b.topic,b.cue,
            EXISTS(SELECT 1 FROM memory_feedback f WHERE f.version_id=b.version_id AND f.dismissed=1)
        FROM memory_behavior b
        JOIN ({TABLES}) ON v.id=b.version_id
        WHERE {where} AND m.workspace=? AND v.version=m.version
        AND (instr(?,b.topic)>0 OR b.topic IN (
            SELECT topic FROM memory_behavior WHERE version_id IN (SELECT value FROM json_each(?))))
        ORDER BY (instr(?,b.topic)>0) DESC,v.valid_from DESC,v.id DESC LIMIT 1""",
        (*params, store.workspace, query, json.dumps(sorted(ids)), query),
    ).fetchone()
    if not row:
        return None
    current, previous, topic, cue, dismissed = row
    direct = mentions(query, topic)
    if not previous or cue in query or (not direct and not {previous, current} <= ids):
        return None
    explicit = (
        m.content
        for m in candidates
        if m.kind in ("constraint", "preference") or m.signal
    )
    overrides = normalize("\n".join((user, *signals, *explicit)))
    if topic in overrides or cue in overrides:
        return None
    pair = tuple(
        store.memory(r)
        for r in store.db.execute(
            f"""SELECT {COLUMNS} FROM {TABLES} WHERE {where} AND m.workspace=?
        AND v.id IN (?,?) AND v.version=m.version AND v.closed_by IS NULL
        ORDER BY v.valid_from,v.id""",
            (*params, store.workspace, previous, current),
        )
    )
    if len(pair) != 2:
        return None
    if not direct:
        shared = topic_words(set(terms(query))) - set(terms(cue))
        for item in pair:
            shared.intersection_update(terms(item.content))
        if not any(len(w) > 1 and not w.startswith(("我", "了", "的")) for w in shared):
            return None
    # A more recent mention can change the interpretation without another
    # behavior tag. Prefer silence until independent support is renewed.
    alternatives = [" ".join(terms(s)) for s in (topic, cue)]
    match = " OR ".join(f'"{words}"' for words in alternatives if words)
    if (
        not match
        or store.db.execute(
            f"""SELECT 1 FROM {TABLES} JOIN memory_fts ON memory_fts.rowid=v.id
        WHERE {where} AND m.workspace=? AND v.valid_from>=?
        AND v.id NOT IN (?,?) AND memory_fts MATCH ? LIMIT 1""",
            (*params, store.workspace, pair[0].valid_from, previous, current, match),
        ).fetchone()
    ):
        return None
    spans = approved_spans(store, pair)
    if (
        len(spans) != 2
        or len({s.session_id for s in spans}) != 2
        or any(
            s.role in ("plan", "hypothesis")
            or s.quote != m.content
            or cue not in normalize(s.quote)
            for s, m in zip(spans, pair, strict=True)
        )
    ):
        return None
    return Prediction(
        pair, cue, "topic" if direct else "shared_subject", bool(dismissed)
    )
