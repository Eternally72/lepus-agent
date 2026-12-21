"""End-to-end source checks on tiny, isolated conversation imports."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from lepus_agent import api


class DialogueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "state"
        self.db = self.enterContext(api.open_state(self.home))
        self.events = []
        self.store = api.AtomicStore(self.db, self.root, "test", now=lambda: 10)
        self.entries = []

    def turn(self, text, speaker="user", session="a", **options):
        item = self.store.record(f"{speaker}: {text}", **options)
        self.entries.append((item, api.DialogueTurn(session, speaker, text)))
        return item

    def prepare(self, question, *, graph="auto", read="auto", index=None, **options):
        policy = api.MemoryPolicy(
            graph=graph, read=read, retrieval=api.RetrievalConfig(**options)
        )
        self.engine = api.MemoryEngine(
            self.db,
            self.home,
            self.root,
            "test",
            policy,
            now=lambda: 10,
            on_trace=self.events.append,
        )
        self.engine.prepare(question, dialogue=index or api.DialogueIndex(self.entries))
        return [hit.memory.id for hit in self.engine.snapshot.hits]

    def test_structured_import_can_recover_a_missing_link_without_faking_similarity(
        self,
    ):
        source = self.store.record("天池的管理部门为保护站。")
        target = self.store.record("保护站的当班日为周六。")
        index = api.DialogueIndex(
            [(m, api.DialogueTurn(m.id, "用户", m.content)) for m in (source, target)],
            similarity=lambda _: {0: 0.99},
        )
        self.assertEqual(
            self.prepare("天池的轮值安排是什么？", index=index), [source.id, target.id]
        )
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertIsNone(trace["selected"][1]["similarity"])
        self.assertEqual(trace["property_link"], [(source.id, 1), (target.id, 1)])

    def test_reply_can_supply_answer_without_lexical_overlap(self):
        anchor = self.turn("Where is the observatory?", "Mia")
        answer = self.turn("On the hill.", "Liam")
        self.turn("Behind the shop.", "Mia", "other")
        self.assertEqual(self.prepare("observatory"), [anchor.id, answer.id])
        self.assertEqual(
            self.engine.snapshot.hits[-1].path, (anchor.id, "adjacent", answer.id)
        )
        self.assertEqual(self.prepare("observatory", graph=False), [anchor.id])
        self.assertEqual(self.prepare("observatory", graph_max_sources=0), [anchor.id])
        self.prepare("observatory", max_sources=1)
        self.assertEqual(
            [r.sources for r in self.engine.context_references()], [((anchor.id, 1),)]
        )

    def test_shared_entity_then_reply_respects_path_depth_and_retraction(self):
        anchor = self.turn("I booked a ferry to Riverton.")
        pivot = self.turn("Where in Riverton?", session="b")
        last = self.turn("The north pier.", "assistant", "b")
        self.assertEqual(self.prepare("ferry", graph_hops=1), [anchor.id, pivot.id])
        self.assertEqual(self.prepare("ferry"), [anchor.id, pivot.id, last.id])
        self.assertEqual(
            self.engine.snapshot.hits[-1].path,
            (anchor.id, "shared_entity", pivot.id, "adjacent", last.id),
        )
        self.store.forget(pivot.id, 1)
        self.assertNotIn("pier", str(self.engine.references()))
        self.assertNotIn("Riverton", json.dumps([e.data for e in self.events]))

    def test_hubs_do_not_link_unrelated_sessions(self):
        items = [
            self.turn(f"Meet at Downtown for task{i}", session=str(i)) for i in range(7)
        ]
        self.assertEqual(self.prepare("task1"), [items[1].id])

    def test_semantic_hit_is_direct_and_low_or_invalid_scores_are_not_used(self):
        item = self.turn("My bicycle is red.")
        self.turn("My scooter is black.", session="b")
        self.turn("My car is white.", session="c")
        scorer = Mock(
            return_value={0: 0.88, 1: 0.1, 2: float("nan"), -1: 0.99, 10: 0.9}
        )
        index = api.DialogueIndex(self.entries, similarity=scorer)
        self.assertEqual(
            self.prepare("two-wheeler", graph=False, index=index), [item.id]
        )
        scorer.assert_called_once_with("two-wheeler")
        self.assertIsNone(self.engine.snapshot.hits[0].lexical_rank)
        self.assertTrue(self.engine.snapshot.hits[0].direct)
        self.assertIn("bicycle", str(self.engine.references()))

    def test_off_manual_and_stale_imports_do_not_run_the_scorer(self):
        item = self.turn("Copper is red.")
        scorer = Mock(side_effect=AssertionError)
        index = api.DialogueIndex(self.entries, similarity=scorer)
        for mode in ("off", "manual"):
            self.assertEqual(self.prepare("copper", read=mode, index=index), [])
        self.store.revise(item.id, 1, "Copper is orange.", correction=True)
        self.prepare("copper", index=index)
        self.assertIn("orange", str(self.engine.references()))
        self.assertNotIn("red.", str(self.engine.references()))

    def test_workspace_and_time_are_checked_before_similarity(self):
        self.turn("Private mountain trip")
        index = api.DialogueIndex(
            self.entries, similarity=Mock(side_effect=AssertionError)
        )
        for workspace, now in ((self.root / "another", 20), (self.root, 9)):
            store = api.AtomicStore(
                self.db, workspace, "check", now=lambda now=now: now
            )
            self.assertIsNone(index.recall(store, "trip", api.MemoryPolicy()))
        self.turn("Extra mountain trip")
        self.assertIsNone(index.recall(self.store, "trip", api.MemoryPolicy()))

    def test_identifiers_and_exact_aliases_still_use_existing_retriever(self):
        item = self.turn("Assigned CI-27", aliases=["订单"])
        self.turn("Another reply")
        index = api.DialogueIndex(
            self.entries, similarity=Mock(side_effect=AssertionError)
        )
        for term in ("CI-27", "订单"):
            self.assertEqual(self.prepare(term, index=index), [item.id])

    def test_preference_link_only_uses_same_session_user_statements(self):
        anchor = self.turn("Tell me about yarn")
        self.turn("I love silk.", "assistant")
        self.turn("Thanks!")
        preference = self.turn("I prefer cotton.")
        self.turn("I love wool.", session="b")
        self.assertEqual(
            self.prepare("Can you suggest yarn?", graph_neighbors=1, graph_hops=1),
            [anchor.id, preference.id],
        )
        self.assertIn(
            "recommendation", {ref.key for ref in self.engine.context_references()}
        )
        self.prepare("What yarn did you recommend?")
        self.assertNotIn(
            "recommendation", {ref.key for ref in self.engine.context_references()}
        )

    def test_rejects_duplicate_sources_and_mismatched_text(self):
        item = self.turn("Hello")
        with self.assertRaises(ValueError):
            api.DialogueIndex(self.entries * 2)
        with self.assertRaises(ValueError):
            api.DialogueIndex([(item, api.DialogueTurn("one", "user", "another body"))])
