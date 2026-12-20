"""Regression contracts for the SQLite profile and its transaction boundary."""

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent.application.migrations import MIGRATIONS, open_state
from lepus_agent.application.runtime import open_session
from lepus_agent.sessions.history import list_sessions, read_history
from lepus_agent.storage.database import open_database, open_readonly
from lepus_agent.storage.migration import apply_migrations, schema_version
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
            with (
                self.assertRaises(sqlite3.OperationalError),
                new_transaction(self.db, write=True),
            ):
                self.fail("A second transaction cannot own the same connection")
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.other.execute("SELECT * FROM entries").fetchall(), [])
        row = self.other.execute("SELECT * FROM entries").fetchone()
        self.assertEqual(row, ("outer",))


class ConnectionTests(unittest.TestCase):
    def test_database_without_a_session_has_no_business_tables(self):
        home = Path(self.enterContext(TemporaryDirectory())) / "profile #? 数据"
        with open_readonly(home) as missing:
            self.assertIsNone(missing)
        self.assertFalse(home.exists())
        with open_database(home) as writer:
            self.assertEqual(writer.execute("PRAGMA foreign_keys").fetchone(), (1,))
            self.assertFalse(
                writer.execute("SELECT name FROM sqlite_schema").fetchall()
            )
            writer.execute("CREATE TABLE entries(value)")
            with open_readonly(home) as reader:
                self.assertEqual(reader.execute("SELECT * FROM entries").fetchall(), [])
                with self.assertRaises(sqlite3.OperationalError):
                    reader.execute("INSERT INTO entries VALUES (1)")
        for db in (reader, writer):
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")


class MigrationTests(unittest.TestCase):
    def test_failed_upgrade_rolls_back_bootstrap_schema_data_and_version(self):
        with open_database(None) as db:
            db.execute("CREATE TABLE legacy(id INTEGER PRIMARY KEY)")
            with db:
                db.execute("INSERT INTO legacy VALUES (1)")
            bootstrap = ("CREATE TABLE events(id INTEGER PRIMARY KEY)",)
            first = ("ALTER TABLE legacy ADD COLUMN detail TEXT", "DELETE FROM legacy")
            broken = ("INSERT INTO events VALUES (1)", "INSERT INTO events VALUES (1)")
            with self.assertRaises(sqlite3.IntegrityError):
                apply_migrations(db, (first, broken), bootstrap=bootstrap)
            self.assertEqual(schema_version(db), 0)
            self.assertEqual(db.execute("SELECT * FROM legacy").fetchall(), [(1,)])
            self.assertFalse(db.execute("PRAGMA table_info(events)").fetchall())
            apply_migrations(db, (first,), bootstrap=bootstrap)
            self.assertEqual(schema_version(db), 1)

    def test_current_profile_does_not_request_a_writer_lock(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        with (
            open_state(home) as writer,
            write_transaction(writer),
            open_database(home) as other,
        ):
            other.execute("PRAGMA busy_timeout=0")
            apply_migrations(other, MIGRATIONS)
            self.assertEqual(schema_version(other), len(MIGRATIONS))


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())) / "profile"

    def test_initialized_state_without_session_or_lock_files(self):
        with open_state(self.home) as db:
            self.assertEqual(schema_version(db), len(MIGRATIONS))
            for table in ("turns", "memories", "skills"):
                self.assertFalse(db.execute(f"SELECT * FROM {table}").fetchall())
        self.assertFalse((self.home / "locks").exists())
        with open_state(None) as db:
            db.execute("CREATE TABLE local_only(id)")
        with open_state(None) as other:
            self.assertFalse(other.execute("PRAGMA table_info(local_only)").fetchall())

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

    def test_reopened_database_enforces_foreign_keys(self):
        for _ in range(2):
            with open_session(self.home, "demo") as session:
                db = session.db
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone(), (1,))
                version = db.execute("PRAGMA user_version").fetchone()[0]
                self.assertGreaterEqual(version, 27)

    def test_newer_database_is_rejected_before_creating_legacy_tables(self):
        self.home.mkdir()
        path = self.home / "state.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA user_version=9999")
        before = path.read_bytes()
        with (
            self.assertRaisesRegex(ValueError, "版本较新"),
            open_session(self.home, "demo"),
        ):
            self.fail("A newer database must not be opened for writing")
        self.assertEqual(path.read_bytes(), before)
