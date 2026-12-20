"""Measure logical model calls without retaining messages, arguments or responses."""

from collections.abc import Sequence
from dataclasses import dataclass

from lepus_agent.tools.base import ToolDefinition
from lepus_agent.tracing import Trace

from .base import (
    AssistantMessage,
    Message,
    ModelProvider,
    ProviderTimeout,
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
            except ProviderTimeout, TimeoutError:
                info["timeout"] = True
                raise
            if (usage := reply.usage) is not None:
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
            info["tool_calls"] = len(reply.tool_calls)
            return reply


def observed(provider: ModelProvider, trace: Trace, purpose: str) -> ModelProvider:
    return _ObservedProvider(provider, trace, purpose) if trace else provider
