"""Check and, where safe, extend ordered excerpts of a single user utterance."""

import re
from dataclasses import dataclass

from .coverage import safe_to_extend
from .store import KINDS
from .temporal import mentions_day

_END = re.compile(r"[。！？!?；;\r\n]|\.(?=\s|$)")
_GAP = re.compile(r"(?:[,，][ \t]*|[ \t]+)([^\W\d_]{1,12})[ \t]+")
_DEPENDENT_END = re.compile(r"\s+(?:and|but)\s+(?:it|this|that)\b", re.IGNORECASE)
_LIMIT = re.compile(
    r"^(?:仅|只|直到|限于|除非|在.+?期间|(?:only|until|during|except|unless|for now)\b)",
    re.IGNORECASE,
)
_CONTRAST = re.compile(
    r"^(?:但|不过|然而|却|而非|(?:[这那两其彼它][^，,]{0,10})?(?:并[非不没未]|不是|没有|无关|毫无)|"
    r"(?:but|yet|not|except|unless|only)\b)",
    re.IGNORECASE,
)
_ANAPHORA = re.compile(
    r"(?:it(?:['’]s|\s+(?:is|was))\b|它(?:让|使|给|对)|这(?:件事)?让我)", re.IGNORECASE
)


@dataclass(frozen=True)
class Span:
    start: int
    stop: int
    adjustment: str = ""


def _complete(
    text: str, start: int, stop: int, floor: int, limit: int, *, closed: bool
) -> Span | None:
    """A qualifier can extend a clause, never cross another selected excerpt."""
    left, right = start, stop
    if text[:start].rstrip().endswith(("，", ",")):
        prefix = _END.split(text[:start])[-1].lstrip()
        if start - len(prefix) >= floor:
            if not safe_to_extend(prefix):
                return None
            if _LIMIT.match(prefix):
                left -= len(prefix)
    if text[stop - 1] not in "。！？!?；;.":
        boundary = _END.search(text, stop)
        end = boundary.end() if boundary else len(text.rstrip())
        if end <= limit:
            suffix = text[stop:end]
            comma = text[stop - 1] in "，," or suffix.lstrip().startswith(("，", ","))
            tail = suffix.lstrip(" ，,")
            # A separate request ("..., and could you tell me if ...?")
            # cannot invalidate a complete assertion that precedes it.
            if comma and not safe_to_extend(tail):
                question = tail.endswith("?") and re.search(
                    r"\S\s+if\b", tail, re.IGNORECASE
                )
                if not question or not safe_to_extend(
                    re.sub(r"\bif\b", "", tail, flags=re.IGNORECASE)
                ):
                    return None
            if (
                comma and (_CONTRAST.match(tail) or _LIMIT.match(tail))
            ) or _DEPENDENT_END.match(suffix):
                right = end
    if not closed and right == stop:
        return None
    if (left, right) == (start, stop):
        return Span(start, stop)
    sentence = text[left:right]
    if (
        len(sentence) > 400
        or not sentence.isprintable()
        or not safe_to_extend(sentence)
        or sentence.endswith(("?", "？"))
    ):
        return None
    return Span(left, right, "completed")


def _join_observations(
    text: str, entries: list[dict], checked: list[Span | None]
) -> None:
    """Keep the original positions. A dependent clause cannot stand alone."""
    for i, current in enumerate(checked):
        if not current:
            continue
        entry = entries[i]
        explicit = "continues" in entry
        clause = text[current.start : current.stop]
        if not explicit:
            if entry.get("kind") != "experience" or not _ANAPHORA.match(clause):
                continue
            # Impersonal “it is useful to ...” already names the activity.
            if re.search(r"\b(?:to|that)\s+\w", clause, re.IGNORECASE):
                continue
        checked[i] = None
        previous = checked[i - 1] if i else None
        if not previous:
            continue
        if explicit:
            # One-based pointer must identify the immediately preceding proposal.
            ref = entry["continues"]
            if type(ref) is not int or ref != i or entry.get("kind") not in KINDS:
                continue
        elif entries[i - 1].get("kind") not in ("event", "experience"):
            continue
        if (
            current.stop - previous.start > 400
            or not re.fullmatch(r"[。.!！]? *", text[previous.stop : current.start])
            or mentions_day(clause)
            or not safe_to_extend(text[previous.start : current.stop])
        ):
            continue
        checked[i - 1] = Span(previous.start, current.stop, "joined")


def check_boundaries(
    text: str, entries: list[dict], spans: list[tuple[int, int]]
) -> tuple[list[Span | None], int]:
    """Keep intact outside boundaries; restore one omitted word between anchors."""
    edges = "。！；，.!;,\n—"
    starts, ends = [], []
    for start, stop in spans:
        left = text[:start].rstrip(" \t\r")
        right = text[stop:].lstrip(" \t\r")
        starts.append(not left or left[-1] in edges + "？?" or left.endswith(" -"))
        ends.append(
            not right
            or text[stop - 1] in edges
            or right[0] in edges
            or right.startswith("- ")
        )
    aligned = spans.copy()
    restored = 0
    for i in range(1, len(spans)):
        prior = spans[i - 1][1]
        start, stop = spans[i]
        gap = _GAP.fullmatch(text, prior, start)
        if gap and starts[i - 1] and ends[i] and stop - gap.start(1) <= 400:
            aligned[i] = (gap.start(1), stop)
            starts[i] = ends[i - 1] = True
            restored += 1
    checked = []
    for i, (start, stop) in enumerate(aligned):
        if not starts[i] or text[stop - 1] in "?？":
            checked.append(None)
            continue
        floor = aligned[i - 1][1] if i else 0
        limit = aligned[i + 1][0] if i + 1 < len(aligned) else len(text)
        checked.append(_complete(text, start, stop, floor, limit, closed=ends[i]))
    _join_observations(text, entries, checked)
    return checked, restored
