import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.application.runtime import open_session
from lepus_agent.memory.engine import MemoryEngine
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.store import AtomicStore
from lepus_agent.memory.topics import describe_topics, topics


class TopicTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        first = self.enterContext(open_session(self.home, "s1", self.root))
        second = self.enterContext(open_session(self.home, "s2", self.root))
        self.a = AtomicStore(first.db, self.root, "turn1")
        self.b = AtomicStore(second.db, self.root, "turn2")

    def test_multi_session_overlapping_labels_and_grounded_injection(self):
        first = self.a.record("Python 3.14", aliases=["Lepus", "开发"], kind="decision")
        self.assertFalse(topics(self.a))
        second = self.b.record(
            "uv 管理项目", aliases=["lepus", "开发"], kind="constraint"
        )
        self.assertEqual(len(topics(self.a)), 2)
        [item] = topics(self.a, "LEPUS")
        self.assertEqual(item.count, 2)
        self.assertIn(first.id, item.describe())
        self.assertIn(second.id, item.describe())
        engine = MemoryEngine(self.a.db, self.home, self.root, "new", MemoryPolicy())
        engine.prepare("介绍 Lepus 的约定")
        prompt = "\n".join(engine.references())
        self.assertIn("L1 · lepus", prompt)
        self.assertEqual(prompt.count(first.content), 1)
        self.assertEqual(prompt.count(second.content), 1)
        self.b.revise(second.id, 1, "改用 poetry", correction=True)
        self.assertNotIn(second.content, str(engine.references()))
        [updated] = topics(self.a, "Lepus")
        self.assertNotEqual(item.revision, updated.revision)
        self.assertIn("改用 poetry", updated.describe())
        self.assertNotIn(second.content, updated.describe())
        self.a.forget(first.id, 1)
        self.assertFalse(topics(self.b))

    def test_project_and_global_are_never_combined(self):
        for shared in (True, False):
            for i in (1, 2):
                self.a.record(
                    f"{'global' if shared else 'private'} fact {i}",
                    aliases=["共享"],
                    global_scope=shared,
                )
        self.assertEqual(len(topics(self.a)), 2)
        other = AtomicStore(self.b.db, self.root / "other", "turn3")
        [only] = topics(other)
        self.assertEqual(only.workspace, "")
        self.assertNotIn("private", only.describe())
        self.assertIn("global", only.describe())

    def test_expiry_archive_and_repetition(self):
        self.a.record("约定甲", aliases=["协议"], valid_from=1)
        self.b.record("约定甲", aliases=["协议", "工作"], valid_from=1)
        self.assertFalse(topics(self.a))
        item = self.b.record("约定乙", aliases=["协议"], valid_from=1, valid_until=5)
        with patch("lepus_agent.memory.store.time", return_value=4):
            self.assertIn("约定乙", describe_topics(topics(self.a)))
            self.b.archive(item.id, 1)
            self.assertFalse(topics(self.a))
            self.b.archive(item.id, 1, restore=True)
            self.assertTrue(topics(self.a))
        self.assertFalse(topics(self.a))
