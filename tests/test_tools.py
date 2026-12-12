import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from lepus_agent.tools import (
    ECHO,
    Permission,
    Tool,
    ToolCall,
    ToolDefinition,
    ToolRegistry,
    ToolResult,
    execute_calls,
)


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_ambiguous_batch_before_any_handler_runs(self):
        handler = Mock(return_value="ok")
        registry = ToolRegistry([Tool(ECHO.definition, handler, Permission.ALLOW)])
        for second_id in ["a", "", "  "]:
            calls = [
                ToolCall("a", "echo", '{"text":"one"}'),
                ToolCall(second_id, "echo", '{"text":"two"}'),
            ]
            with (
                self.subTest(second_id=second_id),
                self.assertRaisesRegex(ValueError, "调用 ID"),
            ):
                await execute_calls(calls, registry)
        handler.assert_not_called()

    def test_duplicate_names_fail_registration(self):
        with self.assertRaisesRegex(ValueError, "echo"):
            ToolRegistry([ECHO, Tool(ECHO.definition, Mock())])

    async def test_sync_and_async_handlers_finish_in_call_order(self):
        events = []

        async def first():
            events.append("start")
            await asyncio.sleep(0)
            events.append("finish")
            return "one"

        def second():
            events.append("second")
            return "two"

        tools = [
            Tool(ToolDefinition("first", "", {}), first, Permission.ALLOW),
            Tool(ToolDefinition("second", "", {}), second, Permission.ALLOW),
        ]
        registry = ToolRegistry(tools)
        self.assertEqual(registry.definitions, tuple(tool.definition for tool in tools))
        results = await execute_calls(
            [
                ToolCall("a", "first", "{}"),
                ToolCall("b", "second", "{}"),
            ],
            registry,
        )
        self.assertEqual(events, ["start", "finish", "second"])
        self.assertEqual(results, [ToolResult("a", "one"), ToolResult("b", "two")])

    async def test_handler_failure_is_isolated_to_its_call(self):
        broken = Tool(
            ToolDefinition("broken", "", {}),
            AsyncMock(side_effect=RuntimeError),
            Permission.ALLOW,
        )
        registry = ToolRegistry([broken, ECHO])
        with self.assertLogs("lepus_agent.tools.executor", level="ERROR"):
            results = await execute_calls(
                [
                    ToolCall("a", "broken", "{}"),
                    ToolCall("b", "echo", '{"text":"ok"}'),
                ],
                registry,
            )
        self.assertEqual(results[0].tool_call_id, "a")
        self.assertIn("工具调用失败", results[0].content)
        self.assertEqual(results[1], ToolResult("b", "ok"))

    async def test_handler_must_return_text(self):
        registry = ToolRegistry(
            [Tool(ECHO.definition, Mock(return_value=42), Permission.ALLOW)]
        )
        results = await execute_calls(
            [ToolCall("a", "echo", '{"text":"ok"}')], registry
        )
        self.assertEqual(results, [ToolResult("a", "工具调用失败：工具必须返回字符串")])

    async def test_cancellation_stops_the_batch(self):
        handler = Mock(return_value="x")
        registry = ToolRegistry(
            [
                Tool(
                    ToolDefinition("cancel", "", {}),
                    AsyncMock(side_effect=asyncio.CancelledError),
                    Permission.ALLOW,
                ),
                Tool(ECHO.definition, handler),
            ]
        )
        with self.assertRaises(asyncio.CancelledError):
            await execute_calls(
                [
                    ToolCall("a", "cancel", "{}"),
                    ToolCall("b", "echo", '{"text":"x"}'),
                ],
                registry,
            )
        handler.assert_not_called()
