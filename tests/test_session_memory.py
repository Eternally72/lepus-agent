"""Session memory through public APIs and real isolated SQLite profiles."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


class SessionMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "home"
        self.db = self.enterContext(api.open_state(self.home))
        self.policy = api.MemoryPolicy(write="auto")
        self.model = Mock(complete=AsyncMock(return_value=api.AssistantMessage("好的")))
        self.options = {"home": self.home, "workspace": self.work}
        self.clock = 1800000000.0

    def now(self):
        return self.clock

    async def say(self, text, session="a", policy=None):
        self.model.complete.return_value = api.AssistantMessage("好的")
        await api.run_agent(
            text,
            self.model,
            session_id=session,
            memory_policy=policy or self.policy,
            now=self.now,
            **self.options,
        )

    async def view(self):
        return await api.session_memory(
            **self.options, policy=self.policy, now=self.now
        )

    async def process(self, draft=None, **options):
        if draft is None:
            draft = {"title": "", "summary": ""}
        self.model.complete.return_value = api.AssistantMessage(
            json.dumps(draft, ensure_ascii=False)
        )
        return await api.consolidate_memory(
            self.model, **self.options, policy=self.policy, now=self.now, **options
        )

    async def test_commit_is_durable_before_answer_observers(self):
        seen = []

        def check(_):
            seen.append(
                self.db.execute("SELECT COUNT(*) FROM memory_inbox").fetchone()[0]
            )

        await api.run_agent(
            "回家",
            self.model,
            session_id="s",
            memory_policy=self.policy,
            now=self.now,
            on_answer=check,
            **self.options,
        )
        self.assertEqual(seen, [1])

    async def test_limits_and_denials_do_not_consume_work(self):
        await self.say("开源周")
        self.model.reset_mock()
        await self.process(permissions={"memory_write": "deny"})
        with self.assertRaises(api.TokenLimitExceeded):
            await self.process(limits=api.TokenLimits(project=0))
        self.model.complete.assert_not_awaited()
        self.assertEqual((await self.view()).unprocessed, 1)

    async def test_extraction_has_separate_meter_and_revalidates_limits(self):
        from dataclasses import replace

        await self.say("私人来源不要写进日志")
        self.model.complete.return_value = api.AssistantMessage(
            '{"title":"","summary":""}', usage=api.TokenUsage(21, 6, 3)
        )
        await api.consolidate_memory(
            self.model,
            **self.options,
            policy=self.policy,
            now=self.now,
            record_runs=True,
            limits=api.TokenLimits(project=100000, session=100000),
        )
        [usage] = api.usage_summary(**self.options)
        self.assertEqual(
            (usage.requests, usage.total_tokens, usage.cached_tokens), (1, 27, 3)
        )
        self.assertEqual(api.token_balance(**self.options, session_id="a").session, 27)
        [run] = api.list_runs(**self.options)
        self.assertTrue(run.committed)
        self.assertNotIn("私人来源", str(run))
        await self.say("我在苏州出差，周三回程。")
        self.policy = replace(
            self.policy, extraction=replace(self.policy.extraction, max_chars=64)
        )
        with self.assertRaises(ValueError):
            await self.process({"title": "返程", "summary": "长" * 70})
        self.assertEqual((await self.view()).unprocessed, 1)

    async def test_short_or_cancelled_lease_does_not_consume_the_next_batch(self):
        import asyncio

        await self.say("准备出行")
        self.model.complete.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.process()
        self.model.complete.side_effect = None
        self.clock += 61
        await self.process()
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_refusal_never_sent_for_consolidation(self):
        await self.say("我打算买一台打印机。这只是假设，不要替我记下来。")
        await self.say("我的旧地址是月桥，别帮我存进记忆。")
        await self.say("别忘了帮我记住展览日期。")
        await self.process()
        data = json.loads(self.model.complete.await_args.args[0][-1].content)
        self.assertEqual(
            [r["user"] for r in data["turns"]], ["别忘了帮我记住展览日期。"]
        )

    async def test_structured_format_only_for_extraction(self):
        from dataclasses import replace

        from lepus_agent.provider.openai import OpenAIProvider
        from tests.test_provider import completion

        client = Mock()
        call = client.chat.completions.create = AsyncMock(
            return_value=completion({"content": '{"title":"","summary":""}'})
        )
        provider = OpenAIProvider(client, "fixture")
        for fmt in ["json_schema", "json_object", "text"]:
            await self.say("公开样本" + fmt)
            policy = replace(
                self.policy,
                extraction=api.ExtractionConfig.from_values(
                    {"LEPUS_MEMORY_EXTRACTION_FORMAT": fmt}
                ),
            )
            await api.consolidate_memory(
                provider, **self.options, policy=policy, now=self.now
            )
            request = call.await_args.kwargs
            self.assertEqual(
                request.get("response_format", {"type": "text"})["type"], fmt
            )
            if fmt == "json_schema":
                schema = request["response_format"]["json_schema"]
                self.assertTrue(schema["strict"])
                self.assertFalse(schema["schema"]["additionalProperties"])
                self.assertEqual(
                    set(schema["schema"]["required"]), {"title", "summary", "takeaway"}
                )
            await provider.complete([api.TextMessage("user", "对话")])
            self.assertNotIn("response_format", call.await_args.kwargs)

    async def test_timeout_retries_smaller_ordered_batches(self):
        for i in range(4):
            await self.say(f"第{i}个任务")
        self.model.complete.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await self.process()
        self.model.complete.side_effect = None
        self.clock += 61
        for i in (0, 2):
            await self.process()
            data = json.loads(self.model.complete.await_args.args[0][-1].content)
            self.assertEqual(
                [t["user"] for t in data["turns"]], [f"第{i}个任务", f"第{i + 1}个任务"]
            )
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_consolidation_prioritizes_complete_user_turns(self):
        self.model.complete.return_value = api.AssistantMessage("长" * 480)
        for i in range(18):
            await api.run_agent(
                f"第{i}处有变动",
                self.model,
                session_id="a",
                memory_policy=self.policy,
                now=self.now,
                **self.options,
            )
        await self.process()
        body = self.model.complete.await_args.args[0][-1].content
        self.assertLessEqual(len(body.encode()), 24000)
        self.assertEqual(
            [r["user"] for r in json.loads(body)["turns"]],
            [f"第{i}处有变动" for i in range(18)],
        )

    async def test_lease_is_per_session_until_the_slow_model_releases_it(self):
        import asyncio

        await self.say("我在杭州。")
        await self.say("周六回去。")
        await self.say("周一去成都。", "b")
        ready, finish = asyncio.Event(), asyncio.Event()

        async def hold(messages, *, tools):
            self.assertNotIn("成都", messages[-1].content)
            ready.set()
            await finish.wait()
            return api.AssistantMessage('{"title":"回家","summary":"周六计划回杭州。"}')

        first = asyncio.create_task(
            api.consolidate_memory(
                Mock(complete=hold), policy=self.policy, now=self.now, **self.options
            )
        )
        try:
            await asyncio.wait_for(ready.wait(), timeout=2)
            self.assertEqual(
                await self.process({"title": "成都", "summary": "周一计划去成都。"}), 1
            )
            request = self.model.complete.await_args.args[0][-1].content
            self.assertNotIn("杭州", request)
            self.assertIn("成都", request)
            self.assertEqual(await self.process(), 0)
            # Another writer can commit while the first model is still running.
            await self.say("航班改到周日。")
        finally:
            finish.set()
            await first
        view = await self.view()
        self.assertEqual(view.unprocessed, 1)
        self.assertEqual({i.session_id for i in view.summaries}, {"a", "b"})
        await self.process({"title": "回家", "summary": "周日回杭州。"})
        self.assertIn(
            "周六计划回杭州", self.model.complete.await_args.args[0][-1].content
        )
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_lost_lease_cannot_publish_over_a_retry(self):
        await self.say("试验在金竹研究所进行。")

        async def slow(*args, **kwargs):
            self.clock += 360
            self.assertEqual(
                await self.process(
                    {"title": "试验", "summary": "试验场地为金竹研究所。"}
                ),
                1,
            )
            return api.AssistantMessage('{"title":"超时","summary":"过期回复"}')

        with self.assertRaisesRegex(ValueError, "租约"):
            await api.consolidate_memory(
                Mock(complete=slow), policy=self.policy, now=self.now, **self.options
            )
        [current] = (await self.view()).summaries
        self.assertEqual(current.title, "试验")
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_long_user_input_advances_in_bounded_pages_without_gaps(self):
        original = ('海鸥。月湾\t苏溪\\"🚲\n' * 2030) + "最后一站清河。"
        with api.open_session(self.home, "large", self.work) as session:
            session.record_event(
                api.RunEvent("turn.completed", "large", "long-turn"),
                [api.TextMessage("user", original), api.AssistantMessage("好")],
                enqueue_at=self.now(),
                raw_allowed=True,
            )
        parts = []
        for n in range(12):
            if not (await self.view()).unprocessed:
                break
            await self.process({"title": "路线", "summary": f"读完第 {n + 1} 页。"})
            raw = self.model.complete.await_args.args[0][-1].content
            self.assertLessEqual(len(raw.encode()), 24000)
            data = json.loads(raw)
            if n:
                self.assertIn(f"第 {n} 页", data["previous"]["summary"])
            [row] = data["turns"]
            parts.append(row["user"])
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), original)
        self.assertEqual(len((await self.view()).summaries), 1)
        self.assertEqual((await self.view()).unprocessed, 0)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM memory_history_fts").fetchone()[0], 1
        )

    async def test_stale_forget_cannot_erase_the_new_revision_or_future_turns(self):
        await self.say("原定下周二寄往湖州。")
        await self.process({"title": "寄件", "summary": "下周二寄件，目的地湖州。"})
        [old] = (await self.view()).summaries
        await self.say("改成嘉兴，周二不变。")
        await self.process({"title": "寄件", "summary": "下周二寄往嘉兴。"})
        [live] = (await self.view()).summaries
        await self.say("新的议题是海鸥观测。")
        for number in (old.id, True, 0, 2**63):
            with self.assertRaises(ValueError):
                api.forget_summary(number, **self.options)
        for locked in (api.MemoryPolicy(read="off"), api.MemoryPolicy(write="off")):
            with self.assertRaises(ValueError):
                api.forget_summary(live.id, policy=locked, **self.options)
        with self.assertRaises(ValueError):
            api.forget_summary(
                live.id, home=self.home, workspace=self.work / "elsewhere"
            )
        self.assertEqual(api.forget_summary(live.id, **self.options), 2)
        state = await self.view()
        self.assertFalse(state.summaries)
        self.assertEqual(state.unprocessed, 1)
        self.assertFalse(await api.search_history("嘉兴", **self.options))
        self.assertEqual(len(await api.search_history("海鸥", **self.options)), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM turns").fetchone()[0], 3)

    async def test_review_configuration_never_implies_consent_to_auto_publish(self):
        for terminal in (True, False):
            policy = api.MemoryPolicy.from_values(
                {"LEPUS_MEMORY_WRITE": "review"}, terminal=terminal
            )
            self.assertEqual(policy.write, "explicit")
            await self.say("旧配置只同意先审核", policy=policy)
        self.assertFalse((await self.view()).unprocessed)
        self.assertFalse(await api.search_history("旧配置", **self.options))

    async def test_a_quoted_summary_is_not_copied_back_into_the_archive(self):
        text = "蓝杉的验收地点是西溪科技展览馆。"
        await self.say("蓝杉项目在西溪科技展览馆验收。")
        await self.process({"title": "蓝杉验收", "summary": text})
        [source] = (await self.view()).summaries
        for prompt in ("蓝杉验收呢？", "再说一次。"):
            self.model.complete.return_value = api.AssistantMessage("回复如下。" + text)
            await api.run_agent(
                prompt,
                self.model,
                session_id="other",
                memory_policy=self.policy,
                **self.options,
            )
        self.assertEqual(api.forget_summary(source.id, **self.options), 1)
        self.assertFalse(await api.search_history("展览馆", **self.options))
        self.assertTrue(await api.search_history("再说", **self.options))
        await self.process()
        body = json.loads(self.model.complete.await_args.args[0][-1].content)
        self.assertEqual([entry["assistant"] for entry in body["turns"]], ["", ""])
        self.assertNotIn("展览馆", str(body))
