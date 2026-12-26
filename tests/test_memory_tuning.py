"""Independent experiments for extraction reliability and lifecycle ranking."""

import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from httpx2 import Request, Response
from openai import APIConnectionError, APIStatusError

from lepus_agent import api

DAY = 86400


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
        config = api.ExtractionConfig(4.5, 1000, 4)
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
            api.ExtractionConfig(25, 8000, 3),
        )
        for name, value in (
            ("timeout", 0),
            ("timeout", float("nan")),
            ("max_chars", 0),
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


class ProviderErrorTests(unittest.IsolatedAsyncioTestCase):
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
