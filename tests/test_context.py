import unittest
from unittest.mock import AsyncMock, Mock

from lepus_agent.core.context import ContextBudget
from lepus_agent.core.loop import run
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.tools import ToolCall, ToolDefinition, ToolResult


class ContextTests(unittest.IsolatedAsyncioTestCase):
    def test_drops_old_turn_with_all_of_its_tool_messages(self):
        system = TextMessage("system", "system")
        recent = [TextMessage("user", "recent"), AssistantMessage("ok")]
        history = [
            TextMessage("user", "x" * 300),
            AssistantMessage(tool_calls=(ToolCall("a", "echo", "{}"),)),
            ToolResult("a", "first"),
            AssistantMessage("old answer"),
            *recent,
        ]
        current = [TextMessage("user", "next")]
        self.assertEqual(
            ContextBudget(240, 50).prepare(system, history, current, []),
            [system, *recent, *current],
        )
        self.assertEqual(len(history), 6)

    def test_tool_schema_reasoning_and_output_reservation_count(self):
        system = TextMessage("system", "identity")
        current = [TextMessage("user", "ask")]
        schema = ToolDefinition("large", "", {"description": "x" * 350})
        budget = ContextBudget(500, 200)
        self.assertEqual(budget.prepare(system, [], current, []), [system, *current])
        for messages, tools in [
            (current, [schema]),
            (
                [
                    *current,
                    AssistantMessage(content="x", reasoning_content="推理" * 150),
                ],
                [],
            ),
        ]:
            with self.assertRaisesRegex(ValueError, "上下文预算"):
                budget.prepare(system, [], messages, tools)

    async def test_oversize_user_prompt_stops_before_provider(self):
        provider = Mock(complete=AsyncMock())
        with self.assertRaisesRegex(ValueError, "上下文预算"):
            await run("长输入" * 200, provider, budget=ContextBudget(500, 100))
        provider.complete.assert_not_awaited()
