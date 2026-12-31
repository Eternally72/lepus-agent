"""Conservative, reversible withdrawal of automatic sources. No tool deletion."""

import re
import sqlite3

from lepus_agent.learning.sources import UserSource, sensitive
from lepus_agent.shared.lexical import normalize, terms

from .lexical import content_words
from .privacy import declined
from .raw import question

_REQUEST = re.compile(
    r"(?:(?:please\s+)?forget\s+(?:that\s+(?=i\b|my\b)|(?P<preference>my preference (?:for|about)\s+))"
    r"|(?:请)?(?:忘记|忘掉|遗忘)(?=我))"
    r"(?P<subject>[^。！？?!;；\n]{3,240}?)[。.!！]?",
    re.IGNORECASE,
)


def target(text: str) -> str:
    match = _REQUEST.fullmatch(text.strip())
    if not match or sensitive(text):
        return ""
    statement = normalize(match["subject"]).rstrip(".。")
    return "i prefer " + statement if match["preference"] else statement


def _anchors(text: str) -> set[str]:
    words = content_words(set(terms(text))) - {
        "also",
        "about",
        "from",
        "during",
        "that",
        "with",
        "through",
        "like",
        "enjoy",
        "prefer",
        "love",
        "have",
        "want",
        "over",
        "when",
        "some",
        "喜欢",
        "偏好",
        "我喜",
        "我的",
        "常常",
        "平时",
        "经常",
    }
    return {
        w.removesuffix("s") if w.isascii() else w
        for w in words
        if len(w) >= (4 if w.isascii() else 2)
    }


def _related_question(
    subject: str, question: str, answer: str, prior: UserSource | None
) -> bool:
    # A reply may disambiguate the immediately preceding request. It cannot
    # identify another turn or establish a fact about the user.
    if not question.rstrip().endswith(("?", "？")) or len(question) > 600:
        return False
    keys = _anchors(subject)
    exchange = question + " " + answer[:2000]
    if _matches(keys, exchange):
        return True
    # A follow-up may omit the topic. Require two anchors in the previous
    # user's question and one of those anchors again in this exchange.
    if (
        not prior
        or len(prior.text) > 600
        or not prior.text.rstrip().endswith(("?", "？"))
        or declined(prior.text)
    ):
        return False
    topic = keys & _anchors(prior.text)
    return len(topic) >= 2 and any(
        len(word) >= 5 for word in topic & _anchors(exchange)
    )


def _matches(keys: set[str], text: str) -> bool:
    if not keys:
        return False
    words = _anchors(text)
    match = keys & words
    if not match:
        return False
    if len(match) >= 2 or (keys == match and len(next(iter(match))) >= 5):
        return True
    # One exact anchor plus another, independently inflected long word.
    return any(
        min(len(a), len(b)) >= 5 and (a.startswith(b) or b.startswith(a))
        for a in keys - match
        if a.isascii()
        for b in words - match
    )


def _withdraw_raw(db: sqlite3.Connection, request: UserSource, subject: str) -> None:
    """Remove only the search projection across sessions, never the transcript."""
    # A paragraph may combine multiple turns. Only revoke its inputs on an
    # explicit match, never because of a loose keyword overlap.
    matches = db.execute(
        """SELECT a.id, json_extract(t.messages,'$[0].content')
        FROM memory_summary_inputs a JOIN turns t ON a.id=t.id
        WHERE a.workspace=? AND a.id < (SELECT id FROM turns WHERE turn_id=?)""",
        (request.workspace, request.turn_id),
    )
    revoke = [
        (key,)
        for key, text in matches
        if isinstance(text, str) and subject in normalize(text)
    ]
    db.executemany("DELETE FROM memory_summary_inputs WHERE id=?", revoke)
    keys = _anchors(subject)
    rows = db.execute(
        """SELECT t.turn_id, json_extract(t.messages,'$[0].content') FROM turns t
        WHERE t.workspace=? AND t.id < (SELECT id FROM turns WHERE turn_id=?)
        AND t.turn_id IN (SELECT turn_id FROM memory_raw WHERE workspace=?
                          UNION ALL SELECT turn_id FROM memory_inbox WHERE raw_allowed=1)""",
        (request.workspace, request.turn_id, request.workspace),
    )
    suppressed = [
        (turn,)
        for turn, text in rows
        if isinstance(text, str)
        and (subject in normalize(text) or _matches(keys, text))
    ]
    db.executemany("DELETE FROM memory_raw WHERE turn_id=?", suppressed)
    db.executemany("UPDATE memory_inbox SET raw_allowed=0 WHERE turn_id=?", suppressed)


