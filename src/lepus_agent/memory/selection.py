"""Project reviewed versions into context without exposing pending statements."""

import json
import re
from collections.abc import Iterable
from typing import Literal

from lepus_agent.learning.sources import UserSource

from .choices import retraction
from .store import COLUMNS, TABLES, AtomicStore, Memory

_BEFORE_CHANGE = re.compile(
    r"(?:变更|调整|改动|修改|更改|更名|改名|切换|迁移|搬迁|搬家|变动|取消|延期|改期)(?:之|以)?前|"
    r"(?:更?换|调整|变更|切换|修改)[\u3400-\u9fff]{1,10}前(?=是|有|在|由|谁|叫|的|[,?])|"
    r"上一任|前一任|(?:原来|原先|过去|以前|之前)(?:的|是|叫|有|在|住|放)|"
    r"\b(?:previous(?:ly)?|former|used to|before(?=\??$)|before (?:the |its |that )?(?:last )?"
    r"(?:change|switch|move|rename|update|cancellation|rescheduling))\b"
)
_COMPARISON = re.compile(
    r"前后|(?:怎么|如何|什么|哪些|有何)(?:变|改)|变化(?:情况|过程|历程|了)|"
    r"从(?:哪|谁|几|什么|多少).{0,14}(?:到|变|换|改|搬)|"
    r"(?:以前|之前|过去|原来|原先).{0,6}(?:和|与|跟|相比).{0,3}(?:现在|目前)|"
    r"\b(?:how|what)\b.{0,90}\b(?:chang\w*|evolv\w*)\b|\bbefore and after\b"
)
type Period = Literal["current", "previous", "change"]
_PREDECESSOR = re.compile(r"上一任|前一任|(?<![当之以])前任(?!务)|\bpredecessor\b")


def asks_predecessor(query: str) -> bool:
    return bool(_PREDECESSOR.search(query))


def period(query: str) -> Period:
    if _COMPARISON.search(query):
        return "change"
    if asks_predecessor(query):
        return "previous"
    if _BEFORE_CHANGE.search(query) and not re.search(
        r"现在|目前|当前|\b(?:now|current\w*|today)\b", query
    ):
        return "previous"
    return "current"


def needs_predecessor(query: str, direct: Iterable[Memory]) -> bool:
    """A request for a predecessor needs an explicit history, not a current title."""
    return asks_predecessor(query) and not any(
        _PREDECESSOR.search(m.content) or _BEFORE_CHANGE.search(m.content)
        for m in direct
    )


def previous_states(store: AtomicStore, items: Iterable[Memory]) -> dict[str, Memory]:
    """Only the immediately preceding valid state of a directly matched current fact."""
    versions = [item.rowid for item in items if not item.signal and not item.declared]
    if not versions:
        return {}
    where, params = store.view().predicate()
    # A correction inherits valid_from. Skip corrected versions and never
    # bridge a gap in validity, an archive, or a change of workspace.
    rows = store.db.execute(
        f"""WITH active AS (
                SELECT v.memory_id, v.valid_from FROM {TABLES}
                WHERE {where} AND v.id IN (SELECT value FROM json_each(?))
            )
            SELECT {COLUMNS} FROM {TABLES} JOIN active a ON a.memory_id=v.memory_id
            WHERE v.closed_by='superseded' AND v.valid_until=a.valid_from
              AND v.valid_from<v.valid_until AND v.declared=0 AND v.signal=''""",
        (*params, json.dumps(versions)),
    )
    result = {row[1]: store.memory(row) for row in rows}
    if store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='memory_changes'"
    ).fetchone():
        # A corrected value was never true. Walk through its version ID only,
        # towards the last valid update, stopping at any broken time boundary.
        rows = store.db.execute(
            f"""WITH RECURSIVE active AS (
           SELECT v.id,v.memory_id,v.valid_from,m.workspace FROM {TABLES}
           WHERE {where} AND v.id IN (SELECT value FROM json_each(?))
           UNION
           SELECT v.id,a.memory_id,a.valid_from,a.workspace FROM active a
           JOIN memory_changes c ON c.replacement=a.id AND c.action='correct'
           JOIN memory_versions v ON v.id=c.previous
           JOIN memories m ON m.id=v.memory_id
           WHERE m.archived=0 AND m.workspace=a.workspace AND v.closed_by='corrected'
             AND v.valid_from=a.valid_from AND v.declared=0 AND v.signal=''
        ) SELECT {COLUMNS},a.memory_id FROM active a
          JOIN memory_changes c ON c.replacement=a.id AND c.action='update'
          JOIN memory_versions v ON v.id=c.previous
          JOIN memories m ON m.id=v.memory_id
          WHERE m.archived=0 AND m.workspace=a.workspace AND v.closed_by='superseded'
            AND v.valid_until=a.valid_from AND v.declared=0 AND v.signal=''""",
            (*params, json.dumps(versions)),
        )
        result.update((row[-1], store.memory(row[:-1])) for row in rows)
    return result


def disputed_versions(
    store: AtomicStore, items: Iterable[Memory]
) -> set[tuple[str, int]]:
    """Suspend only the exact personal choice denied by the original speaker."""
    choices = {
        (m.id, m.version)
        for m in items
        if m.workspace == store.workspace
        and m.version == m.latest
        and m.kind in ("decision", "preference")
        and not m.declared
    }
    if not choices:
        return set()
    rows = store.db.execute(
        """SELECT c.turn_id,c.evidence,json_extract(c.proposal,'$.targets[0][0]'),
        json_extract(c.proposal,'$.targets[0][1]')
        FROM memory_candidates c JOIN turns t ON t.turn_id=c.turn_id
        WHERE t.workspace=? AND c.status='pending' AND json_extract(c.proposal,'$.action')='correct'
        AND json_type(c.proposal,'$.episode')='object' AND json_array_length(c.proposal,'$.targets')=1""",
        (store.workspace,),
    )
    paused = set()
    for turn, quote, key, version in rows:
        if (key, version) in choices and retraction(quote):
            source = UserSource.load(store.db, store.workspace, turn)
            if source and source.text == quote:
                paused.add((key, version))
    return paused
