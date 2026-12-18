"""Regression contracts for the SQLite profile and its transaction boundary."""

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent.memory.history import list_sessions, open_session, read_history
from lepus_agent.storage.transaction import new_transaction, write_transaction


class TransactionTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        self.db = self.enterContext(closing(sqlite3.connect(path)))
        self.other = self.enterContext(closing(sqlite3.connect(path, timeout=0)))
        self.db.execute("CREATE TABLE entries (value TEXT UNIQUE)")

    def test_writer_reserves_before_reading_and_releases_on_commit(self):
        with write_transaction(self.db):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.other.execute("BEGIN IMMEDIATE")
            self.db.execute("INSERT INTO entries VALUES ('committed')")
        with write_transaction(self.other):
            rows = self.other.execute("SELECT * FROM entries").fetchall()
            self.assertEqual(rows, [("committed",)])

    def test_nested_write_does_not_commit_the_callers_transaction(self):
        with self.assertRaises(sqlite3.IntegrityError), self.db:
            self.db.execute("INSERT INTO entries VALUES ('outer')")
            with write_transaction(self.db):
                self.db.execute("INSERT INTO entries VALUES ('inner')")
            self.db.execute("INSERT INTO entries VALUES ('outer')")
        self.assertEqual(self.other.execute("SELECT * FROM entries").fetchall(), [])

    def test_failed_write_rolls_back_and_releases_the_lock(self):
        with self.assertRaises(sqlite3.IntegrityError), write_transaction(self.db):
            self.db.execute("INSERT INTO entries VALUES ('first')")
            self.db.execute("INSERT INTO entries VALUES ('first')")
        with write_transaction(self.other):
            self.assertEqual(self.other.execute("SELECT * FROM entries").fetchall(), [])

    def test_operation_requiring_its_own_commit_cannot_end_an_outer_write(self):
        with write_transaction(self.db):
            self.db.execute("INSERT INTO entries VALUES ('outer')")
            with self.assertRaises(sqlite3.OperationalError), new_transaction(
                self.db, write=True
            ):
                self.fail("A second transaction cannot own the same connection")
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.other.execute("SELECT * FROM entries").fetchall(), [])
        self.assertEqual(self.other.execute("SELECT * FROM entries").fetchone(), ("outer",))


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())) / "profile"

    def test_browsing_never_creates_or_upgrades_a_profile(self):
        self.assertEqual(list_sessions(self.home), [])
        self.assertFalse(self.home.exists())
        self.home.mkdir()
        path = self.home / "state.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE legacy(id INTEGER PRIMARY KEY)")
        before = path.read_bytes()
        self.assertEqual(read_history(self.home, "demo"), [])
        self.assertEqual(list_sessions(self.home), [])
        self.assertEqual(path.read_bytes(), before)

    def test_reopened_database_enforces_foreign_keys_and_rejects_newer_versions(self):
        for _ in range(2):
            with open_session(self.home, "demo") as session:
                db = session.db
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone(), (1,))
                version = db.execute("PRAGMA user_version").fetchone()[0]
                self.assertGreaterEqual(version, 27)
        with closing(sqlite3.connect(self.home / "state.db")) as db:
            db.execute("PRAGMA user_version=9999")
        with (
            self.assertRaisesRegex(ValueError, "版本较新"),
            open_session(self.home, "demo"),
        ):
            self.fail("A newer database must not be opened for writing")
