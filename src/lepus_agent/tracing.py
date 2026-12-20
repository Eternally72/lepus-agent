"""Per-invocation diagnostics. A separate opt-in subscriber saves selected metrics."""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from itertools import count
from time import perf_counter_ns
from uuid import uuid4


@dataclass(frozen=True)
class TraceEvent:
    kind: str
    run_id: str
    turn_id: str
    step: int | None
    span_id: int
    parent_id: int | None
    elapsed_ms: float
    status: str
    data: dict[str, object]


type Observer = Callable[[TraceEvent], None]


class Trace:
    """One call tree, owned by one turn or local store. Events arrive on exit."""

    def __init__(self, observer: Observer | None, turn_id: str = ""):
        self.observer = observer
        self.turn_id = turn_id
        self.run_id = uuid4().hex if observer is not None else ""
        self.ids = count(1)
        self.requests = 0
        self.reported = 0
        self.parent: int | None = None
        self.step: int | None = None

    def __bool__(self) -> bool:
        return self.observer is not None

    @contextmanager
    def span(
        self, kind: str, *, step: int | None = None, **data: object
    ) -> Iterator[dict]:
        if self.observer is None:
            yield data
            return
        parent, previous = self.parent, self.step
        self.parent = span_id = next(self.ids)
        if step is not None:
            self.step = step
        start = perf_counter_ns()
        status = "ok"
        try:
            yield data
        except BaseException as exc:
            status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
            data["error_type"] = type(exc).__name__
            raise
        finally:
            elapsed = (perf_counter_ns() - start) / 1e6
            if kind == "agent.total":
                data.update(
                    logical_calls=self.requests,
                    reported_calls=self.reported,
                    usage_coverage=self.reported / self.requests
                    if self.requests
                    else None,
                )
            event = TraceEvent(
                kind,
                self.run_id,
                self.turn_id,
                self.step,
                span_id,
                parent,
                elapsed,
                status,
                data,
            )
            self.parent, self.step = parent, previous
            # Observers are advisory. Never log exception messages or payloads.
            with suppress(Exception, asyncio.CancelledError):
                self.observer(event)


def trace_for(observer: Observer | Trace | None, turn_id: str = "") -> Trace:
    return observer if isinstance(observer, Trace) else Trace(observer, turn_id)
