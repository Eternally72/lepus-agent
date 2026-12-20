"""Read-time ranking signals. Age never alters evidence or its validity interval."""

from dataclasses import InitVar, dataclass, field
from typing import TYPE_CHECKING

from .policy import DEFAULT_POLICY, RetrievalConfig

if TYPE_CHECKING:
    from .store import Memory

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
    config: InitVar[RetrievalConfig] = DEFAULT_POLICY.retrieval
    multiplier: float = field(init=False)

    def __post_init__(self, config: RetrievalConfig):
        reliability = self.confidence if self.confidence is not None else 0.5
        multiplier = (
            1
            + config.importance_weight * (self.importance - 0.5)
            + config.confidence_weight * (reliability - 0.5)
            - config.freshness_weight * (1 - self.freshness)
        )

        object.__setattr__(self, "multiplier", multiplier)

    @property
    def warning(self) -> str:
        reasons = []
        if self.freshness <= 0.25:
            reasons.append("长期未确认")
        if self.confidence is not None and self.confidence < 0.4:
            reasons.append("可信度低")
        return " · 待复核（" + "、".join(reasons) + "）" if reasons else ""


def assess(
    item: Memory,
    now: float | None = None,
    *,
    config: RetrievalConfig = DEFAULT_POLICY.retrieval,
) -> Signals:
    # Events, experience and explicit declarations never decay.
    half_life = getattr(config, "half_life_" + item.kind, None)
    freshness = 1.0
    if half_life and not item.declared:
        anchor = (
            item.confirmed_at if item.confirmed_at is not None else item.recorded_at
        )
        age = max(
            0, (item.now() if now is None else now) - max(item.valid_from, anchor)
        )
        freshness = 2 ** (-age / (86400 * half_life))
    importance = (
        item.importance
        if item.importance is not None
        else _IMPORTANCE.get(item.kind, 0.5)
    )
    return Signals(freshness, importance, item.confidence, config)
