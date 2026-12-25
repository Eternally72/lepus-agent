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
            api.MemoryPolicy("auto", "explicit", False, True),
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
            "LEPUS_MEMORY_TOPICS": "false",
            "LEPUS_MEMORY_DOMAINS": "false",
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
                    topics=False,
                    domains=False,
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
        for name in ("TOPICS", "DOMAINS", "PROFILES", "GRAPH_WEIGHT", "GRAPH_HOPS"):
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

    def engine(self, **options):
        return api.MemoryEngine(
            self.db,
            self.home,
            self.workspace,
            "turn",
            api.MemoryPolicy(**options),
            now=self.now,
            on_trace=self.observe,
        )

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

    def test_request_wording_cannot_outrank_the_subject_in_a_single_slot(self):
        topic = self.store.record("My favorite weekend hobby is pottery.")
        filler = self.store.record(
            "I collect creative ideas and good ways to help my team."
        )
        question = "Can you suggest good creative ideas for pottery?"
        config = api.RetrievalConfig(candidate_limit=1, recall_limit=1, semantic=False)
        result = api.recall(
            self.store, question, automatic=True, graph=False, config=config
        )
        self.assertEqual([r.memory for r in result.hits], [topic])
        self.assertEqual(self.events[-1].data["topic_term_count"], 1)
        self.assertEqual(
            api.recall(self.store, question, graph=False, config=config).hits[0].memory,
            filler,
        )
        direct = self.store.record("已保存的别名", aliases=[question])
        self.assertEqual(
            api.recall(self.store, question, automatic=True, graph=False, config=config)
            .hits[0]
            .memory,
            direct,
        )

    def test_open_request_can_consider_a_nearby_paraphrase_but_exact_lookup_cannot(
        self,
    ):
        item = self.store.record("上周末我在山里参加了徒步。")
        other = self.store.record("去年我认识了新的同事。")
        scores = {item.rowid: 0.42, other.rowid: 0.28}

        def search(question, automatic):
            result = api.recall(
                self.store, question, automatic=automatic, dense=scores, graph=False
            )
            return [h.memory for h in result.hits]

        self.assertEqual(search("Can you suggest an outdoor adventure?", True), [item])
        self.assertEqual(search("Can you suggest an outdoor adventure?", False), [])
        self.assertEqual(search("Where did I spend Saturday?", True), [])
        self.assertEqual(search("What did you suggest last time?", True), [])

    def test_advice_can_prioritize_a_strong_paraphrase_with_one_slot(self):
        topic = self.store.record("I shape clay on a wheel every weekend.")
        incidental = self.store.record("I passed a pottery shop on the way to work.")
        result = api.recall(
            self.store,
            "Can you suggest pottery projects?",
            automatic=True,
            architecture="session",
            graph=False,
            dense={topic.rowid: 0.78, incidental.rowid: 0.32},
            config=api.RetrievalConfig(candidate_limit=1, recall_limit=1),
        )
        self.assertEqual([h.memory for h in result.hits], [topic])

    def test_vector_rank_and_gap_do_not_override_the_visible_candidate_budget(self):
        a, b, c, d, e = [
            self.store.record(text)
            for text in ("porcelain", "vase", "sculpture", "engraving", "textile")
        ]
        other = api.AtomicStore(self.db, self.root / "other", "elsewhere", now=self.now)
        hidden = other.record("private")
        dense = {
            m.rowid: score
            for m, score in (
                (hidden, 0.99),
                (b, 0.89),
                (a, 0.85),
                (c, 0.62),
                (d, 0.58),
                (e, 0.1),
            )
        }
        config = api.RetrievalConfig(semantic=True)
        result = api.recall(
            self.store, "porcelain", graph=False, dense=dense, config=config
        )
        data = self.events[-1].data
        self.assertEqual([h.memory for h in result.hits], [a, b, c, d])
        first, second, third, fourth = data["candidates"]
        self.assertEqual((first["lexical_rank"], first["semantic_rank"]), (1, 2))
        self.assertEqual((second["lexical_rank"], second["semantic_rank"]), (None, 1))
        self.assertEqual((third["semantic_rank"], fourth["semantic_rank"]), (3, 4))
        self.assertFalse(data["pruned"])
        for private in (hidden.id, e.id, "porcelain", "vase"):
            self.assertNotIn(private, str(data))
        quiet = api.AtomicStore(self.db, self.workspace, "quiet", now=self.now)
        self.assertEqual(
            api.recall(quiet, "porcelain", graph=False, dense=dense, config=config),
            result,
        )
        api.recall(
            self.store,
            "porcelain",
            graph=False,
            dense={hidden.rowid: 0.99, b.rowid: 0.89},
            config=replace(config, candidate_limit=1),
        )
        [excluded] = self.events[-1].data["pruned"]
        self.assertEqual(
            (excluded["id"], excluded["filtered"]), (b.id, "candidate_limit")
        )
        self.assertNotIn(hidden.id, str(self.events[-1].data))

    def test_semantic_matches_can_survive_incidental_wording_beyond_first_place(self):
        a = self.store.record("I have been to a national park.")
        b = self.store.record("I have seen the canyon at dawn.")
        c = self.store.record("I have read the morning paper.")
        result = api.recall(
            self.store,
            "What outdoor activities have I tried?",
            automatic=True,
            architecture="session",
            graph=False,
            dense={a.rowid: 0.81, b.rowid: 0.61, c.rowid: 0.18},
        )
        self.assertEqual({h.memory.id for h in result.hits}, {a.id, b.id})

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

    def test_layer_switches_source_limit_and_expiry(self):
        for turn, text in enumerate(("青禾确定采用蓝图", "青禾试用样板")):
            api.AtomicStore(self.db, self.workspace, str(turn), now=self.now).record(
                text, aliases=["青禾"], domain="绘图", valid_until=DAY
            )
        claim = api.declare(self.store, "语言=中文")
        self.assertEqual(self.events[-1].data["action"], "declare")
        for topics, domains, profiles, expected in (
            (False, False, False, ["L0", "L0"]),
            (True, False, False, ["L0", "L1"]),
            (False, True, False, ["L0", "L2"]),
            (False, False, True, ["L3", "L0", "L0"]),
            (True, True, False, ["L0", "L2"]),
            (True, True, True, ["L3", "L0", "L2"]),
        ):
            engine = self.engine(topics=topics, domains=domains, profiles=profiles)
            engine.prepare("青禾绘图语言")
            refs = engine.context_references()
            self.assertEqual([ref.level for ref in refs], expected)
            self.assertEqual(engine.references(), [ref.content for ref in refs])
            self.assertEqual(
                any((claim.id, 1) in ref.sources for ref in refs), profiles
            )
        engine = self.engine(retrieval=api.RetrievalConfig(max_sources=1))
        engine.prepare("青禾绘图")
        self.assertEqual([ref.level for ref in engine.context_references()], ["L3"])
        self.assertIn(
            "max_sources", {d["reason"] for d in self.events[-1].data["dropped"]}
        )
        self.day = 1
        self.assertFalse(api.topics(self.store))
        self.assertFalse(api.domains(self.store))
        self.assertEqual(len(api.profiles(self.store)), 1)
        self.assertFalse(any(self.transactions))

    def test_profiles_off_still_blocks_rejected_evidence(self):
        for turn, text in enumerate(("青禾用蓝色", "青禾首选蓝色")):
            api.AtomicStore(self.db, self.workspace, str(turn), now=self.now).record(
                text, aliases=["青禾"], signal="配色=蓝色"
            )
        (profile,) = api.profiles(self.store)
        policy = api.MemoryPolicy(profiles=False)
        api.review_profile(self.store, policy, profile.id, approve=False)
        engine = self.engine(profiles=False)
        engine.prepare("青禾")
        self.assertFalse(engine.references())
        self.assertIn(
            "conflict_or_rejected",
            {d["reason"] for d in self.events[-1].data["dropped"]},
        )
