"""Exercise what a person sees and types in the two interactive terminals."""

import io
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent.cli import main
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.terminal import Conversation
from lepus_agent.tools import ToolCall


class SurfaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        project = root / "星图-demo"
        project.mkdir()
        self.enterContext(chdir(project))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", root))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LEPUS_API_KEY": "fixture-not-for-display",
                    "LEPUS_BASE_URL": "https://offline.invalid/v1",
                    "LEPUS_MODEL": "demo-model",
                    "TERM": "xterm-256color",
                    "COLUMNS": "92",
                    "LINES": "24",
                },
                clear=True,
            )
        )
        start = self.enterContext(patch("lepus_agent.cli.openai_provider"))
        self.complete = AsyncMock(return_value=AssistantMessage("答复内容"))
        start.return_value.__aenter__.return_value.complete = self.complete

    def cli(self, commands, tty=True):
        stdin, out, err = io.StringIO(commands), io.StringIO(), io.StringIO()
        for stream in stdin, out, err:
            stream.isatty = lambda: tty
        with (
            patch("sys.argv", ["lepus", "--session", "private-label"]),
            patch("sys.stdin", stdin),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(main(), 0, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_interactive_header_hides_id_and_pipes_remain_plain(self):
        out, err = self.cli("帮我看看\n/exit\n")
        for field in "Lepus", "demo-model", "星图-demo", "最近会话":
            self.assertIn(field, err)
        self.assertNotIn("private-label", out + err)
        self.assertNotIn("fixture-not-for-display", out + err)
        self.assertIn("●", out)
        self.assertIn("答复内容", out)
        piped, _ = self.cli("换个问题\n/exit\n", tty=False)
        self.assertEqual(piped, "答复内容\n")

    async def test_welcome_only_in_empty_project_session(self):
        chat = Conversation("private-label", {})
        await chat.send("编辑 [标题] 教程", AsyncMock(), lambda event: None)
        other = Path("other")
        other.mkdir()
        with chdir(other):
            await Conversation("elsewhere", {}).send(
                "其他项目的对话", AsyncMock(), lambda event: None
            )
        chat.select()
        app = LepusApp(chat)
        async with app.run_test(size=(96, 24)) as pilot:
            await pilot.pause()
            welcome = app.query_one("#welcome")
            for field in (
                "Lepus",
                "demo-model",
                "星图-demo",
                "最近会话",
                "编辑 [标题] 教程",
            ):
                self.assertIn(field, welcome.content.plain)
            self.assertNotIn("其他项目", welcome.content.plain)
            self.assertNotIn("private-label", welcome.content.plain)
            self.assertNotIn("fixture-not-for-display", welcome.content.plain)
            self.assertLessEqual(len(welcome.content.plain.splitlines()), 10)
            self.assertLess(welcome.region.y, 2)
            self.assertIn("?", app.export_screenshot())
            await pilot.press("ctrl+s", "enter")
            await pilot.pause()
            self.assertFalse(app.query("#welcome"))
            self.assertEqual(chat.history[-1], ("assistant", "答复内容"))
            await pilot.press("ctrl+n")
            self.assertTrue(app.query("#welcome"))
            app.editor.load_text("检查 [项目] 内容")
            await pilot.press("enter")
            await pilot.pause()
            self.assertFalse(app.query("#welcome"))
            self.assertFalse(app.query("#top"))
            question, answer = app.query_one(".user"), app.query_one(".assistant")
            self.assertEqual(question.region.x, answer.region.x)
            self.assertEqual(question.region.x, app.editor.region.x)
            self.assertLess(question.region.x, 7)
            self.assertLess(question.region.y, 3)
            self.assertLess(question.region.y, answer.region.y)
            self.assertNotIn("private-label", app.export_screenshot())
            self.assertTrue(app.editor.has_focus)

    async def test_fixed_prompt_and_history_navigation(self):
        self.complete.return_value = AssistantMessage(
            "\n\n".join(f"第 {i} 段" for i in range(80))
        )
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(74, 18)) as pilot:
            original = app.editor.region
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertFalse(app.query("#welcome"))
            self.assertGreater(app.transcript.max_scroll_y, 50)
            self.assertEqual(app.transcript.scroll_y, app.transcript.max_scroll_y)
            await pilot.press("ctrl+home")
            await pilot.pause()
            self.assertEqual(app.transcript.scroll_y, 0)
            self.assertEqual(app.editor.region, original)
            self.assertTrue(app.query_one("#latest").display)
            await pilot.press("ctrl+end")
            await pilot.pause()
            self.assertEqual(app.transcript.scroll_y, app.transcript.max_scroll_y)
            self.assertFalse(app.query_one("#latest").display)
            self.assertEqual(app.editor.region, original)

    async def test_tool_receipt_compact_expandable_and_replayed(self):
        Path("README.md").write_text("工具的私有回执\n更多内容", encoding="utf-8")
        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(ToolCall("hidden-id", "read_file", '{"path":"README.md"}'),)
            ),
            AssistantMessage("检查结束"),
        ]
        app = LepusApp(Conversation("reader"))
        async with app.run_test(size=(96, 24)) as pilot:
            await pilot.press("a", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            for repeat in range(2):
                if repeat:
                    await pilot.press("ctrl+n", "ctrl+s", "enter")
                    await pilot.pause()
                receipt = app.query_one(".receipt")
                self.assertIn("README.md", str(receipt.content))
                self.assertNotIn("hidden-id", str(receipt.content))
                self.assertNotIn("私有回执", str(receipt.content))
                self.assertLess(receipt.region.y, app.query_one(".assistant").region.y)
                app.editor.load_text("草稿")
                await pilot.press("ctrl+o")
                self.assertIn("私有回执", str(receipt.content))
                await pilot.press("ctrl+o")
                self.assertNotIn("私有回执", str(receipt.content))
                self.assertEqual(app.editor.text, "草稿")
            self.assertEqual(self.complete.await_count, 2)

    async def test_shortcuts_local_history_and_literal_questions(self):
        chat = Conversation(None, {})
        await chat.send("第一轮", AsyncMock(), lambda event: None)
        await chat.send("/new", AsyncMock(), lambda event: None)
        app = LepusApp(chat)
        async with app.run_test(size=(70, 17)) as pilot:
            await pilot.press("question_mark")
            self.assertTrue(app.guide.display)
            self.assertFalse(app.editor.text)
            await pilot.press("escape", "up")
            self.assertEqual(app.editor.text, "//new")
            await pilot.press("up")
            self.assertEqual(app.editor.text, "第一轮")
            await pilot.press("down", "down")
            self.assertEqual(app.editor.text, "")
            await pilot.press("a", "question_mark", "up")
            self.assertEqual(app.editor.text, "a?")
            self.assertFalse(app.guide.display)
            await pilot.press("ctrl+n", "up")
            self.assertFalse(app.editor.text)
            self.assertTrue(await pilot.click("#slash"))
            self.assertEqual(app.editor.text, "/")
            self.assertTrue(app.editor.suggestions.display)
        self.assertEqual(self.complete.await_count, 2)

    async def test_approval_is_below_the_turn_and_denies_by_default(self):
        from lepus_agent.lepus_tui.dialogs import Approval
        from lepus_agent.tools import Permission

        Path("fixture.txt").write_text("do not open")
        request = AssistantMessage(
            tool_calls=(ToolCall("hidden-call", "read_file", '{"path":"fixture.txt"}'),)
        )
        self.complete.side_effect = [request, AssistantMessage("已取消")]
        app = LepusApp(Conversation(None, {"read_file": Permission.ASK}))
        async with app.run_test(size=(60, 16)) as pilot:
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Approval)
            self.assertEqual(app.focused.id, "deny")
            panel = app.screen.query_one(".panel")
            self.assertEqual(panel.region.bottom, app.size.height)
            self.assertGreater(
                panel.region.y, app.transcript.query_one(".user").region.y
            )
            self.assertLess(
                app.screen.query_one("#allow").region.bottom, app.size.height
            )
            await pilot.press("down")
            self.assertEqual(app.focused.id, "allow")
            await pilot.press("up", "enter")
            await pilot.pause()
            self.assertIn("拒绝", self.complete.await_args.args[0][-1].content)
            self.assertNotIn("do not open", app.export_screenshot())
            self.assertTrue(app.editor.has_focus)

    def test_interactive_session_choice_uses_order_and_hides_private_keys(self):
        self.cli("项目一\n/exit\n")
        out, err = self.cli("/new private-two\n项目二\n/sessions\n2\n/history\n/exit\n")
        self.assertNotIn("private-", out + err)
        self.assertIn("1. 项目二", out)
        self.assertIn("2. 项目一", out)
        self.assertIn("项目一", out.split("回车返回")[-1])
        self.assertNotIn("项目二", out.split("回车返回")[-1])

    def test_cli_help_and_preview_are_local_and_do_not_edit_input(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        from lepus_agent.lepus_cli.completion import command_prompt

        with (
            create_pipe_input() as source,
            create_app_session(input=source, output=DummyOutput()),
        ):
            read = command_prompt(chat=Conversation("local", {}))
            source.send_text("??说说?\x0f\x0f\n第二行\r")
            self.assertEqual(read(), "说说?\n第二行")
        self.complete.assert_not_awaited()

    def test_narrow_cli_wraps_instead_of_truncating_questions_and_replies(self):
        with patch.dict(os.environ, COLUMNS="40", LINES="12"):
            self.complete.return_value = AssistantMessage(
                "查" * 70 + "结论" + "\n\n" + "x" * 140
            )
            out, _ = self.cli("问" * 71 + "问题结尾\n/exit\n")
        self.assertEqual(out.count("问"), 72)
        self.assertEqual(out.count("查"), 70)
        self.assertGreaterEqual(out.count("x"), 140)
        self.assertIn("结论", out)
        self.assertNotIn("…", out.replace("正在思考…", ""))

    def test_welcome_fits_long_titles_in_cells_without_mutating_storage(self):
        from rich.cells import cell_len

        from lepus_agent.commands.welcome import WelcomeCard
        from lepus_agent.sessions.history import SessionSummary

        recent = tuple(
            SessionSummary("private-" + str(i), "星图 🐇 [red]\n" * 10, 3, 1e50)
            for i in range(5)
        )
        card = WelcomeCard(
            "an-extra-long-provider-model-name-2026", "~/中文项目" * 12, recent
        )
        for width in [0, 1, 18, 35, 36, 50, 61, 62, 71, 92, 140]:
            for height in [0, 1, 6, 8, 9, 12]:
                view = card.render(width, height, tui=True).plain
                with self.subTest(width=width, height=height):
                    self.assertNotIn("private-", view)
                    self.assertLessEqual(len(view.splitlines()), height)
                    for line in view.splitlines():
                        self.assertLessEqual(cell_len(line), width)
        home = Path.cwd() / "absent"
        self.assertFalse(WelcomeCard.load(home, "demo").recent)
        self.assertFalse(home.exists())

    async def test_tool_preview_failure_cannot_turn_a_saved_reply_into_an_error(self):
        import sqlite3

        Path("note").write_text("临时")
        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(ToolCall("hidden", "read_file", '{"path":"note"}'),)
            ),
            AssistantMessage("已答复"),
        ]
        chat = Conversation("fixture")
        with patch(
            "lepus_agent.terminal.read_turn",
            side_effect=sqlite3.OperationalError("busy"),
        ):
            await chat.send("可以读取吗", AsyncMock(), lambda event: None)
        self.assertIsNone(chat.latest_receipt)
        self.assertEqual(chat.history[-1], ("assistant", "已答复"))
        chat.select("fixture")
        self.assertIn("临时", chat.latest_receipt.result)
        self.complete.assert_awaited()

    def test_grouped_tools_are_bounded_and_do_not_claim_success_on_denial(self):
        from lepus_agent.commands.receipts import receipt
        from lepus_agent.events import RunEvent
        from lepus_agent.tools import ToolResult

        calls = tuple(
            ToolCall(str(i), "read_file", '{"path":"file.txt"}') for i in range(4)
        )
        messages = [AssistantMessage(tool_calls=calls)]
        events = []
        for i, call in enumerate(calls):
            messages.append(
                ToolResult(call.id, ("file.txt:1: [red] 范例\x1b[0m\n" * 1000))
            )
            state = "tool.denied" if i == 1 else "tool.succeeded"
            events.append(RunEvent(state, "s", "t", tool_call_id=call.id))
        preview = receipt(messages, events)
        self.assertIn("4 次", preview.title)
        self.assertIn("1 次未完成", preview.title)
        self.assertIn("已拒绝", preview.result)
        self.assertIn("另有 1 次调用", preview.result)
        self.assertLessEqual(len(preview.result.splitlines()), 10)
        self.assertNotIn("\x1b", preview.result)
        self.assertNotIn("已读", receipt(messages).result)

    async def test_long_approval_can_be_scrolled_without_changing_consent(self):
        import json

        from textual.containers import VerticalScroll

        from lepus_agent.lepus_tui.dialogs import Approval

        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(32, 12)) as pilot:
            tool = ToolCall(
                "approval",
                "sandbox_run",
                json.dumps({"files": [f"src/file{i}.py" for i in range(30)]}),
            )
            app.push_screen(Approval(tool))
            await pilot.pause()
            details = app.screen.query_one(VerticalScroll)
            for width, height in ((32, 12), (50, 16), (110, 34)):
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                self.assertGreater(details.size.height, 0)
                self.assertGreater(details.max_scroll_y, 0)
                self.assertLessEqual(
                    app.screen.query_one("#allow").region.bottom, height
                )
                self.assertEqual(app.focused.id, "deny")
            await pilot.press("pagedown")
            await pilot.pause()
            self.assertGreater(details.scroll_y, 0)
            self.assertEqual(app.focused.id, "deny")
            await pilot.press("escape")
            self.assertTrue(app.editor.has_focus)
        self.complete.assert_not_awaited()
