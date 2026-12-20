"""Project reviewed versions into context without exposing pending statements."""

import json
import re
from collections.abc import Iterable

from .claims import Claim, identify
from .store import COLUMNS, TABLES, AtomicStore, Memory

_BEFORE_CHANGE = re.compile(
    r"(?:变更|调整|改动|修改|更改|更名|改名|切换|迁移|变动)(?:之|以)?前|"
    r"\bbefore (?:the |its |that )?(?:last )?(?:change|switch|move|rename|update)\b"
)
_FACTS = {"fact", "decision"}


def previous_states(
    store: AtomicStore, query: str, items: Iterable[Memory]
) -> dict[str, Memory]:
    """Only the immediately preceding valid state of a directly matched current fact."""
    if not _BEFORE_CHANGE.search(query):
        return {}
    versions = [
        item.rowid
        for item in items
        if item.version > 1 and not item.signal and not item.declared
    ]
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
    return {row[1]: store.memory(row) for row in rows}


def disputed_versions(
    store: AtomicStore, items: Iterable[Memory]
) -> set[tuple[str, int]]:
    """A differing, unreviewed assertion can withhold a fact, never supply a value."""
    visible = {
        (m.id, m.version): m
        for m in items
        if m.workspace == store.workspace and m.kind in _FACTS and not m.signal
    }
    if not visible:
        return set()
    rows = store.db.execute(
        """SELECT v.memory_id,v.version,json_extract(c.proposal,'$.claim'),
                  mc.slot,mc.value_hash
           FROM memory_candidates c JOIN turns t ON t.turn_id=c.turn_id
           JOIN json_each(c.proposal,'$.targets') target
           JOIN memory_versions v ON v.memory_id=json_extract(target.value,'$[0]')
                AND v.version=json_extract(target.value,'$[1]')
           LEFT JOIN memory_claims mc ON mc.version_id=v.id
           WHERE t.workspace=? AND c.status='pending' AND c.kind IN ('fact','decision')
             AND c.signal='' AND json_extract(c.proposal,'$.action')='conflict'
             AND json_extract(c.proposal,'$.tentative')=0""",
        (store.workspace,),
    )
    disputed = set()
    for key, version, raw, slot, value_hash in rows:
        item = visible.get((key, version))
        if not item or not raw:
            continue
        proposed = Claim(**json.loads(raw))
        if slot is None:
            original = identify(item.content, item.content)
            if not original:
                continue
            slot, value_hash = original.key, original.value_hash
        if slot == proposed.key and value_hash != proposed.value_hash:
            disputed.add((key, version))
    return disputed
