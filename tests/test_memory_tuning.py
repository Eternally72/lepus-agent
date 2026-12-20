"""Independent experiments for extraction reliability and lifecycle ranking."""

import asyncio
import json
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from httpx2 import Request, Response
from openai import APIConnectionError, APIStatusError

from lepus_agent import api

DAY = 86400
SOURCE = "白鹭使用纸质清单"
ENTRY = {"content": SOURCE, "evidence": SOURCE, "kind": "fact"}
REPLY = api.AssistantMessage(json.dumps({"candidates": [ENTRY]}))


class TuningTests(unittest.TestCase):
    def test_cost_controls_are_optional_and_independent(self):
        for key in ("LEPUS_MEMORY_EXTRACTION_ECONOMY", "LEPUS_MEMORY_CACHE_HISTORY"):
            with self.assertRaises(ValueError):
                api.MemoryPolicy.from_values({key: "maybe"})
        policy = api.MemoryPolicy.from_values(
            {
                "LEPUS_MEMORY_EXTRACTION_ECONOMY": "true",
                "LEPUS_MEMORY_CACHE_HISTORY": "true",
            }
        )
        self.assertTrue(policy.cache_history and policy.extraction.economy)
        self.assertEqual(policy.write, "explicit")
        self.assertFalse(api.MemoryPolicy().cache_history)
        self.assertFalse(api.MemoryPolicy().extraction.economy)

    def test_environment_and_bounds(self):
        config = api.ExtractionConfig(4.5, 2, 0.1, 1000, 4)
        policy = api.MemoryPolicy.from_values(
            {
                **{
                    "LEPUS_MEMORY_EXTRACTION_" + k.upper(): str(v)
                    for k, v in asdict(config).items()
                },
                "LEPUS_MEMORY_FRESHNESS_WEIGHT": "0.10",
                "LEPUS_MEMORY_HALF_LIFE_PLAN": "7",
            }
        )
        self.assertEqual(policy.extraction, config)
        self.assertEqual(policy.retrieval.freshness_weight, 0.1)
        self.assertEqual(policy.retrieval.half_life_plan, 7)
        self.assertEqual(
            api.ExtractionConfig.from_values({}),
            api.ExtractionConfig(25, 1, 2, 8000, 3),
        )
        for name, value in (
            ("timeout", 0),
            ("timeout", float("nan")),
            ("retry_delay", -1),
            ("retry_delay", float("inf")),
            ("max_chars", 0),
            ("max_retries", True),
            ("max_retries", 4),
            ("max_candidates", 0),
            ("max_candidates", 11),
        ):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, name.upper()),
            ):
                replace(config, **{name: value})
        for name in ("freshness_weight", "confidence_weight", "importance_weight"):
            for value in (-1, float("inf"), float("nan"), True):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    api.RetrievalConfig(**{name: value})
        with self.assertRaises(ValueError):
            api.RetrievalConfig(freshness_weight=1, importance_weight=0.5)
        for kind in ("fact", "plan", "constraint", "decision", "preference"):
            with self.assertRaises(ValueError):
                api.RetrievalConfig(**{"half_life_" + kind: 0})

    def test_rank_weights_half_lives_and_review_share_the_same_clock(self):
        with api.open_state(None) as db:
            day = 0
            store = api.AtomicStore(db, Path("fixture"), "first", now=lambda: day * DAY)
            recent = store.record("画册使用红纸", importance=0.6)
            old = store.record("画册使用蓝纸")
            stable = store.record("活动结束", kind="event")
            # Preserve the BM25 tie-break order while refreshing the first record.
            day = 90
            store.rate(recent.id, 1, confirm=True)
            plain = api.RetrievalConfig(
                freshness_weight=0, importance_weight=0, confidence_weight=0
            )
            self.assertEqual(
                api.recall(store, "画册", config=plain).hits[0].memory, old
            )
            cfg = replace(plain, half_life_fact=45, freshness_weight=0.10)
            hit, second = api.recall(store, "画册", config=cfg).hits
            self.assertEqual(hit.memory.id, recent.id)
            self.assertAlmostEqual(second.signals.multiplier, 0.925)
            self.assertEqual(api.assess(stable, config=cfg).freshness, 1)
            self.assertEqual(store.review_due(config=cfg), [old])
            self.assertFalse(store.review_due())
            self.assertIsNone(
                api.recall(store, "画册", at=0, config=cfg).hits[0].signals
            )


class ExtractionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "data"
        self.db = self.enterContext(api.open_state(self.home))
        self.trace = []

    async def run_case(self, *steps, **options):
        self.trace.clear()
        replies = iter(steps)

        async def complete(messages, *, tools=()):
            if tools:
                return api.AssistantMessage("已提交")
            step = next(replies)
            if isinstance(step, BaseException):
                raise step
            if callable(step):
                return await step()
            return step

        config = api.ExtractionConfig(retry_delay=0, **options)
        model = Mock(complete=AsyncMock(side_effect=complete))
        result = await api.run_agent(
            SOURCE,
            model,
            home=self.home,
            workspace=self.work,
            memory_policy=api.MemoryPolicy(write="review", extraction=config),
            on_trace=self.trace.append,
        )
        self.assertEqual(result, "已提交")
        self.assertTrue(self.trace[-1].data["committed"])
        (extraction,) = [e for e in self.trace if e.kind == "memory.extraction"]
        self.assertEqual(model.complete.await_count, 1 + extraction.data["attempts"])
        return extraction.data, model

    async def test_economy_is_scoped_to_extraction_even_after_errors(self):
        from lepus_agent.provider.base import economy_request

        async def broken():
            self.assertTrue(economy_request.get())
            raise api.ProviderError("unavailable")

        with self.assertLogs("lepus_agent.memory.candidates", level="WARNING"):
            info, _ = await self.run_case(broken, economy=True)
        self.assertEqual(info["outcome"], "request_failed")
        self.assertFalse(economy_request.get())
        self.assertEqual(
            [
                (e.data["purpose"], e.data["economy"])
                for e in self.trace
                if e.kind == "model.request"
            ],
            [("main", False), ("memory_extraction", True)],
        )
        info, _ = await self.run_case(REPLY)
        self.assertEqual(info["count"], 1)
        self.assertFalse(
            any(e.data["economy"] for e in self.trace if e.kind == "model.request")
        )

    async def test_timeout_recovers_once_and_never_repeats_the_answer(self):
        async def stalled():
            await asyncio.Event().wait()

        info, provider = await self.run_case(stalled, REPLY, timeout=0.02)
        self.assertEqual(
            (info["attempts"], info["timeouts"], info["retries"], info["count"]),
            (2, 1, 1, 1),
        )
        self.assertEqual(
            [e.data["purpose"] for e in self.trace if e.kind == "model.request"],
            ["main", "memory_extraction", "memory_extraction"],
        )
        self.assertEqual(
            provider.complete.await_args_list[1], provider.complete.await_args_list[2]
        )
        self.assertEqual(len(api.pending(self.db, self.work, api.MemoryPolicy())), 1)

    async def test_transient_only_and_response_limits(self):
        for transient in (
            api.ProviderTimeout(),
            api.TransientProviderError(),
            ConnectionError(),
        ):
            info, _ = await self.run_case(transient, REPLY)
            self.assertEqual((info["attempts"], info["outcome"]), (2, "pending"))
        too_many = api.AssistantMessage(json.dumps({"candidates": [ENTRY, ENTRY]}))
        for invalid, options in (
            (api.ProviderError(), {}),
            (REPLY, {"max_chars": 5}),
            (too_many, {"max_candidates": 1}),
            (api.AssistantMessage("bad"), {}),
            (api.ProviderTimeout(), {"max_retries": 0}),
        ):
            with self.assertLogs("lepus_agent.memory.candidates"):
                info, provider = await self.run_case(invalid, REPLY, **options)
            self.assertEqual(info["attempts"], 1)
            self.assertIn(info["outcome"], ("request_failed", "invalid_response"))
            if "max_candidates" in options:
                self.assertIn(
                    "最多 1 条", provider.complete.await_args.args[0][0].content
                )

    async def test_single_json_fence_enters_normal_review_without_retry(self):
        for text in (
            f"```json\n{REPLY.content}\n```",
            f"  ```JSON\r\n{REPLY.content}\r\n```\n",
            f"```\n{REPLY.content}\n```",
        ):
            with self.subTest(text=text):
                info, _ = await self.run_case(api.AssistantMessage(text))
                self.assertEqual((info["outcome"], info["attempts"]), ("pending", 1))
                (item,) = api.pending(self.db, self.work, api.MemoryPolicy())
                self.assertEqual((item.content, item.evidence), (SOURCE, SOURCE))
                api.decide(
                    self.db, self.work, api.MemoryPolicy(), item.id, approve=False
                )

    async def test_fences_cannot_bypass_response_or_source_validation(self):
        def block(*entries):
            return "```json\n" + json.dumps({"candidates": entries}) + "\n```"

        valid = block(ENTRY)
        for text, options in (
            ("结果如下\n" + valid, {}),
            (valid + "\n结束", {}),
            (valid + "\n" + valid, {}),
            (valid[:-3], {}),
            (valid.replace("json", "python"), {}),
            ("```json\nnot JSON\n```", {}),
            (block({**ENTRY, "kind": "invalid"}), {}),
            (block({**ENTRY, "content": "密码=示例"}), {}),
            (block(ENTRY, ENTRY), {"max_candidates": 1}),
            (valid, {"max_chars": len(valid) - 1}),
        ):
            with (
                self.subTest(text=text, options=options),
                self.assertLogs("lepus_agent.memory.candidates"),
            ):
                info, _ = await self.run_case(api.AssistantMessage(text), **options)
                self.assertEqual(
                    (info["outcome"], info["attempts"]), ("invalid_response", 1)
                )
        with self.assertLogs("lepus_agent.memory.candidates"):
            fake = block({**ENTRY, "evidence": "另一条用户消息"})
            info, _ = await self.run_case(api.AssistantMessage(fake))
            self.assertEqual((info["outcome"], info["attempts"]), ("invalid_source", 1))
        self.assertFalse(api.pending(self.db, self.work, api.MemoryPolicy()))

    async def test_cancel_and_source_changes_abort_further_requests(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.run_case(asyncio.CancelledError(), REPLY)
        self.assertEqual(self.trace[-1].status, "cancelled")

        async def remove_source():
            turn = self.trace[-1].turn_id
            with self.db:
                self.db.execute("DELETE FROM turns WHERE turn_id=?", (turn,))
            raise api.ProviderTimeout()

        info, _ = await self.run_case(remove_source, REPLY)
        self.assertEqual((info["outcome"], info["attempts"]), ("source_changed", 1))
        self.assertFalse(api.pending(self.db, self.work, api.MemoryPolicy()))

    async def test_sdk_errors_retain_retry_classification(self):
        client = Mock()
        provider = api.OpenAIProvider(client, "fake")
        for code in (401, 403, 429, 500, 503):
            error = APIStatusError(
                "mock",
                response=Response(
                    code, request=Request("POST", "https://offline.invalid")
                ),
                body=None,
            )
            client.chat.completions.create = AsyncMock(side_effect=error)
            with self.assertRaises(api.ProviderError) as raised:
                await provider.complete([])
            self.assertEqual(
                isinstance(raised.exception, api.TransientProviderError),
                code in (429, 500, 503),
            )
        client.chat.completions.create = AsyncMock(
            side_effect=APIConnectionError(request=Mock(headers={}))
        )
        with self.assertRaises(api.TransientProviderError):
            await provider.complete([])
