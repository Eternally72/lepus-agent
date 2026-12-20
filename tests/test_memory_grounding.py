"""Evidence boundaries for automatic injection, independent of the answer model."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


class GroundingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.db = self.enterContext(api.open_state(self.home))
        self.store = api.AtomicStore(self.db, self.root, "write")
        self.events = []

    def engine(self, graph=False):
        return api.MemoryEngine(
            self.db,
            self.home,
            self.root,
            "read",
            api.MemoryPolicy(graph=graph),
            on_trace=self.events.append,
        )

    def test_provisional_fact_is_not_an_unrelated_requested_field(self):
        temporary = self.store.record(
            "云帆跑团 888E259 的临时联络点1为春树站。",
            aliases=["云帆跑团"],
            domain="运动",
        )
        for graph in (False, "auto"):
            engine = self.engine(graph)
            for name in ("云帆跑团", "运动"):
                engine.prepare(
                    f"请只给出结论或说明情况。\n帮我确认一下{name} 888E259 的碰头地点。"
                )
                self.assertTrue(engine.snapshot.hits)
                self.assertNotIn("春树站", str(engine.references()))
                self.assertIn(
                    "attribute_mismatch",
                    {r["reason"] for r in self.events[-1].data["dropped"]},
                )
            for q in (
                "云帆跑团 888E259 的临时联络点1是什么？",
                "云帆跑团 888E259 的联络点？",
                "888E259 的相关信息",
                "云帆跑团 888E259 的集合点和临时联络点？",
            ):
                engine.prepare(q)
                self.assertIn("春树站", str(engine.references()), q)
        self.assertEqual(self.store.get(temporary.id), temporary)

    def test_request_to_record_does_not_hide_the_source_attribute(self):
        self.store.record("请帮我记下来，巡演 PQ-784 的临时仓库是西楼。")
        self.store.record("请记住，巡演 PQ-784 的正式会场是南楼。")
        engine = self.engine()
        engine.prepare("没有足够依据时直接说明。\n巡演 PQ-784 的正式会场是哪里？")
        self.assertIn("南楼", str(engine.references()))
        self.assertNotIn("西楼", str(engine.references()))
        engine.prepare("巡演 PQ-784 的临时仓库是哪里？")
        self.assertIn("西楼", str(engine.references()))

    def test_alternate_spelling_and_multi_fact_remain_available(self):
        self.store.record("研讨会 AC-315 的备用仪器是蓝鲸。")
        self.store.record("研讨会 AC-315 的临时地址是西楼。最终会场是南楼。")
        engine = self.engine("auto")
        engine.prepare("研讨会 AC-315 的后备设备是什么？")
        self.assertIn("蓝鲸", str(engine.references()))
        engine.prepare("研讨会 AC-315 的最终会场在哪里？")
        self.assertIn("南楼", str(engine.references()))

    def test_name_and_year_require_distinct_support_without_hiding_facts(self):
        near = self.store.record("Marian reserved the meeting room in 2023.")
        engine = self.engine()
        for q in (
            "Which room did Marin reserve?",
            "Which room did Marian reserve in 2024?",
        ):
            engine.prepare(q)
            refs = engine.context_references()
            self.assertIn(near.id, {k for r in refs for k, _ in r.sources})
            self.assertIn("unmatched_detail", {r.key for r in refs})
            self.assertNotIn("Marin", str(self.events[-1].data))
        engine.prepare("Which room did Marian reserve in 2023?")
        self.assertNotIn(
            "unmatched_detail", {r.key for r in engine.context_references()}
        )
        engine.prepare("Which room did Marin reserve?")
        self.store.archive(near.id, 1)
        self.assertFalse(engine.context_references())

    def test_later_search_can_supply_a_missing_name_and_turn_reset_forgets_it(self):
        self.store.record("Marian reserved the meeting room.")
        engine = self.engine()
        question = "Which room did Marin reserve?"
        engine.prepare(question)

        def warnings():
            return [r.key for r in engine.context_references() if r.level == "fixed"]

        self.assertEqual(warnings(), ["unmatched_detail"])
        direct = self.store.record("Marin booked the music room.")
        engine.track([direct], search=True)
        self.assertEqual(warnings(), [])
        self.store.archive(direct.id, 1)
        engine.prepare(question)
        self.assertEqual(warnings(), ["unmatched_detail"])

    def test_different_record_is_not_a_fallback_for_explicit_property(self):
        self.store.record("云帆跑团 AC-3150 的出发时间是清晨。")
        self.store.record("云帆跑团 AC-315 的临时负责人是梅子。")
        for graph in (False, "auto"):
            engine = self.engine(graph)
            engine.prepare("云帆跑团 AC-315 的出发时间是什么？")
            self.assertFalse(engine.references())
            engine.prepare("云帆跑团 AC-315 和 AC-3150 的出发时间是什么？")
            self.assertIn("清晨", str(engine.references()))
