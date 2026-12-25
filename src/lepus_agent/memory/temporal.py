"""Interpret a single calendar day against the local clock of the statement."""

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal

_WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
_DAYS = {
    "前天": -2,
    "昨天": -1,
    "今天": 0,
    "明天": 1,
    "后天": 2,
    "yesterday": -1,
    "today": 0,
    "tomorrow": 1,
}
_DAY = re.compile(
    r"(?<!\d)(?P<year>\d{4})\s*(?:年\s*|-)(?P<month>\d{1,2})\s*(?:月\s*|-)(?P<day>\d{1,2})(?!\d)\s*[日号]?"
    r"|(?P<week>上|本|这|下)(?:个)?(?:周|星期)(?P<weekday>[一二三四五六日天])"
    r"|\b(?P<week_en>last|this|next) (?P<weekday_en>monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    r"|前天|昨天|今天|明天|后天|\b(?:yesterday|today|tomorrow)\b",
    re.IGNORECASE,
)


def mentions_day(text: str) -> bool:
    return _DAY.search(text) is not None


def calendar_day(text: str, anchor: float) -> date | None:
    matches = list(_DAY.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    today = datetime.fromtimestamp(anchor).date()
    if match["year"]:
        try:
            return date(int(match["year"]), int(match["month"]), int(match["day"]))
        except ValueError:
            return None
    if match["week"]:
        offset = {"上": -7, "本": 0, "这": 0, "下": 7}[match["week"]]
        offset += (
            "一二三四五六日".index(match["weekday"].replace("天", "日"))
            - today.weekday()
        )
    elif match["week_en"]:
        offset = _WEEKDAYS.index(match["weekday_en"].lower()) - today.weekday()
        if match["week_en"].lower() == "last" and offset >= 0:
            offset -= 7
        elif match["week_en"].lower() == "next" and offset <= 0:
            offset += 7
    else:
        offset = _DAYS[match[0].lower()]
    return today + timedelta(days=offset)


def time_label(kind: str, occurred_at: float | None, stated_at: float | None) -> str:
    """The resolved calendar day is absolute, even if the quote says 'yesterday'."""
    dates = []
    if occurred_at is not None:
        label = "计划于" if kind == "plan" else "发生于"
        dates.append(f"{label} {date.fromtimestamp(occurred_at)}")
    if stated_at is not None:
        dates.append(f"发言于 {date.fromtimestamp(stated_at)}")
    return " · ".join(dates)


def midnight(day: date) -> float:
    return datetime.combine(day, datetime.min.time()).timestamp()


def event_day(text: str, kind: str, anchor: float) -> float | None:
    if kind in {"event", "experience", "plan"} and (day := calendar_day(text, anchor)):
        return midnight(day)
    return None


def effective_day(text: str, anchor: float) -> float | None:
    """A date mention alone does not establish when a new state takes effect."""
    match = _DAY.search(text)
    if not match or not (
        re.match(r"\s*(?:起|开始|生效|启用)", text[match.end() :])
        or re.search(
            r"\b(?:from|effective(?: as of)?|starting)\s*$",
            text[: match.start()],
            re.IGNORECASE,
        )
    ):
        return None
    day = calendar_day(text, anchor)
    return midnight(day) if day else None


# Remove question boilerplate before ranking on the subject. A date alone
# must not become a lexical match with the same relative phrase in another week.
_CN_MONTHS = [
    "一",
    "二",
    "三",
    "四",
    "五",
    "六",
    "七",
    "八",
    "九",
    "十",
    "十一",
    "十二",
]
_MONTH = re.compile(
    r"(?<!\d)(\d{4})\s*(?:年\s*(\d{1,2}|[一二三四五六七八九十]{1,2})\s*月(?!\s*\d)|-(\d{2})(?![\d-]))"
)


def _window(query: str, now: float) -> tuple[date, date, str] | None:
    day = calendar_day(query, now)
    if day and day != date.max and not _MONTH.search(query):
        return day, day + timedelta(days=1), _DAY.sub(" ", query)
    matches = list(_MONTH.finditer(query))
    if len(matches) != 1 or mentions_day(query):
        return None
    year, cn, iso = matches[0].groups()
    name = cn or iso
    try:
        month = int(name) if name.isdecimal() else _CN_MONTHS.index(name) + 1
        start = date(int(year), month, 1)
        stop = date(start.year + int(month == 12), month % 12 + 1, 1)
    except ValueError:
        return None
    return start, stop, _MONTH.sub(" ", query)


_ACTIVITY = re.compile(
    r"那次|回家|出发|出行|乘机|坐飞机|拍照|做了|去了|去哪|去过|发生|活动|比赛|运动|参加|经历|计划|安排|见了|见过|遇到|一起|和谁|哪天|"
    r"\b(?:did|happened|went|visited|played|met|plans?|activities)\b",
    re.IGNORECASE,
)
_RECALL_WORDS = re.compile(
    r"请问|还记得|我(?:和|与|跟)|发生了什么|都?做了什么|去了哪[里儿]|有什么(?:活动|计划|安排)|"
    r"做过什么|干了什么|什么事|计划|安排|活动|"
    r"\b(?:what|where|did|do|go|i|my|our|we|happened|on|with|activities|plans?)\b",
    re.IGNORECASE,
)
_PLAN = re.compile(
    r"计划|打算|安排|预定|准备|\b(?:plans?|planned|planning|scheduled)\b", re.IGNORECASE
)


@dataclass(frozen=True)
class EventWindow:
    start: float
    stop: float
    mode: Literal["plans", "actual", "all"]
    subject: str
    spanning: tuple[int, ...] = ()

    def include_ranges(self, store):
        from dataclasses import replace

        if not any(
            r[1] == "ends_at"
            for r in store.db.execute("PRAGMA table_info(memory_cards)")
        ):
            return self
        keys = store.db.execute(
            """SELECT c.version_id FROM memory_cards c JOIN memory_versions v ON v.id=c.version_id
            JOIN memories m ON m.id=v.memory_id WHERE m.workspace=? AND c.ends_at>=? AND v.occurred_at<?""",
            (store.workspace, self.start, self.start),
        )
        return replace(self, spanning=tuple(r[0] for r in keys))

    @classmethod
    def parse(cls, query: str, now: float) -> EventWindow | None:
        interval = _window(query, now)
        if interval is None or not _ACTIVITY.search(query):
            return None
        day, stop, text = interval
        subject = _RECALL_WORDS.sub(" ", text).strip()
        return cls(
            midnight(day),
            midnight(stop),
            "plans"
            if _PLAN.search(query)
            else "all"
            if day > date.fromtimestamp(now)
            else "actual",
            subject,
        )

    def accepts(self, when: float | None, kind: str) -> bool:
        return (
            when is not None
            and self.start <= when < self.stop
            and (self.mode == "all" or (self.mode == "plans") == (kind == "plan"))
        )


@dataclass(frozen=True)
class StateAt:
    as_of: float
    question: str
    subject: str

    @classmethod
    def parse(cls, query: str, now: float) -> StateAt | None:
        day = calendar_day(query, now)
        if not day or day == date.max:
            return None
        # Only strip a leading date for a single explicit subject. A date in
        # the value, a date range or a comparison isn't a point-in-time lookup.
        text = re.sub(r"^(?:请问)?(?:截至|在|于)?\s*", "", query)
        if not (prefix := _DAY.match(text)):
            return None
        rest = text[prefix.end() :].lstrip(" ,，:：")
        subject, sep, field = rest.partition("的")
        if (
            not subject
            or not sep
            or not field.strip(" ?？。！!")
            or "的" in field
            or re.search("和|、|对比|比较", subject)
        ):
            return None
        # End of the requested local day, or the present moment for today.
        stamp = (
            now
            if day == date.fromtimestamp(now)
            else math.nextafter(midnight(day + timedelta(days=1)), -math.inf)
        )
        return cls(stamp, rest, subject)


_SHORT_DATE = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})[日号]")


def quoted_day(quote: str, statement: str, kind: str, anchor: float) -> float | None:
    """An omitted year must be supported by the same statement, never by a model guess."""
    short = list(_SHORT_DATE.finditer(quote))
    if len(short) > 1:
        return None
    if not short or mentions_day(quote):
        return event_day(quote, kind, anchor)
    years = set(re.findall(r"(?<!\d)(\d{4})年", statement))
    if not years and "今年" in quote:
        years.add(str(datetime.fromtimestamp(anchor).year))
    if len(years) != 1:
        return None
    return event_day(years.pop() + "年" + short[0][0], kind, anchor)


def event_range(text, anchor):
    """Recognize one explicit inclusive range, not dates in separate clauses."""
    days = list(_DAY.finditer(text))
    if len(days) != 2 or not re.fullmatch(
        r"\s*(?:至|到|~|～|—|–|to)\s*",
        text[days[0].end() : days[1].start()],
        re.IGNORECASE,
    ):
        return None
    labels = [d[0] for d in days]
    values = [calendar_day(label, anchor) for label in labels]
    if not all(values) or values[1] < values[0]:
        return None
    return labels, midnight(values[0]), midnight(values[1])
