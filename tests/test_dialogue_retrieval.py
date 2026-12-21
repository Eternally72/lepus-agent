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

    def test_trace_distinguishes_candidates_from_selected_without_text(self):
        left = self.turn("Who built the lighthouse?", "Lee")
        right = self.turn("The harbor staff.", "Ava")
        other = self.turn("The lighthouse is old!", "Lee", "other")
        picked = self.prepare("lighthouse", recall_limit=1)
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertCountEqual(trace["direct"], [(left.id, 1), (other.id, 1)])
        self.assertEqual(trace["expanded"], [(right.id, 1)])
        self.assertEqual([x["id"] for x in trace["selected"]], picked)
        self.assertNotIn("lighthouse", json.dumps(trace))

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

    def test_bridge_can_guide_search_without_using_an_answer_slot(self):
        pivot = self.turn("What did you collect at Elmwood?", "Ava")
        answer = self.turn("Seashells and driftwood.", "Leo")
        self.turn("What else did you collect at Elmwood?", "Ava", "b")
        other = self.turn("Amber.", "Leo", "b")
        self.assertCountEqual(
            self.prepare("What did Leo collect at Elmwood?", recall_limit=2),
            [answer.id, other.id],
        )
        self.assertNotIn("What did you", str(self.engine.references()))
        self.store.forget(pivot.id, 1)
        self.assertNotIn("Seashells", str(self.engine.references()))
        self.assertIn("Amber", str(self.engine.references()))

    def test_hubs_do_not_link_unrelated_sessions(self):
        items = [
            self.turn(f"Meet at Downtown for task{i}", session=str(i)) for i in range(7)
        ]
        self.assertEqual(self.prepare("task1"), [items[1].id])

    def test_named_subject_continues_across_sessions_with_a_small_fanout(self):
        self.turn("A nearby unrelated message.", "Mia")
        anchor = self.turn("I borrowed 《春江集》.", "Mia")
        self.turn("Great!", "Leo")
        end = self.turn("《春江集》 was by a poet from Suzhou.", "Mia", "b")
        self.assertIn(
            end.id, self.prepare("What books did Mia borrow?", graph_neighbors=2)
        )
        self.assertEqual(
            next(h.path for h in self.engine.snapshot.hits if h.memory == end),
            (anchor.id, "shared_entity", end.id),
        )

    def test_followup_uses_a_missing_relation_across_speakers(self):
        title = self.turn("I recommended 《The Glass River》.", "Kay")
        self.turn("I prefer mysteries.", "Sam", "b")
        reply = self.turn("I read that book you recommended.", "Sam", "c")
        self.turn("Let's go outside.", "Kay", "c")
        question = "Which book did Sam read on Kay's advice?"
        self.assertCountEqual(
            self.prepare(question, recall_limit=2), [reply.id, title.id]
        )
        self.assertNotIn(title.id, self.prepare(question, graph=False))
        self.assertNotIn(title.id, self.prepare(question, graph_max_sources=0))

    def test_topic_probe_uses_only_question_terms_and_keeps_original_cosine(self):
        first = self.turn("We spent Sunday climbing.", "Sam")
        second = self.turn("My newest hobby is kayaking.", "Sam", "b")
        question = "Which activities does Sam enjoy?"
        scorer = Mock(side_effect=[{0: 0.86}, {1: 0.85}])
        index = api.DialogueIndex(self.entries, similarity=scorer)
        self.assertCountEqual(
            self.prepare(question, index=index), [first.id, second.id]
        )
        self.assertEqual(scorer.call_count, 2)
        self.assertNotIn("kayaking", str(scorer.call_args_list))
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertEqual(trace["refined"], [(second.id, 1)])
        self.assertIsNone(
            next(h["similarity"] for h in trace["selected"] if h["id"] == second.id)
        )

    def test_disabled_fixed_or_zero_budget_never_calls_a_second_probe(self):
        self.turn("I enjoy swimming.", "Nora")
        question = "Which sports does Nora enjoy?"
        for options in (
            {"graph": False},
            {"graph": "on"},
            {"graph_weight": 0},
            {"graph_max_sources": 0},
        ):
            with self.subTest(options=options):
                scorer = Mock(return_value={0: 0.9})
                self.prepare(
                    question,
                    index=api.DialogueIndex(self.entries, similarity=scorer),
                    **options,
                )
                scorer.assert_called_once_with(question)

    def test_comparison_covers_each_speaker_before_more_of_the_same(self):
        one = self.turn("I visited Oslo.", "Amy")
        self.turn("I visited Rome.", "Amy", "b")
        other = self.turn("I visited the old harbor in Oslo.", "Tim", "c")
        self.assertCountEqual(
            self.prepare("Which cities have Amy and Tim both visited?", recall_limit=2),
            [one.id, other.id],
        )

    def test_neighbor_reinforces_a_direct_answer_without_hiding_its_origin(self):
        self.turn("Do you enjoy it?", "Lee")
        answer = self.turn("Very much, the scenery is perfect.", "Mia")
        self.turn("My sister has a new bike.", "Mia", "b")
        index = api.DialogueIndex(
            self.entries, similarity=lambda _: {0: 0.9, 1: 0.6, 2: 0.8}
        )
        self.assertEqual(
            self.prepare("Does Mia like cycling?", index=index, recall_limit=1),
            [answer.id],
        )
        self.assertTrue(self.engine.snapshot.hits[0].direct)

    def test_inventory_prioritizes_user_facts_over_repeated_advice(self):
        a = self.turn("I spent 20 dollars on bike repairs.")
        self.turn("For bike repairs you can buy these items.", "assistant")
        self.turn("Bike repairs can cost 20 dollars.", "assistant", "b")
        b = self.turn(
            "I paid 50 for the bike's brake service at the store.", "user", "c"
        )
        self.assertCountEqual(
            self.prepare(
                "How much did I spend in total on my bike repairs?", recall_limit=2
            ),
            [a.id, b.id],
        )

    def test_recalling_a_conversation_is_not_a_personal_inventory(self):
        self.turn("I joined a history tour.")
        self.turn("The guided tour included three galleries.", "assistant")
        self.prepare(
            "I was thinking of our earlier conversation. How many galleries were on the tour?"
        )
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertFalse(trace["multihop"])

    def test_chinese_speaker_and_two_hops_without_injecting_bridge(self):
        start = self.turn("李小明借阅了《流光》。", "李小明")
        bridge = self.turn("《流光》的译者是谁？", "小雨", "b")
        target = self.turn("林杉。", "李小明", "b")
        q = "李小明借阅了哪些作品？"
        self.assertEqual(self.prepare(q, recall_limit=2), [start.id, target.id])
        self.assertEqual(
            self.engine.snapshot.hits[1].path,
            (start.id, "shared_entity", bridge.id, "adjacent", target.id),
        )
        self.assertNotIn(target.id, self.prepare(q, graph_hops=1))

    def test_past_inventory_relaxes_age_but_preserves_current_lookup(self):
        old = self.turn("I visited an observatory.", "Mia")
        recent_store = api.AtomicStore(self.db, self.root, "later", now=lambda: 90_000)
        recent = recent_store.record("Mia: I visited an observatory yesterday.")
        self.entries.append(
            (
                recent,
                api.DialogueTurn("b", "Mia", "I visited an observatory yesterday."),
            )
        )
        index = api.DialogueIndex(self.entries)
        policy = api.MemoryPolicy(
            graph="auto", retrieval=api.RetrievalConfig(half_life_fact=1)
        )
        history = index.recall(
            recent_store, "List all observatories Mia visited", policy
        )
        current = index.recall(
            recent_store, "Which observatory did Mia visit recently?", policy
        )
        self.assertEqual(history.hits[0].memory.id, old.id)
        self.assertEqual(current.hits[0].memory.id, recent.id)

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
