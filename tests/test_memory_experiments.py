"""External callers can run memory experiments using only the public surface."""

import json
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent import api

DAY = 86400


class ConfigurationTests(unittest.TestCase):
    def test_defaults_and_environment(self):
        self.assertEqual(
            api.MemoryPolicy.from_values({}),
            api.MemoryPolicy("auto", "explicit", "auto", True),
        )
        self.assertEqual(
            api.RetrievalConfig(), api.RetrievalConfig(20, 8, 8, 5, 2, 5, 100, 0.5)
        )
        config = api.RetrievalConfig(12, 6, 3, 2, 1, 4, 250, 0.25)
        values = {
            "LEPUS_API_KEY": "fixture",
            "LEPUS_MODEL": "mock",
            "LEPUS_BASE_URL": "http://example.invalid",
            "LEPUS_HOME": ".unused-fixture",
            "LEPUS_MAX_STEPS": "5",
            "LEPUS_MEMORY_PROFILES": "false",
            "LEPUS_MEMORY_GRAPH": "true",
            **{f"LEPUS_MEMORY_{k.upper()}": str(v) for k, v in asdict(config).items()},
        }
        with patch("lepus_agent.config.environment", return_value=values):
            settings = api.Settings.load()
            self.assertEqual(settings.max_steps, 5)
            self.assertEqual(
                settings.memory,
                api.MemoryPolicy(
                    graph=True,
                    retrieval=config,
                    profiles=False,
                ),
            )
            for value in ("0", "-1", "2.5", "nan"):
                values["LEPUS_MAX_STEPS"] = value
                with self.assertRaisesRegex(ValueError, "MAX_STEPS"):
                    api.Settings.load()

    def test_limits_and_invalid_settings(self):
        for field, upper in {
            "candidate_limit": 1000,
            "recall_limit": 100,
            "max_sources": 100,
            "graph_seeds": 100,
            "graph_hops": 5,
            "graph_neighbors": 50,
            "graph_timeout_ms": 5000,
        }.items():
            for value in (1, upper):
                api.RetrievalConfig(**{field: value})
            for value in (0, -1, True, 1.5, upper + 1):
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaisesRegex(ValueError, field.upper()),
                ):
                    api.RetrievalConfig(**{field: value})
        for weight in (0, 0.25, 1000):
            api.RetrievalConfig(graph_weight=weight)
        for value in (-1, float("nan"), float("inf"), float("-inf"), True, 1001):
            with self.assertRaisesRegex(ValueError, "GRAPH_WEIGHT"):
                api.RetrievalConfig(graph_weight=value)
        for name in ("PROFILES", "GRAPH_WEIGHT", "GRAPH_HOPS"):
            with self.assertRaisesRegex(ValueError, name):
                api.MemoryPolicy.from_values({"LEPUS_MEMORY_" + name: "invalid"})


