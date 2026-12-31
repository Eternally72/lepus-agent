"""Exercise what a person sees and types in the two interactive terminals."""

import asyncio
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

    def test_native_cli_keeps_its_loop_while_reading_the_next_question(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        stdin, out, err = io.StringIO(), io.StringIO(), io.StringIO()
        for stream in stdin, out, err:
            stream.isatty = lambda: True
            stream.fileno = lambda: 1
        done = asyncio.Event()
        order = []

        async def observe(db, home, workspace, events, prompt, *args, **kwargs):
            order.append(prompt)
            if prompt == "第一轮":
                try:
                    await asyncio.wait_for(done.wait(), 1.5)
                finally:
                    order.append("第一轮分析结束")
            else:
                done.set()

        with (
            create_pipe_input() as source,
            create_app_session(input=source, output=DummyOutput()),
            patch("sys.argv", ["lepus", "--new"]),
            patch("sys.stdin", stdin),
            redirect_stdout(out),
            redirect_stderr(err),
            patch("lepus_agent.application.agent.after_turn", observe),
        ):
            source.send_text("第一轮\r第二轮\r/exit\r")
            self.assertEqual(main(), 0)
        self.assertEqual(order, ["第一轮", "第二轮", "第一轮分析结束"])
        self.assertEqual(self.complete.await_count, 2)

    def test_interactive_header_hides_id_and_pipes_remain_plain(self):
        out, err = self.cli("帮我看看\n/exit\n")
        for field in "Lepus", "demo-model", "星图-demo", "✦":
            self.assertIn(field, err)
        self.assertNotIn("最近会话", err)
        self.assertNotIn("╭", err)
        self.assertNotIn("private-label", out + err)
        self.assertNotIn("fixture-not-for-display", out + err)
        self.assertIn("●", out)
        self.assertIn("答复内容", out)
        piped, _ = self.cli("换个问题\n/exit\n", tty=False)
        self.assertEqual(piped, "答复内容\n")

    def test_cli_separates_turns_but_leaves_pipes_unformatted(self):
        from rich.console import Console

        from lepus_agent.lepus_cli.surface import Transcript

        output = io.StringIO()
        transcript = Transcript(Console(file=output, width=60))
        transcript.question("第一问")
        transcript.answer("答复的第一段\n\n第一轮末尾")
        transcript.question("第二问")
        rows = [row.strip() for row in output.getvalue().splitlines()]
        self.assertEqual(rows[0], "❯ 第一问")
        self.assertEqual(rows[rows.index("第一轮末尾") + 1 : -1], ["", "", "❯ 第二问"])
        plain, _ = self.cli("第一问\n第二问\n/exit\n", tty=False)
        self.assertEqual(plain, "答复内容\n答复内容\n")

    async def test_tui_separates_turns_in_live_and_restored_conversations(self):
        self.complete.side_effect = [
            AssistantMessage("第一段\n\n第一轮末尾"),
            AssistantMessage("第二轮答复"),
        ]
        for replay in (False, True):
            app = LepusApp(Conversation("spacing", {}))
            async with app.run_test(size=(70, 26)) as pilot:
                if not replay:
                    for prompt in ("第一问", "第二问"):
                        app.editor.load_text(prompt)
                        await pilot.press("enter")
                        await app.workers.wait_for_complete()
                await pilot.pause()
                rows = [s.text.strip() for s in app.screen._compositor.render_strips()]
                start = rows.index("第一轮末尾")
                self.assertEqual(rows[start + 1 : start + 4], ["", "", "❯ 第二问"])
                self.assertEqual(rows[start + 4 : start + 6], ["", "● 第二轮答复"])

    async def test_live_turn_renders_each_tool_before_the_answer_and_replaces_draft(
        self,
    ):
        from lepus_agent.provider.streaming import current_stream

        Path("a.txt").write_text("不要自动展开")
        Path("b.txt").write_text("仅在点开后显示")
        waiting = asyncio.Event()
        finish = asyncio.Event()

        async def reply(messages, *, tools):
            output = current_stream.get()
            if output.step == 1:
                output.emit("summary", "**核对两个文件**\n" + "摘要" * 70)
                return AssistantMessage(
                    tool_calls=(
                        ToolCall("hidden-id", "read_file", '{"path":"a.txt"}'),
                        ToolCall("hidden-two", "read_file", '{"path":"b.txt"}'),
                    )
                )
            output.emit("text", "第一段")
            output.emit("text", "\x1b[9m草稿")
            waiting.set()
            await finish.wait()
            return AssistantMessage("第一段，**这是终稿**")

        self.complete.side_effect = reply
        app = LepusApp(Conversation("stream"))
        async with app.run_test(size=(94, 25)) as pilot:
            await pilot.press("a", "enter")
            await asyncio.wait_for(waiting.wait(), 3)
            await pilot.pause(0.12)
            self.assertEqual(len(app.query(".receipt")), 2)
            view = "\n".join(s.text for s in app.screen._compositor.render_strips())
            self.assertIn("核对两个文件", view)
            self.assertNotIn("**核对两个文件**", view)
            self.assertEqual(view.count("读取文件"), 2)
            self.assertIn("第一段", view)
            self.assertIn("草稿", view)
            self.assertNotIn("hidden-id", view)
            self.assertNotIn("不要自动展开", view)
            self.assertFalse(app.chat.history)
            self.assertFalse(app.query(".assistant"))
            self.assertNotIn("\x1b", str(app.query_one(".draft").content))
            first, last = app.query(".receipt")
            self.assertEqual(first.region.bottom, last.region.y)
            self.assertEqual(first.region.height, 1)
            self.assertNotIn("read_file", view)
            self.assertIn("a.txt", str(first.content))
            self.assertIn("b.txt", str(last.content))
            await pilot.press("ctrl+o")
            self.assertIn("仅在点开后显示", str(last.content))
            self.assertNotIn("不要自动展开", str(first.content))
            await pilot.press("ctrl+o")
            finish.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertFalse(app.query(".draft"))
            self.assertEqual(len(app.query(".assistant")), 1)
            self.assertEqual(len(app.query(".receipt")), 2)
            view = "\n".join(s.text for s in app.screen._compositor.render_strips())
            self.assertEqual(view.count("第一段"), 1)
            self.assertIn("这是终稿", view)
            self.assertNotIn("草稿", view)
            self.assertIn("a.txt", view)
            self.assertIn("b.txt", view)
            self.assertEqual(app.chat.history[-1][1], "第一段，**这是终稿**")
            first, last = app.query(".receipt")
            await pilot.click(first)
            await pilot.pause()
            self.assertIn("不要自动展开", str(first.content))
            self.assertNotIn("仅在点开后显示", str(last.content))
            await pilot.press("ctrl+o")
            self.assertIn("仅在点开后显示", str(last.content))
            await pilot.press("ctrl+n", "ctrl+s", "enter")
            await pilot.pause()
            self.assertFalse(app.query(".summary"))
            self.assertEqual(len(app.query(".receipt")), 2)
            self.assertEqual(len(app.query(".assistant")), 1)

    async def test_web_steps_show_results_and_source_without_model_instructions(self):
        from lepus_agent.lepus_tui.dialogs import Approval
        from lepus_agent.tools.web import PAGE_NOTICE, SEARCH_NOTICE

        os.environ["LEPUS_SEARCH_URL"] = "https://example.org/search"
        download = self.enterContext(patch("lepus_agent.tools.web._download"))
        fetch = asyncio.Event()

        async def page_contents(url, types, **options):
            if url.path == "/search":
                return (
                    "application/json",
                    '{"results":[{"title":"北京天气预报","url":"https://example.org/bj"}]}',
                )
            await fetch.wait()
            return "text/plain", "北京白天多云，夜间晴。"

        download.side_effect = page_contents
        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(ToolCall("one", "web_search", '{"query":"北京天气"}'),)
            ),
            AssistantMessage(
                tool_calls=(
                    ToolCall(
                        "two", "web_fetch", '{"url":"https://example.org/bj?q=private"}'
                    ),
                )
            ),
            AssistantMessage("见[北京天气预报](https://example.org/bj)"),
        ]
        app = LepusApp(Conversation("weather"))
        async with app.run_test(size=(96, 27)) as pilot:
            app.editor.load_text("查一下北京天气")
            await pilot.press("enter")
            for i, name in enumerate(("web_search", "web_fetch")):
                await pilot.pause()
                self.assertIsInstance(app.screen, Approval)
                self.assertEqual(app.screen.call.name, name)
                shown = str(app.screen.query_one("VerticalScroll Static").content)
                self.assertEqual(
                    shown, ("北京天气", "https://example.org/bj?q=private")[i]
                )
                self.assertEqual(download.await_count, i)
                self.assertIn(
                    "等待确认", str(app.thread.query(".receipt").last().content)
                )
                await pilot.press("y")
            await pilot.pause()
            search, page = app.query(".receipt")
            self.assertIn("执行中", str(page.content))
            await pilot.press("ctrl+o")
            self.assertIn("北京天气预报", str(search.content))
            self.assertNotIn("Ctrl+T", str(search.content))
            fetch.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertIn("Ctrl+T", str(search.content))
            self.assertIn("1 条结果", str(search.content))
            self.assertIn("example.org", str(page.content))
            self.assertNotIn("已完成", str(page.content))
            self.assertNotIn("web_fetch", str(page.content))
            self.assertLess(search.region.y, page.region.y)
            self.assertLess(page.region.y, app.query_one(".assistant").region.y)
            await pilot.press("ctrl+o")
            self.assertIn("北京天气预报", str(search.content))
            self.assertIn("北京白天多云", str(page.content))
            for row in (search, page):
                self.assertNotIn("仅作参考", str(row.content))
                self.assertNotIn("q=private", str(row.content))
            inputs = self.complete.await_args.args[0]
            self.assertTrue(inputs[-3].content.startswith(SEARCH_NOTICE))
            self.assertTrue(inputs[-1].content.startswith(PAGE_NOTICE))
            await pilot.press("ctrl+o")
            await pilot.resize_terminal(44, 20)
            await pilot.pause()
            self.assertIn("example.org", str(page.content))
            self.assertIn("1 条结果", str(search.content))
            self.assertNotIn("Ctrl+O", str(search.content))

    async def test_escape_cleans_partial_stream_and_restores_editor(self):
        from lepus_agent.provider.streaming import current_stream

        async def blocked(messages, *, tools):
            current_stream.get().emit("text", "还没有结束")
            await asyncio.Event().wait()

        self.complete.side_effect = blocked
        app = LepusApp(Conversation("interrupted"))
        async with app.run_test(size=(42, 14)) as pilot:
            await pilot.press("a", "enter")
            await pilot.pause(0.1)
            self.assertIn("还没有结束", str(app.query_one(".draft").content))
            app.editor.load_text("下一条问题")
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.query(".draft"))
            self.assertFalse(app.query(".assistant"))
            self.assertFalse(app.chat.history)
            self.assertEqual(app.editor.text, "下一条问题")
            self.assertTrue(app.editor.has_focus)

    async def test_follow_long_draft_scroll_back_and_retry_a_failed_stream(self):
        from lepus_agent.provider.base import TransientProviderError
        from lepus_agent.provider.streaming import current_stream

        more, fail = asyncio.Event(), asyncio.Event()

        async def reply(messages, *, tools):
            if self.complete.await_count > 1:
                return AssistantMessage("重试成功")
            stream = current_stream.get()
            stream.emit("text", "开头\n" + "测试\n" * 35 + "当前结尾")
            await more.wait()
            stream.emit("text", "\n补充一段")
            await fail.wait()
            raise TransientProviderError("连接中断")

        self.complete.side_effect = reply
        app = LepusApp(Conversation("long"))
        async with app.run_test(size=(48, 15)) as pilot:
            app.editor.load_text("原问题")
            await pilot.press("enter")
            await pilot.pause(0.15)
            view = "\n".join(s.text for s in app.screen._compositor.render_strips())
            self.assertIn("当前结尾", view)
            await pilot.press("ctrl+home")
            more.set()
            await pilot.pause(0.15)
            self.assertEqual(app.transcript.scroll_y, 0)
            await pilot.press("ctrl+end")
            await pilot.pause()
            view = "\n".join(s.text for s in app.screen._compositor.render_strips())
            self.assertIn("补充一段", view)
            fail.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertFalse(app.query(".draft"))
            self.assertFalse(app.chat.history)
            self.assertEqual(app.editor.text, "原问题")
            self.assertIn("连接中断", str(app.query_one(".error").content))
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(
                app.chat.history, [("user", "原问题"), ("assistant", "重试成功")]
            )
            self.assertEqual(len(app.query(".assistant")), 1)

    def test_cli_live_output_clears_before_commit_and_pipes_see_only_the_answer(self):
        from lepus_agent.provider.streaming import current_stream

        async def reply(messages, *, tools):
            if preview := current_stream.get():
                if preview.step == 1:
                    preview.emit("summary", "公开摘要")
                    return AssistantMessage(
                        tool_calls=(ToolCall("ignored-key", "current_time", "{}"),)
                    )
                preview.emit("text", "临时预览")
            return AssistantMessage("完整回复")

        self.complete.side_effect = reply
        out, _ = self.cli("看看时间\n/exit\n")
        self.assertIn("公开摘要", out)
        self.assertIn("临时预览", out)
        self.assertEqual(out.count("完整回复"), 1)
        self.assertEqual(out.count("已完成"), 1)
        self.assertNotIn("ignored-key", out)
        plain, _ = self.cli("看看时间\n/exit\n", tty=False)
        self.assertEqual(plain, "完整回复\n")

    def test_one_shot_shows_preview_only_to_a_terminal_and_keeps_id_for_scripts(self):
        from lepus_agent.provider.streaming import current_stream

        async def reply(messages, *, tools):
            if preview := current_stream.get():
                preview.emit("text", "仅供预览")
            return AssistantMessage("确认结果")

        self.complete.side_effect = reply
        for terminal, trace in ((True, False), (False, False), (True, True)):
            out, err = io.StringIO(), io.StringIO()
            out.isatty = err.isatty = lambda terminal=terminal: terminal
            args = ["lepus", "--session", "private-label", "单次请求"]
            if trace:
                args.insert(1, "--trace")
            with (
                self.subTest(terminal=terminal, trace=trace),
                patch("sys.argv", args),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                self.assertEqual(main(), 0, err.getvalue())
                self.assertEqual("仅供预览" in out.getvalue(), terminal and not trace)
                self.assertEqual(
                    "private-label" in err.getvalue(), trace or not terminal
                )
                self.assertEqual(out.getvalue().count("确认结果"), 1)
                if not terminal:
                    self.assertEqual(out.getvalue(), "确认结果\n")

    async def test_intro_scrollback_and_session_picker_keep_titles_private(self):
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
            for field in ("Lepus", "demo-model", "星图-demo"):
                self.assertIn(field, welcome.content.plain)
            self.assertNotIn("最近会话", welcome.content.plain)
            self.assertNotIn("编辑 [标题] 教程", welcome.content.plain)
            self.assertNotIn("其他项目", welcome.content.plain)
            self.assertNotIn("private-label", welcome.content.plain)
            self.assertNotIn("fixture-not-for-display", welcome.content.plain)
            self.assertEqual(len(welcome.content.plain.splitlines()), 3)
            self.assertEqual(welcome.region.height, 3)
            self.assertLess(welcome.region.y, 2)
            self.assertIn("F1", app.export_screenshot())
            await pilot.press("ctrl+s", "enter")
            await pilot.pause()
            self.assertFalse(app.query("#welcome"))
            self.assertEqual(chat.history[-1], ("assistant", "答复内容"))
            await pilot.press("ctrl+n")
            self.assertTrue(app.query("#welcome"))
            app.editor.load_text("检查 [项目] 内容")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(len(app.query("#welcome")), 1)
            self.assertFalse(app.query("#top"))
            question, answer = app.query_one(".user"), app.query_one(".assistant")
            self.assertEqual(question.region.x, answer.region.x)
            self.assertEqual(question.region.x, app.editor.region.x)
            self.assertEqual(question.region.x, 3)
            self.assertLessEqual(question.region.y, 6)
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

    async def test_intro_scrolls_as_one_mark_and_model_moves_to_the_footer(self):
        self.complete.return_value = AssistantMessage("正文\n\n" * 32)
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(96, 24)) as pilot:

            def screen():
                return "\n".join(s.text for s in app.screen._compositor.render_strips())

            editor = app.editor.region
            self.assertEqual(screen().count("demo-model"), 1)
            await pilot.press("a", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertNotIn("Lepus Agent", screen())
            self.assertIn("demo-model", screen().splitlines()[-1])
            self.assertEqual(app.editor.region, editor)
            await pilot.press("ctrl+home")
            await pilot.pause()
            self.assertIn("Lepus Agent", screen())
            app.transcript.scroll_to(y=2, animate=False)
            await pilot.pause()
            self.assertNotIn("星图-demo", screen())
            self.assertIn("回到最新", screen())
            await pilot.press("ctrl+end")
            await pilot.pause()
            self.assertEqual(screen().count("demo-model"), 1)

    async def test_footer_fits_long_plan_model_notices_and_full_shortcuts(self):
        from dataclasses import replace

        chat = Conversation(None, {})
        await chat.send("继续上次的工作", AsyncMock(), lambda _: None)
        from lepus_agent.provider.selection import Plan

        chat.settings = replace(
            chat.settings,
            subscription=Plan("chatgpt", "fixture", "plan"),
            model="很长的模型名" * 9,
        )
        app = LepusApp(chat)
        async with app.run_test(size=(100, 24)) as pilot:
            app.review_label.update("待审 999")
            app.inbox_button.label = "未读 20+"
            app.hints.add_class("pending", "unread")
            for width in (28, 45, 62, 72, 80, 99, 108, 145):
                await pilot.resize_terminal(width, 19)
                await pilot.pause()
                row = app.screen._compositor.render_strips()[-1].text
                with self.subTest(width=width):
                    self.assertIn("F1 快捷键", row)
                    self.assertIn("未读 20+", row)
                    if width >= 62:
                        self.assertIn("管理用量", row)
                    for widget in app.hints.children:
                        if not widget.display or not widget.region.width:
                            continue
                        self.assertTrue(
                            app.hints.content_region.contains_region(widget.region)
                        )
                        if widget is not app.model_label:
                            value = (
                                widget.label
                                if hasattr(widget, "label")
                                else widget.content
                            )
                            self.assertIn(str(value), row)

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

    async def test_guide_and_commands_have_distinct_keys_and_targets(self):
        app = LepusApp(Conversation("guide", {}))
        async with app.run_test(size=(119, 15)) as pilot:
            for key in ("f1", "question_mark", "FULLWIDTH QUESTION MARK"):
                with self.subTest(key=key):
                    await pilot.press(key)
                    self.assertTrue(app.guide.display)
                    self.assertFalse(app.editor.suggestions.display)
                    self.assertEqual(app.editor.text, "")
                    await pilot.press("escape")
            for key in ("slash", "FULLWIDTH SOLIDUS"):
                with self.subTest(key=key):
                    app.editor.load_text("")
                    await pilot.press(key, "m")
                    self.assertEqual(app.editor.text, "/m")
                    self.assertTrue(app.editor.suggestions.display)
                    await pilot.press("f1")
                    self.assertTrue(app.guide.display)
                    self.assertFalse(app.editor.suggestions.display)
                    await pilot.resize_terminal(80, 20)
                    await pilot.pause()
                    self.assertFalse(app.editor.suggestions.display)
                    await pilot.press("escape")
                    self.assertFalse(app.guide.display)
                    self.assertEqual(app.editor.text, "/m")
                    self.assertTrue(app.editor.suggestions.display)
            app.editor.load_text("")
            await pilot.press(
                "a",
                "FULLWIDTH QUESTION MARK",
                "FULLWIDTH SOLIDUS",
                "question_mark",
                "slash",
            )
            draft = "a？／?/"
            self.assertEqual(app.editor.text, draft)
            await pilot.press("f1", "f1")
            self.assertFalse(app.guide.display)
            self.assertEqual(app.editor.text, draft)
            app.editor.load_text("")
            for width in (119, 72, 55):
                await pilot.resize_terminal(width, 15)
                await pilot.pause()
                slash = app.query_one("#slash")
                self.assertFalse(app.keys_button.region.overlaps(slash.region))
                self.assertTrue(await pilot.click("#keys", offset=(2, 0)))
                self.assertTrue(app.guide.display)
                self.assertTrue(await pilot.click("#slash", offset=(2, 0)))
                self.assertFalse(app.guide.display)
                self.assertEqual(app.editor.text, "/")
                self.assertTrue(app.editor.suggestions.display)
                app.editor.load_text("")
        self.complete.assert_not_awaited()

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

    def test_short_approval_preserves_exact_targets_and_falls_back_for_extra_data(self):
        import json

        from lepus_agent.terminal import tool_arguments

        for params in (
            {"query": "今天 [red] 天气"},
            {"query": "今天", "limit": 2},
            {"query": "第一行\n第二行"},
            {"query": "空格 "},
            {"query": "\x1b[2J"},
        ):
            call = ToolCall("test", "web_search", json.dumps(params))
            self.assertEqual(json.loads(tool_arguments(call)), params)
            shown = tool_arguments(call, approval_home=Path.cwd())
            if params["query"] == "今天 [red] 天气":
                self.assertEqual(shown, params["query"])
            else:
                self.assertEqual(json.loads(shown), params)
                self.assertNotIn("\x1b", shown)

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

    async def test_cli_help_and_preview_are_local_and_do_not_edit_input(self):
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
            self.assertEqual(await read(), "说说?\n第二行")
            source.send_text("？？草稿？／?/\x1bOP\x1bOP\r")
            self.assertEqual(await read(), "草稿？／?/")
            source.send_text("／help\r")
            self.assertEqual(await read(), "/help")
            source.send_text("/tas\x1bOP\x1bOP\x1b[B\r\r")
            self.assertEqual(await read(), "/task")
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

    def test_intro_fits_long_text_in_cells_without_opening_history(self):
        from rich.cells import cell_len

        from lepus_agent.commands.welcome import WelcomeCard

        card = WelcomeCard(
            "an-extra-long-provider-model-name-2026", "~/中文项目 🐇 [red]" * 12
        )
        for width in [0, 1, 18, 35, 36, 50, 61, 62, 71, 92, 140]:
            for height in [0, 1, 6, 8, 9, 12]:
                view = card.render(width, height).plain
                with self.subTest(width=width, height=height):
                    self.assertLessEqual(len(view.splitlines()), min(height, 3))
                    for line in view.splitlines():
                        self.assertLessEqual(cell_len(line), width)
        chat = Conversation(None, {})
        with patch(
            "lepus_agent.sessions.history.list_sessions", side_effect=AssertionError
        ):
            self.assertEqual(WelcomeCard.current(chat).model, "demo-model")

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
