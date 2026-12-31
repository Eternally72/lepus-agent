"""Offline acceptance through the public runtime API."""

import asyncio
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api
from tests.test_agent_tracing import ANSWER, Scripted


class RunHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_response_settles_reported_usage_without_committing(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock

        client = Mock(max_retries=0)
        client.chat.completions.create = AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(finish_reason="length", message=None)],
                usage=SimpleNamespace(
                    prompt_tokens=44,
                    completion_tokens=17,
                    total_tokens=61,
                    prompt_cache_hit_tokens=11,
                ),
            )
        )
        with self.assertRaisesRegex(api.ProviderError, "length"):
            await api.run_agent(
                "截断",
                api.OpenAIProvider(client, "offline"),
                **self.scope,
                record_runs=True,
                limits=api.TokenLimits(project=100_000),
            )
        balance = api.token_balance(**self.scope)
        self.assertEqual((balance.project, balance.project_pending), (61, 0))
        (run,) = api.list_runs(**self.scope)
        self.assertEqual((run.status, run.committed), ("error", False))
        (usage,) = api.usage_summary(**self.scope)
        self.assertEqual(
            (usage.requests, usage.reported, usage.total_tokens, usage.cached_tokens),
            (1, 1, 61, 11),
        )

    async def test_approval_cannot_redirect_profile_or_project_during_turn(self):
        import os
        from contextlib import chdir

        other = self.work / "other"
        other.mkdir()

        async def approve(call):
            os.chdir(other)
            return True

        call = api.ToolCall(
            "note", "memory", '{"action":"add","target":"user","content":"tea"}'
        )
        with chdir(self.work):
            await api.run_agent(
                "记住偏好",
                Scripted(api.AssistantMessage(tool_calls=(call,)), ANSWER),
                home=Path("profile"),
                workspace=Path("."),
                record_runs=True,
                policy=api.ToolPolicy(confirm=approve),
            )
        self.assertFalse((other / "profile").exists())
        self.assertEqual((self.home / "memories/USER.md").read_text().strip(), "tea")
        self.assertEqual(len(api.list_tasks(**self.scope)), 1)
        self.assertEqual(len(api.list_runs(**self.scope)), 1)
        self.assertFalse(api.list_runs(home=self.home, workspace=other))

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "profile"
        self.scope = {"home": self.home, "workspace": self.work}

    async def test_blocked_budget_emits_no_model_started_progress(self):
        events = []
        with self.assertRaises(api.TokenLimitExceeded):
            await api.run_agent(
                "未发送",
                Scripted(ANSWER),
                **self.scope,
                limits=api.TokenLimits(project=0),
                on_event=events.append,
            )
        self.assertNotIn("model.started", [e.kind for e in events])
        self.assertEqual(events[-1].kind, "turn.failed")

    async def test_optional_summary_failure_leaves_recent_history_and_no_exception_text(
        self,
    ):
        def unavailable(count):
            raise OSError("private-path")

        provider = Scripted(ANSWER)
        spans = []
        history = [api.TextMessage("user", "需保留"), api.AssistantMessage("好的")]
        await api.run_turn(
            "继续",
            provider,
            history=history,
            summary=unavailable,
            on_trace=spans.append,
        )
        self.assertEqual(provider.calls[0][1:-1], history)
        (ctx,) = (s for s in spans if s.kind == "context.prepare")
        self.assertTrue(ctx.data["summary_failed"])
        self.assertNotIn("private-path", repr(spans))

    async def test_short_summary_uses_free_space_before_evicting_a_complete_turn(self):
        history = [
            api.TextMessage("user", "a" * 40),
            api.AssistantMessage("x" * 40),
            api.TextMessage("user", "b" * 40),
            api.AssistantMessage("y" * 40),
        ]
        provider = Scripted(ANSWER)
        result = await api.run_turn(
            "c",
            provider,
            history=history,
            system_prompt="s",
            summary=lambda count: f"早期{count}",
            budget=api.ContextBudget(340, 40),
        )
        self.assertEqual(result.replayed_turns, 2)
        self.assertIn("早期2", provider.calls[0][0].content)
        self.assertEqual(provider.calls[0][1:-1], history)

    async def test_run_context_keeps_component_counts_without_memory_or_call_ids(self):
        with api.open_local_memory(self.home, workspace=self.work) as store:
            item = store.record("青禾合同用蓝图")
        call = api.ToolCall("private-tool-id", "echo", '{"text":"private-content"}')
        runner = Scripted(api.AssistantMessage(tool_calls=(call,)), ANSWER)
        await api.run_agent(
            "青禾合同",
            runner,
            memory_policy=api.MemoryPolicy(strategy="cards"),
            **self.scope,
            record_runs=True,
        )
        spans = api.read_run(**self.scope, number=1)
        first, second = [s.data for s in spans if s.kind == "context.prepare"]
        self.assertEqual(first["injected_count"], 1)
        self.assertGreater(first["estimated_bytes"]["memory"], 0)
        self.assertGreater(
            second["estimated_bytes"]["current"], first["estimated_bytes"]["current"]
        )
        self.assertNotIn(item.id, repr(spans))
        self.assertNotIn("private", repr(spans))

    async def test_optional_token_counter_controls_window_and_trims_only_result_copies(
        self,
    ):
        user_text = "量" * 120
        call = api.ToolCall("q", "read", "{}")
        provider = Scripted(api.AssistantMessage(tool_calls=(call,)), ANSWER)
        tool = api.Tool(
            api.ToolDefinition("read", "只读", {}),
            lambda: "字" * 1000,
            api.Permission.ALLOW,
        )
        trace = []
        result = await api.run_turn(
            user_text,
            provider,
            tools=[tool],
            system_prompt="说明",
            budget=api.ContextBudget(420, 50, count_tokens=len),
            on_trace=trace.append,
        )
        self.assertEqual(provider.calls[0][-1].content, user_text)
        self.assertIn("已截断", provider.calls[1][-1].content)
        self.assertEqual(result.messages[-2].content, "字" * 1000)
        second = [s for s in trace if s.kind == "context.prepare"][1]
        self.assertLessEqual(sum(second.data["estimated_tokens"].values()), 370)
        self.assertNotIn("estimated_bytes", second.data)
        with self.assertRaises(api.ContextBudgetExceeded):
            await api.run_turn(
                user_text,
                Scripted(ANSWER),
                tools=[tool],
                system_prompt="说明",
                budget=api.ContextBudget(420, 50),
            )

    async def test_background_extraction_has_a_separate_run_budget(self):
        provider = Scripted(
            api.AssistantMessage("已提交", usage=api.TokenUsage(30000, 1)), ANSWER
        )
        await api.run_agent(
            "项目青禾使用蓝图",
            provider,
            **self.scope,
            record_runs=True,
            memory_policy=api.MemoryPolicy(write="review"),
            limits=api.TokenLimits(run=30500),
        )
        self.assertEqual(len(provider.calls), 1)
        self.assertTrue(api.list_runs(**self.scope)[0].committed)
        self.assertEqual(api.usage_summary(**self.scope)[0].requests, 1)
        self.assertEqual(
            (
                await api.session_memory(
                    policy=api.MemoryPolicy(write="review"), **self.scope
                )
            ).unprocessed,
            1,
        )
        with self.assertRaises(api.TokenLimitExceeded):
            await api.consolidate_memory(
                provider,
                **self.scope,
                record_runs=True,
                policy=api.MemoryPolicy(write="review"),
                limits=api.TokenLimits(run=1),
            )
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(
            (
                await api.session_memory(
                    policy=api.MemoryPolicy(write="review"), **self.scope
                )
            ).unprocessed,
            1,
        )
        self.assertFalse(api.list_runs(**self.scope)[0].committed)

    async def test_failed_request_preserves_pending_and_blocks_next_session_call(self):
        options = {
            **self.scope,
            "session_id": "keep",
            "limits": api.TokenLimits(session=32768),
            "budget": api.ContextBudget(32768, 18000),
        }
        with self.assertRaises(api.ProviderTimeout):
            await api.run_agent("超时", Scripted(api.ProviderTimeout()), **options)
        held = api.token_balance(**self.scope, session_id="keep")
        self.assertGreater(held.session_pending, 18000)
        self.assertEqual((held.session, held.project_pending), (0, 0))
        with self.assertRaisesRegex(api.TokenLimitExceeded, "会话"):
            await api.run_agent("下一问", Scripted(ANSWER), **options)
        self.assertEqual(held, api.token_balance(**self.scope, session_id="keep"))

    async def test_project_limit_covers_concurrent_sessions_before_model_await(self):
        ready, finish = asyncio.Event(), asyncio.Event()

        class Blocked:
            async def complete(self, messages, *, tools):
                ready.set()
                await finish.wait()
                return ANSWER

        limits = api.TokenLimits(project=32768, session=32768)
        settings = {
            **self.scope,
            "limits": limits,
            "budget": api.ContextBudget(32768, 18000),
        }
        pending = asyncio.create_task(
            api.run_agent("第一问", Blocked(), **settings, session_id="one")
        )
        try:
            await asyncio.wait_for(ready.wait(), timeout=2)
            denied = Scripted(ANSWER)
            with self.assertRaisesRegex(api.TokenLimitExceeded, "项目"):
                await api.run_agent("第二问", denied, **settings, session_id="two")
            self.assertFalse(denied.calls)
        finally:
            finish.set()
            await pending
        await api.run_agent("第三问", Scripted(ANSWER), **settings, session_id="two")
        counts = api.token_balance(**self.scope, session_id="two")
        self.assertEqual(
            (counts.project, counts.session, counts.project_pending), (42, 21, 0)
        )
        self.assertFalse(api.list_runs(**self.scope))

    async def test_budget_denial_is_local_and_never_counts_as_a_model_request(self):
        provider = Scripted(ANSWER)
        with self.assertRaises(api.TokenLimitExceeded):
            await api.run_agent(
                "预算不足",
                provider,
                **self.scope,
                record_runs=True,
                limits=api.TokenLimits(run=10),
            )
        self.assertFalse(provider.calls)
        self.assertFalse(api.usage_summary(**self.scope))
        (run,) = api.list_runs(**self.scope)
        self.assertFalse(run.committed)
        (reserve,) = (
            e
            for e in api.read_run(**self.scope, number=run.number)
            if e.kind == "budget.reserve"
        )
        self.assertEqual((reserve.status, reserve.data["blocked"]), ("error", "run"))

    async def test_partial_cache_reporting_never_turns_unknown_cost_into_zero(self):
        for cached in (0, None):
            reply = api.AssistantMessage(
                "好", usage=api.TokenUsage(100, 2, cached_tokens=cached)
            )
            await api.run_agent(
                "费用",
                Scripted(reply),
                **self.scope,
                record_runs=True,
                price=api.ModelPrice("simulator", "2", "4", "0"),
            )
        (row,) = api.usage_summary(**self.scope)
        self.assertEqual(
            (row.requests, row.reported, row.cache_reported, row.priced), (2, 2, 1, 1)
        )
        self.assertEqual(
            (row.cached_tokens, row.estimated_cny), (0, Decimal("0.000208"))
        )

    async def test_estimates_keep_original_rates_and_distinguish_missing_prices(self):
        price = api.ModelPrice(
            "simulator", input_cny="2", cached_cny="0.5", output_cny="6"
        )
        for rate in (
            price,
            api.ModelPrice("other", input_cny="8", output_cny="4"),
            api.ModelPrice("simulator", input_cny="1", output_cny="1"),
        ):
            await api.run_agent(
                "问题", Scripted(ANSWER), **self.scope, record_runs=True, price=rate
            )
        (first,) = api.usage_summary(**self.scope, number=1)
        self.assertEqual(first.estimated_cny, Decimal("0.000046"))
        (combined,) = api.usage_summary(**self.scope)
        self.assertEqual(
            (combined.estimated_cny, combined.priced, combined.requests),
            (Decimal("0.000067"), 2, 3),
        )
        (unknown,) = api.usage_summary(**self.scope, number=2)
        self.assertIsNone(unknown.estimated_cny)
        requests = [
            s for s in api.read_run(**self.scope, number=1) if s.kind == "model.request"
        ]
        self.assertEqual(requests[0].data["rates_cny"]["cached"], "0.5")

    async def test_all_spans_share_the_business_turn_even_before_session_open(self):
        events, spans = [], []
        await api.run_agent(
            "提问",
            Scripted(ANSWER),
            **self.scope,
            on_trace=spans.append,
            on_event=events.append,
        )
        self.assertEqual({s.turn_id for s in spans}, {events[0].turn_id})
        self.assertEqual(len({s.run_id for s in spans}), 1)
        (request,) = (s for s in spans if s.kind == "model.request")
        (step,) = (s for s in spans if s.span_id == request.parent_id)
        self.assertEqual(
            (step.kind, request.step, request.data["request"]), ("turn.step", 1, 1)
        )

    async def test_opt_in_history_is_scoped_and_sorted_without_mutating_the_profile_on_read(
        self,
    ):
        self.assertFalse(api.list_runs(**self.scope))
        self.assertFalse(self.home.exists())
        await api.run_agent("不记录", Scripted(ANSWER), **self.scope)
        self.assertFalse(api.list_runs(**self.scope))
        raw = []
        await api.run_agent(
            "私密提问",
            Scripted(ANSWER),
            **self.scope,
            record_runs=True,
            on_trace=raw.append,
            session_id="私密会话",
        )
        (run,) = api.list_runs(**self.scope)
        self.assertEqual((run.status, run.committed), ("ok", True))
        self.assertEqual((run.run_id, run.turn_id), (raw[-1].run_id, raw[-1].turn_id))
        self.assertGreaterEqual(run.elapsed_ms, run.answer_latency_ms)
        tree = api.read_run(**self.scope, number=run.number)
        self.assertEqual([s.span_id for s in tree], sorted(s.span_id for s in raw))
        self.assertEqual(tree[0].kind, "agent.total")
        self.assertNotIn("私密", repr((run, tree)))
        other = self.work / "other"
        other.mkdir()
        self.assertFalse(api.list_runs(home=self.home, workspace=other))
        self.assertFalse(
            api.read_run(home=self.home, workspace=other, number=run.number)
        )

    async def test_replay_distinguishes_rejection_and_failure_without_model_payloads(
        self,
    ):
        async def deny(call):
            return False

        reply = api.AssistantMessage(
            tool_calls=(
                api.ToolCall("private-id", "echo", '{"text":"private-args"}'),
                api.ToolCall("private-id2", "private-name", "{}"),
            )
        )
        policy = api.ToolPolicy({"echo": api.Permission.ASK}, confirm=deny)
        await api.run_agent(
            "private-question",
            Scripted(reply, ANSWER),
            **self.scope,
            record_runs=True,
            policy=policy,
        )
        (run,) = api.list_runs(**self.scope)
        spans = api.read_run(**self.scope, number=run.number)
        denied, failed = [s for s in spans if s.kind == "tool.execute"]
        self.assertEqual(
            (denied.data["name"], denied.data["outcome"]), ("echo", "tool.denied")
        )
        self.assertGreaterEqual(denied.data["approval_ms"], 0)
        self.assertEqual(
            (failed.data["name"], failed.data["reason"]), ("unknown", "unknown_tool")
        )
        self.assertNotIn("private", repr(spans))
        self.assertNotIn("terms", repr(spans))

    async def test_timeout_is_unreported_and_not_a_zero_token_success(self):
        with self.assertRaises(api.ProviderTimeout):
            await api.run_agent(
                "失败",
                Scripted(api.ProviderTimeout("private")),
                **self.scope,
                record_runs=True,
            )
        (run,) = api.list_runs(**self.scope)
        self.assertEqual(
            (run.committed, run.status, run.answer_latency_ms), (False, "error", None)
        )
        spans = api.read_run(**self.scope, number=run.number)
        (request,) = (s for s in spans if s.kind == "model.request")
        self.assertTrue(request.data["timeout"])
        self.assertNotIn("private", repr(spans))
        (main,) = api.usage_summary(**self.scope)
        self.assertEqual(
            (main.purpose, main.requests, main.reported, main.total_tokens),
            ("main", 1, 0, None),
        )

    async def test_learning_cancelled_after_commit_counts_main_and_learning_separately(
        self,
    ):
        await api.run_agent("其他", Scripted(ANSWER), **self.scope, record_runs=True)
        policy = api.MemoryPolicy(write="review")
        await api.run_agent(
            "请记住我喜欢青色",
            Scripted(ANSWER),
            **self.scope,
            session_id="subject",
            record_runs=True,
            memory_policy=policy,
        )
        with self.assertRaises(asyncio.CancelledError):
            await api.consolidate_memory(
                Scripted(asyncio.CancelledError()),
                **self.scope,
                policy=policy,
                record_runs=True,
            )
        latest, answer, _ = api.list_runs(**self.scope)
        self.assertEqual((latest.status, latest.committed), ("cancelled", False))
        self.assertTrue(answer.committed)
        main, learning = api.usage_summary(**self.scope, session_id="subject")
        self.assertEqual(
            (
                main.input_tokens,
                main.output_tokens,
                main.total_tokens,
                main.cached_tokens,
            ),
            (17, 4, 21, 8),
        )
        self.assertEqual(
            (
                learning.purpose,
                learning.requests,
                learning.reported,
                learning.cached_tokens,
            ),
            ("memory_extraction", 1, 0, None),
        )
        self.assertEqual(
            api.usage_summary(**self.scope, number=latest.number), [learning]
        )
        self.assertEqual(api.usage_summary(**self.scope)[0].total_tokens, 42)

    async def test_locked_store_does_not_break_answer_delivery_or_trace_subscriber(
        self,
    ):
        observed, answers = [], []
        with api.open_state(self.home) as lock:

            def contend(event):
                observed.append(event)
                if event.kind == "learning.after_turn":
                    lock.execute("BEGIN IMMEDIATE")

            with self.assertLogs("lepus_agent.observability", level="WARNING"):
                result = await api.run_agent(
                    "private",
                    Scripted(ANSWER),
                    **self.scope,
                    session_id="busy",
                    record_runs=True,
                    on_answer=answers.append,
                    on_trace=contend,
                )
            lock.rollback()
        self.assertEqual(
            (result, answers, observed[-1].kind), ("完成", ["完成"], "agent.total")
        )
        self.assertFalse(api.list_runs(**self.scope))
        with api.open_session(self.home, "busy", self.work) as session:
            self.assertEqual(session.load()[-1].content, "完成")

    async def test_text_false_cannot_accidentally_opt_into_diagnostics(self):
        with self.assertRaisesRegex(ValueError, "record_runs"):
            await api.run_agent(
                "不应发送", Scripted(ANSWER), **self.scope, record_runs="false"
            )
        self.assertFalse(self.home.exists())
