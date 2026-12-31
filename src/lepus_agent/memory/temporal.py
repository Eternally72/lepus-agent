"""Display times from explicitly managed records."""

from datetime import date


def time_label(kind: str, occurred_at: float | None, stated_at: float | None) -> str:
    """The resolved calendar day is absolute, even if the quote says 'yesterday'."""
    dates = []
    if occurred_at is not None:
        label = "计划于" if kind == "plan" else "发生于"
        dates.append(f"{label} {date.fromtimestamp(occurred_at)}")
    if stated_at is not None:
        dates.append(f"发言于 {date.fromtimestamp(stated_at)}")
    return " · ".join(dates)
