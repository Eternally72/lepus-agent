from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import cast

from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    omit,
)
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallUnion,
    ChatCompletionToolParam,
)

from lepus_agent.config import Settings
from lepus_agent.provider.base import (
    AssistantMessage,
    Message,
    ModelProvider,
    ProviderError,
    ProviderTimeout,
    TextMessage,
    TokenUsage,
)
from lepus_agent.tools.base import ToolCall, ToolDefinition, ToolResult


def _encode_message(message: Message) -> ChatCompletionMessageParam:
    if isinstance(message, TextMessage):
        if message.role == "system":
            return {"role": "system", "content": message.content}
        return {"role": "user", "content": message.content}
    if isinstance(message, ToolResult):
        return {
            "role": "tool",
            "tool_call_id": message.tool_call_id,
            "content": message.content,
        }

    payload: dict[str, object] = {"role": "assistant", "content": message.content}
    if message.tool_calls:
        payload["tool_calls"] = [
            {
                "type": "function",
                "id": call.id,
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in message.tool_calls
        ]
    if message.reasoning_content is not None:
        payload["reasoning_content"] = message.reasoning_content
    # OpenAI-compatible services can extend the SDK's assistant message shape.
    return cast(ChatCompletionMessageParam, payload)


def _decode_call(call: ChatCompletionMessageToolCallUnion) -> ToolCall:
    if getattr(call, "type", None) != "function":
        raise ProviderError("目前仅支持 function 工具调用")
    function = getattr(call, "function", None)
    name = getattr(function, "name", None)
    arguments = getattr(function, "arguments", None)
    call_id = getattr(call, "id", None)
    if not isinstance(name, str) or not name.strip() or not isinstance(arguments, str):
        raise ProviderError("模型返回的工具名称或参数格式无效")
    if not isinstance(call_id, str) or not call_id.strip():
        raise ProviderError("模型返回的工具调用缺少调用 ID")
    return ToolCall(call_id, name, arguments)


def _decode_response(response: ChatCompletion) -> AssistantMessage:
    # Compatible endpoints can return plain text or partially populated SDK models.
    choices = getattr(response, "choices", None)
    if not isinstance(choices, list) or not choices:
        raise ProviderError("模型服务未返回有效的 choices")
    choice = choices[0]
    reason = getattr(choice, "finish_reason", None)
    if reason in ("length", "content_filter"):
        raise ProviderError(f"模型回复中断（{reason}）")
    message = getattr(choice, "message", None)
    if message is None:
        raise ProviderError("模型回复缺少 message")

    raw_calls = getattr(message, "tool_calls", None)
    if raw_calls is not None and not isinstance(raw_calls, list):
        raise ProviderError("模型返回了无效的工具调用列表")
    calls = tuple(_decode_call(call) for call in raw_calls or ())
    if reason == "tool_calls" and not calls:
        raise ProviderError("模型请求使用工具但未返回调用列表")
    content = getattr(message, "content", None) or getattr(message, "refusal", None)
    if content is not None and not isinstance(content, str):
        raise ProviderError("模型返回了无效的文本格式")
    if not content and not calls:
        raise ProviderError("模型回复缺少文本或工具调用")
    reasoning = getattr(message, "reasoning_content", None)
    if reasoning is not None and not isinstance(reasoning, str):
        raise ProviderError("模型返回了无效的 reasoning_content")
    usage = getattr(response, "usage", None)
    prompt = getattr(usage, "prompt_tokens", None)
    output = getattr(usage, "completion_tokens", None)
    counts = (
        TokenUsage(prompt, output)
        if all(type(count) is int and count >= 0 for count in (prompt, output))
        else None
    )
    return AssistantMessage(content, calls, reasoning, usage=counts)


class OpenAIProvider:
    def __init__(
        self,
        client: AsyncOpenAI,
        model: str,
        *,
        output_tokens: int | None = None,
        output_parameter: str = "max_completion_tokens",
    ):
        self._client = client
        self._model = model
        self._output_limit = (
            {output_parameter: output_tokens} if output_tokens is not None else {}
        )

    async def complete(
        self, messages: Sequence[Message], *, tools: Sequence[ToolDefinition] = ()
    ) -> AssistantMessage:
        definitions: list[ChatCompletionToolParam] = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in tools
        ]
        try:
            response = await self._client.chat.completions.create(
                model=self._model,
                messages=[_encode_message(message) for message in messages],
                tools=definitions or omit,
                **self._output_limit,
            )
        except APITimeoutError as exc:
            raise ProviderTimeout("模型请求超时") from exc
        except APIConnectionError as exc:
            raise ProviderError(
                "无法连接模型服务，请检查 LEPUS_BASE_URL 和网络"
            ) from exc
        except APIStatusError as exc:
            raise ProviderError(f"模型服务返回 HTTP {exc.status_code}") from exc
        except APIError as exc:
            raise ProviderError("模型服务响应异常") from exc

        return _decode_response(response)


@asynccontextmanager
async def openai_provider(settings: Settings) -> AsyncIterator[ModelProvider]:
    async with AsyncOpenAI(
        api_key=settings.api_key,
        base_url=settings.base_url,
        timeout=30.0,
        max_retries=0,
    ) as client:
        yield OpenAIProvider(
            client,
            settings.model,
            output_tokens=settings.budget.output,
            output_parameter=settings.output_parameter,
        )
