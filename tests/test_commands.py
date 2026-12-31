"""Offline tests at the two terminal entry points and the command API."""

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


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.home = root / "profile"
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", root))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LEPUS_HOME": str(self.home),
                    "LEPUS_API_KEY": "offline",
                    "LEPUS_BASE_URL": "https://offline.invalid",
                    "LEPUS_MODEL": "test-model",
                },
                clear=True,
            )
        )
        provider = self.enterContext(patch("lepus_agent.cli.openai_provider"))
        self.complete = AsyncMock(return_value=AssistantMessage("ok"))
        provider.return_value.__aenter__.return_value.complete = self.complete

    def cli(self, *args, stdin=""):
        with (
            patch("sys.argv", ["lepus", *args]),
            patch("sys.stdin", io.StringIO(stdin)),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            status = main()
        return status, out.getvalue(), err.getvalue()

    def test_notification_controls_are_project_local_without_model(self):
        os.environ.clear()
        os.environ["LEPUS_HOME"] = str(self.home)
        self.assertIn("桌面通知已关闭", self.cli("notify", "status")[1])
        self.assertFalse(self.home.exists())
        self.assertIn("/runtime start", self.cli("/notify on")[1])
        self.assertIn(
            "22:00", self.cli("notify", "quiet", "22:00", "08:00", "Asia/Shanghai")[1]
        )
        self.assertIn("Asia/Shanghai", self.cli("/notify")[1])
        self.assertNotEqual(0, self.cli("/notify quiet 08:00 08:00")[0])
        self.assertIn("无免打扰", self.cli("/notify quiet off")[1])
        self.assertIn("桌面通知已关闭", self.cli("notify", "off")[1])
        self.complete.assert_not_awaited()

    def test_desktop_probe_is_explicit_and_never_inherits_secrets(self):
        import subprocess

        with patch(
            "subprocess.run", return_value=subprocess.CompletedProcess([], 0)
        ) as launch:
            code, output, _ = self.cli("notify", "test")
        self.assertEqual(code, 0)
        self.assertIn("已提交", output)
        called = launch.call_args
        self.assertTrue(Path(called.args[0][0]).is_absolute())
        self.assertFalse(called.kwargs.get("shell"))
        self.assertNotIn("LEPUS_API_KEY", called.kwargs["env"])
        self.assertNotIn("LEPUS_HOME", called.kwargs["env"])
        self.assertNotEqual(Path(called.kwargs["cwd"]), Path.cwd())
        self.assertLessEqual(called.kwargs["timeout"], 10)
        self.assertIn("已关闭", self.cli("/notify")[1])
        self.complete.assert_not_awaited()

    def test_external_script_can_submit_stdin_without_creating_a_chat(self):
        os.environ.clear()
        os.environ["LEPUS_HOME"] = str(self.home)
        self.assertIn("本地", self.cli("schedule", "on-event", "build")[1])
        code, out, err = self.cli(
            "event", "send", "build", "ci-852", stdin="第三方内容\n/schedule run"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("事件 #1", out)
        self.assertIn("已排队", out)
        self.assertNotIn("第三方内容", out)
        self.assertIn(
            "未重复",
            self.cli(
                "event", "send", "build", "ci-852", stdin="第三方内容\n/schedule run"
            )[1],
        )
        self.assertIn("已收到", self.cli("schedule", "run")[1])
        self.assertIn("/inbox 1", self.cli("event", "status", "1")[1])
        self.assertNotIn("第三方内容", self.cli("/inbox")[1])
        contents = self.cli("/inbox 1")[1]
        self.assertIn("外部事件", contents)
        self.assertEqual(contents.count("第三方内容"), 1)
        local = self.cli("/schedule result 1")[1]
        self.assertIn("外部事件原文", local)
        self.assertIn("│ /schedule run", local)
        self.assertIn("暂无", self.cli("/sessions")[1])
        self.complete.assert_not_awaited()

    async def test_tui_registers_a_bounded_event_and_distinguishes_data_from_analysis(
        self,
    ):
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            for cmd, labels in [
                (
                    "/schedule on-event checks --runs 2 --then 提取失败测试名",
                    ("最多 2 次", "发送给后台模型"),
                ),
                ("/event send checks test-1 原文内容", ("事件 #1", "已排队")),
                ("/schedule run", ("回答已保存",)),
                ("/inbox 1", ("外部事件原文", "│ 原文内容", "模型分析", "ok")),
                ("/event status 1", ("已完成", "/inbox 1")),
            ]:
                app.editor.load_text(cmd)
                await pilot.press("enter")
                await pilot.pause()
                for label in labels:
                    self.assertIn(label, app.screen.text)
                await pilot.press("escape")
                await pilot.pause()
        self.complete.assert_awaited_once()

    def test_event_result_is_plain_terminal_text_in_both_views(self):
        self.complete.return_value = AssistantMessage(
            "分析完成\x1b[0m\r\u202e\n两项通过"
        )
        self.cli("/schedule on-event build --then 检查状态")
        self.cli("/event send build job-42 两项通过")
        self.assertIn("已保存", self.cli("/schedule run")[1])
        for command in ("/inbox 1", "/schedule result 1"):
            output = self.cli(command)[1]
            self.assertIn("分析完成", output)
            self.assertIn("\n两项通过", output)
            self.assertNotRegex(output, r"[\x1b\r\u202e]")

    def test_event_analysis_does_not_turn_external_text_into_a_user_session(self):
        self.cli("/schedule on-event checks --then 提取检查名")
        self.cli("/event send checks build-9 外部脚本内容")
        self.assertIn("已保存", self.cli("/schedule run")[1])
        self.complete.assert_awaited_once()
        self.assertIn("外部脚本内容", self.cli("/inbox 1")[1])
        self.assertIn("暂无", self.cli("/sessions")[1])
        self.assertIn("没有匹配", self.cli("/history 外部脚本内容")[1])

    def test_batched_local_events_never_ask_for_provider_credentials(self):
        from lepus_agent import api

        os.environ.clear()
        os.environ["LEPUS_HOME"] = str(self.home)
        scope = {"home": self.home, "workspace": Path.cwd()}
        api.create_event_trigger("checks", **scope)
        for n in range(33):
            api.enqueue_event("checks", f"build-{n}", "成功", **scope)
        status, result, err = self.cli("/schedule run")
        self.assertEqual(status, 0, err)
        self.assertEqual(result.count("已收到"), 32)
        self.assertEqual(self.cli("/schedule run")[1].count("已收到"), 1)
        self.complete.assert_not_awaited()

    def test_mixed_dispatch_honors_the_same_local_batch_limit(self):
        from lepus_agent import api

        scope = {"home": self.home, "workspace": Path.cwd()}
        api.create_event_trigger("checks", **scope)
        for n in range(33):
            api.enqueue_event("checks", f"build-{n}", "通过", **scope)
        api.create_event_trigger("summary", question="归纳", **scope)
        api.enqueue_event("summary", "job", "测试失败", **scope)
        status, result, err = self.cli("/schedule run")
        self.assertEqual(status, 0, err)
        self.assertEqual(result.count("已收到"), 32)
        self.assertEqual(api.event_status(33, **scope).status, "queued")
        self.assertEqual(api.event_status(34, **scope).status, "completed")
        self.assertEqual(api.runtime_status(**scope).queued_events, 1)
        pending = self.cli("/runtime status")[1]
        self.assertIn("事件排队 1", pending)
        self.assertNotIn("测试失败", pending)
        self.assertEqual(self.cli("/schedule run")[1].count("已收到"), 1)
        self.complete.assert_awaited_once()

    def test_model_event_needs_a_fresh_opt_in_after_topic_replacement(self):
        self.cli("/schedule on-event checks --then 哪个任务失败了")
        self.cli("/event send checks check-31 bad")
        with self.assertLogs("lepus", level="ERROR") as errors:
            self.assertNotEqual(self.cli("/event send checks check-32 bad")[0], 0)
        self.assertIn("剩余", errors.output[0])
        self.assertEqual(self.cli("/schedule pause 1")[0], 0)
        self.assertIn("/schedule resume 1", self.cli("/event status 1")[1])
        self.assertIn("已取消", self.cli("/schedule cancel 1")[1])
        self.assertIn("已取消", self.cli("event", "status", "1")[1])
        self.cli("/schedule on-event checks")
        self.assertIn("未重复", self.cli("/event send checks check-31 bad")[1])
        self.assertIn("暂无", self.cli("/schedule run")[1])
        self.complete.assert_not_awaited()

    def test_runtime_controls_are_local_and_need_no_model(self):
        os.environ.clear()
        os.environ["LEPUS_HOME"] = str(self.home)
        code, output, _ = self.cli("runtime", "status")
        self.assertEqual(code, 0)
        self.assertIn("未运行", output)
        self.assertFalse(self.home.exists())
        self.assertIn("未运行", self.cli("/runtime")[1])
        self.assertNotEqual(self.cli("/runtime sleep bad")[0], 0)
        self.assertNotEqual(self.cli("/runtime unknown")[0], 0)
        self.complete.assert_not_awaited()

    def test_runtime_overview_does_not_expose_reminder_text_or_open_a_chat(self):
        self.assertEqual(
            self.cli("/remind every 1d --at 2000-01-01T00:00Z private")[0], 0
        )
        self.assertEqual(self.cli("/remind 30m private")[0], 0)
        self.assertEqual(self.cli("/schedule pause 2")[0], 0)
        self.assertEqual(self.cli("/schedule run")[0], 0)
        overview = self.cli("runtime", "status")[1]
        self.assertNotIn("private", overview)
        for part in ("已启用 1", "暂停 1", "下次", "未读 1", "/inbox"):
            self.assertIn(part, overview)
        self.assertEqual(self.cli("/inbox 1")[0], 0)
        self.assertNotIn("未读 1", self.cli("/runtime")[1])
        self.complete.assert_not_awaited()

    def test_file_watch_is_local_and_honors_tool_configuration(self):
        Path("进度 表.md").write_text("v1")
        self.assertIn("文件变动提醒", self.cli("/schedule on-change 30m 进度 表.md")[1])
        self.assertIn(
            "允许模型",
            self.cli(
                "schedule", "on-change", "30m", "进度 表.md", "--then", "核对负责人"
            )[1],
        )
        self.assertNotIn("进度 表", self.cli("/schedule list")[1])
        self.assertIn("进度 表.md", self.cli("/schedule show 2")[1])
        self.assertNotEqual(
            self.cli(
                "--tool-permission",
                "read_file=deny",
                "/schedule on-change 5m 进度 表.md",
            )[0],
            0,
        )
        self.complete.assert_not_awaited()

    def test_plan_flags_do_not_hide_terminal_permissions(self):
        Path("notes.txt").write_text("v1")
        deny = ["--tool-permission", "read_file=deny"]
        watch = ["schedule", "on-change", "15m", "notes.txt", "--then", "整理"]
        for argv in [deny + watch, watch + deny]:
            with self.assertLogs("lepus", level="ERROR") as errors:
                code, _, _ = self.cli(*argv)
            self.assertNotEqual(code, 0)
            self.assertIn("只读权限", errors.output[0])
        self.assertIn("暂无计划", self.cli("schedule", "list")[1])
        code, _, _ = self.cli(
            "--tools",
            "none",
            "/remind",
            "daily",
            "08:00",
            "--tz",
            "UTC",
            "--runs",
            "2",
            "检查 --tool-permission 参数",
        )
        self.assertEqual(code, 0)
        detail = self.cli("schedule", "show", "1")[1]
        self.assertIn("检查 --tool-permission 参数", detail)
        self.assertIn("08:00 UTC", detail)
        self.complete.assert_not_awaited()

    def test_deferred_schedule_is_explicit_and_only_resumes_interactively(self):
        from lepus_agent.api import ToolCall

        call = ToolCall("m1", "web_fetch", '{"url":"https://example.org/calendar"}')
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(call,)),
            AssistantMessage("今天是空闲日"),
        ]
        with (
            patch(
                "lepus_agent.tools.web._fetch", new=AsyncMock(return_value="今天空闲")
            ) as fetch,
            patch(
                "lepus_agent.lepus_cli.main._confirm_local",
                new=AsyncMock(return_value=True),
            ) as confirm,
        ):
            code, out, _ = self.cli(
                "schedule", "at", "2000-01-01T00:00Z", "--review", "查日历"
            )
            self.assertEqual(code, 0)
            self.assertIn("需确认时暂停", out)
            self.assertNotIn("--review", self.cli("/schedule show 1")[1])
            self.assertIn("等待本人确认", self.cli("/schedule run")[1])
            self.assertIn("/task resume 1", self.cli("/inbox 1")[1])
            self.assertIn("/task resume 1", self.cli("inbox", "pending")[1])
            confirm.assert_not_awaited()
            fetch.assert_not_awaited()
            status, answer, error = self.cli("/task resume 1")
            self.assertEqual(status, 0, error)
            self.assertIn("今天是空闲日", answer)
            confirm.assert_awaited_once()
            fetch.assert_awaited_once()
            self.assertIn("今天是空闲日", self.cli("inbox", "1")[1])
            self.assertNotIn("/task resume", self.cli("inbox", "pending")[1])
        self.assertNotEqual(self.cli("/schedule in 30m --review")[0], 0)
        self.assertNotEqual(self.cli("/remind 5m --review 提醒")[0], 0)

    async def test_tui_deferred_schedule_shows_review_mode_and_actual_prompt(self):
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            for line, expected in [
                (
                    "/schedule weekdays 08:30 --tz Asia/Shanghai --review 看日历",
                    "需确认时暂停",
                ),
                ("/schedule show 1", "问题 · 看日历"),
            ]:
                app.editor.load_text(line)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn(expected, app.screen.text)
                await pilot.press("escape")
                await pilot.pause()
        self.complete.assert_not_awaited()

    def test_reminders_work_without_credentials_and_never_select_a_chat(self):
        os.environ.clear()
        os.environ["LEPUS_HOME"] = str(self.home)
        self.assertEqual(self.cli("remind", "at", "2000-01-01T00:00Z", "取快递")[0], 0)
        self.assertIn("本地提醒", self.cli("/remind 15m 站起来")[1])
        self.assertIn(
            "周一至周五", self.cli("/remind weekdays 09:30 --tz Asia/Shanghai 开会")[1]
        )
        self.assertIn("每天", self.cli("/schedule daily 08:20 今日安排")[1])
        self.assertNotIn("取快递", self.cli("/schedule list")[1])
        self.assertIn("提醒已送达", self.cli("schedule", "run")[1])
        self.assertNotIn("取快递", self.cli("/inbox")[1])
        self.assertIn("取快递", self.cli("/inbox 1")[1])
        self.assertIn("暂无", self.cli("/sessions")[1])
        self.complete.assert_not_awaited()

    def test_schedule_limit_flags_may_precede_time_options_but_not_free_text(self):
        for mode, label in [("schedule", "需确认时暂停"), ("remind", "本地提醒")]:
            args = ["--review"] if mode == "schedule" else []
            status, output, error = self.cli(
                mode,
                "every",
                "2h",
                "--runs",
                "4",
                *args,
                "--at",
                "2030-01-01T00:00:00Z",
                "检查 --runs 50",
            )
            self.assertEqual(status, 0, error)
            self.assertIn(label, output)
            self.assertIn("已触发 0/4 次", output)
        self.assertIn("检查 --runs 50", self.cli("/schedule show 2")[1])
        for bad in (
            "/remind 20m --runs 3 浇水",
            "/schedule weekdays 08:00 --tz Asia/Shanghai --runs 0 读文件",
            "/schedule every 1h --runs 1 --runs 2 看进度",
            "/schedule in 10m --review --review 吃饭",
        ):
            self.assertNotEqual(self.cli(bad)[0], 0)
        self.complete.assert_not_awaited()

    def test_task_feedback_is_local_and_separate_from_skill_feedback(self):
        self.assertEqual(self.cli("今天读什么？")[0], 0)
        self.complete.reset_mock()
        self.assertIn("无帮助", self.cli("/task feedback 1 unhelpful")[1])
        self.assertIn("评价无帮助", self.cli("/tasks 1")[1])
        impact = self.cli("/task impact #1")[1]
        self.assertIn("示范已暂停", impact)
        self.assertIn("会话摘要", impact)
        self.assertNotIn("今天读什么", impact)
        self.assertEqual(self.cli("/task feedback #1 clear")[0], 0)
        self.assertNotIn("评价无帮助", self.cli("/tasks")[1])
        self.assertNotEqual(self.cli("/task feedback 1 ok")[0], 0)
        self.complete.assert_not_awaited()

    async def test_tui_can_rate_a_completed_task_without_selecting_its_session(self):
        from lepus_agent import api
        from lepus_agent.commands.completion import Menu
        from tests.test_general_tools import Scenario

        await api.run_agent("private", Scenario(), home=self.home, workspace=Path.cwd())
        menu = Menu("tui", self.home)
        for prefix, expected in [
            ("/task impact ", ["1"]),
            ("/task feedback ", ["1"]),
            ("/task feedback #1 ", ["helpful", "unhelpful", "clear"]),
            ("/task feedback 1 un", ["unhelpful"]),
        ]:
            menu.update(prefix, len(prefix))
            self.assertEqual([c.value for c in menu.items], expected)
            self.assertNotIn("private", str(menu.items))
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            app.editor.load_text("/task feedback 1 helpful")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("有帮助", app.screen.text)
            await pilot.press("escape")
            app.editor.load_text("/task impact 1")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("会话摘要", app.screen.text)
            self.assertIn("技能", app.screen.text)
            self.assertIn("工作流", app.screen.text)
            self.assertNotIn("private", app.screen.text)
            self.assertEqual(app.chat.history, [])
        self.assertEqual(
            api.read_task(number=1, home=self.home, workspace=Path.cwd()).feedback,
            "helpful",
        )
        self.complete.assert_not_awaited()

    async def test_tui_notification_settings_keep_the_conversation_untouched(self):
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            for command, message in [
                ("/notify on", "桌面通知已开启"),
                ("/notify quiet 23:30 07:00 UTC", "23:30–07:00 · UTC"),
                ("/notify off", "桌面通知已关闭"),
            ]:
                app.editor.load_text(command)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn(message, app.screen.text)
                await pilot.press("escape")
                await pilot.pause()
        self.complete.assert_not_awaited()

    async def test_tui_runtime_status_is_local(self):
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            await pilot.pause()
            app.editor.load_text("/runtime status")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("未运行", app.screen.text)
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(app.chat.history, [])
            self.complete.assert_not_awaited()

    def test_one_shot_unknown_commands_are_local_and_slash_text_can_be_escaped(self):
        with self.assertLogs("lepus", level="ERROR") as logs:
            status, _, _ = self.cli("/taskz private")
        err = "\n".join(logs.output)
        self.complete.assert_not_awaited()
        self.assertEqual(status, 1)
        self.assertIn("/help", err)
        self.assertNotIn("private", err)
        self.assertEqual(self.cli("//tmp/input.txt")[0], 0)
        self.assertEqual(self.complete.await_args.args[0][-1].content, "/tmp/input.txt")

    def test_help_and_memory_index_respect_the_terminal(self):
        del os.environ["LEPUS_API_KEY"]
        status, index, _ = self.cli("/memory")
        self.assertEqual(status, 0)
        self.assertIn("/summary", index)
        self.assertIn("/history", index)
        self.assertIn("/memory forget", index)
        self.assertNotIn("/review", index)
        self.assertNotIn("/approve", self.cli("/help")[1])
        _, out, err = self.cli(stdin="/help\n/typo\n/memory\n/quit\n")
        self.assertIn("/memory", out)
        self.assertNotIn("/approve", out)
        self.assertIn("未知命令", err)
        self.complete.assert_not_awaited()

    def test_help_columns_align_in_all_terminals_and_keep_usage_in_details(self):
        from rich.cells import cell_len

        from lepus_agent.commands.actions import actions
        from lepus_agent.commands.registry import catalog, help_text

        for surface in ("once", "cli", "tui"):
            lines = help_text(surface).splitlines()
            offsets = set()
            for command, line in zip(catalog(surface), lines, strict=True):
                self.assertTrue(line.endswith(command.description))
                label = line.removesuffix(command.description)
                offsets.add(cell_len(label))
                self.assertEqual(label.strip(), command.name)
                detail = help_text(surface, topic=command.name)
                self.assertIn(f"{command.name} {command.usage}".rstrip(), detail)
                self.assertIn(command.description, detail)
                positions = set()
                for key, text in actions(command.name, surface).items():
                    row = next(
                        s
                        for s in detail.splitlines()
                        if s.startswith(f"{command.name} {key} ")
                    )
                    self.assertTrue(row.endswith(text))
                    prefix = row.removesuffix(text)
                    self.assertEqual(prefix.strip(), f"{command.name} {key}")
                    positions.add(cell_len(prefix))
                self.assertLessEqual(len(positions), 1)
            self.assertEqual(len(offsets), 1, offsets)
        self.assertEqual(self.cli("/help")[1].rstrip(), help_text("once"))
        self.assertNotIn("\x1b", self.cli("/help memory")[1])
        self.complete.assert_not_awaited()

    def test_narrow_help_and_mixed_width_completion_keep_the_full_command(self):
        from rich.cells import cell_len

        from lepus_agent.commands.completion import Choice, Menu
        from lepus_agent.commands.presentation import suggestion_rows
        from lepus_agent.commands.registry import help_text

        for memory in (True, False):
            for width in (26, 38, 68):
                listing = help_text("cli", memory=memory, width=width)
                self.assertTrue(
                    all(cell_len(line) <= width for line in listing.splitlines())
                )
                self.assertEqual(
                    listing.split()[:1], help_text("cli", memory=memory).split()[:1]
                )
                self.assertEqual(
                    "".join(listing.split()),
                    "".join(help_text("cli", memory=memory).split()),
                )
        menu = Menu("cli")
        menu.update("/sessions ", 10)
        names = ["a", "中文会话", "project/" + "z" * 60]
        menu.items = [Choice(name, "说明", True) for name in names]
        menu.index = 2
        rows = list(suggestion_rows(menu, 38, 3))
        self.assertEqual([selected for _, selected in rows], [False, False, True])
        self.assertEqual(
            len({cell_len(row.plain.split("说明")[0]) for row, _ in rows}), 1
        )
        self.assertTrue(all(row.cell_len == 36 for row, _ in rows))
        self.assertIn("…", rows[2][0].plain)
        self.assertEqual(menu.key("tab")[0], "/sessions " + names[2])

    async def test_tui_help_browser_aligns_rows_and_never_submits_a_draft(self):
        from rich.cells import cell_len
        from textual.widgets import OptionList

        from lepus_agent.commands.registry import catalog

        app = LepusApp(Conversation("demo"))
        async with app.run_test(size=(120, 30)) as pilot:
            app.editor.load_text("你好")
            await pilot.click("#slash")
            await pilot.pause()
            listing = app.screen.query_one(OptionList)
            self.assertEqual(listing.option_count, len(catalog("tui")))
            rows = [listing.render_line(i).text for i in range(10)]
            offsets = set()
            for command, row in zip(catalog("tui"), rows):
                self.assertIn(command.name, row)
                self.assertIn(command.description, row)
                offsets.add(cell_len(row.split(command.description)[0]))
            self.assertEqual(len(offsets), 1)
            await pilot.press("down", "down")
            self.assertIn("/memory [index|notes|forget 编号]", self.rendered(app))
            await pilot.press("enter")
            self.assertIn("/memory forget", self.rendered(app))
            await pilot.press("escape")
            self.assertIs(app.focused, listing)
            self.assertEqual(listing.highlighted, 2)
            await pilot.resize_terminal(38, 14)
            await pilot.press("end")
            await pilot.pause()
            self.assertIn("/exit", self.rendered(app))
            self.assertIn("Esc", self.rendered(app))
            await pilot.press("escape")
            self.assertTrue(app.editor.has_focus)
            self.assertEqual(app.editor.text, "你好")
            self.assertFalse(app.chat.history)
        self.complete.assert_not_awaited()

    @staticmethod
    def rendered(app):
        return "\n".join(s.text for s in app.screen._compositor.render_strips())

    async def test_tui_keeps_unknown_input_and_routes_panel_shortcuts_locally(self):
        from lepus_agent.lepus_tui.dialogs import MemoryPanel, Sessions, ToolDetails

        app = LepusApp(Conversation("private-session"))
        async with app.run_test() as pilot:
            app.editor.load_text("/this-is-a-typo")
            await pilot.press("enter")
            await pilot.pause()
            self.complete.assert_not_awaited()
            self.assertEqual(app.editor.text, "/this-is-a-typo")
            self.assertIn("/help", str(app.status.content))
            for command, panel in [
                ("/memory", MemoryPanel),
                ("/memory", MemoryPanel),
                ("/tools", ToolDetails),
                ("/sessions", Sessions),
                ("/resume", Sessions),
            ]:
                app.editor.load_text(command)
                await pilot.press("enter")
                self.assertIsInstance(app.screen, panel)
                await pilot.press("escape")
            app.editor.load_text("/help")
            await pilot.press("enter")
            from textual.widgets import OptionList

            options = app.screen.query_one(OptionList).options
            names = [str(option.prompt).split()[0] for option in options]
            self.assertIn("/episodes", names)
            self.assertNotIn("/approve", names)
            self.complete.assert_not_awaited()

    def test_tab_cycles_the_original_prefix_and_escape_restores_the_draft(self):
        from lepus_agent.commands.completion import Menu

        menu = Menu("cli")
        menu.update("/t", 2)
        expected = ["/tasks", "/task", "/tools"]
        self.assertEqual([item.value for item in menu.items], expected)
        for value in [*expected, "/tasks"]:
            draft = menu.key("tab")
            self.assertEqual(draft, (value, len(value)))
            menu.update(*draft)
        self.assertEqual(menu.key("shift+tab"), ("/tools", 6))
        self.assertEqual(menu.key("escape"), ("/t", 2))
        menu.update("/t", 2)
        self.assertFalse(menu.items)
        menu.update("/tas 23", 4)
        self.assertEqual(menu.key("enter"), ("/tasks 23", 6))
        self.assertIsNone(menu.key("enter"))
        for text in ["see /t", "//t", "a\n/t", "/t\ntext", "/missing"]:
            menu.update(text, len(text))
            self.assertFalse(menu.items)

    async def test_tui_suggestions_are_live_and_never_steal_typing(self):
        app = LepusApp(Conversation("test"))
        async with app.run_test(size=(76, 23)) as pilot:
            await pilot.press("slash")
            panel = app.query_one("#completions")
            self.assertTrue(panel.display)
            self.assertIn("/memory", str(panel.content))
            await pilot.press("t")
            self.assertNotIn("/memory", str(panel.content))
            await pilot.press("tab", "tab")
            self.assertEqual(app.editor.text, "/task")
            await pilot.press("shift+tab")
            self.assertEqual(app.editor.text, "/tasks")
            await pilot.press("escape")
            self.assertEqual(app.editor.text, "/t")
            self.assertFalse(panel.display)
            await pilot.press("a", "s", "down", "enter")
            self.assertEqual(app.editor.text, "/task")
            self.assertIs(app.focused, app.editor)
            await pilot.press("backspace", "up", "tab")
            self.assertEqual(app.editor.text, "/task")
            await pilot.press("backspace", "tab", "enter")
            self.assertIn("暂无", app.screen.text)
            self.complete.assert_not_awaited()

    async def test_interactive_cli_uses_the_same_keys_and_keeps_plain_prompts(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        from lepus_agent.lepus_cli.completion import command_prompt

        with (
            create_pipe_input() as source,
            create_app_session(input=source, output=DummyOutput()),
        ):
            prompt = command_prompt()
            source.send_text("/t\t\t\r")
            self.assertEqual(await prompt(), "/task")
            source.send_text("/t\t\x1b[Z\r")
            self.assertEqual(await prompt(), "/tools")
            source.send_text("/tas\x1b[B\r\r")
            self.assertEqual(await prompt(), "/task")
            source.send_text("normal text /t\r")
            self.assertEqual(await prompt(), "normal text /t")
            source.send_text("/skill\r")
            self.assertEqual(await prompt(), "/skill")
            source.send_text("/skills hist\t guide\r")
            self.assertEqual(await prompt(), "/skills history guide")

    def test_subcommands_follow_the_selected_parent_and_ui_capabilities(self):
        from lepus_agent.commands.completion import Menu

        menu = Menu("tui")
        for surface in ("cli", "tui"):
            editor = Menu(surface)
            for prefix, command in (
                ("/hom", "/home"),
                ("/sou", "/soul"),
                ("/profile e", "/profile edit"),
            ):
                editor.update(prefix, len(prefix))
                self.assertEqual(editor.key("tab")[0], command)
        menu.update("/task", 5)
        self.assertEqual(menu.key("space"), ("/task ", 6))
        self.assertEqual(
            [item.value for item in menu.items],
            ["start", "impact", "feedback", "pause", "resume", "resolve", "discard"],
        )
        menu.update("/task res", 9)
        self.assertEqual(menu.key("tab"), ("/task resume", 12))
        self.assertEqual(menu.key("tab"), ("/task resolve", 13))
        self.assertEqual(menu.key("escape"), ("/task res", 9))
        menu.update("/skills ", 8)
        self.assertNotIn("scan", [item.value for item in menu.items])
        self.assertIn("install", [item.value for item in menu.items])
        for text in (
            "/task start private",
            "/workflow publish 1 2 ",
            "/learn edit x ",
            "/skills install ",
        ):
            menu.update(text, len(text))
            self.assertFalse(menu.items)
        help_text = self.cli("/help task")[1]
        self.assertIn("/task resume", help_text)
        self.assertIn("编号", help_text)

    def test_resume_only_offers_resumable_tasks_from_this_project(self):
        from lepus_agent.commands.completion import Menu
        from lepus_agent.provider.base import ProviderError

        self.complete.side_effect = [ProviderError("stopped"), AssistantMessage("ok")]
        with self.assertLogs("lepus"):
            self.assertEqual(self.cli("/task start private input")[0], 1)
        self.assertEqual(self.cli("another private input")[0], 0)
        menu = Menu("cli", self.home)
        line = "/task resume "
        menu.update(line, len(line))
        self.assertEqual([item.value for item in menu.items], ["1"])
        self.assertNotIn("private", str(menu.items))
        self.assertEqual(menu.key("tab"), (line + "1", len(line) + 1))
        self.assertEqual(self.complete.await_count, 2)
        Path("another").mkdir()
        with chdir("another"):
            other = Menu("tui", self.home)
            other.update(line, len(line))
            self.assertFalse(other.items)

    async def test_tui_completes_scoped_skill_names_without_loading_the_body(self):
        from lepus_agent.application.runtime import open_registry

        fixture = Path(__file__).parent / "fixtures/skills/project-guide/SKILL.md"
        with open_registry(self.home) as registry:
            path = registry.project_dir / "project-guide" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(fixture.read_text())
            registry.register("project/project-guide")
        app = LepusApp(Conversation("private-session"))
        async with app.run_test() as pilot:
            await pilot.press("slash", *"skill", "space", *"hist", "tab", "space")
            self.assertEqual(app.editor.text, "/skill history ")
            await pilot.press("p", "r", "tab")
            self.assertEqual(app.editor.text, "/skill history project/project-guide")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("v1 当前", app.screen.text)
            self.complete.assert_not_awaited()

    def test_unread_completions_never_show_the_prompt_or_mark_a_result_read(self):
        from lepus_agent.commands.completion import Menu

        self.assertEqual(self.cli("/schedule at 2000-01-01T10:00Z private task")[0], 0)
        self.complete.return_value = AssistantMessage("private result")
        self.assertEqual(self.cli("/schedule run")[0], 0)
        for terminal in ("cli", "tui"):
            menu = Menu(terminal, self.home)
            menu.update("/inbox #", len("/inbox #"))
            self.assertEqual([item.value for item in menu.items], ["#1"])
            self.assertNotIn("private", str(menu.items))
        self.assertIn("/inbox 1", self.cli("/inbox")[1])
        self.assertIn("private result", self.cli("/inbox 1")[1])
        menu = Menu("cli", self.home)
        menu.update("/inbox #", len("/inbox #"))
        self.assertFalse(menu.items)
        self.complete.assert_awaited_once()

    def test_project_suggestions_are_local_scoped_and_filter_by_status(self):
        from lepus_agent.commands.completion import Menu

        self.assertEqual(self.cli("/schedule in 10m private meeting")[0], 0)
        self.assertEqual(self.cli("/schedule in 20m other agenda")[0], 0)
        self.assertEqual(self.cli("/schedule pause 1")[0], 0)
        menu = Menu("cli", self.home)
        for text, expected in (
            ("/schedule resume ", ["1"]),
            ("/schedule pause ", ["2"]),
            ("/schedule show #1", ["#1"]),
            ("/schedule cancel 9", []),
        ):
            menu.update(text, len(text))
            self.assertEqual([item.value for item in menu.items], expected)
            self.assertNotIn("private", str(menu.items))
        self.complete.assert_not_awaited()

    def test_cli_session_names_and_run_numbers_hide_conversation_content(self):
        from lepus_agent.commands.completion import Menu

        os.environ["LEPUS_RECORD_RUNS"] = "true"
        self.cli("--session", "notes", "private body")
        self.cli("another private body")
        menu = Menu("cli", self.home)
        menu.update("/resume ", 8)
        self.assertEqual([i.value for i in menu.items], ["notes"])
        self.assertNotIn("private", str(menu.items))
        for command in ("/usage ", "/context ", "/runs "):
            menu.update(command, len(command))
            self.assertEqual([i.value for i in menu.items], ["2", "1"])
            self.assertNotIn("private", str(menu.items))
        menu = Menu("tui", self.home)
        menu.update("/resume ", 8)
        self.assertFalse(menu.items)

    async def test_workflow_ids_match_the_review_state_without_completing_consent(self):
        from lepus_agent import api
        from lepus_agent.commands.completion import Menu
        from tests.test_general_tools import Scenario

        Path("guide.txt").write_text("not a suggestion")
        for _ in range(2):
            await api.run_agent(
                "read",
                Scenario(("list_files", {}), ("read_file", {"path": "guide.txt"})),
                home=self.home,
                workspace=Path.cwd(),
                policy=api.ToolPolicy(api.tool_grants("workspace")),
            )
        chat = Conversation("work")
        await chat.workflow_command("/workflow propose guide 1 2 --authorize")
        menu = Menu("tui", self.home)
        line = "/workflow approve "
        menu.update(line, len(line))
        self.assertEqual([item.value for item in menu.items], ["1"])
        self.assertNotIn("guide.txt", str(menu.items))
        await chat.workflow_command(line + "1")
        menu.update("/workflow ", 10)
        menu.update(line, len(line))
        self.assertFalse(menu.items)
        for path in ("/workflow publish 1 1 ", "/workflow propose guide 1 2 "):
            menu.update(path, len(path))
            self.assertFalse(menu.items)

    async def test_plugin_picker_reads_only_installed_entries_and_obeys_state(self):
        from lepus_agent import api
        from lepus_agent.commands.completion import Menu
        from tests.test_plugins import SERVER

        if not (await api.sandbox_status()).available:
            self.skipTest("需要断网沙箱安装测试插件")
        Path("sample.py").write_text(SERVER)
        chat = Conversation("test")
        await chat.plugin_command("/plugin add sample.py")
        menu = Menu("tui", self.home)
        menu.update("/plugin enable ", 15)
        self.assertEqual([item.value for item in menu.items], ["1"])
        await chat.plugin_command("/plugin enable 1")
        menu.update("/plugin disable ", 16)
        self.assertEqual([item.value for item in menu.items], ["1"])
        menu.update("/plugin enable ", 15)
        self.assertFalse(menu.items)

    def test_skill_selectors_only_suggest_explicitly_enabled_references(self):
        from lepus_agent.application.runtime import open_registry
        from lepus_agent.commands.completion import Menu

        menu = Menu("cli", self.home)
        menu.update("$", 1)
        self.assertFalse(menu.items)
        self.assertFalse(self.home.exists())
        fixture = Path(__file__).parent / "fixtures/skills/project-guide/SKILL.md"
        with open_registry(self.home) as registry:
            path = registry.project_dir / "project-guide" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(fixture.read_text())
            item = registry.register("project/project-guide")
            menu.update("", 0)
            menu.update("$", 1)
            self.assertFalse(menu.items)
            registry.set_enabled(item.ref, True, version=item.version)
        menu.update("", 0)
        menu.update("$project-g", 10)
        self.assertEqual(menu.key("tab")[0], "$project/project-guide")
        menu.update("$100", 4)
        self.assertFalse(menu.items)
        with patch.dict(os.environ, {"LEPUS_SKILL_ACTIVATION": "off"}):
            menu = Menu("tui", self.home)
            menu.update("$", 1)
            self.assertFalse(menu.items)

    def test_chinese_keywords_complete_names_and_actions_but_never_dispatch(self):
        from lepus_agent.commands.completion import Menu
        from lepus_agent.commands.registry import parse

        menu = Menu("tui", self.home)
        for query, expected in (
            ("/记忆", "/memory"),
            ("/工具", "/tools"),
            ("/任务", "/tasks"),
            ("/新建", "/new"),
            ("/task 恢复", "/task resume"),
            ("/SKI", "/skills"),
        ):
            menu.update(query, len(query))
            self.assertTrue(menu.items, query)
            self.assertEqual(menu.key("tab")[0], expected)
        with self.assertRaises(ValueError):
            parse("/任务", "tui")
        self.assertFalse(self.home.exists())

    async def test_interactive_use_moves_only_matching_commands_and_remembers_no_arguments(
        self,
    ):
        from lepus_agent.commands.completion import Menu

        self.cli("/tasks")
        self.cli(stdin="/tasks\n/tasks\n/exit\n")
        app = LepusApp(Conversation("private-session"))
        async with app.run_test() as pilot:
            before = set(self.home.rglob("*"))
            await pilot.press("slash", "t", "tab", "escape")
            self.assertEqual(app.editor.text, "/t")
            self.assertEqual(set(self.home.rglob("*")), before)
            self.assertFalse((self.home / "command-usage.json").exists())
            app.editor.load_text("/tools")
            await pilot.press("enter", "escape")
            app.editor.load_text("/help tasks")
            await pilot.press("enter", "escape")
        menu = Menu("cli", self.home)
        menu.update("/t", 2)
        self.assertEqual(menu.items[0].value, "/tools")
        menu.update("/task", 5)
        self.assertEqual(menu.items[0].value, "/task")
        self.assertEqual(menu.key("tab")[0], "/task")
        import json

        stats = self.home / "command-usage.json"
        self.assertEqual(json.loads(stats.read_text()), {"/tools": 1, "/help": 1})
        stats.write_text("{broken")
        fallback = Menu("tui", self.home)
        fallback.update("/t", 2)
        self.assertEqual(fallback.items[0].value, "/tasks")

    async def test_resize_with_open_menu_keeps_the_composer_above_shortcuts(self):
        app = LepusApp(Conversation("test"))
        async with app.run_test(size=(90, 26)) as pilot:
            await pilot.press("slash", "t")
            for size in [(46, 16), (32, 12), (100, 28)]:
                await pilot.resize_terminal(*size)
                await pilot.pause()
                panel = app.query_one("#completions")
                self.assertLessEqual(panel.region.height, min(5, max(2, size[1] - 12)))
                self.assertLess(
                    app.editor.region.bottom, app.query_one("#hints").region.y
                )
                self.assertGreaterEqual(panel.region.y, app.editor.region.bottom)
                self.assertLessEqual(
                    panel.region.bottom, app.query_one("#hints").region.y
                )
                self.assertIs(app.focused, app.editor)
            await pilot.press("tab")
            self.assertEqual(app.editor.text, "/tasks")

    async def test_tui_failed_literal_slash_retry_cannot_turn_into_a_command(self):
        from lepus_agent.provider.base import ProviderError

        self.complete.side_effect = [ProviderError("offline"), AssistantMessage("ok")]
        app = LepusApp(Conversation("literal"))
        async with app.run_test() as pilot:
            app.editor.load_text("//tasks")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app.editor.text, "//tasks")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            self.assertEqual(self.complete.await_count, 2)
            self.assertEqual(self.complete.await_args.args[0][-1].content, "/tasks")

    def test_skill_help_and_search_offer_one_canonical_command(self):
        from lepus_agent.commands.completion import Menu
        from lepus_agent.commands.registry import help_text, parse

        for surface in ("cli", "tui", "once"):
            names = [row.split()[0] for row in help_text(surface).splitlines()]
            self.assertEqual(names.count("/skills"), 1)
            self.assertNotIn("/skill", names)
            self.assertEqual(
                help_text(surface, topic="skill"), help_text(surface, topic="/skills")
            )
            self.assertEqual(parse("/skill history foo", surface).name, "/skills")
            menu = Menu(surface)
            for query in ("/", "/ski", "/skill", "/技能"):
                menu.update(query, len(query))
                matches = [
                    item.value for item in menu.items if item.value.startswith("/ski")
                ]
                self.assertEqual(matches, ["/skills"], (surface, query))
            menu.update("/ski", 4)
            self.assertEqual(menu.key("tab"), ("/skills", 7))
            self.assertEqual(menu.key("tab"), ("/skills", 7))
        self.assertFalse(self.home.exists())

    def test_both_spellings_preserve_skill_views_and_lookup_offline(self):
        from lepus_agent.application.runtime import open_registry

        del os.environ["LEPUS_API_KEY"]
        fixture = Path(__file__).parent / "fixtures/skills/project-guide/SKILL.md"
        with open_registry(self.home) as registry:
            path = registry.project_dir / "project-guide" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(fixture.read_text())
            registry.register("project/project-guide")
        self.assertNotIn("project/project-guide", self.cli("/skills")[1])
        complete_list = self.cli("/skills list")[1]
        self.assertIn("project/project-guide", complete_list)
        self.assertEqual(self.cli("/skill")[1], complete_list)
        snapshot = self.cli("/skills show project/project-guide")[1]
        self.assertIn("SKILL.md", snapshot)
        for cmd in (
            "/skills project-guide",
            "/skill project/project-guide",
            "/skill show project-guide",
        ):
            self.assertEqual(self.cli(cmd)[1], snapshot, cmd)
        self.assertEqual(
            self.cli("/skills history project-guide")[1],
            self.cli("/skill history project-guide")[1],
        )
        self.complete.assert_not_awaited()

    def test_help_and_completion_hide_aliases_for_each_terminal(self):
        from lepus_agent.commands.completion import Menu
        from lepus_agent.commands.registry import help_text, parse

        for surface in ("cli", "tui", "once"):
            names = [row.split()[0] for row in help_text(surface).splitlines()]
            self.assertEqual(len(names), len(set(names)))
            self.assertFalse({"/skill", "/resume", "/quit"} & set(names))
            self.assertFalse(
                {"/approve", "/review", "/connections", "/declare", "/stale"}
                & set(names)
            )
            menu = Menu(surface)
            menu.update("/", 1)
            self.assertEqual([item.value for item in menu.items], names)
            menu.update("/退出", 3)
            self.assertEqual(
                [item.value for item in menu.items],
                [] if surface == "once" else ["/exit"],
            )
        for surface in ("cli", "tui"):
            with self.assertRaises(ValueError):
                parse("/review", surface)
        for line in ("/resume notes", "/sessions notes"):
            with self.assertRaises(ValueError):
                parse(line, "once")
        self.assertNotIn("/learn help ", help_text("tui", topic="learn"))
        self.assertIn("/task resume", help_text("cli", topic="task"))
        self.assertIn("/schedule resume", help_text("cli", topic="schedule"))

    def test_session_menu_and_legacy_resume_switch_only_existing_sessions(self):
        from lepus_agent.commands.completion import Menu

        self.assertEqual(self.cli("--session", "notes", "saved message")[0], 0)
        self.complete.reset_mock()
        for command in ("/sessions", "/resume"):
            menu = Menu("cli", self.home)
            menu.update(command + " n", len(command) + 2)
            self.assertEqual(menu.key("tab")[0], command + " notes")
            _, out, err = self.cli(
                stdin=f"{command} notes\n/history\n{command} missing\n/exit\n"
            )
            self.assertIn("你 › saved message", out)
            self.assertIn("请使用 /sessions", err)
        self.complete.assert_not_awaited()

    def test_old_command_counts_move_to_primary_names_without_arguments(self):
        import json

        from lepus_agent.commands.completion import Menu

        self.home.mkdir()
        stats = self.home / "command-usage.json"
        stats.write_text(
            json.dumps(
                {
                    "/skill": 4,
                    "/skills": 3,
                    "/sessions": 4,
                    "/resume": 2,
                    "/quit": 8,
                    "/skill private": 9,
                }
            )
        )
        menu = Menu("tui", self.home)
        menu.update("/s", 2)
        self.assertEqual(
            [item.value for item in menu.items[:2]], ["/skills", "/sessions"]
        )
        menu.record("/memory")
        self.assertEqual(
            json.loads(stats.read_text()), {"/skills": 7, "/sessions": 6, "/memory": 1}
        )

    def test_contended_completion_keeps_local_actions_and_retries_after_unlock(self):
        from time import monotonic

        from lepus_agent import api
        from lepus_agent.commands.completion import Menu

        self.cli("--session", "notes", "private body")
        menu = Menu("cli", self.home)
        with api.open_state(self.home) as db:
            db.execute("BEGIN EXCLUSIVE")
            start = monotonic()
            menu.update("/sessions ", 10)
            self.assertLess(monotonic() - start, 1)
            self.assertFalse(menu.items)
            tui = Menu("tui", self.home)
            tui.update("/skills ", 8)
            self.assertIn("show", [i.value for i in tui.items])
        menu.update("/sessions n", 11)
        self.assertEqual([i.value for i in menu.items], ["notes"])
