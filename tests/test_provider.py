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
        response.usage = Mock(prompt_tokens=10, completion_tokens=None)
        self.assertIsNone((await self.provider.complete([reply])).usage)
        self.assertEqual(
            self.create.await_args.kwargs["messages"],
            [{"role": "assistant", "content": "ok"}],
        )
        response.usage = Mock(prompt_tokens=True, completion_tokens=-1)
        self.assertIsNone((await self.provider.complete([reply])).usage)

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