def withdraw(db: sqlite3.Connection, request: UserSource) -> None:
    """Resolve a direct request in its session, inside the turn commit."""
    subject = target(request.text)
    if not subject or not request.current(db):
        return
    _withdraw_raw(db, request, subject)
    rows = db.execute(
        """SELECT turn_id, substr(json_extract(messages,'$[0].content'),1,601),
                  substr(json_extract(messages,'$[#-1].content'),1,2000)
        FROM turns WHERE workspace=? AND session_id=?
        AND id < (SELECT id FROM turns WHERE turn_id=?)
        AND json_extract(messages,'$[0].role')='user' ORDER BY id DESC LIMIT 128""",
        (request.workspace, request.session_id, request.turn_id),
    ).fetchall()
    prior = (
        UserSource.load(
            db, request.workspace, rows[1][0], session_id=request.session_id
        )
        if len(rows) > 1
        else None
    )
    for position, (key, text, answer) in enumerate(rows):
        if not isinstance(text, str) or sensitive(text):
            continue
        if position == 0 and question(text):
            # An indirect preference may not share any words with this request.
            # Drop the adjacent question from raw retrieval only.
            db.execute("DELETE FROM memory_raw WHERE turn_id=?", (key,))
            db.execute("UPDATE memory_inbox SET raw_allowed=0 WHERE turn_id=?", (key,))
        if normalize(text).rstrip(".。") == subject:
            _suppress(db, request, key)
        elif (
            position == 0
            and isinstance(answer, str)
            and not sensitive(answer)
            and _related_question(subject, text, answer, prior)
        ):
            _suppress(db, request, key, adjacent=True)


def _related_pair(db, request, version, key):
    """Do not archive a mixed card because one of its questions was withdrawn."""
    extra = db.execute(
        """SELECT t.turn_id,json_extract(t.messages,'$[0].content') FROM memory_spans s
           JOIN turns t USING(turn_id) WHERE s.version_id=? AND s.turn_id<>?""",
        (version, key),
    ).fetchall()
    if not extra:
        return True
    if len(extra) != 1:
        return False
    preceding = db.execute(
        """SELECT turn_id FROM turns WHERE workspace=? AND session_id=?
           AND id<(SELECT id FROM turns WHERE turn_id=?) ORDER BY id DESC LIMIT 1""",
        (request.workspace, request.session_id, key),
    ).fetchone()
    other, text = extra[0]
    source = UserSource.load(db, request.workspace, key)
    if (
        preceding != (other,)
        or not source
        or not isinstance(text, str)
        or sensitive(text)
        or len(text) > 600
        or not text.rstrip().endswith(("?", "？"))
    ):
        return False
    shared = _anchors(target(request.text)) & _anchors(source.text) & _anchors(text)
    return any(len(word) >= 5 for word in shared)


def _suppress(
    db: sqlite3.Connection, request: UserSource, key: str, *, adjacent=False
) -> None:
    # Removing the lease invalidates a late write. Reviewed or subsequently
    # edited versions need the normal explicit tool and its approval.
    db.execute("DELETE FROM memory_summary_inputs WHERE turn_id=?", (key,))
    db.execute("DELETE FROM memory_inbox WHERE turn_id=? AND automatic=1", (key,))
    db.execute("DELETE FROM memory_raw WHERE turn_id=?", (key,))
    rows = db.execute(
        """SELECT v.id,m.id FROM memory_spans s
        JOIN memory_versions v ON v.id=s.version_id
        JOIN memories m ON m.id=v.memory_id
        JOIN memory_cards c ON c.version_id=v.id
        JOIN memory_auto_saves a ON a.version_id=v.id
        WHERE s.turn_id=? AND m.workspace=? AND c.session_id=?
        AND m.version=v.version AND v.closed_by IS NULL AND v.declared=0
        AND (NOT ? OR v.version=1)
        AND v.confirmed_at IS NULL AND v.importance IS NULL AND v.confidence IS NULL
        AND NOT EXISTS (SELECT 1 FROM profile_reviews WHERE v.id IN (first_version,second_version))""",
        (key, request.workspace, request.session_id, adjacent),
    ).fetchall()
    for version, mid in rows:
        if adjacent and not _related_pair(db, request, version, key):
            continue
        db.execute("UPDATE memories SET archived=1 WHERE id=?", (mid,))
        db.execute(
            "UPDATE memory_cards SET shelved_at=NULL WHERE version_id=?", (version,)
        )
