"""Stateless Responses API transport for Sign in with ChatGPT."""

import os
from collections import deque
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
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
from lepus_agent.tools.base import ToolCall, ToolDefinition, ToolResult

from .callback import RESOURCE
from .errors import plan_error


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
    def __init__(self, client: AsyncOpenAI, model: str):
        self.client = client
        self.model = model
        # Keep encrypted reasoning and message phases inside this provider.
        # Never serialize them to chat history, other providers, or the task log.
        self._replay = deque(maxlen=16)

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
        options = {}
        if (schema := response_schema.get()) is not None:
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
        async with await self.client.responses.create(
            model=self.model,
            input=list(_input(messages, self._replay)),
            stream=True,
            store=False,
            tools=[_tools(tools)] if tools else [],
            **options,
        ) as stream:
            async for event in stream:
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
                    return self._completed(event.response)
        raise ProviderError("ChatGPT 回复中断")

    def _completed(self, response):
        try:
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
                if item.type != "reasoning" or item.encrypted_content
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

    # Never inherit another provider's URL, proxy, project, headers or credentials.
    async with (
        httpx2.AsyncClient(trust_env=False, follow_redirects=False) as http,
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
