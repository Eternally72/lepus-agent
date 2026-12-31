"""Project persisted and in-process tool events using identical rules."""

from dataclasses import dataclass, replace

from lepus_agent.events import RunEvent, RunEvents

from .verification import Verification, verify


@dataclass(frozen=True)
class Checkpoint:
    kind: str
    step: int | None
    timestamp: float
    loop_period: int = 0
    rejected_before_start: bool = False
    unmet: bool = False


@dataclass(frozen=True)
class ToolReceipt:
    event_id: int
    step: int
    tool: str
    effect: str
    outcome: str
    change: str | None = None
    needs_confirmation: bool = False
    approved: bool = False


class Evidence:
    def __init__(self):
        self.checkpoints: list[Checkpoint] = []
        self.receipts: dict[tuple[int, str], ToolReceipt] = {}
        self._requests: set[tuple[int, str]] = set()

    def observe(self, events: RunEvents) -> RunEvents:
        """Track approvals and outcomes, forwarding executor events unchanged."""

        def record(event: RunEvent) -> None:
            self.add(
                0,
                event.kind,
                event.step,
                event.timestamp,
                event.tool_name,
                event.tool_call_id,
                event.detail,
            )
            if events.sink is not None:
                events.sink(event)

        return RunEvents(events.session_id, events.turn_id, record)

    def verification(self) -> Verification:
        return verify(tuple(self.checkpoints), tuple(self.receipts.values()))

    def can_preview_answer(self) -> bool:
        """Hold back claims about writes and unresolved or failed attempts."""
        return self.verification().status in {"none", "executed"} and all(
            r.effect in {"read", "network"} for r in self.receipts.values()
        )

    def approved(self, step: int, call_id: str) -> bool:
        receipt = self.receipts.get((step, call_id))
        return receipt is not None and receipt.approved

    def add(
        self,
        event_id: int,
        kind: str,
        step: int | None,
        when: float,
        name: str | None,
        call_id: str | None,
        detail: str | None,
        change: str | None = None,
    ) -> None:
        receipts = self.receipts
        period = (
            {"repeat": 1, "alternating": 2}.get(detail, 0)
            if kind == "task.loop_detected"
            else 0
        )
        # Preflight failures have no receipt. For started tools use the latest
        # outcome, which may supersede a timeout after manual verification.
        rejected = (
            kind in {"tool.denied", "tool.failed"} and (step, call_id) not in receipts
        )
        self.checkpoints.append(
            Checkpoint(
                kind,
                step,
                when,
                period,
                rejected,
                kind == "turn.completed" and detail == "unmet",
            )
        )
        # A model may reuse call IDs in later steps. Never disclose the ID or
        # unregistered tool names, arguments, exception text or tool responses.
        if step is None or call_id is None or name is None:
            return
        key = (step, call_id)
        if kind == "tool.approval_requested":
            self._requests.add(key)
        elif kind == "tool.started":
            receipts[key] = ToolReceipt(
                event_id,
                step,
                name,
                detail or "unknown",
                "unknown",
                change,
                detail != "read",
                key in self._requests,
            )
        elif key in receipts and kind in {"task.confirmed", "task.skipped"}:
            receipts[key] = replace(
                receipts[key],
                outcome=kind.removeprefix("task."),
                needs_confirmation=False,
            )
        elif key in receipts and kind in {
            "tool.succeeded",
            "tool.cancelled",
            "tool.failed",
            "tool.denied",
        }:
            ambiguous = kind == "tool.cancelled" or (
                kind == "tool.failed" and detail in {"timeout", "execution_error"}
            )
            receipts[key] = replace(
                receipts[key],
                outcome=kind.removeprefix("tool."),
                needs_confirmation=ambiguous and receipts[key].effect != "read",
            )
