"""Ground a destination only when both the traveller and day agree."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


class ItineraryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "state"
        self.db = self.enterContext(api.open_state(self.home))
        self.store = api.AtomicStore(self.db, self.root, "test", now=lambda: 10)
        self.place = self.store.record("星河读书会的地点是南岭图书馆。")
        self.store.record("小明周日要去体育馆。")
        self.store.record("小红周六要去科技馆。")
        self.store.record("小明下周六要去公园。")
        self.store.record("小明周六要从家里出发。")

    def prepare(self, query="小明周六要去哪里？", graph="auto", **config):
        policy = api.MemoryPolicy(
            strategy="cards",
            graph=graph,
            read="auto",
            retrieval=api.RetrievalConfig(**config),
        )
        self.engine = api.MemoryEngine(
            self.db, self.home, self.root, "test", policy, now=lambda: 10
        )
        self.engine.prepare(query)
        return [
            source for ref in self.engine.context_references() for source in ref.sources
        ]

    def test_event_and_place_are_one_revocable_unit(self):
        event = self.store.record("小明周六要参加星河读书会。")
        self.assertEqual(self.prepare(), [(event.id, 1), (self.place.id, 1)])
        self.store.forget(event.id, 1)
        self.assertFalse(self.engine.context_references())

    def test_direct_trip_needs_no_bridge(self):
        direct = self.store.record("小明周六打算去海洋馆。")
        self.assertEqual(self.prepare("小明周六去哪儿"), [(direct.id, 1)])

    def test_other_person_day_or_departure_does_not_answer_destination(self):
        self.assertEqual(self.prepare(), [])

    def test_ambiguous_or_tentative_schedule_cannot_supply_a_venue(self):
        self.store.record("小明周六可能参加星河读书会。")
        self.assertNotIn((self.place.id, 1), self.prepare())
        self.store.record("小明周六参加星河读书会。")
        self.store.record("小明周六出席科普讲座。")
        self.assertNotIn((self.place.id, 1), self.prepare())

    def test_no_orphan_if_budget_too_small_or_destination_ambiguous(self):
        self.store.record("小明周六准备参加星河读书会。")
        self.assertFalse(self.prepare(max_sources=1))
        self.assertFalse(self.prepare(recall_limit=1))
        self.store.record("星河读书会的会场是白云书店。")
        self.assertFalse(self.prepare())

    def test_does_not_expand_explicit_search_or_disabled_graph(self):
        self.store.record("小明周六要参加星河读书会。")
        for options in (
            {"graph": "off"},
            {"graph_weight": 0},
            {"graph_max_sources": 0},
        ):
            self.assertNotIn((self.place.id, 1), self.prepare(**options))
        hits = api.recall(self.store, "小明周六要去哪里？", graph="auto").hits
        self.assertNotIn(self.place, [h.memory for h in hits])
