"""Stateless Responses API transport for Sign in with ChatGPT."""

import os
from collections import deque
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
)

from lepus_agent.provider.base import (
    AssistantMessage,
    Message,
    ProviderError,
    ProviderTimeout,
    TextMessage,
    TokenUsage,
    TransientProviderError,
    response_schema,
)
from lepus_agent.provider.streaming import current_stream
from lepus_agent.tools.base import ToolCall, ToolDefinition, ToolResult

from . import transport
from .callback import RESOURCE
from .errors import plan_error
from .search import search_results


def _usage(response) -> TokenUsage | None:
    usage = response.usage
    if usage is None:
        return None

    def count(n):
        return n if type(n) is int and n >= 0 else None

    inputs, outputs = count(usage.input_tokens), count(usage.output_tokens)
    if inputs is None or outputs is None:
        return None
    return TokenUsage(
        inputs,
        outputs,
        count(getattr(usage.input_tokens_details, "cached_tokens", None)),
        count(usage.total_tokens),
    )


def _input(messages, replay):
    start = max(
        (
            i
            for i, m in enumerate(messages)
            if isinstance(m, TextMessage) and m.role == "user"
        ),
        default=0,
    )
    for i, message in enumerate(messages):
        if isinstance(message, TextMessage):
            role = "developer" if message.role == "system" else "user"
            yield {"role": role, "content": message.content}
        elif isinstance(message, ToolResult):
            yield {
                "type": "function_call_output",
                "call_id": message.tool_call_id,
                "output": message.content,
            }
        elif i >= start and (
            items := next((v for reply, v in replay if reply is message), None)
        ):
            yield from items
        else:
            if message.content:
                yield {"role": "assistant", "content": message.content}
            for call in message.tool_calls:
                yield {
                    "type": "function_call",
                    "namespace": "lepus",
                    "name": call.name,
                    "arguments": call.arguments,
                    "call_id": call.id,
                }


def _tools(tools):
    return {
        "type": "namespace",
        "name": "lepus",
        "description": "Tools executed locally by Lepus.",
        "tools": [
            {
                "type": "function",
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
                "strict": False,
            }
            for tool in tools
        ],
    }


def _summary(response) -> str:
    return "\n".join(
        section.text
        for item in response.output
        if item.type == "reasoning"
        for section in (getattr(item, "summary", None) or ())
        if getattr(section, "type", None) == "summary_text"
        and isinstance(getattr(section, "text", None), str)
    )


def _reply(response):
    if response.status != "completed" or not isinstance(response.output, list):
        raise ProviderError("ChatGPT 回复状态异常")
    calls, text = [], []
    for item in response.output:
        if getattr(item, "status", None) not in ("completed", None):
            raise ProviderError("ChatGPT 回复不完整")
        if item.type == "message":
            for part in item.content:
                if part.type == "output_text":
                    text.append(part.text)
                elif part.type == "refusal":
                    text.append(part.refusal)
                else:
                    raise ProviderError("ChatGPT 消息类型无效")
        elif item.type == "function_call":
            if item.namespace != "lepus" or not all(
                isinstance(x, str) and x.strip()
                for x in (item.call_id, item.name, item.arguments)
            ):
                raise ProviderError("ChatGPT 工具请求无效")
            calls.append(ToolCall(item.call_id, item.name, item.arguments))
        elif item.type != "reasoning":
            raise ProviderError("ChatGPT 返回了不支持的操作")
    content = "".join(text)
    if not calls and not content.strip():
        raise ProviderError("ChatGPT 回复缺少文字或工具请求")
    return AssistantMessage(content or None, tuple(calls), usage=_usage(response))


