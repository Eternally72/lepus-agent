"""Compare complete tool observations within one turn. No durable fingerprints."""

import json
from collections import deque
from collections.abc import Sequence

from .base import ToolCall, ToolResult


def arguments_key(call: ToolCall) -> str | None:
    """Compare JSON structurally without treating reordered arrays as equivalent."""
    try:
        return json.dumps(
            json.loads(call.arguments), sort_keys=True, separators=(",", ":")
        )
    except ValueError, TypeError, RecursionError:
        return None


class Progress:
    def __init__(self):
        self.recent = deque(maxlen=4)

    def observe(
        self,
        calls: Sequence[ToolCall],
        results: Sequence[ToolResult],
        *,
        approved: bool,
    ) -> int:
        if approved:
            # Manual approval breaks an unattended cycle. A denial doesn't.
            self.recent.clear()
            return 0
        batch = tuple(
            (call.name, arguments_key(call) or call.arguments, result.content)
            for call, result in zip(calls, results, strict=True)
        )
        recent = self.recent
        recent.append(batch)
        if len(recent) >= 2 and batch == recent[-2]:
            return 1
        if len(recent) == 4 and recent[0] == recent[2] and recent[1] == recent[3]:
            return 2
        return 0
