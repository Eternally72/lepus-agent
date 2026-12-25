"""Automatic shelving only affects ordinary search. Human archives stay private."""

import re

from lepus_agent.shared.lexical import match_query, normalize, query_terms, terms
from lepus_agent.storage.transaction import write_transaction

from .store import COLUMNS, TABLES, AtomicStore, Memory

IDLE = 180 * 86400
_HISTORY = re.compile(
    r"那次|当时|记得|以前|之前|过去|历史|去年|旧事|曾经|\b(?:previously|remember|last year|historical)\b",
    re.IGNORECASE,
)
_DUE = f"""SELECT m.id,v.id FROM {TABLES}
    JOIN memory_cards c ON c.version_id=v.id JOIN memory_auto_saves a ON a.version_id=v.id
    WHERE m.workspace=? AND m.archived=0 AND v.version=m.version AND v.closed_by IS NULL
    AND v.importance IS NULL AND v.confidence IS NULL AND v.confirmed_at IS NULL
    AND v.valid_until IS NULL AND v.signal='' AND v.declared=0 AND c.state NOT IN ('ongoing','planned')
    AND (m.kind IN ('experience','event') OR (m.kind='plan' AND c.state IN ('completed','failed','cancelled')))
    AND max(v.recorded_at,v.valid_from,coalesce(v.occurred_at,0),coalesce(c.ends_at,0),coalesce(c.last_cited,0))<=?
    AND NOT EXISTS (SELECT 1 FROM profile_reviews WHERE v.id IN (first_version,second_version))
    AND NOT EXISTS (SELECT 1 FROM memory_inbox i JOIN turns t USING(turn_id) WHERE t.workspace=m.workspace AND t.session_id=c.session_id)
    ORDER BY v.id LIMIT 100"""


def supported(db):
    return any(r[1] == "ends_at" for r in db.execute("PRAGMA table_info(memory_cards)"))


def due(db, workspace, now):
    return (
        supported(db)
        and db.execute(_DUE, (str(workspace), now - IDLE)).fetchone() is not None
    )


def archive_idle(db, workspace, now):
    if not due(db, workspace, now):
        return 0
    with write_transaction(db):
        rows = db.execute(_DUE, (str(workspace), now - IDLE)).fetchall()
        db.executemany(
            "UPDATE memory_cards SET shelved_at=? WHERE version_id=?",
            ((now, v) for _, v in rows),
        )
        db.executemany(
            "UPDATE memories SET archived=1 WHERE id=?", ((key,) for key, _ in rows)
        )
    return len(rows)


_QUESTION = re.compile(
    r"[?？]|结果|最后|最终|现在|目前|多少|哪里|何时|哪天|谁|\b(?:what|where|how|when|who|which)\b",
    re.IGNORECASE,
)
_GENERIC = frozenset(
    [
        "项目",
        "今天",
        "现在",
        "目前",
        "之前",
        "结果",
        "最后",
        "最终",
        "我们",
        "我的",
        "多少",
        "有没有",
        "the",
        "with",
        "what",
        "when",
        "where",
        "how",
        "did",
        "want",
        "have",
        "who",
        "which",
        "this",
        "that",
        "for",
        "was",
    ]
)


def _supplement(store, query, active):
    """Require a concrete question and at least two shared content terms."""
    keys = set(query_terms(query)) - _GENERIC
    if len(keys) < 2 or not _QUESTION.search(query):
        return ()

    def overlap(m):
        return len(keys.intersection(terms(m.content)))

    rows = store.db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES} JOIN memory_cards c ON c.version_id=v.id
            JOIN memory_fts ON memory_fts.rowid=v.id
            WHERE m.workspace=? AND m.archived=1 AND c.shelved_at IS NOT NULL
            AND v.version=m.version AND v.closed_by IS NULL AND v.valid_from<=? AND v.valid_until IS NULL
            AND memory_fts MATCH ?
            ORDER BY memory_fts.rank,v.id DESC LIMIT 12""",
        (store.workspace, store.now(), match_query(query)),
    )
    candidates = [store.memory(row) for row in rows]
    if not candidates:
        return ()
    best = max(map(overlap, (*active, *candidates)))
    # A missing connective can remove one overlapping bigram. Only tolerate
    # that gap for a strong match, never for a short shared project name.
    minimum = max(2, best - 1 if best >= 6 else best)
    return tuple(m for m in candidates if overlap(m) >= minimum)[:3]


def historical(store, query, window, active=()):
    if not supported(store.db):
        return ()
    if not window and not _HISTORY.search(query):
        return _supplement(store, query, active)
    now = store.now()
    match = (
        "(v.occurred_at>=? OR c.ends_at>=?) AND v.occurred_at<?"
        if window
        else """EXISTS(
         SELECT 1 FROM memory_entities e WHERE e.version_id=v.id AND instr(?,e.name)>0)"""
    )
    args = (window.start, window.start, window.stop) if window else (normalize(query),)
    rows = store.db.execute(
        f"""SELECT {COLUMNS} FROM {TABLES} JOIN memory_cards c ON c.version_id=v.id
       WHERE m.workspace=? AND m.archived=1 AND c.shelved_at IS NOT NULL
       AND v.version=m.version AND v.closed_by IS NULL AND v.valid_from<=? AND v.valid_until IS NULL
       AND {match} ORDER BY c.shelved_at DESC,v.id DESC LIMIT 3""",
        (store.workspace, now, *args),
    )
    return tuple(store.memory(row) for row in rows)


def still_shelved(store: AtomicStore, item: Memory) -> bool:
    """Human archives and subsequently changed versions are never eligible here."""
    row = store.db.execute(
        "SELECT 1 FROM memory_cards WHERE version_id=? AND shelved_at IS NOT NULL",
        (item.rowid,),
    ).fetchone()
    if not row:
        return False
    try:
        return store.get(item.id, history=True) == item
    except ValueError:
        return False


def cited(db, workspace, versions, now):
    if not versions or not supported(db):
        return
    for key, version in versions:
        row = db.execute(
            f"""SELECT v.id,m.archived,c.shelved_at FROM {TABLES}
               JOIN memory_cards c ON c.version_id=v.id JOIN memory_auto_saves a ON a.version_id=v.id
               WHERE m.workspace=? AND m.id=? AND v.version=? AND v.version=m.version AND v.closed_by IS NULL
               AND v.valid_from<=? AND v.valid_until IS NULL""",
            (str(workspace), key, version, now),
        ).fetchone()
        if not row or (row[1] and row[2] is None):
            continue
        db.execute(
            "UPDATE memory_cards SET last_cited=?,shelved_at=NULL WHERE version_id=?",
            (now, row[0]),
        )
        if row[1]:
            db.execute("UPDATE memories SET archived=0 WHERE id=?", (key,))
