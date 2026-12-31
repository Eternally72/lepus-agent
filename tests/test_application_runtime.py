"""Management commands must not borrow names or locks from conversations."""

import io
import os
import sqlite3
import unittest
from contextlib import ExitStack, chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.application.runtime import (
    Operation,
    open_local_memory,
    open_registry,
    open_runtime,
    open_session,
)
from lepus_agent.lepus_cli.memory import main as memory_main
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.sessions.history import list_sessions
from lepus_agent.sessions.summary import summarize_prefix
from lepus_agent.skills.commands import execute, parse_slash
from lepus_agent.skills.learn_commands import parse_learn
from lepus_agent.terminal import Conversation


class ApplicationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.enterContext(chdir(self.root))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", self.root))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    async def test_real_conversations_cannot_block_local_operations_by_name(self):
        names = (
            "__local_memory__",
            "__local_skills__",
            "__local_install__",
            "__local_learning__",
            "__idle_skills__",
        )
        with ExitStack() as stack:
            for name in names:
                stack.enter_context(open_session(self.home, name))
            chat = Conversation("daily", {})
            self.assertEqual(chat.candidates(), [])
            with (
                patch("sys.argv", ["lepus-memory", "list"]),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(memory_main(), 0)
            listing = await execute(self.home, parse_slash("/skills list"))
            self.assertIn("暂无", listing)
            Path("SKILL.md").write_text(
                "---\nname: guide\ndescription: 帮助\n---\n检查清单"
            )
            result = await execute(self.home, parse_slash("/skills install SKILL.md"))
            self.assertIn("已安装", result)
            result = await chat.learn(
                parse_learn("/learn --name invoice 先核对金额，再检查日期")
            )
            self.assertIn("草稿", result)
            os.environ["LEPUS_SKILL_IDLE_CHECK"] = "true"
            chat.maintenance.check()
            audit = await execute(self.home, parse_slash("/skills audit"))
            self.assertIn("终端空闲", audit)
        self.assertEqual(list_sessions(self.home), [])

    def test_operations_exclude_only_the_same_job_and_release_after_error(self):
        for operation in Operation:
            with self.subTest(operation=operation):
                with (
                    self.assertRaisesRegex(RuntimeError, "stop"),
                    open_runtime(self.home, operation=operation) as db,
                ):
                    with (
                        self.assertRaisesRegex(ValueError, "本地操作"),
                        open_runtime(self.home, operation=operation),
                    ):
                        self.fail("duplicate job")
                    with open_session(self.home, "daily", self.root) as chat:
                        self.assertIsNot(chat.db, db)
                    raise RuntimeError("stop")
                with self.assertRaises(sqlite3.ProgrammingError):
                    db.execute("SELECT 1")
                with open_runtime(self.home, operation=operation) as reopened:
                    self.assertFalse(reopened.in_transaction)
        with open_registry(self.home), open_local_memory(self.home):
            self.assertFalse(list_sessions(self.home))

    def test_browsing_summaries_never_needs_a_memory_job_or_creates_a_profile(self):
        os.environ["LEPUS_MEMORY_STRATEGY"] = "cards"
        chat = Conversation("daily", {})

        def cli():
            with (
                patch("sys.argv", ["lepus-memory", "summary", "daily"]),
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(memory_main(), 0)
            return output.getvalue()

        self.assertIn("尚无", chat.summary())
        self.assertIn("尚无", cli())
        self.assertFalse(self.home.exists())
        with open_session(self.home, "daily", self.root) as session:
            session.append_turn([TextMessage("user", "练习"), AssistantMessage("确认")])
            summarize_prefix(session, 0)
        with open_local_memory(self.home):
            self.assertIn("练习", chat.summary())
            self.assertIn("练习", cli())
