"""Identify recurring personal measurements in a quote, never infer an effective date."""

import re

from lepus_agent.shared.lexical import normalize

from .claims import Claim, tentative_quote

_RATIO = re.compile(
    r"\b\d+(?:\.\d+)?\s+[\w-]+ of (?P<first>[\w-]+) (?:for (?:every )?|per |to )"
    r"\d+(?:\.\d+)?\s+[\w-]+ of (?P<second>[\w-]+)\b",
    re.IGNORECASE,
)
_CADENCE = re.compile(
    r"\b(?:daily|weekly|monthly|yearly|every (?:other |\d+ )?(?:day|week|month|year)s?"
    r"|(?:once|twice|\d+ times) (?:a|per) (?:day|week|month|year))\b"
    r"|每(?:隔)?[\d一二两三四五六七八九十]*(?:天|周|星期|个?月|年)(?:[\d一二两三四五六七八九十]+次)?",
    re.IGNORECASE,
)


def _activity(text: str, topics: list[str], interval: re.Match[str]) -> Claim | None:
    if re.search(
        r"\b(?:temporarily|vacation|used to|would|might|until)\b|临时|仅在|以前|假期|可能",
        text,
        re.IGNORECASE,
    ):
        return None
    before, after = text[: interval.start()], text[interval.end() :]
    subjects = set()
    for topic in topics:
        name = re.escape(topic)
        if re.search(r"\bmy (?:own )?$", before, re.IGNORECASE):
            match = re.match(r"\s+(" + name + r")\b", after, re.IGNORECASE)
        elif re.search(
            r"\bI(?:['’]m planning to| plan to| am planning to) ", before, re.IGNORECASE
        ):
            if not re.search(r"\b(?:like|as) (?:I|we) do $", before, re.IGNORECASE):
                continue
            match = re.search(
                r"\bto (?:play|practice|go|attend) (" + name + r")\b",
                before,
                re.IGNORECASE,
            )
        elif re.search(r"我(?:现在|目前|通常|改为|改成)?$", before):
            match = re.match(r"(?:都)?(?:会)?(?:去|打|练习|上)?(" + name + r")", after)
        else:
            match = re.search(
                r"\bI (?:now |usually )?(?:play|practice|go|attend) (" + name + r")\b",
                before,
                re.IGNORECASE,
            )
        if match:
            subjects.add(match[1])
    if len(subjects) == 1:
        return Claim(subjects.pop(), "活动频率", interval[0], derived=True)
    return None


def measurement(text: str, topics: list[str]) -> Claim | None:
    """Require one unambiguous, verbatim subject. Tags alone carry no value."""
    if tentative_quote(text, text):
        return None
    parts = list(_RATIO.finditer(text))
    if not parts:
        intervals = list(_CADENCE.finditer(text))
        return _activity(text, topics, intervals[0]) if len(intervals) == 1 else None
    if len(parts) != 1 or not re.search(r"\bratio\b", text, re.IGNORECASE):
        return None
    match = parts[0]
    subjects = {
        m[1]
        for topic in topics
        if (m := re.search(r"\bmy (" + re.escape(topic) + r")\b", text, re.IGNORECASE))
    }
    if len(subjects) != 1:
        return None
    attr = "配比 · " + normalize(match["first"]) + "/" + normalize(match["second"])
    return Claim(subjects.pop(), attr, match[0], derived=True)


_BEST = re.compile(
    r"\bmy (?:new )?(?:highest score|high score|personal best|best score)\b|"
    r"我(?:的|个人)?(?:最高分|最佳成绩|个人纪录)",
    re.IGNORECASE,
)
_SCORE = re.compile(r"(?<![.\d-])(\d{1,9})\s*(points?\b|分)", re.IGNORECASE)
_PROGRESS = re.compile(
    r"\b(?:just (?:got|set|hit|reached|scored)|new (?:personal best|high(?:est)? score)|"
    r"(?:beat|broke|improved) my)\b|刚(?:刚)?(?:拿到|得到|打出|达到|突破)|刷新|新纪录",
    re.IGNORECASE,
)


def personal_record(text: str, claim: Claim) -> bool:
    """A single personal record, distinct from a series of individual events."""
    return (
        normalize(claim.attribute)
        in {
            "highest score",
            "high score",
            "best score",
            "personal best",
            "最高分",
            "最佳成绩",
            "个人纪录",
        }
        and bool(_BEST.search(text))
        and normalize(claim.entity) in normalize(text)
    )


def new_record(old: str, evidence: str, claim: Claim) -> bool:
    """Suggest a change only for an unambiguously improved score in the same unit."""
    if not (
        personal_record(old, claim)
        and personal_record(evidence, claim)
        and _PROGRESS.search(evidence)
    ):
        return False
    before = _SCORE.findall(old)
    after = _SCORE.findall(evidence)
    return (
        len(before) == len(after) == 1
        and (score := _SCORE.fullmatch(claim.value)) is not None
        and score.groups() == after[0]
        and before[0][1].lower().rstrip("s") == after[0][1].lower().rstrip("s")
        and int(before[0][0]) < int(after[0][0])
    )
