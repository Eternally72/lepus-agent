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
            MemoryReference("甲" * 20, "L0", compact="甲"),
            MemoryReference("乙" * 20, "L0", compact="乙"),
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

    def test_secondary_references_only_take_spare_tokens_after_their_exact_source(self):
        system = TextMessage("system", "身份")
        current = [TextMessage("user", "问题")]
        fixed = ContextBudget(count_tokens=len).input_size([system, *current], [])
        anchor = MemoryReference("甲" * 12, "L0", (("A", 2),))
        neighbor = MemoryReference(
            "丙", "L0", (("C", 1),), requires=("A", 2), background=True
        )
        other = MemoryReference("乙" * 3, "L0", (("B", 1),))

        def send(primary, spare):
            budget = ContextBudget(fixed + spare + 16, 16, count_tokens=len)
            context = TurnContext(
                system, [], [], budget, lambda: [primary, neighbor, other]
            )
            return context.prepare(current)[0].content

        self.assertEqual(send(anchor, 5), "身份\n\n乙乙乙")
        self.assertEqual(send(anchor, 19), "身份\n\n" + "甲" * 12 + "\n\n乙乙乙")
        self.assertIn("丙", send(anchor, 22))
        self.assertNotIn("丙", send(MemoryReference("旧", "L0", (("A", 1),)), 22))

    def test_prediction_requires_both_exact_versions_after_budget_selection(self):
        system = TextMessage("system", "身份")
        current = [TextMessage("user", "问题")]
        fixed = ContextBudget(count_tokens=len).input_size([system, *current], [])
        prediction = MemoryReference("预测", "L0", requires_all=(("A", 2), ("B", 1)))

        def send(spare, version=2):
            refs = [
                MemoryReference("甲" * 12, "L0", (("A", version),)),
                MemoryReference("乙", "L0", (("B", 1),)),
                prediction,
            ]
            budget = ContextBudget(fixed + spare + 16, 16, count_tokens=len)
            return (
                TurnContext(system, [], [], budget, lambda: refs)
                .prepare(current)[0]
                .content
            )

        self.assertEqual(send(8), "身份\n\n乙")
        self.assertNotIn("预测", send(40, version=1))
        self.assertIn("预测", send(40))

    def test_second_hop_cannot_survive_a_missing_or_replaced_bridge(self):
        system = TextMessage("system", "身份")
        current = [TextMessage("user", "问题")]
        fixed = ContextBudget(count_tokens=len).input_size([system, *current], [])

        def send(spare, version):
            refs = [
                MemoryReference("根", "L0", (("a", 1),)),
                MemoryReference(
                    "途" * 10, "L0", (("b", version),), requires_all=(("a", 1),)
                ),
                MemoryReference(
                    "终", "L0", (("c", 1),), requires_all=(("a", 1), ("b", 2))
                ),
            ]
            budget = ContextBudget(fixed + spare + 16, 16, count_tokens=len)
            return (
                TurnContext(system, [], [], budget, lambda: refs)
                .prepare(current)[0]
                .content
            )

        self.assertEqual(send(8, 2), "身份\n\n根")
        self.assertNotIn("终", send(18, 1))
        self.assertTrue(send(18, 2).endswith("途" * 10 + "\n\n终"))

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
