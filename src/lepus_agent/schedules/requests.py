"""Parse a local schedule without side effects or interpreting its free text as options."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .calendar import Daily


def parse_interval(token: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]{0,5})([mhd])", token)
    if not match:
        raise ValueError("请使用 30m、2h 或 1d 这样的时间间隔")
    seconds = int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]
    if seconds > 365 * 86400:
        raise ValueError("执行间隔最多为 365 天")
    return seconds


def _instant(token: str) -> datetime:
    try:
        at = datetime.fromisoformat(token)
        if at.utcoffset() is not None:
            return at
    except ValueError:
        pass
    raise ValueError("请提供带时区的触发时间，例如 2030-03-01T08:30+08:00")


@dataclass(frozen=True)
class ScheduleRequest:
    body: str
    at: datetime
    interval_seconds: int | None = None
    calendar: Daily | None = None
    max_runs: int | None = None
    review: bool = False


def parse_request(action: str, args: str, *, reminder: bool) -> ScheduleRequest:
    fields = args.split(maxsplit=1)
    if len(fields) != 2:
        raise ValueError("请提供触发时间和计划内容")
    token, rest = fields
    recurring = action in {"every", "daily", "weekdays", "on-change"}
    allowed = set()
    if not reminder and action != "on-change":
        allowed.add("--review")
    if recurring:
        allowed.add("--runs")
    if action in {"daily", "weekdays"}:
        allowed.add("--tz")
    if action == "every":
        allowed.add("--at")

    options = {}
    while rest.startswith("--"):
        fields = rest.split(maxsplit=1)
        if len(fields) != 2:
            raise ValueError("请在选项后填写计划内容")
        key, rest = fields
        if key == "--":
            break
        if key not in allowed or key in options:
            raise ValueError("计划选项重复或不适用，请查看 /remind 或 /schedule")
        if key == "--review":
            options[key] = True
            continue
        fields = rest.split(maxsplit=1)
        if len(fields) != 2 or fields[0].startswith("--"):
            raise ValueError(f"请在 {key} 后填写参数和计划内容")
        options[key], rest = fields

    limit = None
    if "--runs" in options:
        if not re.fullmatch("[1-9][0-9]{0,4}", options["--runs"]):
            raise ValueError("请用 --runs 1 到 --runs 10000 设置次数")
        limit = int(options["--runs"])
    interval = None
    calendar = None
    at = datetime.now(UTC)
    if action in {"daily", "weekdays"}:
        calendar = Daily(token, options.get("--tz", "local"), action == "weekdays")
    elif action == "at":
        at = _instant(token)
    else:
        delay = parse_interval(token)
        at = (
            _instant(options["--at"])
            if "--at" in options
            else at + timedelta(seconds=delay)
        )
        interval = delay if recurring else None
    return ScheduleRequest(rest, at, interval, calendar, limit, "--review" in options)
