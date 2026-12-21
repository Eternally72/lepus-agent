import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

from lepus_agent.application.runtime import open_session
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import TextMessage
from lepus_agent.sessions.history import list_sessions, read_history
from tests.legacy import schema_at


class MigrationTests(unittest.TestCase):
    def test_upgrade_bounds_record_work_and_keeps_versioned_duplicates(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        with schema_at(37), open_session(home, "old") as session:
            store = AtomicStore(session.db, home, "old")
            item = store.record("原方案")
            current = store.revise(item.id, 1, "新方案")
            for i in range(1000):
                store.record(f"项目进度 {i}")

        with open_session(home, "next") as session:
            store = AtomicStore(session.db, home, "next")
            # Count SQLite work instead of depending on wall time or a query plan.
            steps = 0

            def progress():
                nonlocal steps
                steps += 1000
                return 0

            session.db.set_progress_handler(progress, 1000)
            try:
                added = store.record("原方案")
                merged = store.record("新方案")
            finally:
                session.db.set_progress_handler(None, 0)
            self.assertNotEqual(added.id, item.id)
            self.assertEqual(merged, current)
            self.assertEqual(set(store.sources(merged)), {"old", "next"})
            self.assertLess(steps, 10000)

    def test_existing_turns_survive_upgrade_and_new_sessions_are_scoped(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        old = TextMessage("user", "old")
        with closing(sqlite3.connect(home / "state.db")) as db, db:
            db.execute(
                "CREATE TABLE turns(id INTEGER PRIMARY KEY,session_id TEXT,messages TEXT)"
            )
            db.execute(
                """INSERT INTO turns VALUES(1,'s','[{"role":"user","content":"old"}]')"""
            )
        a, b = home / "a", home / "b"
        self.assertEqual(read_history(home, "s", a), [old])
        with open_session(home, "s", a) as session:
            self.assertEqual(session.load(), [old])
            session.append_turn([TextMessage("user", "private")])
        with open_session(home, "s", b) as session:
            self.assertEqual(session.load(), [old])
            self.assertGreaterEqual(
                session.db.execute("PRAGMA user_version").fetchone()[0], 2
            )
        self.assertEqual(list_sessions(home, b)[0].turns, 1)
        self.assertEqual(list_sessions(home, a)[0].turns, 2)


class AtomicStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(open_session(self.root, "s")).db
        self.store = AtomicStore(self.db, self.root, "source")

    def test_idempotent_create_and_versioned_changes(self):
        first = self.store.record("pip", operation="a", valid_from=100)
        self.assertEqual(first, self.store.record("pip", operation="a", valid_from=100))
        with self.assertRaisesRegex(ValueError, "操作 ID"):
            self.store.record("other", operation="a")
        other = AtomicStore(self.db, self.root, "other")
        self.assertEqual(first, other.record("pip", valid_from=100))
        self.assertEqual(set(other.sources(first)), {"source", "other"})
        second = self.store.revise(first.id, 1, "uv", operation="b")
        self.assertEqual(second, self.store.revise(first.id, 1, "uv", operation="b"))
        self.assertEqual(self.store.get(first.id, at=101).content, "pip")
        self.assertEqual(self.store.get(first.id, at=second.valid_from).content, "uv")
        self.assertEqual(
            self.store.get(first.id, version=1, history=True).status(), "superseded"
        )
        with self.assertRaisesRegex(ValueError, "版本"):
            other.revise(first.id, 1, "stale")
        corrected = self.store.revise(first.id, 2, "UV", correction=True)
        self.assertEqual(self.store.get(first.id, at=second.valid_from), corrected)
        self.assertEqual(
            self.store.get(first.id, version=2, history=True).status(), "corrected"
        )

    def test_expired_archived_and_future_are_history_only(self):
        expired = self.store.record("限时", valid_from=1, valid_until=2)
        future = self.store.record("计划", valid_from=time() + 999)
        for item in [expired, future]:
            with self.assertRaises(ValueError):
                self.store.get(item.id)
            self.assertEqual(self.store.get(item.id, history=True), item)
        self.assertEqual(self.store.get(expired.id, at=1), expired)
        with self.assertRaises(ValueError):
            self.store.get(expired.id, at=2)
        self.store.archive(expired.id, 1)
        with self.assertRaises(ValueError):
            self.store.get(expired.id, at=1)
        self.store.archive(expired.id, 1, restore=True)
        self.assertEqual(self.store.get(expired.id, history=True).status(), "expired")

    def test_project_visibility_and_invalid_link_roll_back(self):
        item = self.store.record("项目", aliases=["ABC"])
        shared = self.store.record("共享", global_scope=True)
        other = AtomicStore(self.db, self.root / "other", "new")
        self.assertEqual(other.get(shared.id), shared)
        with self.assertRaises(ValueError):
            other.forget(shared.id, 1)
        with self.assertRaises(ValueError):
            other.record("cross", related_id=item.id)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM memory_fts").fetchone()[0], 2
        )
        with self.assertRaises(ValueError):
            other.get(item.id, history=True)

    def test_forget_erases_structured_copies_and_rejects_replay(self):
        item = self.store.record("old", aliases=["alias"], operation="call")
        self.store.record("another", related_id=item.id)
        self.store.revise(item.id, 1, "new")
        self.store.forget(item.id, 2)
        for table, n in [
            ("memories", 1),
            ("memory_versions", 1),
            ("memory_edges", 0),
            ("memory_aliases", 0),
            ("memory_sources", 1),
            ("memory_fts", 1),
        ]:
            self.assertEqual(
                self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], n, table
            )
        with self.assertRaisesRegex(ValueError, "遗忘"):
            self.store.record("old", operation="call")
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_two_sessions_check_expected_version_inside_write_transaction(self):
        first = self.store.record("first")
        with open_session(self.root, "second") as session:
            other = AtomicStore(session.db, self.root, "second")
            old = other.get(first.id)
            self.store.revise(first.id, 1, "second")
            with self.assertRaisesRegex(ValueError, "版本"):
                other.forget(old.id, old.version)
            self.assertEqual(other.get(first.id).content, "second")
