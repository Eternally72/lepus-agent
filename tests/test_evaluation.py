import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from lepus_agent.memory.evaluation import evaluate
from lepus_agent.memory.retrieval import recall
from lepus_agent.provider.base import AssistantMessage


class EvaluationTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_metrics_distinguish_missing_evidence_noise_and_leaks(self):
        report = await evaluate()
        self.assertEqual(report.cases, 15)
        self.assertTrue(report.isolated)
        results = {m.mode: m for m in report.metrics}
        plain, graph = results["bm25"], results["bm25+ppr"]
        self.assertEqual(results["empty"].recall, 0)
        self.assertEqual(plain.multihop, 0)
        self.assertEqual(graph.multihop, 1)
        adaptive = results["auto+adaptive+life"]
        self.assertEqual(adaptive.multihop, 1)
        self.assertEqual(adaptive.misses, [])
        self.assertGreater(results["bm25+life"].top1, plain.top1)
        full = results["auto+ppr+life"]
        self.assertEqual(full.recall, 1)
        self.assertEqual(full.temporal, 1)
        self.assertEqual(full.misses, [])
        self.assertEqual(plain.false_hits, 1)
        self.assertEqual(results["auto+life"].false_hits, 0)
        self.assertLess(full.noise, results["bm25+ppr+life"].noise)

    async def test_optional_model_receives_only_synthetic_context(self):
        def answer(messages, *, tools):
            system, user = messages
            self.assertEqual((system.role, user.role), ("system", "user"))
            self.assertFalse(tools)
            self.assertNotIn("私有说明", system.content)
            for expected in ("北辰石桥", "蓝厅"):
                if expected in system.content:
                    return AssistantMessage(expected + "。")
            return AssistantMessage("未知")

        provider = AsyncMock()
        provider.complete.side_effect = answer
        report = await evaluate(provider=provider)
        self.assertEqual(provider.complete.await_count, 4)
        self.assertEqual(
            [a.correct for a in report.answers], [False, False, True, True]
        )

    async def test_scope_violation_blocks_all_model_calls(self):
        def leak(*args, **kwargs):
            result = recall(*args, **kwargs)
            if not result.hits:
                return result
            first, *other = result.hits
            foreign = replace(first.memory, workspace="another-workspace")
            return replace(result, hits=(replace(first, memory=foreign), *other))

        provider = AsyncMock()
        with patch("lepus_agent.memory.evaluation.recall", side_effect=leak):
            report = await evaluate(provider=provider)
        self.assertFalse(report.isolated)
        self.assertFalse(report.answers)
        provider.complete.assert_not_awaited()
