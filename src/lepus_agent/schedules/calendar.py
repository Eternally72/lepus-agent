"""Advance a wall-clock schedule by local dates, even across offset changes."""

import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def validate_limit(value: int | None, *, recurring: bool) -> None:
    if value is not None and (
        type(value) is not int or not 1 <= value <= 10000 or not recurring
    ):
        raise ValueError("仅周期计划或文件监控可限制次数，范围为 1～10000")


def local_stamp(at: datetime) -> str:
    """Near year boundaries an otherwise valid UTC instant can overflow locally."""
    try:
        at = at.astimezone()
    except OverflowError, OSError, ValueError:
        pass
    return at.isoformat(sep=" ", timespec="seconds")


@dataclass(frozen=True)
class Daily:
    clock: str
    zone: str = "local"
    weekdays: bool = False

    def __post_init__(self):
        if not isinstance(self.clock, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", self.clock
        ):
            raise ValueError("请用 HH:MM 表示时刻，例如 08:30")
        if type(self.weekdays) is not bool:
            raise ValueError("weekdays 应为布尔值")
        self._zone()

    def _zone(self) -> tzinfo | None:
        if self.zone == "local":
            return None
        if self.zone == "UTC":
            return UTC
        try:
            if not isinstance(self.zone, str) or not 1 <= len(self.zone) <= 128:
                raise ValueError
            return ZoneInfo(self.zone)
        except (ValueError, ZoneInfoNotFoundError, OSError) as exc:
            raise ValueError(
                "找不到该时区，请使用本机时区、UTC 或有效的时区名"
            ) from exc

    def label(self) -> str:
        days = "周一至周五" if self.weekdays else "每天"
        zone = "本机时区" if self.zone == "local" else self.zone
        return f"{days} {self.clock} {zone}"

    def describe(self, max_runs: int | None) -> str:
        limit = f"共 {max_runs} 次" if max_runs is not None else "持续至取消"
        return f"{self.label()} · {limit}"

    def pack(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def load(cls, value: str | None) -> Daily | None:
        return cls(**json.loads(value)) if value is not None else None

    def occurrence(
        self, stamp: float, *, previous: bool = False, inclusive: bool = True
    ) -> float:
        """The first fold wins. Skip a missing local time instead of firing early."""
        zone = self._zone()
        direction = -1 if previous else 1
        clock = time.fromisoformat(self.clock)
        try:
            day = datetime.fromtimestamp(stamp, UTC).astimezone(zone).date()
            for step in range(8):
                date = day + timedelta(days=direction * step)
                if self.weekdays and date.weekday() >= 5:
                    continue
                wall = datetime.combine(date, clock)
                utc = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
                if utc.astimezone(zone).replace(tzinfo=None) != wall:
                    continue
                value = utc.timestamp()
                if direction * (value - stamp) > 0 or (inclusive and value == stamp):
                    return value
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError("日程时间超出范围") from exc
        raise ValueError("找不到有效的日程时间")
