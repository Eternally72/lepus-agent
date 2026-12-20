"""Public contracts for standalone history and the application session."""

import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent.application.runtime import open_session
from lepus_agent.application.turns import TurnRecorder
from lepus_agent.events import RunEvent
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.sessions import schema
from lepus_agent.sessions.events import insert_event
from lepus_agent.sessions.history import SessionHistory, read_history
from lepus_agent.storage.database import open_database


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.messages = [TextMessage("user", "启动"), AssistantMessage("已启动")]
        self.event = RunEvent("turn.completed", "daily", "run")

    def test_session_imports_do_not_initialize_business_modules(self):
        script = """
import sys
from lepus_agent.sessions import history, events, locks, summary
for name in sys.modules:
    if name.startswith(("lepus_agent.memory", "lepus_agent.skills", "lepus_agent.application")):
        raise AssertionError(name)
"""
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_history_and_events_work_with_only_session_tables(self):
        with open_database(self.home) as db:
            for sql in (
                *schema.LEGACY,
                *schema.TURN_SCOPE,
                *schema.EVENT_SKILLS,
                schema.EVENT_SCOPE,
            ):
                db.execute(sql)
            history = SessionHistory(db, "daily", self.home)
            with db:
                self.assertTrue(insert_event(db, self.event, self.home))
                self.assertFalse(insert_event(db, self.event, self.home))
                history.append_turn(self.messages, turn_id="run")
            self.assertEqual(history.load(), self.messages)
        self.assertEqual(read_history(self.home, "daily", self.home), self.messages)

    def test_citation_failure_does_not_commit_messages_or_consume_event(self):
        with open_session(self.home, "daily", self.home) as session:
            session.db.execute("""CREATE TEMP TRIGGER reject_reference
                BEFORE INSERT ON skill_memory_inputs
                BEGIN SELECT RAISE(ABORT, 'rejected'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "rejected"):
                session.record_event(self.event, self.messages, citations=[("gone", 1)])
            self.assertEqual(session.load(), [])
            self.assertTrue(session.record_event(self.event, self.messages))
            self.assertFalse(session.record_event(self.event, self.messages))
        self.assertEqual(read_history(self.home, "daily", self.home), self.messages)

    def test_recorder_never_notifies_inside_an_uncommitted_transaction(self):
        with open_session(self.home, "daily", self.home) as session:
            seen = []
            recorder = TurnRecorder(session, track_sources=True, on_event=seen.append)
            session.db.execute("BEGIN")
            with self.assertRaises(sqlite3.OperationalError):
                recorder.start()
            self.assertTrue(session.db.in_transaction)
            self.assertEqual(seen, [])
            session.db.rollback()
            recorder.start()
            self.assertEqual([e.kind for e in seen], ["turn.started"])

    def test_replay_deduplicates_references_in_the_actual_window(self):
        with open_session(self.home, "daily", self.home) as session:
            item = AtomicStore(session.db, self.home, "seed").record("周报按项目整理")
            for turn in ("a", "b"):
                session.record_event(
                    RunEvent("turn.completed", "daily", turn),
                    self.messages,
                    citations=[(item.id, 1)] * 2,
                )
            # Legacy messages occupy replay space, but cannot supply scoped evidence.
            SessionHistory(session.db, "daily").append_turn(self.messages)
            self.assertEqual(session.replay_inputs(1), [])
            for count in (2, 3):
                self.assertEqual(
                    session.replay_inputs(count), [(item.id, 1, item.content)]
                )

    def test_previous_history_and_summary_entry_points_still_work(self):
        from lepus_agent.memory.history import open_session as legacy_session
        from lepus_agent.memory.summary import summarize_prefix

        with legacy_session(self.home, "daily", self.home) as session:
            self.assertTrue(session.record_event(self.event, self.messages))
            self.assertIn("已启动", summarize_prefix(session, 0))
        self.assertEqual(read_history(self.home, "daily", self.home), self.messages)

    def test_replay_does_not_scan_the_archive_to_resolve_one_turn(self):
        with open_session(self.home, "daily", self.home) as session:
            with session.db:
                session.db.execute(
                    """WITH RECURSIVE archive(n) AS (
                           VALUES(1) UNION ALL SELECT n+1 FROM archive WHERE n<20000
                       )
                       INSERT INTO turns(session_id,workspace,turn_id,messages)
                           SELECT 'archive',?,n,'[]' FROM archive""",
                    (str(self.home),),
                )
            session.record_event(self.event, self.messages, citations=[("gone", 1)])
            # Cap VM work, independent of machine load or wall-clock time.
            session.db.set_progress_handler(lambda: 1, 30_000)
            try:
                self.assertEqual(session.replay_inputs(1), [(None, None, "已启动")])
            finally:
                session.db.set_progress_handler(None, 0)
