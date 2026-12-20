from datetime import UTC, datetime

from .lifecycle import Signals, assess
from .policy import DEFAULT_POLICY, RetrievalConfig
from .retrieval import Recall
from .store import Memory


def timestamp(value: str | None) -> float | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请提供 ISO 8601 日期或时间")
    dt = datetime.fromisoformat(value)
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


def _date(value: float | None) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else "∞"


def _ratings(item: Memory, signals: Signals) -> str:
    importance = f"{signals.importance:.2f}" + (
        "（默认）" if item.importance is None else ""
    )
    confidence = "未知" if item.confidence is None else f"{item.confidence:.2f}"
    return f"重要性 {importance} · 可信度 {confidence} · 时效 {signals.freshness:.2f}{signals.warning}"


def describe(
    item: Memory,
    *,
    show_signal: bool = False,
    at: float | None = None,
    ratings: bool = False,
    config: RetrievalConfig = DEFAULT_POLICY.retrieval,
) -> str:
    scope = "global" if not item.workspace else "project"
    parts = [
        f"{item.id} v{item.version} · {scope} · {item.kind} · {item.status(at)}",
        f"有效期 [{_date(item.valid_from)}, {_date(item.valid_until)})",
    ]
    if item.occurred_at is not None:
        parts.append(f"发生于 {_date(item.occurred_at)}")
    if item.domain:
        parts.append(f"领域 {item.domain}")
    if show_signal and item.signal and not item.declared:
        parts.append(f"画像线索 {item.signal}")
    if ratings and at is None:
        parts.append(_ratings(item, assess(item, config=config)))
        if item.confirmed_at is not None:
            parts.append(f"最近确认 {_date(item.confirmed_at)}")
    parts.append(item.content)
    return "\n".join(parts)


def describe_due(
    items: list[Memory],
    *,
    config: RetrievalConfig = DEFAULT_POLICY.retrieval,
    show_ids: bool = True,
) -> str:
    if not items:
        return "暂无待复核记忆"
    if not show_ids:
        return "\n\n".join(
            f"{'项目' if item.workspace else '全局'}{assess(item, config=config).warning}\n{item.content}"
            for item in items
        )
    return "\n\n".join(describe(item, ratings=True, config=config) for item in items)


def describe_recall(result: Recall, *, explain: bool = False) -> str:
    blocks = []
    for hit in result.hits:
        reason = (
            f"词法排名 {hit.lexical_rank}" if hit.lexical_rank else " → ".join(hit.path)
        )
        if hit.probability is not None:
            reason += f" · PPR {hit.probability:.4f}"
        if hit.signals and explain:
            reason += f"\n{_ratings(hit.memory, hit.signals)}\n基础分 {hit.base_score:.5f} × {hit.signals.multiplier:.3f} = {hit.score:.5f}"
        elif hit.signals:
            reason += hit.signals.warning
        blocks.append(f"{describe(hit.memory, at=result.at)}\n{reason}")
    if result.fallback and result.fallback != "no_edges":
        blocks.append(f"已使用词法检索，原因为 {result.fallback}")
    return "\n\n".join(blocks) or "没有匹配的记忆"
