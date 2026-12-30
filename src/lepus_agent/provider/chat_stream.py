"""Assemble OpenAI-compatible Chat Completions before dispatching any tool."""

import httpx2
from openai import APIStatusError, AsyncStream
from openai.lib.streaming.chat import ChatCompletionStreamState
from openai.types.chat import ChatCompletion, ChatCompletionChunk

from .base import ProviderError, TransientProviderError
from .streaming import RequestStream

TOOL_MARKERS = ("<｜｜DSML｜｜", "<｜DSML｜", "<||DSML||")


async def receive(
    completions, request: dict, preview: RequestStream, *, after_tool: bool
) -> ChatCompletion:
    try:
        stream = await completions.create(
            **request, stream=True, stream_options={"include_usage": True}
        )
    except APIStatusError as exc:
        # Fall back only on an explicit parameter rejection, before any output.
        if exc.status_code not in (400, 422) or exc.param not in (
            "stream",
            "stream_options",
            "stream_options.include_usage",
        ):
            raise
        if exc.param == "stream":
            return await completions.create(**request)
        stream = await completions.create(**request, stream=True)
    if isinstance(stream, ChatCompletion):
        return stream
    try:
        async with stream:
            # A few compatible gateways accept stream=True but send one JSON
            # object. Consume that response without issuing a second request.
            if (
                stream.response.headers.get("content-type", "")
                .lower()
                .startswith("application/json")
            ):
                return ChatCompletion.model_validate_json(await stream.response.aread())
            return await _assemble(stream, preview, after_tool)
    except httpx2.HTTPError:
        raise TransientProviderError("模型连接中断") from None
    except ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError:
        raise ProviderError("模型流式响应格式无效") from None


async def _assemble(
    stream: AsyncStream[ChatCompletionChunk], preview: RequestStream, after_tool: bool
) -> ChatCompletion:
    state = ChatCompletionStreamState()
    finished = False
    prefix = ""
    call_count = 0
    async for chunk in stream:
        if not chunk.choices:
            if chunk.usage is not None and finished:
                state.handle_chunk(chunk)
            continue
        if finished or len(chunk.choices) != 1 or chunk.choices[0].index != 0:
            raise ProviderError("模型流式回复顺序异常")
        choice = chunk.choices[0]
        delta = choice.delta
        if choice.finish_reason not in (
            None,
            "stop",
            "tool_calls",
            "length",
            "content_filter",
        ):
            raise ProviderError("模型流式回复结束状态无效")
        if delta.function_call is not None:
            raise ProviderError("不支持旧版 function_call 片段，请使用 tool_calls")
        for part in delta.tool_calls or ():
            if type(part.index) is not int or not 0 <= part.index <= call_count:
                raise ProviderError("模型工具片段序号无效")
            if part.index == call_count:
                call_count += 1
        state.handle_chunk(chunk)
        finished = choice.finish_reason is not None
        # Reasoning content may be required for replay by the endpoint. It is
        # never a presentation channel, nor are partial tool calls.
        text = delta.content or delta.refusal
        if text:
            if after_tool:
                prefix += text
                candidate = prefix.lstrip()
                if candidate.startswith(TOOL_MARKERS) or any(
                    p.startswith(candidate) for p in TOOL_MARKERS
                ):
                    continue
                text, prefix, after_tool = prefix, "", False
            preview.emit("text", text)
    if not finished:
        raise ProviderError("模型流式回复中断，未收到结束标记")
    return state.current_completion_snapshot
