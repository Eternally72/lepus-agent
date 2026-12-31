"""Reorder independent L0 lexical matches without manufacturing graph edges."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


class EvidenceOrderTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        db = self.enterContext(api.open_state(root / "state"))
        self.root, self.db = root, db
        self.events = []
        self.store = api.AtomicStore(
            db, root, "test", now=lambda: 10, on_trace=self.events.append
        )
        self.question = "Who designed the Seabird lighthouse?"
        self.anchor = self.note("Seabird", "The Seabird lighthouse is in Northport.")
        self.other = self.note("Harbor", "Another lighthouse was designed by Tom.")

    def note(self, name, text, **options):
        return self.store.record(name + "\n" + text, aliases=[name], **options)

    def test_semantic_match_survives_an_incidental_function_word(self):
        item = self.store.record("I went camping in the mountains.")
        query = "When was the hiking trip?"
        result = api.recall(self.store, query, automatic=True, dense={item.rowid: 0.74})
        self.assertEqual([h.memory for h in result.hits], [item])
        for weak in ({item.rowid: 0.3}, {}, {item.rowid: float("inf")}):
            self.assertFalse(
                api.recall(self.store, query, automatic=True, dense=weak).hits
            )

    def test_age_cannot_push_the_best_semantic_match_out_of_a_crowded_window(self):
        trip = self.store.record("I went camping in the mountains.", kind="plan")
        self.store.now = lambda: 366 * 86400
        for i in range(12):
            self.store.record(f"The camping equipment list contains {i} bowls.")
        result = api.recall(
            self.store,
            "When did I go camping?",
            automatic=True,
            dense={trip.rowid: 0.71},
            limit=4,
        )
        self.assertIn(trip, [h.memory for h in result.hits])

    def test_explicit_note_title_is_a_stronger_anchor_than_incidental_words(self):
        note = self.note("Silverstone", "Popular artists train here.")
        distractor = self.note(
            "School", "The new orchestra founder was born in Northport."
        )
        self.question = "Where was the new orchestra founder of Silverstone born?"
        self.assertEqual(self.search(graph="off")[0], distractor)
        self.assertEqual(self.search()[0], note)
        self.question = "Where was the new orchestra founder of Silverstonepark born?"
        self.assertEqual(self.search()[0], distractor)

    def search(self, automatic=True, graph="auto", **config):
        result = api.recall(
            self.store,
            self.question,
            automatic=automatic,
            graph=graph,
            config=api.RetrievalConfig(**config),
        )
        self.assertTrue(all(h.direct for h in result.hits))
        return [h.memory for h in result.hits]

    def test_follow_title_then_rare_name_with_fixed_slots(self):
        port = self.note("Northport", "The lighthouse belongs to Oaklight Trust.")
        architect = self.note(
            "Architect", "The Oaklight Trust hired Lisa for a lighthouse."
        )
        baseline = self.search(automatic=False)
        self.assertEqual(baseline[:2], [self.anchor, self.other])
        self.assertEqual(self.search()[:3], [self.anchor, port, architect])
        self.assertEqual(
            self.events[-1].data["note_pairs"],
            [(self.anchor.id, port.id), (port.id, architect.id)],
        )
        self.assertNotIn("Northport", json.dumps(self.events[-1].data))
        self.assertCountEqual(self.search(), baseline)
        self.assertEqual(self.search(graph_hops=1)[:3], [self.anchor, port, self.other])
        self.assertEqual(
            self.search(graph_max_sources=1)[:3], [self.anchor, port, self.other]
        )
        for opts in (
            {"graph": "off"},
            {"graph_weight": 0},
            {"graph_max_sources": 0},
        ):
            self.assertEqual(self.search(**opts), baseline)

    def test_no_cross_scope_substring_or_query_name_link(self):
        self.note("Northport", "The lighthouse is here.", global_scope=True)
        self.note("North", "The lighthouse is cold.")
        self.note("Travel", "A view of the Seabird.")
        self.assertEqual(self.search(), self.search(automatic=False))

    def test_repeated_alias_and_popular_name_cannot_resolve_a_reference(self):
        for i in range(4):
            self.note("Northport", f"The lighthouse is near neighborhood {i}.")
        self.assertEqual(self.search(), self.search(automatic=False))

    def test_ordinary_untitled_records_keep_their_order(self):
        self.store.record("The Northport coast has a lighthouse.")
        self.assertEqual(self.search(), self.search(automatic=False))

    def test_injection_revalidates_each_independent_note(self):
        port = self.note("Northport", "The lighthouse belongs to Oaklight Trust.")
        policy = api.MemoryPolicy(
            strategy="cards",
            read="auto",
            graph="auto",
            retrieval=api.RetrievalConfig(max_sources=2),
        )
        engine = api.MemoryEngine(
            self.db, self.root / "state", self.root, "test", policy, now=lambda: 10
        )
        engine.prepare(self.question)
        self.assertEqual(
            [r.sources[0] for r in engine.context_references()],
            [(self.anchor.id, 1), (port.id, 1)],
        )
        self.store.forget(port.id, 1)
        self.assertNotIn(port.id, str(engine.context_references()))
