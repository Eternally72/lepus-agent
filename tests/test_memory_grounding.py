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
            api.MemoryPolicy(strategy="cards", graph=graph),
            on_trace=self.events.append,
        )

    def test_named_field_filters_sibling_claims_from_atoms_and_summaries(self):
        fact = self.store.record("云岭集市的地址为东堤。", aliases=["云岭集市"])
        self.store.record("云岭集市的主办单位为南风社。", aliases=["云岭集市"])
        self.store.record("云岭集市分会的费用为十元。")
        for mode in (False, "auto"):
            engine = self.engine(mode)
            engine.prepare("请问云岭集市的费用是多少？")
            self.assertTrue(engine.snapshot.hits)
            self.assertFalse(engine.context_references())
            engine.prepare("云岭集市的地点在哪里？")
            self.assertEqual(
                [r.sources for r in engine.context_references()], [((fact.id, 1),)]
            )
            engine.prepare("请问云岭集市的地址和主办单位是什么？")
            self.assertIn("南风社", str(engine.references()))
            self.assertIn("东堤", str(engine.references()))
        self.assertIn(fact, [h.memory for h in api.recall(self.store, "云岭集市").hits])

    def test_time_qualifiers_do_not_substitute_another_event_or_hide_paragraphs(self):
        self.store.record("飞泉剧场的售票时间为周五。")
        engine = self.engine()
        engine.prepare("飞泉剧场的开演日期是哪天？")
        self.assertFalse(engine.references())
        engine.prepare("飞泉剧场的售票日期是哪天？")
        self.assertIn("周五", str(engine.references()))
        self.store.record("飞泉剧场的地址为西巷。开演定在周六。")
        engine.prepare("飞泉剧场的开演日期是哪天？")
        self.assertIn("周六", str(engine.references()))

    def test_indirect_lookup_uses_exact_entity_and_revalidates_its_bridge(self):
        supplier = self.store.record("山谷营地的供应商为千禾商行。")
        office = self.store.record("千禾商行的联系电话为67001234。")
        for i in range(28):
            self.store.record(f"千禾商行分部{i}的电话为123456。")
        self.store.record("千禾商行的电话为654321。", global_scope=True)
        for mode in (False, "auto"):
            engine = self.engine(mode)
            engine.prepare("请问山谷营地的供应商的电话是多少？")
            self.assertEqual(
                [r.sources for r in engine.context_references()],
                [((supplier.id, 1), (office.id, 1))],
            )
        self.store.revise(supplier.id, 1, "山谷营地的供应商为晴山农场。")
        self.assertNotIn("67001234", str(engine.references()))

    def test_indirect_schedule_requires_one_team_and_yields_to_direct_evidence(self):
        roster = self.store.record("巡检队的轮值时间为周六。")
        self.store.record("巡检队支部的值守日为周二。")
        team = self.store.record("海滨公园的维护团队为巡检队。")
        question = "海滨公园的排班表是什么？"
        for mode in (False, "auto"):
            engine = self.engine(mode)
            engine.prepare(question)
            self.assertEqual(
                [h.memory for h in engine.snapshot.hits[:2]], [team, roster]
            )
            self.assertIn("周六", str(engine.references()))
            self.assertNotIn("周二", str(engine.references()))

        self.store.record("海滨公园的管理部门为运营部。")
        engine.prepare(question)
        self.assertNotIn("周六", str(engine.references()))
        self.store.record("海滨公园的当班安排为周日。")
        engine.prepare(question)
        self.assertIn("周日", str(engine.references()))
        self.assertNotIn("周六", str(engine.references()))

    def test_three_facts_are_verified_and_budgeted_together(self):
        start = self.store.record("春江营地的供应商为青叶公司。")
        bridge = self.store.record("青叶公司的售后部门为滨湖小组。")
        end = self.store.record("滨湖小组的负责人为刘远。")
        self.store.record("青叶公司的负责人为王宁。")
        question = "春江营地的供应商的售后部门的负责人是谁？"
        engine = self.engine("auto")
        engine.prepare(question)
        self.assertEqual(
            [r.sources for r in engine.context_references()],
            [((start.id, 1), (bridge.id, 1), (end.id, 1))],
        )
        self.store.forget(bridge.id, 1)
        self.assertFalse(engine.references())

    def test_long_chain_does_not_mix_ambiguous_suppliers_or_scopes(self):
        self.store.record("星辰站的供应商为晴川公司。")
        self.store.record("晴川公司的服务部门为西北小组。")
        self.store.record("西北小组的负责人为柳明。", global_scope=True)
        question = "星辰站的供应商的服务部门的负责人是谁？"
        engine = self.engine("auto")
        engine.prepare(question)
        self.assertFalse(engine.references())

        self.store.record("西北小组的负责人为金华。")
        self.store.record("星辰站的供应商为山水公司。")
        engine.prepare(question)
        self.assertFalse(engine.references())

    def test_long_chain_does_not_overrun_a_small_budget(self):
        self.store.record("南港社的供应商为振华公司。")
        self.store.record("振华公司的工程部门为研发小组。")
        self.store.record("研发小组的电话为12345678。")
        for options in (
            {"max_sources": 2},
            {"recall_limit": 2},
            {"graph_hops": 1},
            {"graph_max_sources": 1},
        ):
            with self.subTest(options=options):
                policy = api.MemoryPolicy(
                    strategy="cards",
                    graph="auto",
                    retrieval=api.RetrievalConfig(**options),
                )
                engine = api.MemoryEngine(self.db, self.home, self.root, "read", policy)
                engine.prepare("南港社的供应商的工程部门的电话号码是多少？")
                self.assertFalse(engine.references())

    def test_neither_negated_links_nor_ambiguous_values_can_supply_a_roster(self):
        denial = self.store.record("甲岛的管理部门不是晴川公司。")
        self.store.record("晴川公司的轮值时间为周四。")
        engine = self.engine()
        query = "甲岛的排班安排是什么？"
        engine.prepare(query)
        self.assertNotIn("周四", str(engine.references()))
        self.store.revise(denial.id, 1, "甲岛的管理部门为晴川公司。")
        self.store.record("晴川公司的排班表为周三。")
        engine.prepare(query)
        self.assertFalse(engine.references())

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
