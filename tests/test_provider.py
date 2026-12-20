import unittest
from unittest.mock import AsyncMock, Mock

from openai import APITimeoutError, AsyncOpenAI, omit
from openai.types.chat import ChatCompletion

from lepus_agent.provider.base import (
    AssistantMessage,
    ProviderError,
    ProviderTimeout,
    TextMessage,
    TokenUsage,
    economy_request,
    replay_fields,
)
from lepus_agent.provider.openai import OpenAIProvider
from lepus_agent.tools import ToolCall, ToolDefinition, ToolResult


def completion(message, finish_reason="stop"):
    return ChatCompletion.model_validate(
        {
            "id": "local-test",
            "object": "chat.completion",
            "created": 0,
            "model": "test-model",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": finish_reason,
                    "message": {"role": "assistant", **message},
                }
            ],
        }
    )


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        client = Mock(spec=AsyncOpenAI)
        self.create = client.chat.completions.create = AsyncMock()
        self.provider = OpenAIProvider(client, "test-model")

    async def test_text_reply(self):
        self.create.return_value = completion({"content": "你好"})
        reply = await self.provider.complete([TextMessage("user", "hello")])
        self.assertEqual(reply, AssistantMessage("你好"))
        self.create.assert_awaited_once_with(
            model="test-model",
            messages=[{"role": "user", "content": "hello"}],
            tools=omit,
        )

    async def test_provider_usage_is_optional_and_never_replayed(self):
        response = completion({"content": "ok"})
        response.usage = Mock(prompt_tokens=11, completion_tokens=4)
        self.create.return_value = response
        reply = await self.provider.complete([TextMessage("user", "hi")])
        self.assertEqual(reply.usage, TokenUsage(11, 4))
        self.assertNotIn("usage", replay_fields(reply))
        response.usage = Mock(
            prompt_tokens=11,
            completion_tokens=4,
            total_tokens=15,
            prompt_tokens_details=Mock(cached_tokens=0),
        )
        reported = await self.provider.complete([reply])
        self.assertEqual(
            reported.usage, TokenUsage(11, 4, cached_tokens=0, total_tokens=15)
        )
        response.usage = Mock(prompt_tokens=10, completion_tokens=None)
        self.assertIsNone((await self.provider.complete([reply])).usage)
        self.assertEqual(
            self.create.await_args.kwargs["messages"],
            [{"role": "assistant", "content": "ok"}],
        )
        response.usage = Mock(prompt_tokens=True, completion_tokens=-1)
        self.assertIsNone((await self.provider.complete([reply])).usage)

    async def test_raw_tool_syntax_as_a_tool_followup_is_not_an_answer(self):
        self.provider.model = "deepseek-flash"
        payload = '\n<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="memory_search">'
        self.create.return_value = completion({"content": payload})
        with self.assertRaisesRegex(ProviderError, "工具标记"):
            await self.provider.complete([ToolResult("a", "一条记录")])
        # Avoid suppressing ordinary text discussing the syntax.
        reply = await self.provider.complete([TextMessage("user", "请给出语法示例")])
        self.assertEqual(reply.content, payload)
        self.create.return_value = completion({"content": "证据不足。"})
        reply = await self.provider.complete([ToolResult("a", "一条记录")])
        self.assertEqual(reply.content, "证据不足。")

    async def test_flash_only_disables_thinking_for_economical_requests(self):
        self.create.return_value = completion({"content": "ok"})
        messages = [TextMessage("user", "test")]
        with economy_request.set(True):
            await self.provider.complete(messages)
            self.assertNotIn("extra_body", self.create.await_args.kwargs)
            self.provider.model = "deepseek-flash"
            await self.provider.complete(messages)
            self.assertEqual(
                self.create.await_args.kwargs["extra_body"],
                {"thinking": {"type": "disabled"}},
            )
        await self.provider.complete(messages)
        self.assertNotIn("extra_body", self.create.await_args.kwargs)

    async def test_flash_tool_choice_only_on_final_tool_followup(self):
        self.create.return_value = completion({"content": "ok"})
        result = ToolResult("a", "一条记录")
        tool = ToolDefinition("echo", "回显文本", {"type": "object"})
        await self.provider.complete([result])
        self.assertNotIn("tool_choice", self.create.await_args.kwargs)
        for model in ("deepseek-flash", "deepseek-v4-flash"):
            self.provider.model = model
            await self.provider.complete([TextMessage("user", "test")])
            self.assertNotIn("tool_choice", self.create.await_args.kwargs)
            await self.provider.complete([result], tools=[tool])
            self.assertNotIn("tool_choice", self.create.await_args.kwargs)
            await self.provider.complete([result])
            self.assertEqual(self.create.await_args.kwargs["tool_choice"], "none")
            self.assertNotIn("extra_body", self.create.await_args.kwargs)

    async def test_native_cache_usage_preserves_zero_and_rejects_out_of_range(self):
        response = completion({"content": "ok"})
        self.create.return_value = response
        for hit, miss, expected in (
            (19, 1, 19),
            (0, 20, 0),
            (None, 13, 7),
            (21, None, None),
            (False, -1, None),
        ):
            response.usage = Mock(
                prompt_tokens=20,
                completion_tokens=2,
                prompt_tokens_details=None,
                prompt_cache_hit_tokens=hit,
                prompt_cache_miss_tokens=miss,
            )
            result = await self.provider.complete([])
            self.assertEqual(result.usage.cached_tokens, expected)

    async def test_tool_call_and_result_can_be_replayed(self):
        function = {"name": "echo", "arguments": '{"text":"hello"}'}
        call = {"id": "call-1", "type": "function", "function": function}
        assistant = {
            "content": None,
            "tool_calls": [call],
            "reasoning_content": "provider-specific context",
        }
        self.create.side_effect = [
            completion(assistant, "tool_calls"),
            completion({"content": "已完成"}),
        ]
        prompt = TextMessage("user", "echo hello")
        tool = ToolDefinition("echo", "回显文本", {"type": "object"})
        reply = await self.provider.complete([prompt], tools=[tool])
        self.assertEqual(
            reply.tool_calls, (ToolCall("call-1", "echo", '{"text":"hello"}'),)
        )
        self.assertEqual(
            self.create.await_args.kwargs["tools"],
            [
                {
                    "type": "function",
                    "function": {
                        "name": "echo",
                        "description": "回显文本",
                        "parameters": {"type": "object"},
                    },
                }
            ],
        )

        result = ToolResult(reply.tool_calls[0].id, "hello")
        answer = await self.provider.complete([prompt, reply, result], tools=[tool])
        self.assertEqual(answer.content, "已完成")
        self.assertEqual(
            self.create.await_args.kwargs["messages"],
            [
                {"role": "user", "content": "echo hello"},
                {"role": "assistant", **assistant},
                {"role": "tool", "tool_call_id": "call-1", "content": "hello"},
            ],
        )

    async def test_timeout_is_reported_as_a_provider_error(self):
        self.create.side_effect = APITimeoutError(request=Mock(headers={}))
        with self.assertRaisesRegex(ProviderTimeout, "超时"):
            await self.provider.complete([TextMessage("user", "hello")])

    async def test_invalid_compatible_responses_are_provider_errors(self):
        for response in [
            "bad gateway",
            Mock(choices=[Mock(finish_reason="stop", message=None)]),
            Mock(
                choices=[Mock(finish_reason="tool_calls", message=Mock(tool_calls=[]))]
            ),
            Mock(
                choices=[
                    Mock(
                        finish_reason="tool_calls",
                        message=Mock(
                            tool_calls=[
                                Mock(id="call1", type="function", function=None)
                            ]
                        ),
                    )
                ]
            ),
        ]:
            with self.subTest(response=response), self.assertRaises(ProviderError):
                self.create.return_value = response
                await self.provider.complete([TextMessage("user", "hello")])

    async def test_truncated_reply_raises_an_error(self):
        self.create.return_value = completion({"content": "incomplete"}, "length")
        with self.assertRaisesRegex(ProviderError, "length"):
            await self.provider.complete([TextMessage("user", "hello")])
