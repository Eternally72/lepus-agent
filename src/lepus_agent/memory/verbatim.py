"""Explicitly requested notes keep the user's text and never become profile claims."""

import re
from collections.abc import Iterator
from dataclasses import replace
from itertools import islice

from .cards import Draft, Turn
from .claims import whole_statement
from .coverage import uncovered
from .temporal import quoted_day

_NOTE = re.compile(
    r"^(?:请)?(?:原样|原文)保存(?:这条|以下)?笔记[：:]\s*|"
    r"^(?:please )?save (?:this |the following )?note verbatim:\s*",
    re.IGNORECASE,
)


def separate_notes(
    turns: list[Turn], drafts: list[Draft], imported: frozenset[str]
) -> tuple[list[Turn], list[Draft], list[Draft]]:
    """A note is data, even if the organizer proposed it as a profile update."""
    notes = []
    ordinary = []
    for turn in turns:
        parts = _note_parts(turn, imported=turn.source.turn_id in imported)
        if parts:
            notes.extend(parts)
        else:
            ordinary.append(turn)
    if notes:
        ids = {d.turns[0].source.turn_id for d in notes}
        drafts = [
            d for d in drafts if all(t.source.turn_id not in ids for t in d.turns)
        ]
    return ordinary, drafts, notes


def _note_parts(turn: Turn, *, imported: bool) -> list[Draft]:
    if turn.prior is not None:
        return []
    text = turn.source.text
    marker = _NOTE.match(text)
    if (not imported and not marker) or "\0" in text:
        return []
    offset = 0 if imported else marker.end()
    heading, sep, body = text[offset:].partition("\n")
    title = heading.strip()
    if not (sep and body.strip() and 0 < len(title) <= 80 and title.isprintable()):
        return []
    start, end = turn.segment or (0, len(text))
    start = max(start, offset)
    parts = []
    while start < end:
        stop = min(start + 2000, end)
        if stop < end:
            boundary = max(text.rfind(c, start + 1000, stop) for c in "\n。.!?")
            if boundary >= 0:
                stop = boundary + 1
        if text[start:stop].strip():
            source = replace(turn, excerpt=text[start:stop], segment=(start, stop))
            parts.append(
                Draft(title, title, "fact", (source,), (), "", None, operation="note")
            )
        start = stop
    return parts


def supplements(turn: Turn, limit: int) -> Iterator[Draft]:
    """Backstop omitted, independently stated events, never inferred preferences."""
    if turn.segment or turn.prior is not None:
        return
    text = turn.source.text
    for quote, kind, labels in islice(uncovered(text, set()), limit):
        if (
            kind not in {"event", "experience"}
            or text.count(quote) != 1
            or not whole_statement(text, quote)
        ):
            continue
        day = quoted_day(quote, text, kind, turn.stated_at)
        yield Draft(
            labels[0] if labels else quote[:80],
            quote,
            kind,
            (replace(turn, excerpt=quote),),
            (),
            "",
            day,
            operation="supplement",
        )
