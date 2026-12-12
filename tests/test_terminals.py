import asyncio
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent.cli import main
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.lepus_tui.dialogs import Approval, MemoryPanel, Sessions, ToolDetails
from lepus_agent.memory.history import list_sessions, read_history
from lepus_agent.provider.base import AssistantMessage, ProviderError, TextMessage
from lepus_agent.terminal import Conversation
from lepus_agent.tools import ToolCall


class TerminalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", root))
        self.home = root / "profile"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LEPUS_HOME": str(self.home),
                    "LEPUS_API_KEY": "test-key",
                    "LEPUS_BASE_URL": "https://offline.invalid",
                    "LEPUS_MODEL": "test-model",
                },
                clear=True,
            )
        )
        connect = self.enterContext(patch("lepus_agent.cli.openai_provider"))
        self.complete = AsyncMock()
        connect.return_value.__aenter__.return_value.complete = self.complete

    def test_scripted_cli_switches_sessions_and_resumes_history(self):
        self.complete.side_effect = [
            AssistantMessage(text) for text in ("一", "二", "三")
        ]
        commands = "甲\n/new other\n乙\n/sessions\n/resume start\n丙\n/history\n/exit\n"
        with (
            patch("sys.argv", ["lepus", "--session", "start"]),
            patch("sys.stdin", io.StringIO(commands)),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        self.assertEqual(self.complete.await_count, 3)
        self.assertEqual(
            self.complete.await_args.args[0][1:],
            [
                TextMessage("user", "甲"),
                AssistantMessage("一"),
                TextMessage("user", "丙"),
            ],
        )
        self.assertIn("other", out.getvalue())
        self.assertIn("Lepus › 三", out.getvalue())
        self.assertEqual(
            [(s.session_id, s.turns) for s in list_sessions(self.home)],
            [("start", 2), ("other", 1)],
        )

    def test_piped_cli_cannot_approve_tools_and_tui_can_read_the_result(self):
        call = ToolCall(
            "call-1", "memory", '{"target":"user","action":"add","content":"中文"}'
        )
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(call,)),
            AssistantMessage("未写入"),
            AssistantMessage("继续"),
        ]
        with (
            patch("sys.argv", ["lepus", "--session", "shared"]),
            patch("sys.stdin", io.StringIO("写入记忆\ny\n/exit\n")),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        self.assertFalse((self.home / "memories/USER.md").exists())
        self.assertEqual(self.complete.await_count, 3)
        os.environ["LEPUS_API_KEY"] = ""
        app = LepusApp(Conversation("shared", {}))
        self.assertEqual(app.chat.history[-2:], [("user", "y"), ("assistant", "继续")])
        self.assertIn("权限拒绝", app.chat.tool_details())

    async def test_tui_composes_multiple_lines_and_resumes_from_picker(self):
        self.complete.return_value = AssistantMessage("测试 **Markdown**")
        app = LepusApp(Conversation("first", {}))
        async with app.run_test(size=(50, 18)) as pilot:
            await pilot.press("a", "ctrl+j", "b", "enter")
            await pilot.pause()
            self.assertEqual(
                self.complete.await_args.args[0][-1], TextMessage("user", "a\nb")
            )
            self.assertIsNone(app.turn)
            await pilot.press("ctrl+n", "ctrl+s")
            self.assertIsInstance(app.screen, Sessions)
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.chat.session_id, "first")
            self.assertEqual(app.chat.history[0], ("user", "a\nb"))
            self.assertIs(app.focused, app.editor)
            self.assertEqual(len(app.query(".assistant")), 1)

    async def test_tui_review_can_approve_reject_and_open_topics(self):
        entries = [
            {"content": fact, "evidence": fact, "kind": "decision", "topics": ["Lepus"]}
            for fact in ("one", "two", "three")
        ]
        self.complete.side_effect = [
            AssistantMessage("ok"),
            AssistantMessage(json.dumps({"candidates": entries})),
        ]
        chat = Conversation("review", {}, {"LEPUS_MEMORY_WRITE": "review"})
        app = LepusApp(chat)
        async with app.run_test(size=(56, 19)) as pilot:
            app.editor.load_text("one two three")
            await pilot.press("enter", "ctrl+r")
            self.assertIsInstance(app.screen, MemoryPanel)
            self.assertIn("原话", str(app.screen.body.content))
            first = app.screen.candidate_id
            await pilot.press("right")
            self.assertNotEqual(first, app.screen.candidate_id)
            await pilot.press("escape")
            self.assertEqual(len(chat.candidates()), 3)
            await pilot.press("ctrl+r", "n", "y", "y")
            self.assertFalse(chat.candidates())
            await pilot.press("2")
            self.assertIn("L1 · lepus", str(app.screen.body.content))
            self.assertNotIn("one [", str(app.screen.body.content))
            await pilot.press("3")
            self.assertIn("尚无压缩摘要", str(app.screen.body.content))
            await pilot.press("escape")
            self.assertIs(app.focused, app.editor)

    def test_review_cli_shows_evidence_without_automatic_promotion(self):
        entry = {
            "content": "使用 uv",
            "kind": "fact",
            "evidence": "使用 uv",
            "topics": ["Lepus"],
        }
        self.complete.side_effect = [
            AssistantMessage("ok"),
            AssistantMessage(json.dumps({"candidates": [entry]})),
        ]
        with (
            patch("sys.argv", ["lepus", "--memory-write", "review"]),
            patch(
                "sys.stdin", io.StringIO("使用 uv\n/review\n/topics\n/summary\n/exit\n")
            ),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(main(), 0)
        self.assertIn("原话「使用 uv」", out.getvalue())
        self.assertIn("暂无匹配主题", out.getvalue())
        self.assertIn("1 条待审记忆", err.getvalue())
        os.environ["LEPUS_API_KEY"] = ""
        offline = Conversation("new", {})
        [item] = offline.candidates()
        self.assertIn("已保存", offline.review(item.id, approve=True))
        self.assertFalse(offline.candidates())

    async def test_tui_approval_is_per_call_and_results_are_visible(self):
        def request(call_id):
            return AssistantMessage(
                tool_calls=(
                    ToolCall(
                        call_id,
                        "memory",
                        '{"target":"user","action":"add","content":"中文"}',
                    ),
                )
            )

        self.complete.side_effect = [
            request("a"),
            AssistantMessage("denied"),
            request("b"),
            AssistantMessage("done"),
        ]
        app = LepusApp(Conversation("approval", {}))
        async with app.run_test() as pilot:
            await pilot.press("a", "enter")
            self.assertIsInstance(app.screen, Approval)
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse((self.home / "memories/USER.md").exists())
            self.assertIn("拒绝", self.complete.await_args.args[0][-1].content)
            await pilot.press("b", "enter")
            self.assertIsInstance(app.screen, Approval)
            await pilot.press("y")
            await pilot.pause()
            self.assertEqual(
                (self.home / "memories/USER.md").read_text().strip(), "中文"
            )
            await pilot.press("ctrl+t")
            self.assertIsInstance(app.screen, ToolDetails)
            self.assertIn("已更新 USER.md", app.screen.details)
            await pilot.press("escape")
            self.assertIs(app.focused, app.editor)

    async def test_escape_cancels_request_and_releases_session(self):
        started = asyncio.Event()

        async def wait_for_cancel(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        self.complete.side_effect = wait_for_cancel
        app = LepusApp(Conversation("cancel", {}))
        async with app.run_test() as pilot:
            await pilot.press("a", "enter")
            await asyncio.wait_for(started.wait(), timeout=2)
            await pilot.press("ctrl+n", "escape")
            await pilot.pause()
            self.assertEqual(app.chat.session_id, "cancel")
            self.assertIsNone(app.turn)
            self.assertEqual(read_history(self.home, "cancel"), [])
            self.assertEqual(app.chat.events[-1].kind, "turn.cancelled")
            self.complete.side_effect = None
            self.complete.return_value = AssistantMessage("ok")
            await pilot.press("b", "enter")
            await pilot.pause()
            self.assertEqual(app.chat.history, [("user", "b"), ("assistant", "ok")])

    async def test_missing_config_and_model_errors_keep_the_draft(self):
        os.environ["LEPUS_API_KEY"] = ""
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            self.assertIn("LEPUS_API_KEY", str(app.status.content))
            await pilot.press("x", "enter")
            self.complete.assert_not_awaited()
            self.assertEqual(app.editor.text, "x")
            self.assertFalse(self.home.exists())
            os.environ["LEPUS_API_KEY"] = "restored"
            self.complete.side_effect = [
                ProviderError("offline"),
                AssistantMessage("ok"),
            ]
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.editor.text, "x")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.editor.text, "")
            self.assertEqual(len(app.chat.history), 2)
