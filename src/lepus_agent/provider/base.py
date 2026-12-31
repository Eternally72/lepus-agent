from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Literal, Protocol

from lepus_agent.tools.base import ToolCall, ToolDefinition, ToolResult

# Task-local so adapters can honor this optional hint through provider
# decorators without changing the complete() protocol of existing integrations.
# None selects plain text, an empty mapping requests JSON, a schema constrains JSON.
response_schema: ContextVar[dict | None] = ContextVar(
    "lepus_response_schema", default=None
)
economy_request = ContextVar("lepus_economy_request", default=False)


@dataclass(frozen=True)
class TextMessage:
    role: Literal["system", "user"]
    content: str


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int
    cached_tokens: int | None = None
    total_tokens: int | None = None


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

    # A rejected reply may still carry billable usage. Never attach its text.
    usage: TokenUsage | None = None


class SubscriptionLimitExceeded(ProviderError):
    """Plan or app allowance exhausted. Pause dispatch until the user resumes."""


class TransientProviderError(ProviderError):
    """A temporary transport or service failure eligible for bounded retries."""


class ProviderTimeout(TransientProviderError):
    """The provider timed out before a response was available."""


class ModelProvider(Protocol):
    async def complete(
        self, messages: Sequence[Message], *, tools: Sequence[ToolDefinition] = ()
    ) -> AssistantMessage:
        """Request one assistant message for the supplied conversation."""
        ...