class ChatGPTProvider:
    def __init__(
        self,
        client: AsyncOpenAI,
        model: str,
        *,
        search_only: bool = False,
        effort: str | None = None,
    ):
        self.client = client
        self.model = model
        self._search_only = search_only
        self._effort = effort
        # Keep encrypted reasoning and message phases inside this provider.
        # Never serialize them to chat history, other providers, or the task log.
        self._replay = deque(maxlen=16)

    def web_search_provider(self) -> ChatGPTProvider:
        return ChatGPTProvider(self.client, self.model, search_only=True)

    def for_memory_evaluation(self, model: str, effort: str) -> ChatGPTProvider:
        return ChatGPTProvider(self.client, model, effort=effort)

    async def complete(
        self, messages: Sequence[Message], *, tools: Sequence[ToolDefinition] = ()
    ) -> AssistantMessage:
        try:
            return await self._stream(messages, tools)
        except APITimeoutError:
            raise ProviderTimeout("ChatGPT 请求超时") from None
        except APIConnectionError:
            raise TransientProviderError("无法连接 ChatGPT 服务") from None
        except APIStatusError as exc:
            raise plan_error(exc.code, exc.status_code) from None
        except APIError as exc:
            raise plan_error(exc.code) from None
        except ValueError, AttributeError, TypeError:
            raise ProviderError("ChatGPT 响应格式无效") from None

    async def _stream(self, messages, tools):
        preview = current_stream.get()
        options = {
            "model": self.model,
            "input": list(_input(messages, self._replay)),
            "stream": True,
            "store": False,
            "tools": [_tools(tools)] if tools else [],
        }
        if self._search_only:
            if (
                tools
                or len(messages) != 2
                or [m.role for m in messages] != ["system", "user"]
            ):
                raise ProviderError("联网搜索只接受独立查询")
            preview = None
            options.update(
                tools=[{"type": "web_search"}],
                tool_choice="required",
                include=["web_search_call.action.sources"],
            )
        elif (schema := response_schema.get()) is not None:
            preview = None
            options["text"] = {
                "format": (
                    {
                        "type": "json_schema",
                        "name": "result",
                        "strict": True,
                        "schema": schema,
                    }
                    if schema
                    else {"type": "json_object"}
                )
            }
        if self._effort is not None:
            # A rejected effort must fail the trial, never retry at the default.
            preview = None
            options["reasoning"] = {"effort": self._effort}
        elif preview:
            options["reasoning"] = {"summary": "auto"}
        try:
            response = await self.client.responses.create(**options)
        except APIStatusError as exc:
            # Some models reject the optional summary before a stream starts.
            if (
                not preview
                or exc.status_code not in {400, 422}
                or exc.param not in ("reasoning", "reasoning.summary")
            ):
                raise
            del options["reasoning"]
            response = await self.client.responses.create(**options)
        summary_part = None
        done = {}
        async with response as stream:
            async for event in stream:
                if preview:
                    # Allow only public text channels. Never expose raw reasoning,
                    # encrypted replay, or partial function arguments.
                    if event.type in (
                        "response.output_text.delta",
                        "response.refusal.delta",
                    ):
                        preview.emit("text", event.delta)
                    elif event.type == "response.reasoning_summary_text.delta":
                        part = (
                            getattr(event, "item_id", None),
                            getattr(event, "summary_index", 0),
                        )
                        if summary_part is not None and part != summary_part:
                            preview.emit("summary", "\n")
                        summary_part = part
                        preview.emit("summary", event.delta)
                if event.type == "response.output_item.done":
                    index = event.output_index
                    if type(index) is not int or index < 0 or index in done:
                        raise ProviderError("ChatGPT 回复条目编号无效")
                    done[index] = event.item
                if event.type == "error":
                    raise plan_error(event.code)
                if event.type in ("response.failed", "response.incomplete"):
                    error = (
                        plan_error(getattr(event.response.error, "code", None))
                        if event.type == "response.failed"
                        else ProviderError("ChatGPT 回复不完整")
                    )
                    error.usage = _usage(event.response)
                    raise error
                if event.type == "response.completed":
                    # Some plan streams deliver all items separately and report
                    # just status and usage at completion. Never commit a partial stream.
                    if (
                        event.response.output == []
                        and done
                        and max(done) == len(done) - 1
                    ):
                        event.response.output = [done[i] for i in range(len(done))]
                    reply = self._completed(event.response)
                    if preview and summary_part is None:
                        # Some gateways bundle the public summary into the
                        # completed item instead of sending delta events.
                        preview.emit("summary", _summary(event.response))
                    return reply
        raise ProviderError("ChatGPT 回复中断")

    def _completed(self, response):
        try:
            if self._search_only:
                return AssistantMessage(
                    search_results(response), usage=_usage(response)
                )
            reply = _reply(response)
        except ProviderError as exc:
            exc.usage = _usage(response)
            raise
        if reply.tool_calls and any(
            getattr(i, "encrypted_content", None) or getattr(i, "phase", None)
            for i in response.output
        ):
            items = [
                item.model_dump(mode="json", by_alias=True, exclude_none=True)
                for item in response.output
                if item.type != "reasoning" or getattr(item, "encrypted_content", None)
            ]
            self._replay.append((reply, items))
        return reply


@asynccontextmanager
async def plan_provider(home: Path, client_id: str, model: str, *, background: bool):
    from .session import access_token

    if os.environ.get("OPENAI_CUSTOM_HEADERS"):
        raise ProviderError(
            "使用 ChatGPT 套餐前，请先取消 OPENAI_CUSTOM_HEADERS，以免覆盖登录凭据"
        )

    async def bearer():
        try:
            return await access_token(
                home, client_id, model=model, background=background
            )
        except ValueError, OSError:
            raise ProviderError(
                "无法读取 ChatGPT 账户，请检查本地授权文件或重新 /login"
            ) from None

    # Never inherit another provider's URL, project, headers or credentials.
    async with (
        transport.client(RESOURCE, timeout=30) as http,
        AsyncOpenAI(
            api_key=bearer,
            base_url=RESOURCE,
            timeout=30.0,
            max_retries=0,
            http_client=http,
        ) as client,
    ):
        client.organization = client.project = None
        yield ChatGPTProvider(client, model)
