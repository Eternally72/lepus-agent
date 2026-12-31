"""The two terminals share local-only access to the session index and archive."""

import io
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent import api
from lepus_agent.cli import main
from lepus_agent.lepus_cli.memory import main as memory_main
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.lepus_tui.dialogs import MemoryPanel
from lepus_agent.terminal import Conversation

SUMMARY = api.AssistantMessage(
    '{"title":"画展开幕日","summary":"春季画展周六在北馆开幕。","takeaway":""}'
)


class SummaryTerminalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "store"
        self.enterContext(chdir(self.root))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", self.root))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LEPUS_HOME": str(self.home),
                    "LEPUS_API_KEY": "offline",
                    "LEPUS_BASE_URL": "https://offline.invalid",
                    "LEPUS_MODEL": "test",
                },
                clear=True,
            )
        )
        provider = self.enterContext(patch("lepus_agent.cli.openai_provider"))
        self.complete = AsyncMock(return_value=api.AssistantMessage("好的"))
        provider.return_value.__aenter__.return_value.complete = self.complete

    def cli(self, *args, management=False, success=True):
        with (
            patch("sys.argv", ["lepus-memory" if management else "lepus", *args]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            status = memory_main() if management else main()
        if success:
            self.assertEqual(status, 0, err.getvalue())
        else:
            self.assertNotEqual(status, 0)
        return out.getvalue()

    def test_cli_offline_archive_session_memory_and_forget(self):
        self.cli("--session", "gallery", "周六北馆画展，原始水印 gallery891")
        self.assertIn("待整理 1 轮", self.cli("/memory"))
        self.assertIn("gallery891", self.cli("/history 北馆"))
        self.assertIn("gallery891", self.cli("/history"))
        self.complete.return_value = SUMMARY
        self.assertIn("已更新", self.cli("/consolidate"))
        self.assertEqual(self.complete.await_count, 2)
        del os.environ["LEPUS_API_KEY"]
        for output in (
            self.cli("/summary"),
            self.cli("/summary 1"),
            self.cli("summary", "gallery", management=True),
        ):
            self.assertIn("春季画展", output)
            self.assertNotIn("gallery891", output)
        for output in (self.cli("/memory index"), self.cli("index", management=True)):
            self.assertIn("#1", output)
            self.assertIn("画展开幕日", output)
            self.assertNotIn("gallery891", output)
        self.assertIn("gallery891", self.cli("history", "北馆", management=True))
        self.cli("/memory forget xyz", success=False)
        self.assertIn("移除摘要", self.cli("/memory forget #1"))
        self.assertNotIn("画展开幕日", self.cli("/memory index"))
        self.assertNotIn("gallery891", self.cli("/history 北馆"))
        self.assertIn("gallery891", self.cli("/history"))
        self.assertEqual(self.complete.await_count, 2)

    def test_cli_query_is_local_and_stays_out_of_model_history(self):
        self.cli("--session", "gallery", "周六北馆画展，原始水印 gallery891")
        self.complete.return_value = SUMMARY
        self.cli("/consolidate")
        self.assertIn("gallery891", self.cli("--session", "new", "/history gallery891"))
        self.complete.return_value = api.AssistantMessage("周六开幕。")
        self.cli("--session", "new", "画展几号开幕？")
        request = str(self.complete.await_args.args[0])
        self.assertNotIn("gallery891", request)
        self.assertNotIn("历史原文", request)
        self.assertIn("春季画展", request)
        self.assertEqual(self.complete.await_count, 3)

    async def test_tui_index_browser_and_explicit_history_are_local(self):
        chat = Conversation("gallery", {})
        await chat.send(
            "周六北馆画展，原始水印 gallery891", AsyncMock(), lambda _: None
        )
        self.complete.return_value = SUMMARY
        await chat.memory_jobs.run()
        app = LepusApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("ctrl+r")
            await pilot.pause()
            panel = app.screen
            self.assertIsInstance(panel, MemoryPanel)
            self.assertIn("画展开幕日", str(panel.body.content))
            self.assertNotIn("gallery891", str(panel.body.content))
            self.assertFalse(panel.query("#decisions"))
            await pilot.press("2")
            self.assertIn("春季画展", str(panel.body.content))
            await pilot.press("right")
            self.assertEqual(panel.page, 3)
            await pilot.press("4")
            self.assertIn("MEMORY.md", str(panel.body.content))
            await pilot.press("escape")
            app.editor.load_text("/history 北馆")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("仅本地", app.screen.text)
            self.assertIn("gallery891", app.screen.text)
            await pilot.press("escape")
            app.editor.load_text("/summary #1")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("春季画展", app.screen.text)
        self.assertEqual(self.complete.await_count, 2)
        self.assertEqual(len(chat.history), 2)
