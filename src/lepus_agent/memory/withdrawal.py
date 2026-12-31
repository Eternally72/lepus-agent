"""Revoke search and summary grants on explicit requests. Never delete chat history."""

import re
import sqlite3

from lepus_agent.learning.sources import UserSource, sensitive
from lepus_agent.shared.lexical import normalize, terms

from .privacy import declined
from .search_terms import _FILLER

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
    words = (
        set(terms(text))
        - _FILLER
        - {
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
    )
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


def _withdraw_matching(
    db: sqlite3.Connection, request: UserSource, subject: str
) -> None:
    """Invalidate search and dependent summaries across sessions, never the transcript."""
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


def withdraw(db: sqlite3.Connection, request: UserSource) -> None:
    """Resolve a direct request in its session, inside the turn commit."""
    subject = target(request.text)
    if not subject or not request.current(db):
        return
    _withdraw_matching(db, request, subject)
    rows = db.execute(
        """SELECT turn_id, substr(json_extract(messages,'$[0].content'),1,601),
                  substr(json_extract(messages,'$[#-1].content'),1,2000)
        FROM turns WHERE workspace=? AND session_id=?
        AND id < (SELECT id FROM turns WHERE turn_id=?)
        AND json_extract(messages,'$[0].role')='user' ORDER BY id DESC LIMIT 2""",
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
        if (
            position == 0
            and isinstance(answer, str)
            and not sensitive(answer)
            and _related_question(subject, text, answer, prior)
        ):
            db.execute("DELETE FROM memory_summary_inputs WHERE turn_id=?", (key,))
