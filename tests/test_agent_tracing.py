"""Trace callbacks are optional and never participate in turn decisions."""

import asyncio
import json
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent import api


class Scripted:
    model = "simulator"

    def __init__(self, *replies):
        self.request_options = {"max_tokens": 48, "api_key": "not-exported"}
        self.replies = iter(replies)
        self.calls = []

    async def complete(self, messages, *, tools=()):
        self.calls.append(messages)
        await asyncio.sleep(0)
        reply = next(self.replies)
        if isinstance(reply, BaseException):
            raise reply
        return reply


ANSWER = api.AssistantMessage("完成", usage=api.TokenUsage(17, 4, cached_tokens=8))
AUTO = api.MemoryPolicy(write="auto")


def select(events, kind):
    return [event for event in events if event.kind == kind]


def data(events, kind):
    (event,) = select(events, kind)
    return event.data


class AgentTracingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "data"
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.events = []

    async def ask(self, provider, prompt="青禾决定使用蓝图", **options):
        return await api.run_agent(
            prompt,
            provider,
            home=self.home,
            workspace=self.workspace,
            session_id="same",
            on_trace=self.events.append,
            **options,
        )

    async def test_concurrent_experiments_use_explicit_paths_and_private_clocks(self):
        cwd = Path.cwd()

        async def experiment(label, day, limit):
            work, home = self.root / label / "src", self.root / label / "data"
            work.mkdir(parents=True)
            (work / "AGENTS.md").write_text("说明" + label)
            now = lambda: day * 86400
            notes = home / "memories"
            notes.mkdir(parents=True)
            (notes / "USER.md").write_text("图纸 " + label)
            if limit == 2:
                (notes / "MEMORY.md").write_text("说明书 " + label)
            provider = Scripted(ANSWER)
            events = []
            memory = api.MemoryPolicy(retrieval=api.RetrievalConfig(recall_limit=limit))
            await api.run_agent(
                "图纸",
                provider,
                home=home,
                workspace=work,
                session_id="same",
                memory_policy=memory,
                now=now,
                on_trace=events.append,
            )
            refs = data(events, "context.prepare")["injected"]
            self.assertEqual(len(refs), limit)
            outbound = provider.calls[0][0].content
            self.assertIn("说明" + label, outbound)
            self.assertIn("图纸 " + label, outbound)
            self.assertEqual(len({e.run_id for e in events}), 1)
            return events[-1].run_id, outbound

        with patch("lepus_agent.config.environment", side_effect=AssertionError):
            left, right = await asyncio.gather(
                experiment("red", 0, 1), experiment("green", 88, 2)
            )
        self.assertEqual(Path.cwd(), cwd)
        self.assertNotEqual(left[0], right[0])
        self.assertNotIn("green", left[1])
        self.assertNotIn("red", right[1])

    async def test_note_changes_are_rechecked_on_each_model_request(self):
        notes = self.home / "memories"
        notes.mkdir(parents=True)
        (notes / "MEMORY.md").write_text("白鹭纸张颜色为绿色")
        call = api.ToolCall(
            "edit",
            "memory",
            json.dumps(
                {
                    "target": "memory",
                    "action": "remove",
                    "old_text": "白鹭纸张颜色为绿色",
                }
            ),
        )

        async def allow(call):
            return True

        provider = Scripted(api.AssistantMessage(tool_calls=(call,)), ANSWER)
        await self.ask(provider, tool_policy=api.ToolPolicy(confirm=allow))
        self.assertIn("纸张颜色", provider.calls[0][0].content)
        self.assertNotIn("纸张颜色", provider.calls[1][0].content)
        self.assertFalse(select(self.events, "memory.recall"))

    async def test_observer_exceptions_do_not_affect_provider_or_commit(self):
        def broken(event):
            self.events.append(event)
            raise RuntimeError("observer failed")

        provider = Scripted(ANSWER, ANSWER)
        for observer in (None, broken):
            answer = await api.run_agent(
                "重试",
                provider,
                home=self.home,
                workspace=self.workspace,
                on_trace=observer,
            )
            self.assertEqual(answer, "完成")
        self.assertEqual(provider.calls[0], provider.calls[1])
        self.assertTrue(data(self.events, "agent.total")["committed"])
        self.assertEqual(len(select(self.events, "model.request")), 1)

    async def test_step_limit_timeout_and_no_false_commit(self):
        call = api.ToolCall("q1", "echo", '{"text":"redacted"}')
        with self.assertRaises(api.StepLimitExceeded):
            await self.ask(
                Scripted(api.AssistantMessage(tool_calls=(call,))), max_steps=1
            )
        self.assertFalse(select(self.events, "tool.execute"))
        self.assertFalse(data(self.events, "agent.total")["committed"])
        self.assertEqual(
            data(self.events, "learning.after_turn")["extraction"], "not_committed"
        )
        self.events.clear()
        with self.assertRaises(api.ProviderTimeout):
            await self.ask(Scripted(api.ProviderTimeout("redacted")))
        self.assertEqual(self.events[-1].status, "error")
        self.assertTrue(data(self.events, "model.request")["timeout"])
        self.assertIsNone(data(self.events, "model.request")["total_tokens"])
        self.assertNotIn("redacted", repr(self.events))
        with api.open_session(self.home, "same", self.workspace) as session:
            self.assertFalse(session.load())

    async def test_each_step_reports_exact_budget_and_trimmed_calls(self):
        small = api.MemoryReference("小段文字", "summary", (("a", 2),))
        big = api.MemoryReference("太长" * 300, "index", (("b", 1), ("c", 4)))
        tool = api.Tool(
            api.ToolDefinition("read", "read", {}),
            lambda: "长" * 700,
            api.Permission.ALLOW,
        )
        call = api.ToolCall("q1", "read", "{}")
        provider = Scripted(api.AssistantMessage(tool_calls=(call,)), ANSWER)
        refs = [small, big]
        result = await api.run_turn(
            "问题",
            provider,
            tools=[tool],
            system_prompt="sys",
            references=lambda: refs,
            planned_references=[r.metadata() for r in refs],
            budget=api.ContextBudget(512, 64),
            on_trace=self.events.append,
        )
        self.assertEqual(result.answer, ANSWER.content)
        first, second = select(self.events, "context.prepare")
        self.assertEqual((first.step, second.step), (1, 2))
        self.assertEqual(first.data["injected"], [small.metadata()])
        self.assertEqual(first.data["dropped"], [big.metadata()])
        self.assertEqual(
            first.data["estimated_bytes"]["memory"],
            len(("\n\n" + small.content).encode()),
        )
        self.assertIn(small.content, provider.calls[0][0].content)
        self.assertNotIn(big.content, provider.calls[0][0].content)
        self.assertNotIn(small.content, provider.calls[1][0].content)
        self.assertTrue(second.data["skipped_for_budget"])
        self.assertEqual(second.data["not_evaluated"], [r.metadata() for r in refs])
        self.assertFalse(second.data["injected"])
        self.assertEqual(second.data["truncated_tool_calls"], ["q1"])
        self.assertIn("已截断", provider.calls[1][-1].content)
        self.assertEqual(data(self.events, "tool.execute")["outcome"], "tool.succeeded")
        for event, request in zip(
            (first, second), select(self.events, "model.request"), strict=True
        ):
            self.assertEqual(event.parent_id, request.parent_id)
            self.assertGreaterEqual(event.data["remaining"], 0)
            self.assertEqual(
                sum(event.data["estimated_bytes"].values()) + event.data["remaining"],
                448,
            )

    async def budgeted_request(self, prompt, allowance):
        full = Scripted(ANSWER)
        options = {
            "home": self.home,
            "workspace": self.workspace,
            "on_trace": self.events.append,
        }
        await api.run_agent(prompt, full, **options)
        costs = data(self.events, "context.prepare")["estimated_bytes"]
        fixed = sum(costs.values()) - costs["memory"]
        self.events.clear()
        provider = Scripted(ANSWER)
        await api.run_agent(
            prompt,
            provider,
            budget=api.ContextBudget(fixed + allowance + 100, 100),
            **options,
        )
        return (
            full.calls[0][0].content,
            provider.calls[0][0].content,
            data(self.events, "context.prepare"),
        )

    async def test_tight_input_drops_large_notes_and_manual_read_stays_explicit(self):
        notes = self.home / "memories"
        notes.mkdir(parents=True)
        (notes / "USER.md").write_text("白鹭站点" + "图" * 230)
        full, limited, frame = await self.budgeted_request("白鹭", 40)
        self.assertIn("白鹭站点", full)
        self.assertNotIn("白鹭站点", limited)
        self.assertEqual(len(frame["dropped"]), 1)
        self.events.clear()
        call = api.ToolCall("search", "memory_search", '{"query":"USER.md"}')
        provider = Scripted(api.AssistantMessage(tool_calls=(call,)), ANSWER)
        approvals = []

        async def approve(call):
            approvals.append(call)
            return True

        await self.ask(
            provider,
            memory_policy=api.MemoryPolicy(read="manual"),
            tool_policy=api.ToolPolicy(confirm=approve),
        )
        self.assertEqual(len(approvals), 1)
        self.assertEqual(data(self.events, "memory.search")["level"], "fixed")
        self.assertIn("白鹭站点", provider.calls[-1][-1].content)
        self.assertEqual(
            select(self.events, "context.prepare")[-1].data["tool_results"], ["search"]
        )
        self.assertFalse(
            any(e.data["injected"] for e in select(self.events, "context.prepare"))
        )

    async def test_consolidation_and_accounting_do_not_reveal_content(self):
        provider = Scripted(
            ANSWER,
            api.AssistantMessage(
                json.dumps(
                    {
                        "title": "方案选择",
                        "summary": "青禾决定采用蓝图，白鹭为备选。",
                        "takeaway": "",
                    }
                )
            ),
        )
        delivered = []
        result = await self.ask(
            provider,
            memory_policy=AUTO,
            now=lambda: 17,
            on_answer=lambda answer: delivered.append((answer, len(provider.calls))),
        )
        self.assertEqual(delivered, [(result, 1)])
        self.assertEqual(
            data(self.events, "learning.after_turn")["extraction"], "queued"
        )
        self.assertEqual(len(select(self.events, "model.request")), 1)
        await self.ask(
            Scripted(ANSWER),
            prompt="白鹭备选蓝图",
            memory_policy=AUTO,
            now=lambda: 18,
            on_answer=None,
        )
        batch = []
        await api.consolidate_memory(
            provider,
            home=self.home,
            workspace=self.workspace,
            policy=AUTO,
            now=lambda: 20,
            on_trace=batch.append,
        )
        main = select(self.events, "model.request")[0]
        (learning,) = select(batch, "model.request")
        self.assertEqual((main.data["request"], main.data["purpose"]), (1, "main"))
        self.assertEqual(main.data["parameters"], {"max_tokens": 48})
        self.assertEqual(
            (main.data["total_tokens"], main.data["cached_tokens"]), (21, 8)
        )
        self.assertEqual(
            (learning.data["request"], learning.data["purpose"]),
            (1, "memory_extraction"),
        )
        self.assertFalse(learning.data["usage_reported"])
        self.assertIsNone(learning.data["input_tokens"])
        self.assertIsNone(learning.data["total_tokens"])
        self.assertEqual(data(batch, "memory.extraction")["count"], 1)
        total = self.events[-1]
        self.assertEqual(total.kind, "agent.total")
        self.assertTrue(total.data["committed"])
        self.assertEqual(total.data["usage_coverage"], 1.0)
        self.assertLessEqual(total.data["answer_latency_ms"], total.elapsed_ms)
        grouped = {}
        for event in self.events + batch:
            grouped.setdefault(event.turn_id, []).append(event)
        self.assertEqual(len(grouped), 3)
        for trace in grouped.values():
            ids = {e.span_id for e in trace}
            self.assertEqual(len(ids), len(trace))
            roots = {e.span_id for e in trace if e.kind == "agent.total"}
            for event in trace:
                if event.span_id not in roots:
                    self.assertIn(event.parent_id, ids)
                self.assertGreaterEqual(event.elapsed_ms, 0)
        self.assertNotEqual(total.turn_id, batch[-1].turn_id)
        self.assertEqual(data(batch, "memory.extraction")["strategy"], "summaries")
        state = await api.session_memory(home=self.home, workspace=self.workspace)
        self.assertEqual(len(state.summaries), 1)
        self.assertEqual(state.unprocessed, 0)
        serialized = json.dumps(
            [asdict(e) for e in self.events + batch], ensure_ascii=False
        )
        for secret in ("not-exported", "青禾", "蓝图", "完成", str(self.workspace)):
            self.assertNotIn(secret, serialized)

    async def test_learning_cancelled_or_failed_after_commit(self):
        delivered = []
        self.assertEqual(
            await self.ask(
                Scripted(ANSWER),
                memory_policy=AUTO,
                on_answer=delivered.append,
                now=lambda: 1,
            ),
            ANSWER.content,
        )
        self.assertTrue(data(self.events, "agent.total")["committed"])
        for failure, status, instant in (
            (api.ProviderError("private"), "error", 10),
            (asyncio.CancelledError(), "cancelled", 100000),
        ):
            batch = []
            with self.subTest(status=status), self.assertRaises(type(failure)):
                await api.consolidate_memory(
                    Scripted(failure),
                    home=self.home,
                    workspace=self.workspace,
                    policy=AUTO,
                    on_trace=batch.append,
                    now=lambda instant=instant: instant,
                )
            self.assertEqual(batch[-1].status, status)
            self.assertFalse(batch[-1].data["committed"])
        self.assertEqual(delivered, [ANSWER.content])
        with api.open_session(self.home, "same", self.workspace) as session:
            self.assertEqual(session.load()[-1].content, ANSWER.content)

    async def test_extraction_skips_and_invalid_output(self):
        for options, reason in (
            ({}, "disabled"),
            (
                {
                    "memory_policy": AUTO,
                    "tool_policy": api.ToolPolicy(
                        overrides={"memory_write": api.Permission.DENY}
                    ),
                },
                "permission_denied",
            ),
        ):
            self.events.clear()
            await self.ask(Scripted(ANSWER), **options)
            self.assertEqual(
                data(self.events, "learning.after_turn")["extraction"], reason
            )
            self.assertFalse(select(self.events, "memory.extraction"))
        self.events.clear()
        await self.ask(Scripted(ANSWER), memory_policy=AUTO)
        batch = []
        with self.assertRaises(ValueError):
            await api.consolidate_memory(
                Scripted(api.AssistantMessage("!")),
                home=self.home,
                workspace=self.workspace,
                policy=AUTO,
                on_trace=batch.append,
            )
        self.assertEqual(data(batch, "memory.extraction").get("count", 0), 0)
        self.assertEqual(batch[-1].status, "error")
        state = await api.session_memory(home=self.home, workspace=self.workspace)
        self.assertEqual(state.unprocessed, 1)
        self.assertFalse(state.summaries or state.index)
