"""Approval of a natural-language change needs a specific project and version."""

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent import api

REVIEW = api.MemoryPolicy(write="review")
OLD = "银杏流水线的主分支叫作 frost-v2。"
DAY = 86400


class DecisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.home = self.root / "home"
        self.db = self.enterContext(api.open_state(self.home))
        self.day = 0
        self.events = []
        self.store = api.AtomicStore(self.db, self.workspace, "host", now=self.now)
        self.transacting = []

    def now(self):
        return self.day * DAY

    def observe(self, event):
        self.events.append(event)
        self.transacting.append(self.db.in_transaction)

    def test_failed_read_does_not_publish_a_partial_source_list(self):
        style = "回答语言=简体中文"
        profile = self.store.record(
            style, kind="preference", signal=style, declared=True
        )
        branch = self.store.record(OLD)
        engine = api.MemoryEngine(
            self.db,
            self.home,
            self.workspace,
            "q",
            api.MemoryPolicy(strategy="cards"),
            now=self.now,
        )
        engine.prepare("银杏流水线的主分支是什么？")
        get = engine.store.get

        def busy(key, *args, **kwargs):
            if key == branch.id:
                raise sqlite3.OperationalError("busy")
            return get(key, *args, **kwargs)

        with (
            patch.object(engine.store, "get", side_effect=busy),
            self.assertLogs(level="WARNING"),
        ):
            self.assertFalse(engine.context_references())
        self.assertFalse(engine.source_versions())

        expected = {profile.id, branch.id}
        refs = engine.context_references()
        self.assertEqual({key for ref in refs for key, _ in ref.sources}, expected)
        self.assertEqual({row[0] for row in engine.source_versions()}, expected)

    async def test_explicit_prior_state_never_replays_a_correction(self):
        item = self.store.record("山石组的归档点是东楼。", aliases=["山石组"])
        self.day = 1
        revised = self.store.revise(
            item.id, 1, "山石组的归档点是北楼。", correction=True
        )
        self.day = 2
        current = self.store.revise(item.id, 2, "山石组的归档点是南楼。")
        engine = api.MemoryEngine(
            self.db,
            self.home,
            self.workspace,
            "ask",
            REVIEW,
            now=self.now,
            on_trace=self.observe,
        )
        for question in (
            "山石组变更前的归档点是哪里？",
            "Where was 山石组 before the change?",
        ):
            engine.prepare(question)
            refs = engine.context_references()
            self.assertEqual([r.sources for r in refs], [((item.id, revised.version),)])
            self.assertIn("北楼", refs[0].content)
            self.assertIn("历史", refs[0].content)
            self.assertNotIn("东楼", refs[0].content)
            self.assertNotIn("南楼", refs[0].content)
            self.assertEqual(engine.planned[0]["sources"], refs[0].sources)
        engine.prepare("之前提到的山石组归档点现在在哪？")
        self.assertEqual(
            engine.context_references()[0].sources, ((item.id, current.version),)
        )
        engine.prepare("山石组调整之前的归档点")
        self.store.archive(item.id, 3)
        self.assertFalse(engine.context_references())
