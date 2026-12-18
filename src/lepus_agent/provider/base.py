from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Literal, Protocol

from lepus_agent.tools.base import ToolCall, ToolDefinition, ToolResult


@dataclass(frozen=True)
class TextMessage:
    role: Literal["system", "user"]
    content: str


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class AssistantMessage:
    content: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    # Some providers require this field when replaying an assistant message.
    reasoning_content: str | None = field(default=None, repr=False)
    usage: TokenUsage | None = field(default=None, repr=False, compare=False)


type Message = TextMessage | AssistantMessage | ToolResult


def replay_fields(message: Message) -> dict:
    """Keep request accounting separate from conversation and replay data."""
    data = asdict(message)
    data.pop("usage", None)
    return data


class ProviderError(Exception):
    """A model request failed or returned an unusable response."""


class ProviderTimeout(ProviderError):
    """The provider timed out before a response was available."""


class ModelProvider(Protocol):
    async def complete(
        self, messages: Sequence[Message], *, tools: Sequence[ToolDefinition] = ()
    ) -> AssistantMessage:
        """Request one assistant message for the supplied conversation."""
        ...