class MemoryExperiments(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "profile"
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.day = 0
        self.events = []
        self.transactions = []
        self.store = self.enterContext(
            api.open_local_memory(
                self.home, workspace=self.workspace, now=self.now, on_trace=self.observe
            )
        )
        self.db = self.store.db

    def now(self):
        return self.day * DAY

    def observe(self, event):
        self.transactions.append(self.db.in_transaction)
        self.events.append(event)

    def test_invalid_clock_cannot_fall_back_to_wall_time_or_persist(self):
        for invalid in (None, float("inf"), float("nan"), True):
            store = api.AtomicStore(
                self.db, self.workspace, "clock", now=lambda v=invalid: v
            )
            with self.assertRaises(ValueError):
                store.record("不应保存")
            with self.assertRaises(ValueError):
                api.recall(store, "查询")
        self.assertFalse(self.store.recent(history=True))

    def test_paths_are_checked_before_opening_locks_or_storage(self):
        outside = self.root / "unrelated"
        outside.mkdir()
        home = self.root / "bad-profile"
        home.mkdir()
        for name in ("locks", "memories", "state.db"):
            link = home / name
            link.symlink_to(outside)
            with (
                self.assertRaises(ValueError),
                api.open_local_memory(home, workspace=self.workspace),
            ):
                self.fail("不应进入资料目录")
            link.unlink()
        self.assertFalse(list(outside.iterdir()))
        self.assertFalse(list(home.iterdir()))

    def test_business_clock_expiry_history_and_confirmation(self):
        plan = self.store.record(
            "雪山考察", kind="plan", occurred_at=-DAY, valid_until=30 * DAY
        )
        self.assertEqual(
            (plan.recorded_at, plan.valid_from, plan.occurred_at), (0, 0, -DAY)
        )
        for day in (10, 29):
            self.day = day
            (hit,) = api.recall(self.store, "雪山").hits
            self.assertAlmostEqual(hit.signals.freshness, 2 ** (-day / 30))
            self.assertEqual(api.assess(plan), hit.signals)
        checked = self.store.rate(plan.id, 1, confirm=True)
        self.assertEqual(checked.confirmed_at, 29 * DAY)
        self.assertEqual(api.assess(checked).freshness, 1)
        self.day = 30
        self.assertEqual(plan.status(), "expired")
        self.assertFalse(api.recall(self.store, "雪山").hits)
        self.assertFalse(self.store.recent())
        self.day = 60
        (historic,) = api.recall(self.store, "雪山", at=29 * DAY).hits
        self.assertIsNone(historic.signals)
        self.assertEqual(self.store.get(plan.id, at=0), historic.memory)
        self.assertFalse(api.recall(self.store, "雪山", at=30 * DAY).hits)

    def test_write_outcomes_commit_and_correction(self):
        store = self.store
        item = store.record("旧港", operation="op")
        self.assertEqual(store.record("旧港", operation="op"), item)
        self.assertEqual(store.record("旧港"), item)
        with self.assertRaises(ValueError):
            store.record("冲突", operation="op")
        self.assertEqual(self.events.pop().status, "error")
        self.day = 7
        store.revise(item.id, 1, "南港")
        self.day = 12
        store.revise(item.id, 2, "东港", correction=True)
        self.assertEqual(store.get(item.id, at=6 * DAY).content, "旧港")
        self.assertEqual(store.get(item.id, at=7 * DAY).content, "东港")
        self.assertEqual(
            store.get(item.id, history=True, version=2).status(), "corrected"
        )
        store.archive(item.id, 3)
        store.archive(item.id, 3, restore=True)
        store.forget(item.id, 3)
        self.assertFalse(store.recent(history=True))
        self.assertEqual(
            [e.data["outcome"] for e in self.events],
            [
                "created",
                "idempotent",
                "merged",
                "revised",
                "corrected",
                "archived",
                "restored",
                "forgotten",
            ],
        )
        self.assertEqual(self.events[0].data["operation_id"], "op")
        self.assertEqual(self.events[4].data["valid_from"], 7 * DAY)
        self.assertEqual(self.events[4].data["recorded_at"], 12 * DAY)
        self.assertFalse(any(self.transactions))
        count = len(self.events)
        self.db.execute("BEGIN")
        store.record("将回滚")
        self.db.rollback()
        self.assertEqual(len(self.events), count)

    def test_limits_graph_fallback_and_trace_parity(self):
        a = self.store.record("北岸通道", aliases=["CI-17"])
        b = self.store.record("渡轮", related_id=a.id)
        c = self.store.record("夜间航线", related_id=b.id)
        config = api.RetrievalConfig(
            candidate_limit=1,
            graph_hops=1,
            graph_neighbors=1,
            graph_seeds=1,
            recall_limit=1,
        )
        limited = api.recall(self.store, "CI-17", config=config)
        self.assertEqual([h.memory for h in limited.hits], [a])
        data = self.events[-1].data
        self.assertTrue(data["candidates"][0]["alias"])
        self.assertEqual(data["graph"]["seeds"], [(a.id, 1)])
        self.assertEqual(data["graph"]["added"], 1)
        self.assertEqual(data["ranked"][1]["filtered"], "recall_limit")
        self.assertEqual(data["ranked"][1]["path"], (a.id, "related_event", b.id))
        self.assertGreater(data["ranked"][1]["probability"], 0)
        self.assertEqual(data["returned"], [(a.id, 1)])
        config = replace(config, graph_hops=2, recall_limit=3)
        result = api.recall(self.store, "CI-17", config=config)
        self.assertEqual({h.memory.id for h in result.hits}, {a.id, b.id, c.id})
        quiet = api.AtomicStore(self.db, self.workspace, "quiet", now=self.now)
        self.assertEqual(api.recall(quiet, "CI-17", config=config), result)
        fallback = api.recall(self.store, "CI-17", config=config, graph_timeout=0)
        self.assertEqual(self.events[-1].data["graph"]["fallback"], "graph_timeout")
        lexical = api.recall(quiet, "CI-17", graph=False)
        self.assertEqual(fallback.hits, lexical.hits)
        self.assertEqual(
            api.recall(quiet, "CI-17", config=replace(config, graph_weight=0)), lexical
        )
        self.assertFalse(any(self.transactions))

    def test_cross_project_filtering_and_weak_overlap(self):
        other = self.root / "other"
        with api.open_registry(self.home, workspace=other) as registry:
            self.assertEqual(registry.workspace, str(other))
        foreign = api.AtomicStore(self.db, other, "foreign", now=self.now).record(
            "白鹭项目私有"
        )
        for name in ("新城项目", "西桥项目", "东桥项目"):
            self.store.record(name)
        query = "白鹭项目"
        api.recall(
            self.store,
            query,
            automatic=True,
            config=api.RetrievalConfig(candidate_limit=2),
        )
        data = self.events[-1].data
        self.assertEqual(data["candidate_count"], 2)
        self.assertEqual(data["weak_filtered"], 2)
        self.assertEqual(data["returned"], [])
        raw = json.dumps(asdict(self.events[-1]), ensure_ascii=False)
        for value in (query, foreign.id, foreign.content, str(self.root)):
            self.assertNotIn(value, raw)
