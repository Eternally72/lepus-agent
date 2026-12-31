"""The actual terminal hosts share one user selection per workspace."""

import asyncio
import io
import os
import sqlite3
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import AsyncMock, patch

from lepus_agent import api
from lepus_agent.cli import main
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.terminal import Conversation

DRAFT = api.AssistantMessage('{"title":"出行","summary":"周末去机场。"}')
EMPTY = api.AssistantMessage('{"title":"","summary":""}')


class TerminalMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "profile"
        self.enterContext(chdir(self.work))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", self.work))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LEPUS_API_KEY": "fixture",
                    "LEPUS_BASE_URL": "https://offline.invalid",
                    "LEPUS_MODEL": "test",
                    "LEPUS_HOME": "profile",
                },
                clear=True,
            )
        )
        self.complete = AsyncMock(return_value=api.AssistantMessage("好"))
        self.enterContext(
            patch("lepus_agent.cli.openai_provider")
        ).return_value.__aenter__.return_value.complete = self.complete

    def run_cli(self, *args):
        with (
            patch("sys.argv", ["lepus", *args]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        return out.getvalue()

    def test_resume_scoped_to_workspace_and_chosen_by_human(self):
        self.run_cli("--session", "personal", "去机场")
        self.assertIn("去机场", self.run_cli("/history"))
        self.run_cli("--new", "新话题")
        current = Conversation(None, {})
        self.assertNotEqual(current.session_id, "personal")
        self.assertEqual(current.history[0][1], "新话题")
        current.select("personal")
        asyncio.run(
            api.run_agent(
                "后台任务",
                AsyncMock(complete=self.complete),
                session_id="bot",
                workspace=self.work,
                home=self.home,
            )
        )
        self.assertEqual(Conversation(None, {}).session_id, "personal")
        sub = self.work / "sub"
        sub.mkdir()
        with chdir(sub):
            self.assertFalse(Conversation(None, {}).history)

    def test_cli_manual_consolidation_reports_the_next_batch_without_running_it(self):
        self.run_cli("--session", "first", "周末去机场。")
        self.run_cli("--session", "second", "我家在南城。")
        self.complete.return_value = DRAFT
        first = self.run_cli("/consolidate")
        self.assertIn("已更新 1 次会话摘要", first)
        self.assertIn("/consolidate", first)
        self.assertNotIn("南城", first)
        self.assertNotIn("second", first)
        self.assertEqual(self.complete.await_count, 3)
        self.assertIn("待整理 1", self.run_cli("/memory"))
        self.complete.return_value = EMPTY
        self.assertNotIn("/consolidate", self.run_cli("/consolidate"))
        self.assertIn("待整理 0", self.run_cli("/memory"))
        self.assertEqual(self.complete.await_count, 4)

    async def test_tui_an_empty_batch_can_still_leave_more_work(self):
        for session in ("first", "second"):
            await Conversation(session, {}).send(
                "去机场。", AsyncMock(), lambda _: None
            )
        self.complete.return_value = EMPTY
        app = LepusApp(Conversation("second", {}))
        async with app.run_test(size=(82, 25)) as pilot:
            app.editor.load_text("/consolidate")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("本批没有新增记忆", app.screen.text)
            self.assertIn("/consolidate", app.screen.text)
            self.assertEqual(self.complete.await_count, 3)

    def test_cli_next_batch_check_is_local_and_cannot_mask_a_commit(self):
        self.run_cli("周末去机场。")
        self.complete.return_value = DRAFT
        with patch(
            "lepus_agent.commands.maintenance.maintenance_due",
            side_effect=[True, sqlite3.OperationalError("busy")],
        ) as check:
            report = self.run_cli("/consolidate")
        self.assertEqual(check.call_args.kwargs["min_age"], 0)
        self.assertIn("已更新 1 次会话摘要", report)
        self.assertNotIn("/consolidate", report)
        self.assertIn("周末去机场", self.run_cli("/episodes"))
        self.assertEqual(self.complete.await_count, 2)

    async def test_scheduled_checks_obey_current_policy_and_empty_queue(self):
        os.environ["LEPUS_MEMORY_WRITE"] = "auto"
        chat = Conversation(None, {})
        await chat.memory_jobs.check(min_age=0)
        self.complete.assert_not_awaited()
        await chat.send("周末去机场。", AsyncMock(), lambda _: None)
        self.complete.return_value = DRAFT
        os.environ["LEPUS_MEMORY_READ"] = "off"
        await chat.memory_jobs.check(min_age=0)
        self.assertEqual(self.complete.await_count, 1)
        os.environ["LEPUS_MEMORY_READ"] = "auto"
        await chat.memory_jobs.check(min_age=0)
        await chat.memory_jobs.check(min_age=0)
        self.assertEqual(self.complete.await_count, 2)
        self.assertIn("周末去机场", chat.summary())

    async def test_collection_command_shared(self):
        app = LepusApp(Conversation("local", {}))
        async with app.run_test(size=(80, 24)) as pilot:
            app.editor.load_text("/collection off")
            await pilot.press("enter")
            await pilot.pause()
            with api.open_state(self.home) as db:
                self.assertEqual(api.session_collection(db, self.work, "local"), "off")

    def test_collection_cli(self):
        self.assertIn("已关闭", self.run_cli("--session", "quiet", "/collection off"))
        self.assertIn("已关闭", self.run_cli("--session", "quiet", "/collection"))
        self.assertIn("下一轮", self.run_cli("--session", "other", "/collection skip"))

    async def test_automatic_check_skips_recent_turns_but_manual_run_can_collect(self):
        chat = Conversation("today", {})
        await chat.send("周末去机场。", AsyncMock(), lambda _: None)
        self.complete.return_value = DRAFT
        await chat.memory_jobs.check()
        self.assertEqual(self.complete.await_count, 1)
        self.assertIn("已更新 1 次会话摘要", await chat.memory_jobs.run())
        self.assertIn("待整理 0", chat.session_details("overview"))
        self.assertIn("周末去机场", chat.session_details("episodes"))
        self.assertEqual(self.complete.await_count, 2)

    async def test_idle_check_requires_the_whole_session_to_be_ready(self):
        chat = Conversation("waiting", {})
        at = time()
        for offset in (-600, 0):
            await api.run_agent(
                "周末去机场。",
                AsyncMock(complete=self.complete),
                home=self.home,
                workspace=self.work,
                session_id="waiting",
                memory_policy=api.MemoryPolicy(write="auto"),
                now=lambda offset=offset: at + offset,
            )
        with patch("lepus_agent.cli.openai_provider", side_effect=AssertionError):
            self.assertEqual(
                await chat.memory_jobs.run(min_age=300), "暂无可整理的对话"
            )
        self.assertIn("待整理 2", chat.session_details("overview"))

    async def test_backoff_blocks_only_the_failed_session_even_after_new_input(self):
        chat = Conversation("waiting", {})
        await chat.send("我家在南城。", AsyncMock(), lambda _: None)
        self.complete.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await chat.memory_jobs.run()
        self.complete.side_effect = None
        await chat.send("下周打算搬家。", AsyncMock(), lambda _: None)
        with patch("lepus_agent.cli.openai_provider", side_effect=AssertionError):
            self.assertEqual(await chat.memory_jobs.run(), "暂无可整理的对话")

        await Conversation("ready", {}).send(
            "周末去机场。", AsyncMock(), lambda _: None
        )
        self.complete.return_value = DRAFT
        report = await chat.memory_jobs.run()
        self.assertIn("已更新 1 次会话摘要", report)
        self.assertNotIn("/consolidate", report)
        self.assertIn("待整理 2", chat.session_details("overview"))
        self.assertIn("周末去机场", chat.session_details("episodes"))

    async def test_background_catch_up_is_bounded_and_manual_remains_single_batch(self):
        os.environ["LEPUS_MEMORY_WRITE"] = "auto"
        for i in range(5):
            await Conversation(f"job-{i}", {}).send(
                "我家在南城。", AsyncMock(), lambda _: None
            )
        chat = Conversation("start", {})
        self.complete.return_value = EMPTY
        with patch("lepus_agent.commands.maintenance.IDLE_SECONDS", 0):
            await chat.memory_jobs.check()
        self.assertIn("待整理 2", chat.session_details("overview"))
        await chat.memory_jobs.run()
        self.assertIn("待整理 1", chat.session_details("overview"))
