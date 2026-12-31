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
REVIEW = api.MemoryPolicy(write="review")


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
        options.setdefault("memory_policy", api.MemoryPolicy(strategy="cards"))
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
            with api.open_local_memory(home, workspace=work, now=now) as store:
                for n in range(2):
                    store.record(f"图纸 {label} 第{n}版")
            provider = Scripted(ANSWER)
            events = []
            memory = api.MemoryPolicy(
                strategy="cards", retrieval=api.RetrievalConfig(recall_limit=limit)
            )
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
            self.assertEqual(data(events, "memory.recall")["now"], day * 86400)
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

    async def test_tool_correction_invalidates_next_request_and_off_hides_data(self):
        with api.open_local_memory(self.home, workspace=self.workspace) as store:
            source = store.record("纸鸢原型")
        call = api.ToolCall(
            "change",
            "memory_write",
            json.dumps(
                {
                    "action": "correct",
                    "memory_id": source.id,
                    "version": 1,
                    "content": "纸鸢新版",
                }
            ),
        )
        provider = Scripted(api.AssistantMessage(tool_calls=(call,)), ANSWER)
        policy = api.ToolPolicy(overrides={"memory_write": api.Permission.ALLOW})
        await self.ask(provider, prompt="纸鸢", tool_policy=policy)
        first, second = select(self.events, "context.prepare")
        self.assertIn((source.id, 1), first.data["injected"][0]["sources"])
        self.assertFalse(second.data["injected"])
        self.assertNotIn(source.content, provider.calls[1][0].content)
        write = data(self.events, "memory.write")
        self.assertEqual((write["operation_id"], write["version"]), ("change", 2))
        self.events.clear()
        await api.run_agent(
            "纸鸢",
            Scripted(ANSWER),
            home=self.home,
            workspace=self.workspace,
            memory_policy=api.MemoryPolicy(read="off"),
            on_trace=self.events.append,
        )
        self.assertFalse(select(self.events, "memory.recall"))
        self.assertNotIn(source.id, repr(self.events))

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
        small = api.MemoryReference("小段文字", "L0", (("a", 2),))
        big = api.MemoryReference("太长" * 300, "L1", (("b", 1), ("c", 4)))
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
            "memory_policy": api.MemoryPolicy(strategy="cards"),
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

    async def test_tight_input_keeps_both_facts_and_exact_versions(self):
        prompt = "清泉站的承运方的发车时间是什么？"
        with api.open_local_memory(self.home, workspace=self.workspace) as store:
            route = store.record("清泉站的承运方为月光客运。")
            old = store.record("月光客运的发车时间为早八点。")
            time = store.revise(old.id, 1, "月光客运的发车时间为早九点。")
            profile = api.declare(store, "常用语言=中文")
        full, visible, frame = await self.budgeted_request(prompt, 120)
        for source in (profile, route, time):
            self.assertIn(source.id, full)
        self.assertIn(route.content, visible)
        self.assertIn(time.content, visible)
        self.assertNotIn(old.content, visible)
        self.assertNotIn(profile.content, visible)
        self.assertEqual(
            {s for r in frame["injected"] for s in r["sources"]},
            {(route.id, 1), (time.id, 2)},
        )
        self.assertEqual(frame["dropped"][0]["sources"], ((profile.id, 1),))
        self.assertEqual(frame["compacted"], frame["injected"])
        self.assertEqual(frame["estimated_bytes"]["memory"] + frame["remaining"], 120)

    async def test_tight_input_does_not_trade_ids_for_repeated_subject_matches(self):
        prompt = "红松站的站长叫什么？"
        with api.open_local_memory(self.home, workspace=self.workspace) as store:
            store.record("红松站的颜色为蓝色。")
            store.record("红松站的楼层为二楼。")
        _, visible, frame = await self.budgeted_request(prompt, 110)
        self.assertEqual(len(frame["injected"]), 1)
        self.assertFalse(frame["compacted"])
        source, _ = frame["injected"][0]["sources"][0]
        self.assertIn(source, visible)

    async def test_an_indirect_fact_does_not_travel_without_its_long_bridge(self):
        with api.open_local_memory(self.home, workspace=self.workspace) as store:
            place = "海棠岭自然博物馆第二展厅入口服务站"
            store.record(f"{place}的运营团队为红枫协会。")
            fact = store.record("红枫协会的排班表为周五。")
        full, visible, frame = await self.budgeted_request(
            f"{place}的值班日是哪天？", 85
        )
        self.assertIn(fact.content, full)
        self.assertNotIn(fact.content, visible)
        self.assertFalse(frame["injected"])

    async def test_compact_references_preserve_warnings_and_requested_profiles(self):
        with api.open_local_memory(self.home, workspace=self.workspace) as store:
            fact = store.record("北河营地设在水杉林。", confidence=0.2)
            profile = api.declare(store, "常用语言=中文")
        _, visible, frame = await self.budgeted_request("北河营地在哪里？", 90)
        self.assertIn(fact.content, visible)
        self.assertIn("可信度低", visible)
        self.assertTrue(frame["compacted"])
        self.events.clear()
        _, visible, frame = await self.budgeted_request("北河营地的常用语言？", 100)
        self.assertIn(profile.content, visible)
        self.assertNotIn(fact.content, visible)
        self.assertFalse(frame["compacted"])

    async def test_budget_can_exclude_a_real_hit_and_manual_read_respects_limits(self):
        with api.open_local_memory(self.home, workspace=self.workspace) as store:
            item = store.record("白鹭" + "图" * 1500)
            store.record("白鹭" + "纸" * 1500)
        # Use the measured fixed overhead so this test does not pin tool schema lengths.
        await self.ask(Scripted(ANSWER), prompt="白鹭")
        info = data(self.events, "context.prepare")
        fixed = (
            sum(info["estimated_bytes"].values()) - info["estimated_bytes"]["memory"]
        )
        self.events.clear()
        provider = Scripted(ANSWER)
        await api.run_agent(
            "白鹭",
            provider,
            memory_policy=api.MemoryPolicy(strategy="cards"),
            home=self.home,
            workspace=self.workspace,
            budget=api.ContextBudget(fixed + 300, 100),
            on_trace=self.events.append,
        )
        source = (item.id, 1)
        self.assertIn(source, data(self.events, "memory.recall")["returned"])
        refs = data(self.events, "memory.references")["selected"]
        self.assertTrue(any(source in ref["sources"] for ref in refs))
        self.assertEqual(data(self.events, "context.prepare")["dropped"], refs)
        self.assertNotIn(item.id, provider.calls[0][0].content)
        self.events.clear()
        call = api.ToolCall("search", "memory_search", '{"query":"白鹭"}')
        manual = api.MemoryPolicy(
            strategy="cards",
            read="manual",
            retrieval=api.RetrievalConfig(recall_limit=1),
        )
        provider = Scripted(api.AssistantMessage(tool_calls=(call,)), ANSWER)

        async def approve(call):
            return True

        await self.ask(
            provider, memory_policy=manual, tool_policy=api.ToolPolicy(confirm=approve)
        )
        returned = data(self.events, "memory.recall")["returned"]
        self.assertEqual(len(returned), 1)
        self.assertEqual(data(self.events, "memory.search")["sources"], returned)
        self.assertEqual(
            select(self.events, "context.prepare")[-1].data["tool_results"], ["search"]
        )
        self.assertFalse(
            any(e.data["injected"] for e in select(self.events, "context.prepare"))
        )

    async def test_success_review_and_accounting_do_not_reveal_content(self):
        entries = [
            {
                "title": "青禾",
                "kind": "decision",
                "summary": "青禾用蓝图",
                "sources": [1],
            },
            {
                "title": "白鹭",
                "kind": "fact",
                "summary": "白鹭备选蓝图",
                "sources": [2],
            },
        ]
        provider = Scripted(
            ANSWER, api.AssistantMessage(json.dumps({"episodes": entries}))
        )
        delivered = []
        result = await self.ask(
            provider,
            memory_policy=REVIEW,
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
            memory_policy=REVIEW,
            now=lambda: 18,
            on_answer=None,
        )
        batch = []
        await api.consolidate_memory(
            provider,
            home=self.home,
            workspace=self.workspace,
            policy=REVIEW,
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
        self.assertEqual(data(batch, "memory.extraction")["count"], 2)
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
        with api.open_state(self.home) as db:
            candidates = api.pending(db, self.workspace, REVIEW)
            self.assertEqual(len(candidates), 2)
            for candidate, approve in zip(candidates, [True, False], strict=True):
                memory = api.decide(
                    db,
                    self.workspace,
                    REVIEW,
                    candidate.id,
                    approve=approve,
                    now=lambda: 99,
                    on_trace=self.events.append,
                )
                if approve:
                    self.assertEqual(memory.recorded_at, 99)
                else:
                    self.assertIsNone(memory)
                self.assertEqual(self.events[-1].data["source_turn"], candidate.turn_id)
            self.assertFalse(api.pending(db, self.workspace, REVIEW))
        self.assertEqual(
            [e.data["outcome"] for e in select(self.events, "memory.review")],
            ["approved", "rejected"],
        )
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
                memory_policy=REVIEW,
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
                    policy=REVIEW,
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
                    "memory_policy": REVIEW,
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
        await self.ask(Scripted(ANSWER), memory_policy=REVIEW)
        batch = []
        with self.assertRaises(ValueError):
            await api.consolidate_memory(
                Scripted(api.AssistantMessage("!")),
                home=self.home,
                workspace=self.workspace,
                policy=REVIEW,
                on_trace=batch.append,
            )
        self.assertEqual(data(batch, "memory.extraction").get("count", 0), 0)
        self.assertEqual(batch[-1].status, "error")
        state = await api.session_memory(
            policy=REVIEW, home=self.home, workspace=self.workspace
        )
        self.assertEqual(state.unprocessed, 1)
        self.assertFalse(state.sessions or state.profiles)
