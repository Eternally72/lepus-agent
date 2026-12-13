"""Read-time ranking signals. Age never alters evidence or its validity interval."""

from dataclasses import dataclass
from time import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import Memory

# Initial policy in days. Events, experience and explicit declarations do not age.
_HALF_LIFE = {
    "plan": 30,
    "fact": 180,
    "decision": 365,
    "constraint": 365,
    "preference": 365,
}
_IMPORTANCE = {"constraint": 0.7, "decision": 0.65, "preference": 0.6}


def validate_ratings(importance: float | None, confidence: float | None) -> None:
    for name, value in (("importance", importance), ("confidence", confidence)):
        if value is not None and (
            type(value) not in (int, float) or not 0 <= value <= 1
        ):
            raise ValueError(f"{name} 必须是 0 到 1 之间的数值")


@dataclass(frozen=True)
class Signals:
    freshness: float
    importance: float
    confidence: float | None

    @property
    def multiplier(self) -> float:
        reliability = self.confidence if self.confidence is not None else 0.5
        return (
            1
            + 0.3 * (self.importance - 0.5)
            + 0.2 * (reliability - 0.5)
            - 0.35 * (1 - self.freshness)
        )

    @property
    def warning(self) -> str:
        reasons = []
        if self.freshness <= 0.25:
            reasons.append("长期未确认")
        if self.confidence is not None and self.confidence < 0.4:
            reasons.append("可信度低")
        return " · 待复核（" + "、".join(reasons) + "）" if reasons else ""


def assess(item: Memory, now: float | None = None) -> Signals:
    half_life = _HALF_LIFE.get(item.kind)
    freshness = 1.0
    if half_life and not item.declared:
        anchor = (
            item.confirmed_at if item.confirmed_at is not None else item.recorded_at
        )
        age = max(0, (time() if now is None else now) - max(item.valid_from, anchor))
        freshness = 2 ** (-age / (86400 * half_life))
    importance = (
        item.importance
        if item.importance is not None
        else _IMPORTANCE.get(item.kind, 0.5)
    )
    return Signals(freshness, importance, item.confidence)
