"""Project reviewed versions into context without exposing pending statements."""

import json
import re
from collections.abc import Iterable

from lepus_agent.learning.sources import UserSource

from .choices import retraction
from .store import COLUMNS, TABLES, AtomicStore, Memory

_BEFORE_CHANGE = re.compile(
    r"(?:变更|调整|改动|修改|更改|更名|改名|切换|迁移|变动|取消|延期|改期)(?:之|以)?前|"
    r"\bbefore (?:the |its |that )?(?:last )?(?:change|switch|move|rename|update|cancellation|rescheduling)\b"
)


def previous_states(
    store: AtomicStore, query: str, items: Iterable[Memory]
) -> dict[str, Memory]:
    """Only the immediately preceding valid state of a directly matched current fact."""
    if not _BEFORE_CHANGE.search(query):
        return {}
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
        # Only follow an approved update from a directly selected, still-active card.
        # Corrections are not historical states. A removed source severs this edge.
        rows = store.db.execute(
            f"""WITH active AS (
           SELECT v.id,v.memory_id,v.valid_from,m.workspace FROM {TABLES}
           WHERE {where} AND v.id IN (SELECT value FROM json_each(?))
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
