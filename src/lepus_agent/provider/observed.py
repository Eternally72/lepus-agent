"""Measure logical model calls without retaining messages, arguments or responses."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from lepus_agent.tools.base import ToolDefinition
from lepus_agent.tracing import Trace

from .base import (
    AssistantMessage,
    Message,
    ModelProvider,
    ProviderError,
    ProviderTimeout,
    TokenUsage,
    economy_request,
)


@dataclass
class _ObservedProvider:
    provider: ModelProvider
    trace: Trace
    purpose: str

    async def complete(
        self, messages: Sequence[Message], *, tools: Sequence[ToolDefinition] = ()
    ) -> AssistantMessage:
        self.trace.requests += 1
        with self.trace.span(
            "model.request",
            purpose=self.purpose,
            request=self.trace.requests,
            economy=economy_request.get(),
            tools=len(tools),
            usage_reported=False,
            input_tokens=None,
            output_tokens=None,
            total_tokens=None,
            cached_tokens=None,
        ) as info:
            try:
                model = getattr(self.provider, "model", None)
                params = getattr(self.provider, "request_options", None)
            except Exception:  # noqa: BLE001 - optional metadata cannot block a request
                model = params = None
            info["model"] = model if type(model) is str else None
            if type(params) is dict:
                info["parameters"] = {
                    k: v
                    for k, v in params.items()
                    if k
                    in ("timeout", "max_retries", "max_tokens", "max_completion_tokens")
                    and type(v) in (int, float)
                }
            try:
                reply = await self.provider.complete(messages, tools=tools)
            except (ProviderError, TimeoutError) as exc:
                if isinstance(exc, (ProviderTimeout, TimeoutError)):
                    info["timeout"] = True
                if isinstance(exc, ProviderError):
                    self._report(info, exc.usage)
                raise
            self._report(info, reply.usage)
            info["tool_calls"] = len(reply.tool_calls)
            return reply

    def _report(self, info: dict, usage: TokenUsage | None) -> None:
        if usage is None:
            return
        self.trace.reported += 1
        info.update(
            usage_reported=True,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens
            if usage.total_tokens is not None
            else usage.input_tokens + usage.output_tokens,
            cached_tokens=usage.cached_tokens,
        )


type Reserve = Callable[
    [Sequence[Message], Sequence[ToolDefinition]], Callable[[TokenUsage], None]
]


@dataclass
class LimitedProvider:
    provider: ModelProvider
    reserve: Reserve

    async def complete(
        self, messages: Sequence[Message], *, tools: Sequence[ToolDefinition] = ()
    ) -> AssistantMessage:
        return await dispatch(self, messages, tools=tools)


async def dispatch(
    provider: ModelProvider,
    messages: Sequence[Message],
    *,
    tools: Sequence[ToolDefinition],
    on_start: Callable[[], None] | None = None,
) -> AssistantMessage:
    """Publish the start only once the request has a reservation."""
    settle = None
    if isinstance(provider, LimitedProvider):
        settle = provider.reserve(messages, tools)
        provider = provider.provider
    if on_start:
        try:
            on_start()
        except BaseException:
            if settle:
                settle(TokenUsage(0, 0))  # Revoked before any request was sent.
            raise
    try:
        reply = await provider.complete(messages, tools=tools)
    except ProviderError as exc:
        if settle and exc.usage is not None:
            settle(exc.usage)
        raise
    if settle and reply.usage is not None:
        settle(reply.usage)
    return reply


def observed(provider: ModelProvider, trace: Trace, purpose: str) -> ModelProvider:
    if isinstance(provider, LimitedProvider):
        # A local refusal must not appear as a dispatched model request.
        return replace(provider, provider=observed(provider.provider, trace, purpose))
    return _ObservedProvider(provider, trace, purpose) if trace else provider
