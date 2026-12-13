import unittest
from unittest.mock import Mock

from lepus_agent.core.loop import StepLimitExceeded, run, run_turn
from lepus_agent.core.prompt import DEFAULT_IDENTITY
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.tools import ECHO, Tool, ToolCall, ToolResult


class ScriptedProvider:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.requests = []

    async def complete(self, messages, *, tools=()):
        self.requests.append((list(messages), tuple(tools)))
        return next(self.replies)


class LoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_turn_returns_only_new_messages_and_run_appends_them_once(self):
        previous = [TextMessage("user", "旧问题"), AssistantMessage("旧回答")]
        history = list(previous)
        reply = AssistantMessage("新回答")
        provider = ScriptedProvider(reply, reply)
        result = await run_turn("新问题", provider, history=history)
        self.assertEqual(result.messages, (TextMessage("user", "新问题"), reply))
        self.assertEqual(history, previous)
        self.assertEqual(await run("新问题", provider, history=history), result.answer)
        self.assertEqual(history, [*previous, *result.messages])
        self.assertEqual(provider.requests[0], provider.requests[1])

    async def test_direct_answer_takes_one_step(self):
        provider = ScriptedProvider(AssistantMessage("你好"))
        answer = await run("hello", provider, max_steps=1)
        self.assertEqual(answer, "你好")
        self.assertEqual(
            provider.requests,
            [
                (
                    [
                        TextMessage("system", DEFAULT_IDENTITY),
                        TextMessage("user", "hello"),
                    ],
                    (),
                )
            ],
        )

    async def test_tool_results_follow_original_assistant_message_in_order(self):
        reply = AssistantMessage(
            content="我来调用工具",
            tool_calls=(
                ToolCall("a", "echo", '{"text":"hello"}'),
                ToolCall("b", "echo", '{"text":"world"}'),
            ),
            reasoning_content="context",
        )
        provider = ScriptedProvider(reply, AssistantMessage("已完成"))
        answer = await run("回显两次", provider, tools=[ECHO], max_steps=2)
        self.assertEqual(answer, "已完成")
        prompt = TextMessage("user", "回显两次")
        system = TextMessage("system", DEFAULT_IDENTITY)
        self.assertEqual(
            provider.requests,
            [
                ([system, prompt], (ECHO.definition,)),
                (
                    [
                        system,
                        prompt,
                        reply,
                        ToolResult("a", "hello"),
                        ToolResult("b", "world"),
                    ],
                    (ECHO.definition,),
                ),
            ],
        )

    async def test_step_limit_stops_before_executing_the_last_tool_request(self):
        replies = [
            AssistantMessage(tool_calls=(ToolCall(str(i), "echo", '{"text":"x"}'),))
            for i in range(3)
        ]
        provider = ScriptedProvider(*replies)
        handler = Mock(return_value="x")
        with self.assertRaises(StepLimitExceeded):
            await run(
                "重复",
                provider,
                tools=[Tool(ECHO.definition, handler, ECHO.permission)],
                max_steps=3,
            )
        self.assertEqual(len(provider.requests), 3)
        self.assertEqual(handler.call_count, 2)

    async def test_invalid_tool_requests_are_reported_to_the_model(self):
        reply = AssistantMessage(
            tool_calls=(
                ToolCall("a", "unknown", "{}"),
                ToolCall("b", "echo", "{"),
                ToolCall("c", "echo", "[]"),
                ToolCall("d", "echo", '{"text":12}'),
            )
        )
        provider = ScriptedProvider(reply, AssistantMessage("已收到错误"))
        await run("调用工具", provider, tools=[ECHO])
        history, _ = provider.requests[1]
        self.assertEqual(
            [result.tool_call_id for result in history[3:]], ["a", "b", "c", "d"]
        )
        for result in history[3:]:
            self.assertIn("工具调用失败", result.content)
