import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.application.runtime import open_session
from lepus_agent.memory.graph import pagerank
from lepus_agent.memory.retrieval import recall
from lepus_agent.memory.store import AtomicStore


class GraphTests(unittest.TestCase):
    def test_probability_is_conserved_for_cycles_and_dangling_nodes(self):
        result = pagerank({1: 2, 2: 1}, {1: {2: 0.8, 3: 0.2}, 2: {1: 1}})
        self.assertAlmostEqual(sum(result.values()), 1)
        self.assertGreater(result[1], result[3])
        self.assertEqual(pagerank({2: 1}, {}), {2: 1})
        self.assertEqual(pagerank({}, {}), {})
        self.assertIsNone(pagerank({1: 1}, {1: {2: 1}}, iterations=1))
        with self.assertRaises(ValueError):
            pagerank({1: 1}, {1: {2: -1}})


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(open_session(self.root, "s")).db
        self.store = AtomicStore(self.db, self.root, "turn")
        self.cause = self.store.record("CI-17 的根因是上游依赖源间歇性超时。")
        self.event = self.store.record(
            "变更由流水线事件 CI-17 触发。",
            related_id=self.cause.id,
            relation="caused_by",
        )
        self.decision = self.store.record(
            "青禾已切换到离线构建。", related_id=self.event.id, relation="caused_by"
        )
        self.expired = self.store.record(
            "青禾原先采用云端构建。", valid_from=1, valid_until=2
        )
        other = AtomicStore(self.db, self.root / "other", "other")
        self.foreign = other.record("青禾的构建已切换到另一套服务。")
        self.short = self.store.record("默认使用中文回答，使用 uv 管理依赖。")
        with self.db:
            for item in (self.expired, self.foreign):
                self.db.execute(
                    "INSERT INTO memory_edges VALUES(?,?,?,?)",
                    (self.decision.rowid, item.rowid, "caused_by", 1),
                )
        self.query = "青禾为什么更换了构建方案？"

    def test_design_fixture_two_hops_and_filtered_edges(self):
        self.assertEqual(
            [h.memory for h in recall(self.store, self.query, graph=False).hits],
            [self.decision],
        )
        hits = recall(self.store, self.query).hits
        self.assertEqual(
            [h.memory for h in hits], [self.decision, self.event, self.cause]
        )
        self.assertEqual([round(h.probability, 3) for h in hits], [0.410, 0.328, 0.262])
        self.assertEqual(
            hits[-1].path,
            (self.decision.id, "caused_by", self.event.id, "caused_by", self.cause.id),
        )
        self.assertIsNone(hits[-1].lexical_rank)
        self.assertEqual(
            [h.memory for h in recall(self.store, "青禾 构建", at=1).hits],
            [self.expired],
        )
        self.assertEqual(
            {h.memory for h in recall(self.store, "青禾 构建", history=True).hits},
            {self.expired, self.decision},
        )

    def test_fallback_and_invalid_queries(self):
        with patch("lepus_agent.memory.retrieval.pagerank", return_value=None):
            result = recall(self.store, self.query)
        self.assertEqual(result.fallback, "not_converged")
        self.assertEqual(result.hits[0].memory, self.decision)
        self.assertEqual(
            recall(self.store, self.query, graph_timeout=0).fallback, "graph_timeout"
        )
        self.assertEqual(recall(self.store, '"_ OR NEAR(*').hits, ())
        self.assertEqual(recall(self.store, "不存在").hits, ())
        with self.assertRaises(ValueError):
            recall(self.store, " ")
        with self.assertRaises(ValueError):
            recall(self.store, self.query, at=0, history=True)

    def test_short_tokens_exact_aliases_and_boundaries(self):
        for q in ("UV", "中文", "文", "ｕｖ"):
            self.assertEqual(recall(self.store, q).hits[0].memory, self.short)
        item = self.store.record("状态甲", aliases=["A+B.2"])
        linked = self.store.record("状态乙", aliases=["a+b.2"])
        self.assertEqual(recall(self.store, "A+B.2").hits[0].memory, linked)
        self.assertEqual(recall(self.store, "态甲").hits[1].memory, linked)
        self.store.archive(item.id, 1)
        self.assertFalse(recall(self.store, "态甲").hits)

    def test_correction_and_forget_break_dependent_paths(self):
        self.store.revise(self.event.id, 1, "与流水线无关", correction=True)
        self.assertEqual(len(recall(self.store, self.query).hits), 1)
        self.assertFalse(recall(self.store, "触发").hits)
        self.assertEqual(
            recall(self.store, "触发", history=True).hits[0].memory.status(),
            "corrected",
        )
        self.store.forget(self.event.id, 2)
        self.assertFalse(recall(self.store, "触发", history=True).hits)
