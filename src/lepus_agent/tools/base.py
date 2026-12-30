from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal


class Permission(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class Preview(str):
    """A bounded model result with the authorized text available to the local recorder."""

    def __new__(cls, visible: str, original: str):
        value = super().__new__(cls, visible)
        value.original = original
        return value

    def __deepcopy__(self, memo):
        return str(self)


class ToolDeclined(Exception):
    """A user rejected a proposed change after the tool's initial inspection."""


class ToolExecutionError(Exception):
    """A bounded failure report intended for the model, never for diagnostics."""


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, object]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # Raw JSON supplied by the model.


@dataclass(frozen=True)
class ApprovalCall(ToolCall):
    """Local display metadata. The original call stays in history and replay."""

    target: str


@dataclass(frozen=True)
class ToolResult:
    tool_call_id: str
    content: str


type ToolResultSink = Callable[[int, ToolCall, ToolResult], None]


@dataclass(frozen=True)
class Tool:
    definition: ToolDefinition
    handler: Callable[..., str | Awaitable[str]]
    permission: Permission = Permission.ASK
    include_call_id: bool = False
    standalone: bool = False
    # A result can be summarized without offering another tool on the last step.
    final_answer_on_limit: bool = False
    # New capabilities require review after interruption until classified.
    effect: Literal[
        "read", "write", "network", "sandbox", "model", "desktop", "unknown"
    ] = "unknown"
    approval_target: str | Callable[[ToolCall], str] | None = None

    def for_approval(self, call: ToolCall) -> ToolCall:
        if self.approval_target is None:
            return call
        target = self.approval_target
        return ApprovalCall(
            call.id,
            call.name,
            call.arguments,
            target(call) if callable(target) else target,
        )
