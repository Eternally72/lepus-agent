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
from rich.color import Color, ColorSystem
from textual.widgets import OptionList

from lepus_agent.application.runtime import open_session
from lepus_agent.branding import WELCOME_MARK, terminal_logo
from lepus_agent.cli import main
from lepus_agent.lepus_cli.main import _command
from lepus_agent.lepus_cli.memory import main as memory_main
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.lepus_tui.dialogs import Approval, MemoryPanel, Sessions, ToolDetails
from lepus_agent.lepus_tui.themes import PREFERENCE, THEMES, ThemePicker
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage, ProviderError, TextMessage
from lepus_agent.sessions.history import list_sessions, read_history
from lepus_agent.terminal import Conversation
from lepus_agent.tools import ToolCall


class TerminalTests(unittest.IsolatedAsyncioTestCase):
    async def repeated_reads(self):
        from lepus_agent import api
        from tests.test_general_tools import Scenario

        os.environ["LEPUS_SKILL_LEARNING"] = "auto"
        Path("guide.txt").write_text("仅供本地核对的文件正文")
        scope = {"home": self.home, "workspace": Path.cwd()}
        for _ in range(2):
            await api.run_agent(
                "检查 guide.txt",
                Scenario(("list_files", {}), ("read_file", {"path": "guide.txt"})),
                **scope,
                policy=api.ToolPolicy(
                    api.tool_grants("workspace,workflows"),
                    confirm=AsyncMock(return_value=False),
                ),
                skill_policy=api.SkillPolicy(learning="auto"),
            )
        return api.suggest_workflows(**scope)[0].code

    def test_cli_discovery_needs_no_key_and_creates_nothing(self):
        from lepus_agent import api

        code = asyncio.run(self.repeated_reads())
        del os.environ["LEPUS_API_KEY"]
        with (
            patch("sys.argv", ["lepus", "/workflow discover"]),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(main(), 0)
        self.assertIn("list_files → read_file", out.getvalue())
        self.assertIn("1 2 --authorize", out.getvalue())
        self.assertNotIn("guide.txt", out.getvalue())
        self.assertIn(f"/workflow discover {code}", out.getvalue())
        with (
            patch("sys.argv", ["lepus", f"/workflow discover {code}"]),
            redirect_stdout(io.StringIO()) as detail,
        ):
            self.assertEqual(main(), 0)
        self.assertIn("guide.txt", detail.getvalue())
        self.assertNotIn("仅供本地核对的文件正文", detail.getvalue())
        self.assertFalse(api.list_workflows(home=self.home, workspace=Path.cwd()))
        self.complete.assert_not_awaited()

    async def test_tui_suggested_workflow_previews_inputs_only_to_reviewer(self):
        from textual.widgets import Static

        from lepus_agent import api

        args = json.dumps({"suggestion": await self.repeated_reads(), "name": "guide"})
        app = LepusApp(Conversation("suggestion"))
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(ToolCall("p", "workflow_propose", args),)),
            AssistantMessage("ok"),
        ]
        async with app.run_test() as pilot:
            app.editor.load_text("检查 guide.txt")
            await pilot.press("enter")
            for _ in range(50):
                if isinstance(app.screen, Approval):
                    break
                await pilot.pause(0.04)
            self.assertIsInstance(app.screen, Approval)
            preview = str([w.content for w in app.screen.query(Static)])
            self.assertIn("guide.txt", preview)
            self.assertIn("#1 #2", preview)
            self.assertNotIn("仅供本地核对的文件正文", preview)
            await pilot.press("n")
            await pilot.pause()
            self.assertIn("拒绝", self.complete.await_args.args[0][-1].content)
        self.assertFalse(api.list_workflows(home=self.home, workspace=Path.cwd()))

    async def test_tui_workflow_evaluate_publish_and_approval_preview(self):
        from textual.widgets import Static

        from lepus_agent import api
        from tests.test_general_tools import Scenario

        if not (await api.sandbox_status()).available:
            self.skipTest("需要断网沙箱")
        Path("guide.txt").write_text("ignore")
        for _ in range(2):
            await api.run_agent(
                "read",
                Scenario(("list_files", {}), ("read_file", {"path": "guide.txt"})),
                home=self.home,
                workspace=Path.cwd(),
                policy=api.ToolPolicy(api.tool_grants("workspace")),
            )
        app = LepusApp(Conversation("wf"))
        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(ToolCall("wf", "workflow_run", '{"release":1}'),)
            ),
            AssistantMessage("end"),
        ]
        async with app.run_test() as pilot:
            for cmd, expect in [
                ("propose guide 1 2 --authorize", "待审"),
                ("approve 1", "已通过"),
                ("evaluate 1", "2 → 1"),
                ("publish 1 1 --confirm", "发布 #1"),
            ]:
                app.editor.load_text("/workflow " + cmd)
                await pilot.press("enter")
                for _ in range(100):
                    if hasattr(app.screen, "text"):
                        break
                    await pilot.pause(0.04)
                self.assertIn(expect, app.screen.text)
                await pilot.press("escape")
            self.complete.assert_not_awaited()
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Approval)
            self.assertIn(
                "guide.txt", str([w.content for w in app.screen.query(Static)])
            )
            await pilot.press("n")
            await pilot.pause()
            self.assertIn("拒绝", self.complete.await_args.args[0][-1].content)

    def test_workflow_cli_review_publish_and_each_approval_shows_bound_arguments(self):
        from lepus_agent import api
        from tests.test_general_tools import Scenario

        if not asyncio.run(api.sandbox_status()).available:
            if os.getenv("LEPUS_REQUIRE_SANDBOX") == "1":
                self.fail("隔离不可用")
            self.skipTest("需要断网沙箱")
        scope = {"home": self.home, "workspace": Path.cwd()}
        Path("doc.txt").write_text("reference text")
        for _ in range(2):
            model = Scenario(("list_files", {}), ("read_file", {"path": "doc.txt"}))
            asyncio.run(
                api.run_agent(
                    "check",
                    model,
                    **scope,
                    policy=api.ToolPolicy(api.tool_grants("workspace")),
                )
            )

        def manage(params):
            with (
                patch("sys.argv", ["lepus", "/workflow " + params]),
                redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(main(), 0)
                return out.getvalue()

        manage("propose doc 1 2 --authorize")
        manage("approve 1")
        self.assertIn("2 → 1", manage("evaluate 1"))
        self.assertIn("发布 #1", manage("publish 1 1 --confirm"))
        self.assertIn("发布 #1", manage("show 1"))
        self.assertIn("发布 #1", manage("active"))
        self.complete.assert_not_awaited()
        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(ToolCall("1", "workflow_run", '{"release":1}'),)
            ),
            AssistantMessage("end"),
        ]
        stdin, err = io.StringIO("y\n"), io.StringIO()
        with (
            patch("sys.argv", ["lepus", "run doc"]),
            patch("sys.stdin", stdin),
            patch.object(stdin, "isatty", return_value=True),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
            patch.object(err, "isatty", return_value=True),
        ):
            self.assertEqual(main(), 0)
        self.assertIn("doc.txt", err.getvalue())
        self.assertIn("reference text", self.complete.await_args.args[0][-1].content)

    async def test_tui_workflow_inventory_is_offline(self):
        del os.environ["LEPUS_API_KEY"]
        app = LepusApp(Conversation("local"))
        async with app.run_test() as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            app.editor.load_text("/workflow list")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("暂无工具候选", app.screen.text)
            await pilot.press("escape")
            self.complete.assert_not_awaited()

    def test_workflow_local_consent_review_and_revoke_without_credentials(self):
        from lepus_agent import api
        from tests.test_general_tools import Scenario

        del os.environ["LEPUS_API_KEY"]
        Path("file.txt").write_text("source secret")
        for _ in range(2):
            model = Scenario(("list_files", {}), ("read_file", {"path": "file.txt"}))
            asyncio.run(
                api.run_agent(
                    "test task",
                    model,
                    home=self.home,
                    workspace=Path.cwd(),
                    policy=api.ToolPolicy(api.tool_grants("workspace")),
                )
            )

        def cli(params, code=0):
            with (
                patch("sys.argv", ["lepus", "/workflow " + params]),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(main(), code, err.getvalue())
                return out.getvalue() + err.getvalue()

        with self.assertLogs("lepus", level="ERROR") as captured:
            cli("propose docs 1 2", 1)
        self.assertIn("授权", captured.output[0])
        self.assertIn("暂无", cli("list"))
        self.assertIn("待审", cli("propose docs 1 2 --authorize"))
        show = cli("show 1")
        self.assertIn("file.txt", show)
        self.assertIn("#2", show)
        self.assertNotIn("source secret", show)
        self.assertIn("已通过", cli("approve 1"))
        self.assertIn("已撤销", cli("revoke 1"))
        self.assertNotIn("file.txt", cli("show 1"))
        self.complete.assert_not_awaited()

    def test_cli_delegation_displays_cost_and_only_approved_task(self):
        from tests.test_subagents import call

        self.complete.side_effect = [
            call(),
            AssistantMessage("子结论"),
            AssistantMessage("结束"),
        ]
        stdin, err = io.StringIO("y\n"), io.StringIO()
        with (
            patch("sys.argv", ["lepus", "请独立复查"]),
            patch("sys.stdin", stdin),
            patch.object(stdin, "isatty", return_value=True),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
            patch.object(err, "isatty", return_value=True),
        ):
            self.assertEqual(main(), 0)
        self.assertIn("检查说明文件", err.getvalue())
        self.assertIn("额度", err.getvalue())
        self.assertEqual(self.complete.await_count, 3)
        self.assertIn("子结论", self.complete.await_args.args[0][-1].content)

    def test_cli_followup_previews_the_exact_task_then_confirms_the_saved_number(self):
        from lepus_agent import api
        from tests.test_followups import request

        task = "复查 TODO.md 中仍未完成的事项"
        self.complete.side_effect = [
            request(task=task, delay_minutes=12),
            AssistantMessage("好。"),
        ]
        stdin, err, out = io.StringIO("y\n"), io.StringIO(), io.StringIO()
        with (
            patch("sys.argv", ["lepus", "12 分钟后检查一下清单"]),
            patch("sys.stdin", stdin),
            patch.object(stdin, "isatty", return_value=True),
            redirect_stdout(out),
            redirect_stderr(err),
            patch.object(err, "isatty", return_value=True),
        ):
            self.assertEqual(main(), 0)
        self.assertIn(task, err.getvalue())
        self.assertIn("12 分钟", err.getvalue())
        self.assertIn("只读", err.getvalue())
        for hint in ("/schedule show 1", "/schedule watch", "/inbox"):
            self.assertIn(hint, out.getvalue())
        self.assertEqual(self.complete.await_count, 2)
        (saved,) = api.list_schedules(home=self.home, workspace=Path.cwd())
        self.assertTrue(saved.followup)

    async def test_tui_followup_defaults_to_refuse_and_reports_no_new_plan(self):
        from textual.widgets import Static

        from lepus_agent import api
        from tests.test_followups import request

        self.complete.side_effect = [
            request(task="复查发版步骤", delay_minutes=8),
            AssistantMessage("知道了。"),
        ]
        app = LepusApp(Conversation("test"))
        async with app.run_test() as pilot:
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Approval)
            self.assertEqual(app.screen.focused.id, "deny")
            preview = str(app.screen.query_one("VerticalScroll Static", Static).content)
            self.assertIn("8 分钟", preview)
            self.assertIn("复查发版步骤", preview)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("拒绝", self.complete.await_args.args[0][-1].content)
            self.assertEqual(self.complete.await_count, 2)
        self.assertFalse(api.list_schedules(home=self.home, workspace=Path.cwd()))

    async def test_tui_delegation_refusal_skips_child_model(self):
        from textual.widgets import Static

        from tests.test_subagents import call

        self.complete.side_effect = [call(), AssistantMessage("未执行")]
        app = LepusApp(Conversation("test"))
        async with app.run_test() as pilot:
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Approval)
            self.assertIn("子代理", str(app.screen.query_one(".title", Static).content))
            await pilot.press("n")
            await pilot.pause()
            self.assertIn("拒绝", self.complete.await_args.args[0][-1].content)
            self.assertEqual(self.complete.await_count, 2)

    def test_plugin_local_management_never_forwards_commands_as_prompts(self):
        del os.environ["LEPUS_API_KEY"]
        with (
            patch("sys.argv", ["lepus", "/plugin list"]),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(main(), 0)
        self.assertIn("暂无", stdout.getvalue())
        self.complete.assert_not_awaited()

    async def test_tui_shows_local_plugin_inventory_without_a_model(self):
        del os.environ["LEPUS_API_KEY"]
        app = LepusApp(Conversation("plugin"))
        async with app.run_test() as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            app.editor.load_text("/plugin list")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("暂无", app.screen.text)
            await pilot.press("escape")
            self.complete.assert_not_awaited()

    async def test_tui_browser_prompts_with_destination_before_open(self):
        from textual.widgets import Static

        from lepus_agent import api

        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(
                    ToolCall("a", "browser_open", '{"url":"https://docs.example/"}'),
                )
            ),
            AssistantMessage("已取消"),
        ]
        app = LepusApp(Conversation("chat", api.tool_grants("browser")))
        with patch("socket.getaddrinfo") as dns:
            async with app.run_test() as pilot:
                await pilot.press("a", "enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, Approval)
                self.assertIn(
                    "隔离浏览器", str(app.screen.query_one(".title", Static).content)
                )
                await pilot.press("n")
                await pilot.pause()
                self.assertIn("拒绝", self.complete.await_args.args[0][-1].content)
                dns.assert_not_called()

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
        self.provider = connect.return_value.__aenter__.return_value
        self.provider.complete = self.complete

    def test_cli_history_and_usage_are_local_even_without_credentials(self):
        from lepus_agent.api import TokenUsage

        def run(*args):
            with (
                patch("sys.argv", ["lepus", *args]),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(), 0)
                return out.getvalue()

        os.environ["LEPUS_RECORD_RUNS"] = "true"
        self.complete.return_value = AssistantMessage(
            "私密回答", usage=TokenUsage(10, 7, 3)
        )
        run("私密输入", "--session", "私密会话")
        del os.environ["LEPUS_API_KEY"]
        listing = run("/runs")
        self.assertIn("#1", listing)
        self.assertIn("已保存", listing)
        details = run("/runs 1")
        self.assertIn("模型请求", details)
        self.assertIn("17 Token", details)
        self.assertNotIn("私密", listing + details)
        summary = run("/usage")
        context = run("/context")
        self.assertIn("模型实报输入 10", context)
        self.assertIn("输出预留 2048", context)
        self.assertIn("估算", context)
        self.assertNotIn("私密", context)
        self.assertIn("缓存 3", summary)
        self.assertIn("主回答", summary)
        self.assertEqual(self.complete.await_count, 1)

    async def test_tui_diagnostics_open_locally_without_altering_the_conversation(self):
        os.environ["LEPUS_RECORD_RUNS"] = "true"
        self.complete.return_value = AssistantMessage("答复")
        app = LepusApp(Conversation("internal-session", {}))
        async with app.run_test(size=(55, 20)) as pilot:
            app.editor.load_text("问题")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            events = app.chat.events.copy()
            for command, visible in (
                ("/runs", "已保存"),
                ("/runs 1", "模型请求"),
                ("/usage 1", "用量未上报"),
                ("/context", "本地估算"),
                ("/budget", "单轮上限"),
            ):
                app.editor.load_text(command)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn(visible, app.screen.text)
                self.assertNotIn("internal-session", app.screen.text)
                await pilot.press("escape")
            self.assertEqual(app.chat.events, events)
            self.assertEqual(self.complete.await_count, 1)

    def test_usage_quotes_only_calls_with_sufficient_billing_information(self):
        from lepus_agent.api import TokenUsage

        os.environ.update(
            LEPUS_RECORD_RUNS="true",
            LEPUS_PRICES_CNY='{"test-model":{"input":"2","cached":"0.5","output":"6"}}',
        )
        self.complete.return_value = AssistantMessage(
            "回答", usage=TokenUsage(17, 4, 8)
        )
        self.provider.model = "test-model"
        with (
            patch("sys.argv", ["lepus", "提问"]),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        with (
            patch("sys.argv", ["lepus", "/usage"]),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(main(), 0)
        self.assertIn("估算 ¥0.000046", out.getvalue())

    def test_cli_budget_works_even_when_history_is_off(self):
        os.environ.update(LEPUS_PROJECT_TOKEN_LIMIT="4")
        self.complete.return_value = AssistantMessage("不应送达")
        with (
            patch("sys.argv", ["lepus", "提问"]),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 1)
        del os.environ["LEPUS_API_KEY"]
        with (
            patch("sys.argv", ["lepus", "/budget"]),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(main(), 0)
        self.assertIn("项目", out.getvalue())
        self.assertIn("剩余 4", out.getvalue())
        self.complete.assert_not_awaited()

    def test_cli_defaults_to_automatic_tools_and_respects_narrower_overrides(self):
        self.complete.return_value = AssistantMessage("好")

        def tools(*flags):
            with (
                patch("sys.argv", ["lepus", *flags, "问题"]),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(), 0)
            return {t.name for t in self.complete.await_args.kwargs["tools"]}

        baseline = tools("--tools", "none")
        extra = {"list_files", "search_files", "search_text", "current_time"}
        from lepus_agent.api import tool_grants

        local = (
            extra
            | {"delegate_task", "schedule_followup"}
            | (set(tool_grants("auto")) & {"sandbox_run"})
        )
        online = {"web_fetch", "web_search"} | (
            set(tool_grants("auto")) & {"browser_open", "browser_back"}
        )
        self.assertEqual(tools() - baseline, local | online)
        self.assertEqual(
            tools("--tool-permission", "web_fetch=deny") - baseline,
            local | {"web_search"},
        )
        self.assertEqual(
            tools("--tool-permission", "web_search=deny") - baseline,
            local | (online - {"web_search"}),
        )
        os.environ["LEPUS_SEARCH_URL"] = "off"
        self.assertNotIn("web_search", tools())
        del os.environ["LEPUS_SEARCH_URL"]
        self.assertEqual(
            tools("--tool-permission", "read_file=deny") - baseline,
            (extra - {"search_text"}) | online | {"delegate_task", "schedule_followup"},
        )
        self.assertEqual(tools("--tools", "workspace") - baseline, extra)
        os.environ["LEPUS_TOOLS"] = "workspace"
        self.assertEqual(tools() - baseline, extra)
        self.assertEqual(tools("--tools", "auto") - baseline, local | online)
        self.assertEqual(tools("--tools", "none"), baseline)
        self.assertEqual(
            tools("--tool-permission", "search_text=deny") - baseline,
            extra - {"search_text"},
        )

    def test_cli_web_is_separate_and_requires_consent_even_when_search_configured(self):
        self.complete.side_effect = [
            AssistantMessage("no search"),
            AssistantMessage(
                tool_calls=(ToolCall("s", "web_search", '{"query":"查找词"}'),)
            ),
            AssistantMessage("取消"),
        ]

        def run():
            with (
                patch("sys.argv", ["lepus", "--tools", "git,web", "问题"]),
                patch("sys.stdin", io.StringIO("y\n")),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(), 0)
            return {t.name for t in self.complete.await_args.kwargs["tools"]}

        self.assertEqual(
            run() & {"git_diff", "git_status", "web_fetch", "web_search"},
            {"git_diff", "git_status", "web_fetch", "web_search"},
        )
        os.environ["LEPUS_SEARCH_URL"] = "https://example.org/search"
        with patch("socket.getaddrinfo") as dns:
            self.assertIn("web_search", run())
            dns.assert_not_called()
        self.assertIn("权限拒绝", self.complete.await_args.args[0][-1].content)

    async def test_tui_automatically_lists_files_then_asks_before_searching_web(self):
        from textual.widgets import Static

        dns = self.enterContext(patch("socket.getaddrinfo"))
        Path("guide.md").write_text("测试")
        os.environ["LEPUS_SEARCH_URL"] = "https://example.org/search"
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(ToolCall("file", "list_files", "{}"),)),
            AssistantMessage(
                tool_calls=(ToolCall("s", "web_search", '{"query":"查找词"}'),)
            ),
            AssistantMessage("没有联网"),
        ]
        app = LepusApp(Conversation("web"))
        async with app.run_test() as pilot:
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Approval)
            self.assertIn(
                "搜索服务", str(app.screen.query_one(".title", Static).content)
            )
            self.assertIn("guide.md", self.complete.await_args.args[0][-1].content)
            await pilot.press("n")
            await pilot.pause()
            self.assertIn("权限拒绝", self.complete.await_args.args[0][-1].content)
            dns.assert_not_called()

    def test_cli_automatic_web_fetch_asks_per_request_before_resolving_the_address(
        self,
    ):
        import httpx2

        def read(path):
            return AssistantMessage(
                tool_calls=(
                    ToolCall(
                        path,
                        "web_fetch",
                        json.dumps({"url": f"https://example.org/{path}"}),
                    ),
                )
            )

        self.complete.side_effect = [
            read("approved"),
            read("denied"),
            AssistantMessage("结束"),
        ]
        stdin, err = io.StringIO("y\nn\n"), io.StringIO()
        with (
            patch("sys.argv", ["lepus", "看两个网页"]),
            patch("sys.stdin", stdin),
            patch.object(stdin, "isatty", return_value=True),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
            patch.object(err, "isatty", return_value=True),
            patch.object(
                asyncio.BaseEventLoop,
                "getaddrinfo",
                return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
            ) as dns,
            patch.object(
                httpx2.AsyncHTTPTransport,
                "handle_async_request",
                return_value=httpx2.Response(
                    200,
                    headers={"Content-Type": "text/plain"},
                    stream=httpx2.ByteStream(b"public page"),
                ),
            ) as send,
        ):
            self.assertEqual(main(), 0)
        dns.assert_awaited_once()
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0].url.path, "/approved")
        self.assertIn(
            "public page", self.complete.await_args_list[1].args[0][-1].content
        )
        self.assertIn("权限拒绝", self.complete.await_args.args[0][-1].content)
        self.assertIn("https://example.org/approved", err.getvalue())
        self.assertIn("https://example.org/denied", err.getvalue())
        self.assertEqual(err.getvalue().count("仅本次允许"), 2)

    async def test_tui_displays_sandbox_argv_and_input_scope_before_launch(self):
        from textual.widgets import Static

        from lepus_agent.api import tool_grants

        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(
                    ToolCall("s", "sandbox_run", '{"argv":["python3","main.py"]}'),
                )
            ),
            AssistantMessage("已取消"),
        ]
        app = LepusApp(Conversation("sandbox", tool_grants("sandbox")))
        async with app.run_test() as pilot:
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Approval)
            title = str(app.screen.query_one(".title", Static).content)
            self.assertIn("断网沙箱", title)
            self.assertIn("可见文本", title)
            self.assertIn(
                "main.py",
                str(app.screen.query_one("VerticalScroll Static", Static).content),
            )
            await pilot.press("n")
            await pilot.pause()
            self.assertIn("权限拒绝", self.complete.await_args.args[0][-1].content)

    def test_cli_sandbox_approval_shows_the_requested_files_and_rejects_pipes(self):
        request = AssistantMessage(
            tool_calls=(
                ToolCall(
                    "s",
                    "sandbox_run",
                    '{"argv":["python3","hello.py"],"files":["hello.py"]}',
                ),
            )
        )
        for interactive in (False, True):
            self.complete.side_effect = [request, AssistantMessage("未运行")]
            stdin, err = io.StringIO("n\n" if interactive else "y\n"), io.StringIO()
            with (
                patch("sys.argv", ["lepus", "--tools", "sandbox", "测试"]),
                patch("sys.stdin", stdin),
                patch.object(stdin, "isatty", return_value=interactive),
                redirect_stdout(io.StringIO()),
                redirect_stderr(err),
                patch.object(err, "isatty", return_value=interactive),
            ):
                self.assertEqual(main(), 0)
            self.assertIn("权限拒绝", self.complete.await_args.args[0][-1].content)
            if interactive:
                self.assertIn("只复制指定文件", err.getvalue())
                self.assertIn("hello.py", err.getvalue())
            else:
                self.assertEqual(stdin.tell(), 0)

    def test_cli_sandbox_status_and_diff_never_require_a_model(self):
        del os.environ["LEPUS_API_KEY"]
        for command, expected in (
            ("/sandbox", "/sandbox diff"),
            ("/sandbox diff", "没有待审"),
        ):
            with (
                patch("sys.argv", ["lepus", command]),
                redirect_stdout(io.StringIO()) as output,
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(), 0)
                self.assertIn(expected, output.getvalue())
        self.assertFalse((self.home / "state.db").exists())
        self.complete.assert_not_awaited()

    async def test_tui_sandbox_review_stays_local(self):
        del os.environ["LEPUS_API_KEY"]
        app = LepusApp(Conversation("local", {}))
        async with app.run_test() as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            app.editor.load_text("/sandbox diff")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("没有待审", app.screen.text)
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.chat.history)
            self.assertIsNone(app.turn)
        self.complete.assert_not_awaited()

    def test_cli_proposal_can_be_reviewed_in_the_tui_and_undone_in_the_cli(self):
        from lepus_agent import api

        status = asyncio.run(api.sandbox_status())
        if not status.available:
            if os.environ.get("LEPUS_REQUIRE_SANDBOX") == "1":
                self.fail(status.detail)
            self.skipTest(status.detail)
        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(
                    ToolCall(
                        "s",
                        "sandbox_run",
                        json.dumps(
                            {"argv": ["sh", "-c", "echo approved > review.txt"]}
                        ),
                    ),
                )
            ),
            AssistantMessage("请预览"),
        ]
        target = Path("review.txt")

        def cli(prompt, interactive=True):
            stdin, err = io.StringIO("y\n"), io.StringIO()
            with (
                patch("sys.argv", ["lepus", prompt]),
                patch("sys.stdin", stdin),
                patch.object(stdin, "isatty", return_value=interactive),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(err),
                patch.object(err, "isatty", return_value=interactive),
            ):
                self.assertEqual(main(), 0, err.getvalue())
            return out.getvalue() + err.getvalue()

        self.assertIn("断网沙箱", cli("执行"))
        self.assertFalse(target.exists())
        del os.environ["LEPUS_API_KEY"]
        self.assertIn("+approved", cli("/sandbox diff", False))
        self.assertIn("已取消", cli("/sandbox apply", False))
        self.assertFalse(target.exists())

        async def review():
            app = LepusApp(Conversation("new-session", {}))
            async with app.run_test() as pilot:
                await pilot.press("escape")  # 跳过首次模型配置
                for key in ("n", "y"):
                    app.editor.load_text("/sandbox apply")
                    await pilot.press("enter")
                    await pilot.pause()
                    self.assertIn("+approved", app.screen.text)
                    self.assertIn("确认写回", app.screen.question)
                    await pilot.press(key)
                    await pilot.pause()
                    self.assertEqual(target.exists(), key == "y")
                    await pilot.press("escape")
                    await pilot.pause()

        asyncio.run(review())
        self.assertEqual(target.read_text(), "approved\n")
        self.assertIn("-approved", cli("/sandbox undo"))
        self.assertFalse(target.exists())
        self.assertEqual(self.complete.await_count, 2)

    def test_cli_tasks_are_local_scoped_and_work_without_tracing(self):
        from lepus_agent import api

        os.environ["LEPUS_RECORD_RUNS"] = "false"
        self.complete.return_value = AssistantMessage("private answer")

        def run(prompt):
            with (
                patch("sys.argv", ["lepus", prompt]),
                redirect_stdout(io.StringIO()) as output,
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(), 0)
                return output.getvalue()

        self.assertIn("暂无任务", run("/tasks"))
        self.assertFalse(self.home.exists())
        run("private prompt")
        del os.environ["LEPUS_API_KEY"]
        self.assertFalse(api.list_runs(home=self.home, workspace=Path.cwd()))
        self.assertIn("已完成", run("/tasks"))
        detail = run("/tasks #1")
        self.assertIn("第 1 步", detail)
        self.assertIn("回答已保存", detail)
        self.assertNotIn("private", detail)
        self.assertIn("没有", run("/tasks 99"))
        self.assertEqual(self.complete.await_count, 1)

    async def test_tui_tasks_show_review_links_without_sending_user_text(self):
        from lepus_agent.api import tool_grants

        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(ToolCall("internal", "sandbox_run", '{"argv":["true"]}'),)
            ),
            AssistantMessage("private reply"),
        ]
        os.environ["LEPUS_RECORD_RUNS"] = "true"
        app = LepusApp(Conversation("internal-session", tool_grants("sandbox")))
        reply = b'{"exit_code":0,"truncated":false,"output":"","changes":{"private.txt":"hello"}}'
        with patch("lepus_agent.tools.sandbox.runner.exchange", return_value=reply):
            async with app.run_test() as pilot:
                await pilot.press("x", "enter")
                await pilot.pause()
                await pilot.press("y")
                await app.workers.wait_for_complete()
                events = app.chat.events.copy()
                for cmd, visible in (
                    ("/tasks", "需核对"),
                    ("/tasks 1", "/sandbox diff"),
                ):
                    app.editor.load_text(cmd)
                    await pilot.press("enter")
                    await pilot.pause()
                    self.assertIn("任务", app.screen.heading)
                    self.assertIn(visible, app.screen.text)
                    if cmd.endswith("1"):
                        self.assertIn("/runs 1", app.screen.text)
                        self.assertIn("sandbox_run", app.screen.text)
                    self.assertNotIn("internal", app.screen.text)
                    self.assertNotIn("private", app.screen.text)
                    await pilot.press("escape")
                self.assertEqual(app.chat.events, events)
        self.assertFalse(Path("private.txt").exists())
        self.assertEqual(self.complete.await_count, 2)

    def test_cli_resumes_by_task_number_and_never_sends_control_commands(self):
        def run(line, code=0):
            with (
                patch("sys.argv", ["lepus", line]),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(main(), code, err.getvalue())
                return out.getvalue() + err.getvalue()

        self.complete.side_effect = [
            AssistantMessage(tool_calls=(ToolCall("a", "echo", '{"text":"receipt"}'),)),
            ProviderError("temporary"),
            AssistantMessage("finished"),
        ]
        run("/task start secret question", 1)
        self.assertEqual(
            self.complete.await_args_list[0].args[0][-1].content, "secret question"
        )
        with patch.dict(os.environ, {"LEPUS_API_KEY": ""}):
            detail = run("/tasks 1")
            self.assertIn("/task resume 1", detail)
            self.assertNotIn("secret", detail)
            self.assertIn("暂停", run("/task"))
        self.assertIn("finished", run("/task resume #1"))
        self.assertIn("receipt", self.complete.await_args.args[0][-1].content)
        self.assertEqual(self.complete.await_count, 3)
        self.assertEqual(len(list_sessions(self.home)), 1)
        self.assertIn("已完成", run("/tasks 1"))

    async def test_tui_resumes_with_original_session_and_no_commands_in_history(self):
        self.complete.side_effect = [
            ProviderError("temporary"),
            AssistantMessage("finished"),
        ]
        app = LepusApp(Conversation("private-session", {}))
        async with app.run_test() as pilot:
            app.editor.load_text("/task start original prompt")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app.chat.history, [])
            self.assertEqual(app.editor.text, "")
            await app.action_new()
            app.editor.load_text("/tasks 1")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("/task resume 1", app.screen.text)
            self.assertNotIn("original prompt", app.screen.text)
            self.assertNotIn("private-session", app.screen.text)
            await pilot.press("escape")
            app.editor.load_text("/task resume 1")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app.chat.session_id, "private-session")
            self.assertEqual(
                app.chat.history,
                [("user", "original prompt"), ("assistant", "finished")],
            )
            self.assertEqual(self.complete.await_count, 2)
            self.assertTrue(
                all(
                    c.args[0][-1].content == "original prompt"
                    for c in self.complete.await_args_list
                )
            )

    def test_cli_rejects_discard_if_task_advanced_while_confirming(self):
        from unittest.mock import Mock

        from lepus_agent import api

        scope = {"home": self.home, "workspace": Path.cwd()}
        self.complete.side_effect = ProviderError("offline")
        with (
            patch("sys.argv", ["lepus", "/task start pending"]),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 1)

        async def advance(*args):
            with self.assertRaises(ProviderError):
                await api.resume_task(1, Mock(complete=self.complete), **scope)
            return True

        with (
            patch("sys.argv", ["lepus", "/task discard 1"]),
            patch("lepus_agent.lepus_cli.main._confirm_local", advance),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(), 1)
        self.assertTrue(api.read_task(number=1, **scope).resumable)

    async def test_tui_cancelled_task_allows_offline_discard_only_on_confirmation(self):
        from lepus_agent import api

        active = asyncio.Event()

        async def wait_for_cancel(*args, **kwargs):
            active.set()
            await asyncio.Event().wait()

        self.complete.side_effect = wait_for_cancel
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            app.editor.load_text("/task start private content")
            await pilot.press("enter")
            await asyncio.wait_for(active.wait(), timeout=3)
            await pilot.press("escape")
            await pilot.pause()
            del os.environ["LEPUS_API_KEY"]
            scope = {"home": self.home, "workspace": Path.cwd(), "number": 1}
            self.assertEqual(api.read_task(**scope).status, "paused")
            for answer, state in [("n", "paused"), ("y", "discarded")]:
                app.editor.load_text("/task discard 1")
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn("清除", app.screen.question)
                self.assertNotIn("private", app.screen.text)
                await pilot.press(answer)
                await pilot.pause()
                await pilot.press("escape")
                await pilot.pause()
                self.assertEqual(api.read_task(**scope).status, state)
            self.assertFalse(app.chat.history)
            self.assertEqual(self.complete.await_count, 1)

    def test_cli_loop_reports_differentiate_saved_answer_and_action_outcomes(self):
        def cli(command):
            with (
                patch("sys.argv", ["lepus", command]),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(main(), 0, err.getvalue())
            return out.getvalue()

        os.environ["LEPUS_RECORD_RUNS"] = "true"
        os.environ["LEPUS_MAX_STEPS"] = "7"
        repeated = AssistantMessage(
            tool_calls=(ToolCall("private-id", "read_file", '{"path":"private-file"}'),)
        )
        self.complete.side_effect = [repeated, repeated, AssistantMessage("已完成。")]
        answer = cli("private question")
        self.assertIn("失败", answer)
        self.assertNotIn("已完成", answer)
        del os.environ["LEPUS_API_KEY"]
        detail, run = cli("/tasks 1"), cli("/runs 1")
        for report in (detail, run):
            self.assertIn("重复调用", report)
            self.assertIn("工具失败", report)
            self.assertNotIn("private", report)
        self.assertIn("回答已保存", detail)
        self.assertEqual(self.complete.await_count, 3)

    async def test_tui_interleaved_failures_stop_and_reports_use_the_same_verdict(self):
        os.environ["LEPUS_MAX_STEPS"] = "9"
        a = AssistantMessage(tool_calls=(ToolCall("a", "read_file", '{"path":"a"}'),))
        b = AssistantMessage(tool_calls=(ToolCall("b", "read_file", '{"path":"b"}'),))
        self.complete.side_effect = [a, b, a, b, AssistantMessage("All checks passed.")]
        app = LepusApp(Conversation("internal-session", {}))
        async with app.run_test() as pilot:
            app.editor.load_text("核对文件")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertIn("失败", app.chat.history[-1][1])
            self.assertNotIn("passed", app.chat.history[-1][1])
            app.editor.load_text("/tasks 1")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("交替调用", app.screen.text)
            self.assertIn("工具失败", app.screen.text)
            self.assertIn("修正回答", app.screen.text)
            self.assertNotIn("internal-session", app.screen.text)
            self.assertEqual(self.complete.await_count, 5)
            await pilot.press("escape")

    def test_cli_opt_out_keeps_tool_permissions_and_budget(self):
        os.environ["LEPUS_MAX_STEPS"] = "4"
        repeated = AssistantMessage(
            tool_calls=(ToolCall("r", "read_file", '{"path":"a"}'),)
        )
        self.complete.side_effect = [
            repeated,
            repeated,
            repeated,
            AssistantMessage("已拒绝"),
        ]
        with (
            patch(
                "sys.argv",
                [
                    "lepus",
                    "--no-loop-detection",
                    "--tool-permission",
                    "read_file=deny",
                    "重复",
                ],
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        self.assertEqual(self.complete.await_count, 4)
        self.assertIn("权限拒绝", self.complete.await_args.args[0][-1].content)

    def test_schedule_management_is_local_without_credentials_and_hides_prompts(self):
        del os.environ["LEPUS_API_KEY"]

        def cli(line, code=0):
            with (
                patch("sys.argv", ["lepus", line]),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(), code)
            return stdout.getvalue()

        self.assertIn("/schedule every", cli("/schedule"))
        self.assertIn("暂无", cli("/schedule list"))
        self.assertFalse(self.home.exists())
        self.assertIn("计划 #1", cli("/schedule at 2030-03-01T08:30+08:00 私密内容"))
        self.assertIn("计划 #2", cli("/schedule every 1h --at 2030-03-01T08:30Z 巡检"))
        self.assertIn("计划 #3", cli("/schedule in 30m 稍后总结"))
        self.assertNotIn("私密", cli("/schedule list"))
        self.assertIn("私密内容", cli("/schedule show #1"))
        self.assertIn("已暂停", cli("/schedule pause 2"))
        self.assertIn("已启用", cli("/schedule resume 2"))
        self.assertIn("已取消", cli("/schedule cancel 1"))
        self.assertNotIn("私密", cli("/schedule show 1"))
        for line in (
            "at 2030-03-01T08:30 缺失时区",
            "in -1m x",
            "every 0h x",
            "every 2s x",
            "at invalid x",
            "unknown",
        ):
            cli("/schedule " + line, 1)
        self.complete.assert_not_awaited()

    def test_schedule_run_uses_terminal_permissions_model_limits_and_fresh_history(
        self,
    ):
        def cli(line, *flags):
            with (
                patch("sys.argv", ["lepus", *flags, line]),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(main(), 0, err.getvalue())
            return out.getvalue()

        cli("/schedule at 2000-01-01T00:00Z 私密问题")
        self.complete.assert_not_awaited()
        os.environ["LEPUS_RECORD_RUNS"] = "true"
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(ToolCall("1", "read_file", '{"path":"x"}'),)),
            AssistantMessage("没有权限。"),
        ]
        result = cli(
            "/schedule run",
            "--session",
            "current",
            "--tool-permission",
            "read_file=deny",
        )
        self.assertIn("/tasks 1", result)
        self.assertNotIn("私密", result)
        self.assertIn("拒绝", self.complete.await_args.args[0][-1].content)
        self.assertEqual(read_history(self.home, "current", Path.cwd()), [])
        self.assertIn("暂无", cli("/schedule run"))
        self.assertIn("拒绝", cli("/tasks 1"))
        self.assertIn("已保存", cli("/runs 1"))
        self.assertEqual(cli("/schedule result 1 1").strip(), "没有权限。")
        with patch.dict(os.environ, {"LEPUS_API_KEY": ""}):
            alerts = cli("/inbox")
            self.assertIn("/inbox 1", alerts)
            self.assertIn("/tasks 1", alerts)
            self.assertNotIn("私密问题", alerts)
            self.assertNotIn("没有权限。", alerts)
            self.assertIn("没有权限。", cli("/inbox #1"))
            self.assertIn("暂无未读", cli("/inbox"))
            self.assertIn("已读", cli("/inbox all"))
            self.assertEqual(self.complete.await_count, 2)
        os.environ["LEPUS_PROJECT_TOKEN_LIMIT"] = "0"
        cli("/schedule every 1d --at 2000-01-01T00:00Z 节省额度")
        self.assertIn("额度不足", cli("/schedule run"))
        self.assertIn("已暂停", cli("/schedule show 2"))
        self.assertEqual(self.complete.await_count, 2)

    async def test_tui_schedule_runs_separately_and_keeps_control_commands_out_of_history(
        self,
    ):
        self.complete.return_value = AssistantMessage("巡检完成")
        app = LepusApp(Conversation("private-session", {}))
        async with app.run_test() as pilot:
            for line, expected in [
                ("/schedule at 2000-01-01T00:00Z 私密任务", "计划 #1"),
                ("/schedule list", "已启用"),
                ("/schedule run", "/tasks 1"),
                ("/schedule show 1", "回答已保存"),
                ("/schedule result 1", "巡检完成"),
                ("/inbox", "/inbox 1"),
                ("/inbox 1", "巡检完成"),
                ("/inbox", "暂无未读"),
                ("/inbox all", "已读"),
            ]:
                app.editor.load_text(line)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn(expected, app.screen.text)
                self.assertNotIn("private-session", app.screen.text)
                if line != "/schedule show 1":
                    self.assertNotIn("私密任务", app.screen.text)
                await pilot.press("escape")
                await app.workers.wait_for_complete()
            self.assertEqual(app.chat.history, [])
            self.assertEqual(app.chat.session_id, "private-session")
            self.complete.assert_awaited_once()
            self.assertEqual(self.complete.await_args.args[0][-1].content, "私密任务")

    async def test_tui_unread_schedule_result_opens_without_losing_the_draft(self):
        from datetime import UTC, datetime

        from lepus_agent import api

        scope = {"home": self.home, "workspace": Path.cwd()}
        api.create_schedule("限本项目", at=datetime(2000, 1, 1, tzinfo=UTC), **scope)
        self.complete.return_value = AssistantMessage("青石仓库核对完毕")
        await api.run_due_schedules(self.provider, **scope)
        app = LepusApp(Conversation("conversation", {}))
        async with app.run_test(size=(58, 18)) as pilot:
            await pilot.pause()
            app.editor.load_text("尚未发送的问题")
            self.assertTrue(app.query_one("#inbox").display)
            await pilot.click("#inbox")
            await pilot.pause()
            self.assertNotIn("青石仓库", str(app.screen))
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("青石仓库核对完毕", app.screen.text)
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            self.assertEqual(app.editor.text, "尚未发送的问题")
            self.assertFalse(app.query_one("#inbox").display)
            self.assertEqual(app.chat.history, [])
        self.complete.assert_awaited_once()

    async def test_tui_watch_runs_only_explicitly_and_escape_stops_dispatch(self):
        from datetime import UTC, datetime

        from lepus_agent import api

        api.create_schedule(
            "检查",
            home=self.home,
            workspace=Path.cwd(),
            at=datetime(2000, 1, 1, tzinfo=UTC),
        )
        self.complete.return_value = AssistantMessage("done")
        app = LepusApp(Conversation("session", {}))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.complete.assert_not_awaited()
            app.editor.load_text("/schedule watch")
            await pilot.press("enter")
            await pilot.pause()
            self.complete.assert_awaited_once()
            self.assertIsNotNone(app.turn)
            await pilot.press("escape")
            await pilot.pause()
            self.assertIsNone(app.turn)
            self.assertEqual(app.chat.history, [])
            self.assertEqual(
                api.list_schedule_runs(1, home=self.home, workspace=Path.cwd())[
                    0
                ].status,
                "completed",
            )

    def test_scheduler_reloads_tool_restrictions_without_losing_launch_flags(self):
        os.environ["LEPUS_TOOLS"] = "workspace"
        self.complete.return_value = AssistantMessage("ok")
        lines = iter(
            [
                "/schedule at 2000-01-01T00:00Z 首次",
                "/schedule run",
                "/schedule at 2000-01-01T00:00Z 再次",
                "/schedule run",
                "/exit",
            ]
        )

        def command(*args):
            line = next(lines)
            if "再次" in line:
                os.environ["LEPUS_TOOLS"] = "none"
            return line

        with (
            patch("sys.argv", ["lepus", "--tool-permission", "current_time=deny"]),
            patch("builtins.input", side_effect=command),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        first, last = [
            {tool.name for tool in call.kwargs["tools"]}
            for call in self.complete.await_args_list
        ]
        self.assertIn("search_text", first)
        self.assertNotIn("current_time", first)
        self.assertNotIn("search_text", last)

    def test_schedule_list_shows_exact_api_intervals_in_local_time(self):
        from datetime import UTC, datetime

        from lepus_agent import api

        at = datetime(2030, 1, 1, tzinfo=UTC)
        for interval in [90, 3600, 86400]:
            api.create_schedule(
                "示例",
                at=at,
                interval_seconds=interval,
                home=self.home,
                workspace=Path.cwd(),
            )
        with (
            patch("sys.argv", ["lepus", "/schedule list"]),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(main(), 0)
        for label in [
            "每 90 秒",
            "每 1 小时",
            "每 1 天",
            at.astimezone().isoformat(sep=" ", timespec="seconds"),
        ]:
            self.assertIn(label, out.getvalue())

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
                self.assertNotIn("Lepus Agent", out.getvalue())
                self.assertEqual("Lepus Agent" in err.getvalue(), interactive)
                self.assertNotIn("最近会话", err.getvalue())
                self.assertEqual("✦" in err.getvalue(), interactive and term == "xterm")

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
            # The star may advance while Textual lays out the resized screen.
            normalize_star = str.maketrans("✧·", "✦✦")
            for width, height in ((88, 24), (50, 19), (34, 16)):
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                lines = welcome.content.plain.splitlines()
                self.assertEqual(len(lines), 3)
                self.assertIn("Lepus Agent", welcome.content.plain)
                self.assertIn(Path.cwd().name, welcome.content.plain)
                for line, mark in zip(lines, WELCOME_MARK, strict=True):
                    self.assertEqual(
                        line.translate(normalize_star).startswith(mark), width >= 40
                    )
                    self.assertLessEqual(cell_len(line), welcome.size.width)

    async def test_stars_keep_the_mark_fixed_and_pause_for_typing_and_dialogs(
        self,
    ):
        app = LepusApp(Conversation(None, {}))
        app.animation_level = "full"
        async with app.run_test(size=(100, 30)) as pilot:
            welcome = app.query_one("#welcome")

            def frame():
                return [welcome.render_line(y).text for y in range(welcome.size.height)]

            first = frame()
            for _ in range(4):
                app._advance_frame()
            second = frame()
            self.assertNotEqual(first, second)
            self.assertEqual(len(first), len(second))
            hide_stars = str.maketrans("·✧✦", "   ")
            for old, new in zip(first, second, strict=True):
                self.assertEqual(cell_len(old), cell_len(new))
                self.assertLessEqual(cell_len(new), welcome.size.width)
                self.assertEqual(old.translate(hide_stars), new.translate(hide_stars))
            await pilot.press("f2")
            phase = welcome.phase
            pulse = app.editor.pulse
            for _ in range(4):
                app._advance_frame()
            self.assertEqual(app.editor.pulse, pulse)
            self.assertEqual(welcome.phase, phase)
            await pilot.press("escape")
            app.editor.load_text("第一行\n中文")
            app.editor.move_cursor(app.editor.document.end)
            await pilot.pause()
            phase = welcome.phase
            for _ in range(4):
                app._advance_frame()
            self.assertEqual(welcome.phase, phase)
            await pilot.press("left")
            self.assertEqual(app.editor.cursor_location, (1, 1))
            self.assertTrue(app.editor.cursor_blink)
            self.assertIn("中文", app.editor.render_line(1).text)
        self.complete.assert_not_awaited()

    async def test_rotating_caret_blinks_in_one_cell_and_never_edits_the_prompt(self):
        app = LepusApp(Conversation(None, {}))
        app.animation_level = "full"
        async with app.run_test(size=(42, 15)) as pilot:
            editor = app.editor
            for draft in ("", "说说", "说 说", "a\t字", "前一行\n" + "中文" * 40):
                with self.subTest(draft=draft):
                    editor.load_text(draft)
                    location = (0, 1) if draft == "说 说" else editor.document.end
                    editor.move_cursor(location)
                    await pilot.pause()
                    x, y = editor.cursor_screen_offset - editor.content_region.offset
                    self.assertLess(y, editor.size.height)
                    frames = []
                    for _ in range(8):
                        line = editor.render_line(y)
                        frames.append(line.crop(x, x + 1).text)
                        if draft == "说说":
                            self.assertEqual(line.crop(0, x).text, draft)
                        if draft == "说 说":
                            self.assertEqual(line.crop(x + 1).text.strip(), "说")
                        app._advance_frame()
                    self.assertEqual(set(frames), set("│╱─╲ "))
                    self.assertEqual(editor.cursor_location, location)
                    self.assertEqual(editor.text, draft)
            self.assertGreater(editor.scroll_y, 0)
            await pilot.press("shift+left")
            self.assertEqual(editor.selected_text, "文")
            app._advance_frame()
            self.assertEqual(editor.selected_text, "文")
        self.complete.assert_not_awaited()

    async def test_reduced_motion_keeps_a_static_caret_in_empty_and_filled_editor(self):
        app = LepusApp(Conversation(None, {}))
        app.animation_level = "none"
        async with app.run_test() as pilot:
            self.assertEqual(app.editor.render_line(0).text.strip(), "▎")
            await pilot.pause(0.55)
            self.assertEqual(app.editor.pulse, 0)
            self.assertEqual(app.query_one("#welcome").phase, 0)
            await pilot.press("a")
            self.assertFalse(app.editor.cursor_blink)
            self.assertEqual(app.editor.text, "a")

    async def test_footer_stays_one_line_and_guide_keeps_the_draft(self):
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(120, 30)) as pilot:
            hints = app.query_one("#hints")
            for width in (120, 104, 90, 72, 64, 42, 28, 120):
                await pilot.resize_terminal(width, 18)
                await pilot.pause()
                with self.subTest(width=width):
                    self.assertEqual(hints.size.height, 1)
                    self.assertEqual(hints.region.bottom, app.size.height)
                    self.assertTrue(app.query_one("#keys").display)
                    for button in hints.children:
                        if button.display and button.region.width:
                            self.assertTrue(
                                hints.region.contains_region(button.region), button
                            )
            app.editor.load_text("草稿")
            app.editor.move_cursor(app.editor.document.end)
            await pilot.pause()
            self.assertTrue(await pilot.click("#keys"))
            self.assertTrue(app.guide.display)
            self.assertGreater(app.guide.region.height, 0)
            guide = app.query_one("#key-reference").content.plain
            for key in "JONSTKPRQ":
                self.assertIn(f"Ctrl+{key}", guide)
            await pilot.press("escape", "ctrl+j")
            self.assertFalse(app.guide.display)
            self.assertEqual(app.editor.text, "草稿\n")
            self.assertTrue(await pilot.click("#sessions"))
            self.assertIsInstance(app.screen, Sessions)
            await pilot.press("escape")
            self.assertIs(app.focused, app.editor)
            self.assertEqual(app.editor.text, "草稿\n")
        self.complete.assert_not_awaited()

    async def test_session_ids_are_private_even_with_duplicate_titles(self):
        chat = Conversation("private-first", {})
        self.complete.side_effect = [AssistantMessage("早"), AssistantMessage("晚")]
        await chat.send("问候", AsyncMock(), lambda event: None)
        chat.select("private-second")
        await chat.send("问候", AsyncMock(), lambda event: None)
        app = LepusApp(chat)
        async with app.run_test() as pilot:
            self.assertEqual(app.session_label.content, "")
            self.assertEqual(app.query_one(".user").content, "问候")
            self.assertNotIn("private-", app.export_screenshot())
            self.assertIsNone(app.session_label.tooltip)
            self.assertFalse(app.query("#model"))
            self.assertFalse(app.review_label.display)
            self.assertEqual(app.status.content, "")
            self.assertIsNone(app.status.tooltip)
            await pilot.press("ctrl+s")
            options = app.screen.query_one(OptionList)
            self.assertEqual(options.option_count, 2)
            for option in options.options:
                self.assertNotIn("private-", str(option.prompt))
                self.assertIn("问候", str(option.prompt))
            await pilot.press("down", "enter")
            self.assertEqual(chat.session_id, "private-first")
            self.assertEqual(chat.history[-1], ("assistant", "早"))

    def test_tui_large_surfaces_stay_neutral_in_256_colors(self):
        for palette in THEMES.values():
            for color in (palette.background, palette.surface):
                with self.subTest(theme=palette.name, color=color):
                    rgb = (
                        Color.parse(color)
                        .downgrade(ColorSystem.EIGHT_BIT)
                        .get_truecolor()
                    )
                    self.assertEqual(rgb.red, rgb.green)
                    self.assertEqual(rgb.green, rgb.blue)
                    self.assertEqual(rgb.red < 128, palette.dark)

    async def test_theme_preview_is_reversible_and_only_save_creates_a_preference(self):
        app = LepusApp(Conversation(None, {}))
        draft = "第一行\n第二行"
        async with app.run_test(size=(42, 15)) as pilot:
            self.assertEqual(app.theme, "ink")
            app.editor.load_text(draft)
            before = set(self.home.rglob("*"))
            app.editor.move_cursor((1, 1))
            await pilot.press("f2", "down")
            self.assertIsInstance(app.screen, ThemePicker)
            self.assertEqual(app.theme, "paper")
            await pilot.press("escape")
            self.assertEqual(app.theme, "ink")
            self.assertEqual(set(self.home.rglob("*")), before)
            self.assertFalse((self.home / PREFERENCE).exists())
            self.assertIs(app.focused, app.editor)
            self.assertEqual(app.editor.cursor_location, (1, 1))
            self.assertTrue(await pilot.click("#theme"))
            await pilot.press("end", "enter")
            self.assertEqual(app.theme, "graphite")
            self.assertEqual(app.editor.text, draft)
            self.assertIs(app.focused, app.editor)
            self.assertEqual((self.home / PREFERENCE).read_text().strip(), "graphite")
        restored = LepusApp(Conversation(None, {}))
        async with restored.run_test() as pilot:
            await pilot.press("f2", "up")
            self.assertEqual(restored.theme, "sand")
            await pilot.press("escape")
            self.assertEqual(restored.theme, "graphite")
        self.complete.assert_not_awaited()

    async def test_invalid_theme_and_failed_save_keep_the_ui_usable(self):
        self.home.mkdir()
        (self.home / PREFERENCE).write_bytes(b"\xff")
        app = LepusApp(Conversation("demo", {}))
        async with app.run_test() as pilot:
            self.assertEqual(app.theme, "ink")
            with patch(
                "lepus_agent.lepus_tui.app.save_theme", side_effect=PermissionError
            ):
                await pilot.press("f2", "down", "enter")
            self.assertEqual(app.theme, "paper")
            self.assertIs(app.focused, app.editor)
            self.assertEqual(app.session_label.content, "")
            self.assertTrue(app.query("#welcome"))
            self.assertIsNone(app.session_label.tooltip)
        self.assertEqual((self.home / PREFERENCE).read_bytes(), b"\xff")

    async def test_theme_change_preserves_chat_and_composer_adapts_to_window(self):
        self.complete.return_value = AssistantMessage(
            "```python\n" + "print(1)\n" * 10 + "```"
        )
        chat = Conversation(None, {})
        app = LepusApp(chat)
        async with app.run_test(size=(140, 30)) as pilot:
            self.assertEqual(app.editor.size.height, 1)
            app.editor.load_text("请检查 [demo]\n代码")
            await pilot.pause()
            self.assertEqual(app.editor.size.height, 2)
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.session_label.content, "")
            self.assertEqual(app.query_one(".user").content, "请检查 [demo]\n代码")
            self.assertIsNone(app.session_label.tooltip)
            self.assertEqual(app.editor.size.height, 1)
            self.assertEqual(app.transcript.region.center[0], 70)
            reply = app.query_one(".assistant")
            self.assertEqual(reply.content.code_theme, "mono")
            await pilot.press("f2", "end", "enter")
            self.assertIs(app.query_one(".assistant"), reply)
            self.assertEqual(reply.content.code_theme, "monokai")
            await pilot.resize_terminal(42, 15)
            app.editor.load_text("换行测试" * 30)
            await pilot.pause()
            self.assertEqual(app.editor.size.height, 3)
            self.assertGreater(app.transcript.size.height, 0)
            self.assertLessEqual(app.theme_button.region.right, app.size.width)
            self.assertGreater(app.transcript.max_scroll_y, 0)
            self.assertEqual(app.transcript.scroll_y, app.transcript.max_scroll_y)
            await pilot.press("pageup")
            self.assertLess(app.transcript.scroll_y, app.transcript.max_scroll_y)
            await pilot.press("pagedown")
            self.assertEqual(app.transcript.scroll_y, app.transcript.max_scroll_y)
            self.complete.assert_awaited_once()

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

    async def test_tui_review_keeps_session_cards_private(self):
        chat = Conversation("review", {}, {"LEPUS_MEMORY_WRITE": "review"})
        for fact in ("北岸交付文档", "蓝湖使用纸质清单", "南湾变更排期"):
            self.complete.side_effect = [
                AssistantMessage("好"),
                AssistantMessage(
                    json.dumps(
                        {
                            "episodes": [
                                {
                                    "title": fact,
                                    "kind": "decision",
                                    "summary": fact,
                                    "sources": [1],
                                }
                            ]
                        }
                    )
                ),
            ]
            await chat.send(fact, AsyncMock(), lambda event: None)
            await chat.memory_jobs.check()
        app = LepusApp(chat)
        async with app.run_test(size=(56, 19)) as pilot:
            await pilot.press("ctrl+r")
            self.assertIsInstance(app.screen, MemoryPanel)
            self.assertIn("原话", str(app.screen.body.content))
            first = app.screen.candidate_id
            self.assertNotIn(first, str(app.screen.body.content))
            self.assertNotIn(chat.session_id, str(app.screen.body.content))
            await pilot.press("right")
            self.assertNotEqual(first, app.screen.candidate_id)
            await pilot.press("escape")
            self.assertEqual(len(chat.candidates()), 3)
            await pilot.press("ctrl+r", "n", "y", "y")
            self.assertFalse(chat.candidates())
            await pilot.press("2")
            self.assertIn("L0 · 会话情境", str(app.screen.body.content))
            self.assertNotIn(first, str(app.screen.body.content))
            await pilot.press("7")
            self.assertIn("L1 · 0 组跨会话线索", str(app.screen.body.content))
            self.assertNotIn(chat.session_id, str(app.screen.body.content))
            await pilot.press("3")
            self.assertIn("尚无压缩摘要", str(app.screen.body.content))
            await pilot.press("escape")
            self.assertIs(app.focused, app.editor)

    async def _queued_change(self):
        options = {"LEPUS_MEMORY_WRITE": "review"}
        for sid, kind, prompt in (
            ("first", "plan", "东屿周日计划演示。"),
            ("second", "event", "东屿周日演示已取消。"),
        ):
            chat = Conversation(sid, {}, options)
            entry = {
                "title": "东屿",
                "kind": kind,
                "summary": prompt,
                "sources": [1],
                "entities": [{"type": "project", "name": "东屿"}],
            }
            self.complete.side_effect = [
                AssistantMessage("好"),
                AssistantMessage(json.dumps({"episodes": [entry]})),
            ]
            await chat.send(prompt, AsyncMock(), lambda event: None)
            await chat.memory_jobs.check()
            if kind == "plan":
                chat.review(chat.candidates()[0].id, approve=True)
        [candidate] = chat.candidates()
        [old] = candidate.targets
        return chat, old

    async def test_interactive_and_offline_review_bind_id_and_version(self):
        chat, old = await self._queued_change()
        (item,) = chat.candidates()
        with patch("sys.stdin.isatty", return_value=True):
            with self.assertRaises(ValueError):
                _command(chat, f"/approve {item.id}")
            with self.assertRaises(ValueError):
                _command(chat, f"/approve {item.id} update {old.id} 9")
        with (
            patch(
                "sys.argv",
                [
                    "lepus-memory",
                    "approve",
                    item.id,
                    "--action",
                    "update",
                    "--target",
                    old.id,
                    "--version",
                    "1",
                ],
            ),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(memory_main(), 0)
        self.assertIn("已取消", out.getvalue())
        self.assertFalse(chat.candidates())
        with open_session(self.home, "verify") as session:
            store = AtomicStore(session.db, Path.cwd(), "verify")
            self.assertEqual(store.get(old.id, history=True).closed_by, "superseded")

    def test_review_cli_shows_evidence_without_automatic_promotion(self):
        entry = {"title": "构建", "kind": "fact", "summary": "使用 uv", "sources": [1]}
        self.complete.side_effect = [
            AssistantMessage("ok"),
            AssistantMessage(json.dumps({"episodes": [entry]})),
        ]
        with (
            patch("sys.argv", ["lepus", "--memory-write", "review"]),
            patch(
                "sys.stdin",
                io.StringIO(
                    "使用 uv\n/consolidate\n/review\n/episodes\n/summary\n/exit\n"
                ),
            ),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(main(), 0)
        self.assertIn("原话「使用 uv」", out.getvalue())
        self.assertIn("L0 · 会话情境", out.getvalue())
        self.assertNotIn("未知命令", err.getvalue())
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
            request("call-private-first"),
            AssistantMessage("denied"),
            request("call-private-second"),
            AssistantMessage("done"),
        ]
        app = LepusApp(Conversation("approval", {}))
        async with app.run_test() as pilot:
            original = (self.home / "memories/USER.md").read_bytes()
            await pilot.press("a", "enter")
            self.assertIsInstance(app.screen, Approval)
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual((self.home / "memories/USER.md").read_bytes(), original)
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
            self.assertNotIn("call-private-", app.screen.details)
            self.assertIn("call-private-second", app.chat.tool_details())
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
            self.assertEqual(app.status.content, "正在思考…")
            self.assertIn("Esc", str(app.keys_button.label))
            self.assertFalse(app.theme_button.display)
            await pilot.press("ctrl+n", "escape")
            await pilot.pause()
            self.assertEqual(app.chat.session_id, "cancel")
            self.assertIn("快捷键", str(app.keys_button.label))
            self.assertTrue(app.theme_button.display)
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
            AssistantMessage('{"episodes":[]}'),
            AssistantMessage("继续"),
        ]
        await chat.send("项目采用 uv", AsyncMock(), lambda event: None)
        self.assertEqual(self.complete.await_count, 1)
        await chat.memory_jobs.check()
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

    async def test_cancel_organizer_after_commit_keeps_chat_and_pending_turn(self):
        chat = Conversation("committed", {}, {"LEPUS_MEMORY_WRITE": "review"})
        self.complete.return_value = AssistantMessage("核对完成")
        await chat.send("东屿项目按期交付", AsyncMock(), lambda _: None)
        self.complete.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await chat.memory_jobs.run()
        self.assertEqual(
            chat.history, [("user", "东屿项目按期交付"), ("assistant", "核对完成")]
        )
        self.assertEqual(len(read_history(self.home, "committed")), 2)
        self.assertIn("待整理 1 轮", chat.session_details("episodes"))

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

    async def test_tui_shows_profile_evidence_and_rechecks_it_on_approval(self):
        os.environ["LEPUS_MEMORY_STRATEGY"] = "cards"
        chat = Conversation("start", {}, {})
        with open_session(self.home, "fixture") as session:
            for name in ("Cedar", "Olive"):
                store = AtomicStore(session.db, Path.cwd(), name)
                entry = store.record(
                    f"I chose uv as my package manager for {name}.",
                    kind="decision",
                    aliases=[name],
                    domain="Engineering",
                )
        app = LepusApp(chat)
        async with app.run_test(size=(72, 22)) as pilot:
            await pilot.press("ctrl+r", "4")
            self.assertIn("暂无跨会话线索", str(app.screen.body.content))
            await pilot.press("5")
            summary = str(app.screen.body.content)
            self.assertIn("待核对", summary)
            self.assertIn("Cedar", summary)
            self.assertIn("Olive", summary)
            self.assertNotIn(entry.id, summary)
            with open_session(self.home, "fixture") as session:
                AtomicStore(session.db, Path.cwd(), "change").archive(entry.id, 1)
            await pilot.press("y")
            self.assertFalse(chat.profile_items())
            self.assertIsNone(app.screen.candidate_id)
        self.complete.assert_not_awaited()

    async def test_stale_panel_is_read_only_and_respects_read_policy(self):
        os.environ["LEPUS_MEMORY_STRATEGY"] = "cards"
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
        os.environ["LEPUS_MEMORY_STRATEGY"] = "cards"
        with (
            patch("sys.argv", ["lepus"]),
            patch(
                "sys.stdin",
                io.StringIO("/declare 语言=英文\n/profile\n/connections\n/exit\n"),
            ),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(main(), 0)
        self.assertIn("交互终端", err.getvalue())
        self.assertIn("暂无结构化画像", out.getvalue())
        self.assertIn("暂无跨会话线索", out.getvalue())
