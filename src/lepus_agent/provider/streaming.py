"""Ephemeral foreground output, separate from persisted run and trace events."""

from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True, slots=True)
class StreamDelta:
    """A public text fragment. Only the committed answer is authoritative."""

    step: int
    kind: Literal["text", "summary"]
    text: str = field(repr=False)


type StreamSink = Callable[[StreamDelta], None]


@dataclass(frozen=True, slots=True)
class RequestStream:
    step: int
    sink: StreamSink

    def emit(self, kind: Literal["text", "summary"], text: str) -> None:
        if isinstance(text, str) and text:
            # Presentation must not affect tool execution or settlement. Never
            # log a renderer exception, which may contain the fragment itself.
            with suppress(Exception):
                self.sink(StreamDelta(self.step, kind, text))


# Scope to a single dispatch, so decorators and existing non-streaming providers
# keep the complete() contract. Never extend this across tools or learning.
current_stream: ContextVar[RequestStream | None] = ContextVar(
    "lepus_stream", default=None
)
