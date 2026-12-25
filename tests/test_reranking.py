"""Automatic memory retrieval as observed at the answering model."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent import api


class RerankingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "home"
        self.events = []
        self.provider = Mock(
            complete=AsyncMock(return_value=api.AssistantMessage("ok"))
        )
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.work, "seed")
            self.relevant = store.record("I make pottery on a wheel at home.")
            self.noise = store.record("The pottery shop has a pottery sale.")
            other = api.AtomicStore(db, self.work / "private", "seed")
            other.record("Secret pottery workshop.")

    async def ask(self, query="Can you suggest pottery projects?", **opts):
        self.events.clear()
        policy = api.MemoryPolicy(
            architecture="session",
            write="off",
            retrieval=api.RetrievalConfig(
                recall_limit=1, max_sources=1, rerank=True, **opts
            ),
        )
        await api.run_agent(
            query,
            self.provider,
            home=self.home,
            workspace=self.work,
            memory_policy=policy,
            on_trace=self.events.append,
        )
        return self.provider.complete.await_args.args[0][0].content

    def test_wide_candidates_still_require_visibility_and_respect_limits(self):
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.work, "read")
            hidden = api.AtomicStore(db, self.work / "other", "read").record("Clays")
            scores = {
                self.relevant.rowid: 0.29,
                self.noise.rowid: 0.27,
                hidden.rowid: 0.96,
            }

            def recall(wide):
                return api.recall(
                    store,
                    "Any suggestions for working with clay?",
                    graph=False,
                    automatic=True,
                    architecture="session",
                    dense=scores,
                    config=api.RetrievalConfig(wide_recall=wide, candidate_limit=1),
                ).hits

            self.assertFalse(recall(False))
            self.assertEqual(
                [hit.memory.id for hit in recall(True)], [self.relevant.id]
            )

    async def test_local_scores_apply_before_the_last_slot(self):
        from lepus_agent.memory.rerank import REVISION

        (self.home / "models" / REVISION).mkdir(parents=True)

        def score(directory, query, texts):
            self.assertEqual(set(texts), {self.relevant.content, self.noise.content})
            return [5.0 if "wheel" in text else -3.0 for text in texts]

        with patch("lepus_agent.memory.rerank.score", side_effect=score):
            prompt = await self.ask()
        self.assertIn(self.relevant.content, prompt)
        self.assertNotIn(self.noise.content, prompt)
        [event] = [e for e in self.events if e.kind == "memory.rerank"]
        self.assertEqual(event.data["scored"], 2)
        self.assertNotIn("pottery", str(event.data))

    async def test_missing_corrupt_and_nonfinite_models_restore_the_same_order(self):
        from lepus_agent.memory.rerank import REVISION

        plain = await self.ask()
        self.assertIn(self.noise.content, plain)
        (self.home / "models" / REVISION).mkdir(parents=True)
        self.assertEqual(plain, await self.ask())
        for value in ([], [1.0, float("nan")], [float("inf"), 0]):
            with patch("lepus_agent.memory.rerank.score", return_value=value):
                self.assertEqual(plain, await self.ask())
            [event] = [e for e in self.events if e.kind == "memory.rerank"]
            self.assertEqual(event.data["skipped"], "invalid_scores")

    async def test_forget_during_scoring_discards_stale_order(self):
        from lepus_agent.memory.rerank import REVISION

        (self.home / "models" / REVISION).mkdir(parents=True)

        def forget(directory, query, texts):
            with api.open_state(self.home) as db:
                store = api.AtomicStore(db, self.work, "remove")
                store.forget(self.relevant.id, 1)
            return [5.0 if "wheel" in text else -3.0 for text in texts]

        with patch("lepus_agent.memory.rerank.score", side_effect=forget):
            prompt = await self.ask()
        self.assertNotIn(self.relevant.content, prompt)
        self.assertIn(self.noise.content, prompt)
        [event] = [e for e in self.events if e.kind == "memory.rerank"]
        self.assertEqual(event.data["skipped"], "changed")

    async def test_timeout_is_reported_without_model_payload(self):
        from lepus_agent.memory.rerank import REVISION

        (self.home / "models" / REVISION).mkdir(parents=True)
        with patch(
            "lepus_agent.memory.rerank.score", side_effect=TimeoutError("private")
        ):
            self.assertIn(self.noise.content, await self.ask())
        [event] = [e for e in self.events if e.kind == "memory.rerank"]
        self.assertEqual(event.data["skipped"], "timeout")
        self.assertNotIn("private", str(event.data))

    async def test_cancellation_never_becomes_a_fallback_answer(self):
        from lepus_agent.memory.rerank import REVISION

        (self.home / "models" / REVISION).mkdir(parents=True)
        with (
            patch(
                "lepus_agent.memory.rerank.score", side_effect=asyncio.CancelledError
            ),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.ask()
        self.provider.complete.assert_not_called()
