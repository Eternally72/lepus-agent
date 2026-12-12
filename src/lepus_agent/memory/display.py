from datetime import UTC, datetime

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


def describe(item: Memory, *, show_signal: bool = False) -> str:
    scope = "global" if not item.workspace else "project"
    parts = [
        f"{item.id} v{item.version} · {scope} · {item.kind} · {item.status()}",
        f"有效期 [{_date(item.valid_from)}, {_date(item.valid_until)})",
    ]
    if item.occurred_at is not None:
        parts.append(f"发生于 {_date(item.occurred_at)}")
    if item.domain:
        parts.append(f"领域 {item.domain}")
    if show_signal and item.signal and not item.declared:
        parts.append(f"画像线索 {item.signal}")
    parts.append(item.content)
    return "\n".join(parts)


def describe_recall(result: Recall) -> str:
    blocks = []
    for hit in result.hits:
        reason = (
            f"词法排名 {hit.lexical_rank}" if hit.lexical_rank else " → ".join(hit.path)
        )
        if hit.probability is not None:
            reason += f" · PPR {hit.probability:.4f}"
        blocks.append(f"{describe(hit.memory)}\n{reason}")
    if result.fallback and result.fallback != "no_edges":
        blocks.append(f"已使用词法检索，原因为 {result.fallback}")
    return "\n\n".join(blocks) or "没有匹配的记忆"
