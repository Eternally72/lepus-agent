import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch

from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_session
from lepus_agent.memory.display import describe_recall
from lepus_agent.memory.engine import MemoryEngine
from lepus_agent.memory.lifecycle import assess
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.profiles import declare
from lepus_agent.memory.retrieval import recall
from lepus_agent.memory.store import AtomicStore
from lepus_agent.terminal import memory_options, terminal_parser
from tests.legacy import schema_at

DAY = 86400


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.db = self.enterContext(open_session(self.home, "seed")).db
        self.store = AtomicStore(self.db, self.root, "origin")
        self.now = time()

    def record_old(self, text, days, **kwargs):
        with patch("lepus_agent.memory.store.time", return_value=self.now - days * DAY):
            return self.store.record(text, **kwargs)

    def test_time_is_an_explicit_read_signal_and_never_a_write(self):
        plan = self.record_old("书展安排", 30, kind="plan", confidence=0.8)
        event = self.record_old("书展结束", 2000, kind="event", confidence=0.8)
        pref = declare(self.store, "语言=中文")
        changes = self.db.total_changes
        self.assertAlmostEqual(assess(plan, self.now).freshness, 0.5)
        self.assertAlmostEqual(assess(plan, self.now + 30 * DAY).freshness, 0.25)
        self.assertEqual(assess(plan, self.now + 30 * DAY).confidence, 0.8)
        self.assertEqual(assess(event, self.now).freshness, 1)
        self.assertEqual(assess(pref, self.now + 900 * DAY).freshness, 1)
        for _ in range(3):
            recall(self.store, "书展")
        self.assertEqual(self.db.total_changes, changes)
        self.assertIsNone(self.store.get(plan.id).confirmed_at)

    def test_ranking_precedes_limit_with_or_without_expansion(self):
        recent = self.store.record(
            "青禾安排绿厅", kind="plan", valid_from=self.now - 121 * DAY
        )
        old = self.record_old("青禾安排蓝厅", 120, kind="plan", related_id=recent.id)
        for graph in (True, False):
            plain = recall(
                self.store, "青禾安排", graph=graph, lifecycle=False, limit=1
            )
            self.assertEqual(plain.hits[0].memory, old)
            adjusted = recall(self.store, "青禾安排", graph=graph, limit=1)
            self.assertEqual(adjusted.hits[0].memory, recent)
        result = recall(self.store, "青禾安排", graph_timeout=0)
        self.assertEqual(result.fallback, "graph_timeout")
        self.assertEqual(result.hits[0].memory, recent)
        self.assertIn("待复核", result.hits[1].reference())
        self.assertIn("基础分", describe_recall(result, explain=True))

    def test_importance_confidence_and_exact_aliases(self):
        favored = self.store.record("展台选择甲馆", importance=1)
        self.store.record("展台选择乙馆", confidence=0.1)
        self.assertEqual(recall(self.store, "展台选择").hits[0].memory, favored)
        exact = self.store.record(
            "关联名称", aliases=["展台选择"], importance=0, confidence=0
        )
        self.assertEqual(recall(self.store, "展台选择").hits[0].memory, exact)
        self.assertIn("可信度低", recall(self.store, "展台选择").hits[0].reference())
        self.assertEqual(len(self.store.review_due()), 2)

    def test_lone_generic_overlap_is_not_an_automatic_graph_seed(self):
        supplier = self.store.record("纸张短缺")
        manual = self.store.record("石榴活动手册", related_id=supplier.id)
        query = "雾谷活动日"
        self.assertEqual(
            [hit.memory for hit in recall(self.store, query).hits], [manual, supplier]
        )
        engine = MemoryEngine(
            self.db,
            self.home,
            self.root,
            "query",
            MemoryPolicy(strategy="cards", graph=True),
        )
        engine.prepare(query)
        self.assertEqual(engine.references(), [])
        for text in ("活动", "石榴活动"):
            self.assertEqual(
                recall(self.store, text, automatic=True).hits[0].memory, manual
            )
        labeled = self.store.record("专题目录", aliases=["活动"])
        self.assertEqual(
            recall(self.store, query, automatic=True).hits[0].memory, labeled
        )

    def test_historical_rank_and_status_do_not_use_new_ratings(self):
        original = self.record_old("琥珀项目旧版", 100, kind="plan")
        when = self.now - 30 * DAY
        self.store.rate(original.id, 1, confidence=0.1, confirm=True)
        self.store.revise(original.id, 1, "琥珀项目新版")
        at = recall(self.store, "琥珀项目", at=when)
        self.assertEqual(at.hits[0].memory.version, 1)
        self.assertIsNone(at.hits[0].signals)
        self.assertIn("active", describe_recall(at, explain=True))
        self.assertNotIn("待复核", describe_recall(at, explain=True))
        self.assertTrue(
            all(
                h.signals is None
                for h in recall(self.store, "琥珀项目", history=True).hits
            )
        )

    def test_reconfirmation_keeps_version_sources_and_expiry(self):
        old = self.record_old(
            "展览计划", 150, kind="plan", valid_until=self.now + 10 * DAY
        )
        self.assertEqual(self.store.review_due(), [old])
        update = self.store.rate(
            old.id, 1, importance=0.9, confidence=0.8, confirm=True
        )
        self.assertFalse(self.store.review_due())
        self.assertEqual(update.version, 1)
        self.assertEqual(self.store.sources(update), ["origin"])
        self.assertEqual(update.valid_until, old.valid_until)
        self.assertEqual(
            self.store.record(old.content, kind=old.kind, valid_until=old.valid_until),
            update,
        )
        with self.assertRaises(ValueError):
            self.store.record(
                old.content, kind=old.kind, valid_until=old.valid_until, importance=0
            )
        with (
            patch("lepus_agent.memory.store.time", return_value=self.now + 11 * DAY),
            self.assertRaises(ValueError),
        ):
            self.store.rate(old.id, 1, confirm=True)
        new = self.store.revise(old.id, 1, "新的展览计划")
        self.assertIsNone(new.confidence)
        self.assertIsNone(new.confirmed_at)
        self.assertEqual(new.importance, 0.9)
        with self.assertRaises(ValueError):
            self.store.rate(old.id, 1, importance=1)
        self.assertEqual(
            self.store.get(old.id, history=True, version=1).confidence, 0.8
        )

    def test_rating_validation_and_scope(self):
        item = self.store.record("观察")
        for bad in (True, "0.5", 1.1, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.store.rate(item.id, 1, importance=bad)
            with self.assertRaises(ValueError):
                self.store.record("非法", confidence=bad)
        with self.assertRaises(ValueError):
            self.store.rate(item.id, 1)
        other = AtomicStore(self.db, self.root / "other", "other")
        with self.assertRaises(ValueError):
            other.rate(item.id, 1, importance=1)
        shared = self.store.record("公开", global_scope=True)
        with self.assertRaises(ValueError):
            self.store.rate(shared.id, 1, confidence=1)
        self.store.rate(shared.id, 1, confidence=1, allow_global=True)
        self.store.archive(item.id, 1)
        with self.assertRaises(ValueError):
            self.store.rate(item.id, 1, confirm=True)

    def test_stale_markers_in_groups_and_live_snapshot_revalidation(self):
        old = self.record_old("旧场地", 120, kind="plan", aliases=["青禾"])
        self.store.record("新场地", aliases=["青禾"])
        engine = MemoryEngine(
            self.db, self.home, self.root, "query", MemoryPolicy(strategy="cards")
        )
        engine.prepare("青禾")
        self.assertIn("长期未确认", str(engine.references()))
        self.store.rate(old.id, 1, confirm=True)
        self.assertNotIn("长期未确认", str(engine.references()))

    def test_configuration_round_trip(self):
        self.assertFalse(
            MemoryPolicy.from_values({"LEPUS_MEMORY_LIFECYCLE": "false"}).lifecycle
        )
        args = terminal_parser("test", "test").parse_args(["--no-memory-lifecycle"])
        self.assertFalse(MemoryPolicy.from_values(memory_options(args)).lifecycle)
        with self.assertRaises(ValueError):
            MemoryPolicy.from_values({"LEPUS_MEMORY_LIFECYCLE": "sometimes"})

    def test_upgrade_v5_preserves_sources_and_defaults_to_unknown(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute(
                "CREATE TABLE turns(id INTEGER PRIMARY KEY,session_id TEXT,messages TEXT)"
            )
            with schema_at(5):
                migrations.migrate(db)
            with db:
                db.execute(
                    "INSERT INTO memories VALUES ('old',?,'fact',1,0)",
                    (str(self.root),),
                )
                db.execute("""INSERT INTO memory_versions
                    (id,memory_id,version,content,aliases,recorded_at,valid_from)
                    VALUES (1,'old',1,'旧记录','[]',1,1)""")
                db.execute(
                    "INSERT INTO memory_sources VALUES(1,'origin','op','digest')"
                )
            migrations.migrate(db)
            store = AtomicStore(db, self.root, "run")
            item = store.get("old")
            self.assertEqual(
                (item.importance, item.confidence, item.confirmed_at),
                (None, None, None),
            )
            self.assertEqual(store.sources(item), ["origin"])
            self.assertEqual(store.rate("old", 1, importance=0.4).importance, 0.4)
