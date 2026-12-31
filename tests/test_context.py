import unittest
from unittest.mock import AsyncMock, Mock

from lepus_agent.core.context import ContextBudget, TurnContext
from lepus_agent.core.loop import run
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.shared.references import MemoryReference
from lepus_agent.tools import ToolCall, ToolDefinition, ToolResult


class ContextTests(unittest.IsolatedAsyncioTestCase):
    def test_short_forms_use_the_counter_after_reserving_history_and_fixed_text(self):
        system = TextMessage("system", "身份")
        history = [TextMessage("user", "上轮"), AssistantMessage("好")]
        current = [TextMessage("user", "这轮")]
        refs = [
            "手写规则",
            MemoryReference("甲" * 20, "summary", compact="甲"),
            MemoryReference("乙" * 20, "summary", compact="乙"),
        ]
        fixed = ContextBudget(count_tokens=len).input_size(
            [system, *history, *current], []
        )
        extra = "\n\n手写规则\n\n甲\n\n乙"
        budget = ContextBudget(fixed + len(extra) + 16, 16, count_tokens=len)
        context = TurnContext(system, history, [], budget, lambda: refs)
        details = {}
        request = context.prepare(current, details=details)
        self.assertEqual(request[0].content, system.content + extra)
        self.assertEqual(request[1:], [*history, *current])
        self.assertEqual(details["remaining"], 0)

    def test_small_window_fits_the_matching_summary_before_the_background_index(self):
        system = TextMessage("system", "规则")
        current = [TextMessage("user", "任务")]
        fixed = ContextBudget(count_tokens=len).input_size([system, *current], [])
        first = "#1 · 周六出发"
        second = "#2 · 周日出发"
        headings = MemoryReference(
            first + "\n" + second,
            "index",
            key="index",
            background=True,
            compact=first,
            quotes=((1, "周六出发"), (2, "周日出发")),
            compact_quotes=((1, "周六出发"),),
        )
        detail = MemoryReference("车次安排已确定", "summary", key="detail")
        for allowance, rendered, expected in (
            (len(detail.content) + 2, "\n\n" + detail.content, ()),
            (
                len(first) + len(detail.content) + 4,
                "\n\n" + first + "\n\n" + detail.content,
                ((1, "周六出发"),),
            ),
            (200, "\n\n" + headings.content + "\n\n" + detail.content, headings.quotes),
        ):
            with self.subTest(allowance=allowance):
                budget = ContextBudget(fixed + allowance + 20, 20, count_tokens=len)
                context = TurnContext(
                    system, [], [], budget, lambda: [headings, detail]
                )
                selected = []
                details = {}
                sent = context.prepare(
                    current, details=details, on_injected=selected.extend
                )
                self.assertEqual(sent[0].content, system.content + rendered)
                self.assertEqual(
                    tuple(quote for ref in selected for quote in ref.quotes), expected
                )
                self.assertEqual(details["remaining"], allowance - len(rendered))
                self.assertNotIn("出发", str(details))

    def test_cache_history_keeps_the_prefix_and_rechecks_each_reference(self):
        system = TextMessage("system", "identity")
        history = [TextMessage("user", "earlier"), AssistantMessage("done")]
        current = [TextMessage("user", "next")]
        refs = ["old"]
        context = TurnContext(
            system, history, [], ContextBudget(), lambda: refs, cache_history=True
        )
        details = {}
        messages = context.prepare(current, details=details)
        self.assertEqual(messages[:3], [system, *history])
        self.assertEqual(messages[-2].role, "system")
        self.assertIn("old", messages[-2].content)
        self.assertEqual(messages[-1:], current)
        self.assertEqual(
            details["estimated_bytes"]["memory"],
            16 + len(messages[-2].content.encode()),
        )
        refs.clear()
        self.assertEqual(context.prepare(current), [system, *history, *current])
        tight = TurnContext(
            system,
            history,
            [],
            ContextBudget(143, 16),
            lambda: ["raw"],
            cache_history=True,
        )
        sent = tight.prepare(current)
        self.assertEqual(
            sent, [TextMessage("system", "identity\n\nraw"), *history, *current]
        )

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
