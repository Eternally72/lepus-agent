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
            strategy="cards",
            graph=graph,
            read=read,
            retrieval=api.RetrievalConfig(**options),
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

    def test_second_search_follows_a_new_topic_to_a_missing_speaker(self):
        anchor = self.turn("I play the marimba.", "Ava")
        self.turn("I repair the marimba.", "Max", "workshop")
        match = self.turn("I practise marimba on Fridays.", "Noah", "music")
        question = "Which instruments do Ava and Noah both play?"
        self.assertEqual(self.prepare(question), [anchor.id, match.id])
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertEqual(trace["supplemental"], [(match.id, 1)])
        self.assertNotIn("marimba", json.dumps(trace))
        self.assertEqual(
            self.engine.snapshot.hits[1].path, (anchor.id, "topic_link", match.id)
        )
        self.store.forget(anchor.id, 1)
        self.assertNotIn("Fridays", str(self.engine.references()))

    def test_inventory_fills_in_another_session_without_recursive_drift(self):
        anchor = self.turn("I packed the cobalt tent.", "Nora")
        next_item = self.turn("The cobalt tent came with a footprint.", "Nora", "b")
        self.turn("My footprint was in the snow.", "Nora", "c")
        question = "List all camping gear Nora packed."
        scorer = Mock(return_value={0: 0.9})
        self.assertEqual(
            self.prepare(
                question, index=api.DialogueIndex(self.entries, similarity=scorer)
            ),
            [anchor.id, next_item.id],
        )
        self.assertNotIn("cobalt", str(scorer.call_args_list))
        self.assertEqual(scorer.call_count, 2)
        for options in (
            {"graph": False},
            {"graph_max_sources": 0},
            {"graph_weight": 0},
        ):
            self.assertEqual(self.prepare(question, **options), [anchor.id])
        self.assertEqual(self.prepare("What did Nora pack recently?"), [anchor.id])

    def test_comparison_keeps_a_complete_pair_over_repeated_direct_matches(self):
        anchor = self.turn("I play marimba.", "Ava")
        self.turn("I play violin.", "Ava", "b")
        self.turn("I play trumpet.", "Ava", "c")
        shared = self.turn("I practise marimba every day.", "Noah", "d")
        self.turn("I sometimes play football.", "Noah", "e")
        question = "Which instruments do Ava and Noah both play?"
        self.assertCountEqual(
            self.prepare(question, recall_limit=2), [anchor.id, shared.id]
        )
        self.assertEqual(
            [r.sources[0][0] for r in self.engine.context_references()],
            [anchor.id, shared.id],
        )

    def test_inventory_preserves_distinct_answers_over_cross_session_repetitions(self):
        violin = self.turn("I play the violin.", "Ada")
        self.turn("Yes, I play the violin.", "Ada", "b")
        bass = self.turn("I play bass in an orchestra.", "Ada", "c")
        results = self.prepare("Which instruments does Ada play?", recall_limit=2)
        self.assertEqual(results, [violin.id, bass.id])

    def test_inventory_promotes_an_answer_to_a_relevant_question_over_a_reaction(self):
        self.turn("Which crafts do you practise?", "Ben")
        reply = self.turn("I weave baskets.", "Ada")
        self.turn("I like the crafts in that photo.", "Ada", "b")
        index = api.DialogueIndex(
            self.entries, similarity=lambda _: {0: 0.84, 1: 0.32, 2: 0.85}
        )
        self.assertEqual(
            self.prepare(
                "Which crafts does Ada practise?", index=index, recall_limit=1
            ),
            [reply.id],
        )

    def test_date_constraint_prioritizes_the_event_over_a_repeated_topic(self):
        expected = self.turn("I visited the observatory in 2024.", "Ada")
        self.turn("I visited the observatory in 2023.", "Ada", "b")
        self.turn("I returned to the observatory in 2023.", "Ada", "c")
        index = api.DialogueIndex(
            self.entries, similarity=lambda _: {0: 0.32, 1: 0.95, 2: 0.9}
        )
        self.assertEqual(
            self.prepare(
                "Which sites did Ada visit in 2024?", index=index, recall_limit=1
            ),
            [expected.id],
        )

    def test_history_prioritizes_concrete_experiences_over_general_preferences(self):
        trip = self.turn("I went sailing on the lake with my sister.", "Ada")
        self.turn("I love outdoor activities with family.", "Ada", "b")
        index = api.DialogueIndex(self.entries, similarity=lambda _: {0: 0.75, 1: 0.8})
        self.assertEqual(
            self.prepare(
                "Which activities has Ada done with family?",
                index=index,
                recall_limit=1,
            ),
            [trip.id],
        )

    def test_inventory_values_a_concrete_reply_over_repeated_mentions(self):
        self.turn("How was your weekend?", "Sam")
        answer = self.turn("I went sailing with friends.", "Ada")
        self.turn("Great news!", "Sam", "b")
        self.turn("I like outdoor activities.", "Ada", "b")
        index = api.DialogueIndex(self.entries, similarity=lambda _: {1: 0.77, 3: 0.55})
        self.assertEqual(
            self.prepare(
                "Which activities does Ada enjoy?", index=index, recall_limit=1
            ),
            [answer.id],
        )

    def test_family_activity_recall_finds_a_relative_beyond_a_literal_match(self):
        self.turn("I like family activities.", "Alex")
        answer = self.turn("We took my sister hiking.", "Alex", "b")
        self.turn("I took my sister shopping.", "Pat", "c")
        self.assertIn(
            answer.id,
            self.prepare("Which activities has Alex done with family?", recall_limit=2),
        )

    def test_followup_about_the_same_event_keeps_the_second_answer(self):
        start = self.turn("The workshop was amazing.", "Ada")
        self.turn("What did you choose?", "Leo")
        end = self.turn("I chose brass.", "Ada")
        self.turn("The workshop is sold out.", "Ada", "b")
        index = api.DialogueIndex(
            self.entries, similarity=lambda _: {0: 0.95, 2: 0.63, 3: 0.74}
        )
        self.assertEqual(
            self.prepare(
                "What did Ada choose at the workshop?", index=index, recall_limit=2
            ),
            [start.id, end.id],
        )

    def test_an_unrelated_session_cannot_supply_the_followup(self):
        start = self.turn("The workshop was amazing.", "Ada")
        self.turn("What did you choose?", "Leo", "b")
        self.turn("I chose brass.", "Ada", "b")
        other = self.turn("The workshop is sold out.", "Ada", "c")
        index = api.DialogueIndex(
            self.entries, similarity=lambda _: {0: 0.95, 2: 0.63, 3: 0.74}
        )
        self.assertEqual(
            self.prepare(
                "What did Ada choose at the workshop?", index=index, recall_limit=2
            ),
            [start.id, other.id],
        )

    def test_concrete_episode_can_be_probed_but_name_alone_cannot_displace_an_answer(
        self,
    ):
        best = self.turn("I visited the aquarium.", "Ava")
        episode = self.turn("I went kayaking.", "Ava", "other")
        self.turn("Thank you Ava.", "Ava", "misc")
        scores = Mock(side_effect=[{0: 0.9, 1: 0.7, 2: 0.6}, {0: 0.85}])
        index = api.DialogueIndex(self.entries, similarity=scores)
        self.assertEqual(
            self.prepare(
                "Which places has Ava visited?",
                index=index,
                candidate_limit=1,
                recall_limit=1,
            ),
            [best.id],
        )
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertEqual(trace["supplemental"], [(episode.id, 1)])
        self.assertEqual(trace["withheld"], [(episode.id, 1)])
        self.assertEqual(scores.call_count, 2)

    def test_elapsed_time_needs_two_events_even_when_a_reaction_starts_a_session(self):
        first = self.turn("I finished Maple last week.", "Ada")
        self.turn("Good news!", "Ben", "b")
        last = self.turn("I finished Cedar this week.", "Ada", "b")
        self.turn("I still miss working on Maple.", "Ada", "c")
        index = api.DialogueIndex(
            self.entries, similarity=lambda _: {0: 0.97, 2: 0.68, 3: 0.92}
        )
        self.assertEqual(
            self.prepare(
                "How many weeks elapsed between Ada completing Maple and Cedar?",
                index=index,
                recall_limit=2,
            ),
            [first.id, last.id],
        )

    def test_a_joint_event_does_not_ask_for_shared_interests(self):
        event = self.turn("I met Noah at the marimba recital.", "Ava")
        self.turn("I practise marimba every day.", "Noah", "d")
        self.assertEqual(
            self.prepare("Where did Ava and Noah meet at the recital?"), [event.id]
        )

    def test_an_inventory_probes_the_subject_when_questions_fill_the_shortlist(self):
        self.turn("Which crafts have you tried?", "Ben")
        self.turn("I have tried all the crafts.", "Charles", "b")
        answer = self.turn("My first attempt was weaving.", "Mia", "c")
        scorer = Mock(return_value={0: 0.9, 1: 0.7, 2: 0.65})
        result = self.prepare(
            "Which crafts has Mia tried?",
            index=api.DialogueIndex(self.entries, similarity=scorer),
            candidate_limit=1,
            recall_limit=1,
        )
        self.assertEqual(result, [answer.id])
        self.assertTrue(self.engine.snapshot.hits[0].direct)
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertEqual(trace["supplemental"], [(answer.id, 1)])
        self.assertEqual(trace["selected"][0]["similarity"], 0.65)

    def test_inventory_prioritizes_self_reports_over_echoed_questions(self):
        self.turn("What sports have you played?", "Alex")
        tennis = self.turn("I played tennis.", "Alex", "b")
        rugby = self.turn("I played rugby.", "Alex", "c")
        self.assertCountEqual(
            self.prepare("What sports has Alex played?", recall_limit=2),
            [tennis.id, rugby.id],
        )

    def test_topic_and_speaker_probes_share_one_non_recursive_shortlist(self):
        anchor = self.turn("I packed my cobalt tent.", "Nora")
        self.turn("My other choice was something else.", "Nora", "b")
        self.turn("A cobalt tent with pegs.", "Nora", "c")
        self.turn("Something else is not camping gear.", "Nora", "d")
        question = "List all items Nora packed."
        scorer = Mock(return_value={0: 0.95, 1: 0.6})
        got = self.prepare(
            question,
            candidate_limit=1,
            index=api.DialogueIndex(self.entries, similarity=scorer),
        )
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertEqual(len(trace["supplemental"]), 1)
        self.assertIn(anchor.id, got)
        self.assertEqual(len(got), 2)

    def test_inventory_can_recover_a_reply_outside_the_initial_graph_seeds(self):
        self.turn("Which awards did you win?", "Tom")
        a = self.turn("A silver medal.", "Mia")
        self.turn("Did you win more awards?", "Tom", "later")
        b = self.turn("Also an honourable mention.", "Mia", "later")
        self.turn("Did you win more awards this week?", "Tom", "third")
        self.turn("I bought boots.", "Mia", "fourth")
        question = "List all awards Mia won."
        self.assertCountEqual(
            self.prepare(question, graph_seeds=1, recall_limit=2), [a.id, b.id]
        )
        self.assertEqual(
            len(
                self.prepare(
                    question, graph_seeds=1, graph_max_sources=1, recall_limit=2
                )
            ),
            2,
        )
        self.assertEqual(sum(not hit.direct for hit in self.engine.snapshot.hits), 1)

    def test_history_looks_for_distinct_events_instead_of_habitual_restatements(self):
        self.turn("I visited parks.", "Lee")
        early = self.turn("I visited parks last week.", "Lee", "b")
        late = self.turn("Yesterday I visited parks.", "Lee", "c")
        self.assertCountEqual(
            self.prepare("List all parks Lee visited.", recall_limit=2),
            [early.id, late.id],
        )

    def test_future_plans_do_not_trigger_historical_supplements(self):
        plan = self.turn("I am planning to try indoor skating.", "Ali")
        self.turn("I watched indoor skating yesterday.", "Ali", "previous")
        self.assertEqual(
            self.prepare("What sports activity is Ali planning to try?"), [plan.id]
        )

    def test_confirmation_from_the_name_alone_does_not_expand_inventory(self):
        anchor = self.turn("I climbed Kings Peak.", "Lee")
        self.turn("Lee, thanks for calling.", "Lee", "b")
        scorer = Mock(side_effect=[{0: 0.9, 1: 0.49}, {0: 0.85, 1: 0.12}])
        self.assertEqual(
            self.prepare(
                "List all peaks Lee climbed.",
                candidate_limit=1,
                index=api.DialogueIndex(self.entries, similarity=scorer),
            ),
            [anchor.id],
        )

    def test_two_topics_share_slots_before_near_duplicate_evidence(self):
        first = self.turn("I won gold in music.", "Nora")
        self.turn("I won gold in music again.", "Nora", "repeat")
        other = self.turn("I won silver in science at our school fair.", "Nora", "fair")
        self.assertCountEqual(
            self.prepare(
                "Which medals has Nora won in music and science?",
                index=api.DialogueIndex(
                    self.entries, similarity=lambda _: {0: 0.95, 1: 0.92, 2: 0.45}
                ),
                recall_limit=2,
            ),
            [first.id, other.id],
        )

    def test_a_different_session_alone_cannot_displace_the_only_answer(self):
        answer = self.turn("I practise violin.", "Lee")
        noise = self.turn("I bought milk yesterday.", "Lee", "b")
        index = api.DialogueIndex(self.entries, similarity=lambda _: {0: 0.9, 1: 0.8})
        result = self.prepare(
            "List all instruments Lee has used.",
            candidate_limit=1,
            recall_limit=1,
            index=index,
        )
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertEqual(trace["supplemental"], [(noise.id, 1)])
        self.assertEqual(trace["withheld"], [(noise.id, 1)])
        self.assertEqual(result, [answer.id])

    def test_an_indirect_mention_cannot_displace_its_only_anchor(self):
        answer = self.turn("I packed a cobalt lantern.", "Lee")
        self.turn("I repaired the cobalt lantern yesterday.", "Lee", "b")
        self.assertEqual(
            self.prepare("List all items Lee packed.", recall_limit=1, graph_weight=1),
            [answer.id],
        )

    def test_a_missing_topic_can_be_found_later_in_the_same_session(self):
        first = self.turn("I won a music award.", "Nora")
        self.turn("Congratulations!", "Bo")
        self.turn("Thanks!", "Nora")
        second = self.turn("My science exhibition also received a prize.", "Nora")
        self.prepare(
            "List every music and science award Nora won.",
            candidate_limit=1,
            graph_hops=1,
        )
        trace = next(e.data for e in self.events if e.kind == "memory.dialogue")
        self.assertEqual(trace["supplemental"], [(second.id, 1)])
        self.assertEqual(
            [h.memory for h in self.engine.snapshot.hits[:2]],
            [first, second],
        )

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
            strategy="cards",
            graph="auto",
            retrieval=api.RetrievalConfig(half_life_fact=1),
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
