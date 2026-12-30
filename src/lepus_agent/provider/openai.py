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
    TransientProviderError,
    economy_request,
    response_schema,
)
from lepus_agent.provider.chat_stream import TOOL_MARKERS, receive
from lepus_agent.provider.streaming import current_stream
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
    return AssistantMessage(content, calls, reasoning, usage=_decode_usage(response))


def _decode_usage(response: ChatCompletion) -> TokenUsage | None:
    usage = getattr(response, "usage", None)
    prompt = getattr(usage, "prompt_tokens", None)
    output = getattr(usage, "completion_tokens", None)
    cached = getattr(
        getattr(usage, "prompt_tokens_details", None), "cached_tokens", None
    )
    total = getattr(usage, "total_tokens", None)
    if type(prompt) is int and prompt >= 0:
        hit = getattr(usage, "prompt_cache_hit_tokens", None)
        miss = getattr(usage, "prompt_cache_miss_tokens", None)
        if type(hit) is int and 0 <= hit <= prompt:
            cached = hit
        elif type(cached) is not int or not 0 <= cached <= prompt:
            cached = (
                prompt - miss if type(miss) is int and 0 <= miss <= prompt else None
            )
    return (
        TokenUsage(
            prompt,
            output,
            cached if type(cached) is int and cached >= 0 else None,
            total if type(total) is int and total >= 0 else None,
        )
        if all(type(count) is int and count >= 0 for count in (prompt, output))
        else None
    )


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
        self.model = model
        self._output_limit = (
            {output_parameter: output_tokens} if output_tokens is not None else {}
        )

    @property
    def request_options(self) -> dict:
        return {
            **self._output_limit,
            "max_retries": getattr(self._client, "max_retries", None),
            "timeout": getattr(self._client, "timeout", None),
        }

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
            options = {}
            if (schema := response_schema.get()) is not None:
                options["response_format"] = (
                    {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "result",
                            "strict": True,
                            "schema": schema,
                        },
                    }
                    if schema
                    else {"type": "json_object"}
                )
            if self.model in {"deepseek-flash", "deepseek-v4-flash"}:
                if economy_request.get():
                    options["extra_body"] = {"thinking": {"type": "disabled"}}
                if (
                    not definitions
                    and messages
                    and isinstance(messages[-1], ToolResult)
                ):
                    options["tool_choice"] = "none"
            request = dict(
                model=self.model,
                messages=[_encode_message(message) for message in messages],
                tools=definitions or omit,
                **options,
                **self._output_limit,
            )
            completions = self._client.chat.completions
            preview = current_stream.get()
            if preview and schema is None:
                response = await receive(
                    completions,
                    request,
                    preview,
                    after_tool=bool(messages and isinstance(messages[-1], ToolResult)),
                )
            else:
                response = await completions.create(**request)
        except APITimeoutError as exc:
            raise ProviderTimeout("模型请求超时") from exc
        except APIConnectionError as exc:
            raise TransientProviderError(
                "无法连接模型服务，请检查 LEPUS_BASE_URL 和网络"
            ) from exc
        except APIStatusError as exc:
            error = (
                TransientProviderError
                if exc.status_code in {408, 429, 500, 502, 503, 504}
                else ProviderError
            )
            raise error(f"模型服务返回 HTTP {exc.status_code}") from exc
        except APIError as exc:
            raise ProviderError("模型服务响应异常") from exc

        try:
            reply = _decode_response(response)
        except ProviderError as exc:
            exc.usage = _decode_usage(response)
            raise
        # Some compatible gateways put an unparsed call in the text channel
        # after a tool result. Never execute or commit it as a user answer.
        if (
            messages
            and isinstance(messages[-1], ToolResult)
            and reply.content
            and reply.content.lstrip().startswith(TOOL_MARKERS)
        ):
            error = ProviderError("模型返回了未解析的工具标记，无法作为回答")
            error.usage = reply.usage
            raise error
        return reply


@asynccontextmanager
async def openai_provider(settings: Settings) -> AsyncIterator[ModelProvider]:
    if settings.chatgpt_client is not None:
        from .chatgpt.responses import plan_provider

        async with plan_provider(
            settings.home,
            settings.chatgpt_client,
            settings.model,
            background=settings.background_request,
        ) as provider:
            yield provider
        return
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
