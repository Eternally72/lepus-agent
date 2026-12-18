import asyncio
import io
import json
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from rich.cells import cell_len

from lepus_agent.application.runtime import open_session
from lepus_agent.branding import terminal_logo
from lepus_agent.cli import main
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.lepus_tui.dialogs import Approval, MemoryPanel, Sessions, ToolDetails
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage, ProviderError, TextMessage
from lepus_agent.sessions.history import list_sessions, read_history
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

    def test_cli_logo_is_interactive_only_and_stays_off_stdout(self):
        for interactive, term in ((True, "xterm"), (True, "dumb"), (False, "xterm")):
            stdin = io.StringIO("/exit\n")
            with (
                self.subTest(interactive=interactive, term=term),
                patch.dict(os.environ, TERM=term, COLUMNS="80", LINES="24"),
                patch("sys.argv", ["lepus"]),
                patch("sys.stdin", stdin),
                patch.object(stdin, "isatty", return_value=interactive),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
                patch.object(out, "isatty", return_value=True),
                patch.object(err, "isatty", return_value=True),
            ):
                self.assertEqual(main(), 0)
                self.assertNotIn("PERSONAL AI AGENT", out.getvalue())
                self.assertEqual("PERSONAL AI AGENT" in err.getvalue(), interactive)
                self.assertEqual("█" in err.getvalue(), interactive and term == "xterm")

    def test_terminal_logo_fits_long_project_names_and_small_windows(self):
        for width, height in ((80, 24), (40, 8), (32, 8), (7, 1), (0, 0)):
            logo = terminal_logo(width, height, caption="[demo] 天兔座" * 12)
            lines = logo.plain.splitlines()
            self.assertLessEqual(len(lines), height)
            self.assertTrue(all(cell_len(line) <= width for line in lines))
        self.assertTrue(terminal_logo(80, 24, ascii_only=True).plain.isascii())

    async def test_empty_session_resizes_the_welcome_mark(self):
        app = LepusApp(Conversation("empty", {}))
        async with app.run_test(size=(88, 24)) as pilot:
            welcome = app.query_one("#welcome")
            for width, height, rows in ((88, 24, 12), (50, 19, 8), (34, 16, 2)):
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                self.assertEqual(len(welcome.content.plain.splitlines()), rows)
                self.assertIn(Path.cwd().name, welcome.content.plain)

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
            self.assertFalse(app.query("#welcome"))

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

    async def test_next_turn_and_offline_reviews_honor_tightened_dotenv_policy(self):
        env = Path(".env")
        env.write_text("LEPUS_MEMORY_WRITE=review\nLEPUS_SKILL_LEARNING=review\n")
        chat = Conversation("live", {})
        self.complete.side_effect = [
            AssistantMessage("收到"),
            AssistantMessage('{"candidates":[]}'),
            AssistantMessage("继续"),
        ]
        await chat.send("项目采用 uv", AsyncMock(), lambda event: None)
        self.assertEqual(self.complete.await_count, 2)
        env.write_text(
            "LEPUS_MEMORY_READ=off\nLEPUS_MEMORY_WRITE=off\nLEPUS_SKILL_LEARNING=off\nLEPUS_SKILL_ACTIVATION=off\n"
        )
        with self.assertRaisesRegex(ValueError, "已关闭"):
            chat.candidates()
        self.assertEqual(chat.skill_mode, "off")
        await chat.send("项目采用 Python", AsyncMock(), lambda event: None)
        self.assertEqual(self.complete.await_count, 3)
        self.assertEqual(chat.settings.skills.learning, "off")
        self.assertIn("off/off", chat.memory_status)
        self.assertEqual(len(chat.history), 4)

    async def test_invalid_live_config_cannot_fall_back_or_redirect_the_profile(self):
        chat = Conversation("live", {}, {"LEPUS_MEMORY_WRITE": "off"}, "explicit")
        os.environ["LEPUS_MEMORY_WRITE"] = "review"
        os.environ["LEPUS_SKILL_ACTIVATION"] = "auto"
        os.environ["LEPUS_API_KEY"] = ""
        with self.assertRaisesRegex(ValueError, "LEPUS_API_KEY"):
            await chat.send("a", AsyncMock(), lambda event: None)
        os.environ["LEPUS_API_KEY"] = "restored"
        os.environ["LEPUS_HOME"] = "other"
        with self.assertRaisesRegex(ValueError, "资料目录"):
            await chat.send("b", AsyncMock(), lambda event: None)
        self.assertEqual(chat.home, self.home)
        self.complete.assert_not_awaited()
        os.environ["LEPUS_HOME"] = str(self.home)
        os.environ["LEPUS_MODEL"] = "updated"
        self.complete.return_value = AssistantMessage("ok")
        await chat.send("c", AsyncMock(), lambda event: None)
        self.assertEqual(chat.model, "updated")
        self.assertEqual(chat.settings.memory.write, "off")
        self.assertEqual(chat.skill_mode, "explicit")
        self.complete.assert_awaited_once()

    async def test_escape_after_commit_only_stops_learning(self):
        waiting = asyncio.Event()

        async def respond(messages, *, tools):
            if tools:
                return AssistantMessage("核对完成")
            waiting.set()
            await asyncio.Event().wait()

        self.complete.side_effect = respond
        chat = Conversation("committed", {}, {"LEPUS_MEMORY_WRITE": "review"})
        app = LepusApp(chat)
        async with app.run_test() as pilot:
            await pilot.press("a", "enter")
            await asyncio.wait_for(waiting.wait(), 2)
            await pilot.pause()
            self.assertEqual(len(app.query(".assistant")), 1)
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(len(app.query(".assistant")), 1)
            self.assertIn("学习已中止", str(app.query_one(".notice").content))
            self.assertEqual(chat.history, [("user", "a"), ("assistant", "核对完成")])
            self.assertEqual(len(read_history(self.home, "committed")), 2)
            self.complete.side_effect = [
                AssistantMessage("继续"),
                AssistantMessage('{"candidates":[]}'),
            ]
            await pilot.press("b", "enter")
            await pilot.pause()
            self.assertEqual(len(app.query(".assistant")), 2)
            self.assertEqual(
                self.complete.await_args_list[-2]
                .args[0]
                .count(AssistantMessage("核对完成")),
                1,
            )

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

    async def test_tui_upper_memory_requires_separate_review_of_profile(self):
        chat = Conversation("start", {}, {"LEPUS_MEMORY_WRITE": "review"})
        for topic in ("脚本", "服务"):
            prompt = f"我为{topic}选择 uv"
            entry = {
                "content": prompt,
                "evidence": prompt,
                "kind": "decision",
                "topics": [topic],
                "domain": "开发",
                "signal": "工具=uv",
                "declared": True,
            }
            self.complete.side_effect = [
                AssistantMessage("好"),
                AssistantMessage(json.dumps({"candidates": [entry]})),
            ]
            await chat.send(prompt, AsyncMock(), lambda event: None)
            [item] = chat.candidates()
            self.assertIn("画像线索 工具=uv", item.describe())
            self.assertIn("领域 开发", item.describe())
            chat.review(item.id, approve=True)
            chat.select()
        self.assertNotIn("L3 ·", self.complete.await_args_list[-2].args[0][0].content)
        app = LepusApp(chat)
        async with app.run_test(size=(44, 16)) as pilot:
            await pilot.press("ctrl+r", "4")
            self.assertIn("L2 · 开发", str(app.screen.body.content))
            await pilot.press("5")
            self.assertIn("待核对", str(app.screen.body.content))
            await pilot.press("y")
            self.assertIn("已确认", str(app.screen.body.content))
            await pilot.press("escape")
            self.complete.side_effect = [
                AssistantMessage("好"),
                AssistantMessage('{"candidates":[]}'),
            ]
            await chat.send("你好", AsyncMock(), lambda event: None)
            self.assertIn(
                "工具=uv", self.complete.await_args_list[-2].args[0][0].content
            )
            await pilot.press("ctrl+r", "5", "n")
            self.assertFalse(chat.profile_items())
            self.assertIn("暂无结构化画像", str(app.screen.body.content))
            await pilot.press("escape")

    async def test_stale_panel_is_read_only_and_respects_read_policy(self):
        with open_session(self.home, "fixture") as session:
            store = AtomicStore(session.db, Path.cwd(), "test")
            store.record("临时约定", confidence=0.1)
        chat = Conversation("start", {}, {})
        app = LepusApp(chat)
        async with app.run_test(size=(44, 16)) as pilot:
            await pilot.press("ctrl+r", "6", "y", "n")
            self.assertIn("待复核", str(app.screen.body.content))
            self.assertIn("临时约定", str(app.screen.body.content))
            self.assertIsNone(app.screen.candidate_id)
            await pilot.press("escape")
        self.assertIn("可信度低", chat.stale_details())
        disabled = Conversation("start", {}, {"LEPUS_MEMORY_READ": "off"})
        with self.assertRaisesRegex(ValueError, "已关闭"):
            disabled.stale_details()
        self.complete.assert_not_awaited()

    def test_piped_cli_cannot_declare_preferences(self):
        with (
            patch("sys.argv", ["lepus"]),
            patch(
                "sys.stdin",
                io.StringIO("/declare 语言=英文\n/profile\n/domains\n/exit\n"),
            ),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(main(), 0)
        self.assertIn("交互终端", err.getvalue())
        self.assertIn("暂无结构化画像", out.getvalue())
        self.assertIn("暂无匹配领域", out.getvalue())
