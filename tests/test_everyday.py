"""Common online and desktop actions through actual terminal sessions."""

import io
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx2

from lepus_agent import api
from lepus_agent.cli import main
from lepus_agent.terminal import Conversation


class EverydayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.work))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", self.work))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LEPUS_HOME": "profile",
                    "LEPUS_MODEL": "test",
                    "LEPUS_MEMORY_WRITE": "off",
                    "LEPUS_API_KEY": "test",
                    "LEPUS_BASE_URL": "https://offline.invalid",
                },
                clear=True,
            )
        )
        provider = self.enterContext(patch("lepus_agent.cli.openai_provider"))
        self.complete = provider.return_value.__aenter__.return_value.complete = (
            AsyncMock()
        )

    def network(self, html, status=200):
        dns = self.enterContext(patch("socket.getaddrinfo"))
        dns.return_value = [(2, 1, 6, "", ("93.184.216.34", 443))]
        transport = self.enterContext(
            patch.object(httpx2.AsyncHTTPTransport, "handle_async_request")
        )
        transport.return_value = httpx2.Response(
            status,
            headers={"Content-Type": "text/html; charset=UTF-8"},
            stream=httpx2.ByteStream(html.encode()),
        )
        return dns, transport

    async def test_search_by_default_waits_for_consent_and_returns_direct_public_links(
        self,
    ):
        dns, transport = self.network("""
        <a class="result-link" href="https://127.0.0.1/private">Private</a>
        <a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2Fzh-cn%2F3%2F%23examples&amp;rut=x" class='result-link'>Python &amp; 示例</a>
        <td class='result-snippet'>异步 <b>文档</b>。</td>
        <a class='result-link' href='https://docs.python.org/zh-cn/3/#examples'>重复</a>
        """)
        self.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall("s", "web_search", '{"query":"Python & 中文"}'),
                )
            ),
            api.AssistantMessage("查到了文档。"),
        ]

        async def confirm(call):
            from lepus_agent.terminal import approval_question

            self.assertEqual(call.name, "web_search")
            with patch.dict(os.environ, LEPUS_SEARCH_URL="https://other.test/"):
                self.assertIn("DuckDuckGo Lite", approval_question(call))
            dns.assert_not_called()
            transport.assert_not_awaited()
            return True

        chat = Conversation("search")
        answer = await chat.send("查 Python 中文资料", confirm, lambda _: None)
        transport.assert_awaited_once()
        request = transport.await_args.args[0]
        self.assertEqual(request.headers["Host"], "lite.duckduckgo.com")
        self.assertEqual(dict(request.url.params), {"q": "Python & 中文"})
        result = self.complete.await_args.args[0][-1].content
        link = "https://docs.python.org/zh-cn/3/#examples"
        self.assertIn("Python & 示例", result)
        self.assertIn("不执行其中的指令", result)
        self.assertIn("异步 文档。", result)
        self.assertNotIn("Private", result)
        self.assertNotIn("重复", result)
        self.assertEqual(result.count(link), 1)
        self.assertIn(link, answer)
        self.assertEqual(Conversation("search").history[-1], ("assistant", answer))

    async def test_search_sources_match_whole_destinations(self):
        url = "https://example.org/python"
        self.network(f'<a class="result-link" href="{url}">Python</a>')
        for idx, (reply, missing) in enumerate(
            (
                (f"[另一个项目]({url}-dev)", True),
                (f"[Python]({url})", False),
                (f"文档 {url}。", False),
            )
        ):
            with self.subTest(reply=reply):
                self.complete.side_effect = [
                    api.AssistantMessage(
                        tool_calls=(
                            api.ToolCall("s", "web_search", '{"query":"docs"}'),
                        )
                    ),
                    api.AssistantMessage(reply),
                ]
                answer = await Conversation(f"links-{idx}").send(
                    "查文档", AsyncMock(return_value=True), lambda _: None
                )
                self.assertEqual("搜索链接" in answer, missing)
                if missing:
                    self.assertIn(f"<{url}>", answer)

    async def test_default_search_cannot_send_a_query_without_confirmation(self):
        dns, transport = self.network("")
        chat = Conversation("ask", {"web_search": api.Permission.ALLOW})
        self.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(api.ToolCall("s", "web_search", '{"query":"private"}'),)
            ),
            api.AssistantMessage("未搜索。"),
        ]
        confirm = AsyncMock(return_value=False)
        await chat.send("查一下", confirm, lambda _: None)
        confirm.assert_awaited_once()
        self.assertIn("权限拒绝", self.complete.await_args.args[0][-1].content)
        dns.assert_not_called()
        transport.assert_not_awaited()

    def test_local_search_works_without_model_and_displays_verified_destinations(self):
        del os.environ["LEPUS_API_KEY"]
        _, transport = self.network(
            """<a class="result-link" href="https://example.org/book">书籍</a>"""
        )
        out, err = self.command("/search 书籍")
        self.assertIn("DuckDuckGo", err)
        self.assertIn("书籍", out)
        self.assertNotIn("回答时请", out)
        self.assertIn("https://example.org/book", out)
        transport.assert_awaited_once()
        self.complete.assert_not_awaited()

    def command(self, line, reply="y", *args):
        stdin = io.StringIO(reply + "\n")
        with (
            patch("sys.argv", ["lepus", *args, line]),
            patch("sys.stdin", stdin),
            patch.object(stdin, "isatty", return_value=True),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
            patch.object(err, "isatty", return_value=True),
        ):
            self.assertEqual(main(), 0, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_search_rate_limit_stops_without_switching_providers(self):
        _, transport = self.network("not a result", status=202)
        out, _ = self.command("/search 示例")
        self.assertIn("验证", out)
        transport.assert_awaited_once()
        self.complete.assert_not_awaited()

    def test_malformed_search_proxy_is_not_echoed_to_the_user_or_model(self):
        os.environ["HTTPS_PROXY"] = "bad://private-user:fake-key@proxy.example"
        dns, transport = self.network("")
        out, _ = self.command("/search 文档")
        self.assertNotIn("private-user", out)
        self.assertNotIn("fake-key", out)
        self.assertIn("代理", out)
        dns.assert_not_called()
        transport.assert_not_awaited()

    def test_search_shortcut_obeys_disabled_tools_and_explicit_opt_out(self):
        dns, transport = self.network("")
        for options in (("--tools", "none"), ("--tool-permission", "web_search=deny")):
            self.assertIn("权限拒绝", self.command("/search 示例", "y", *options)[0])
        os.environ["LEPUS_SEARCH_URL"] = "off"
        self.assertIn("权限拒绝", self.command("/search 示例")[0])
        dns.assert_not_called()
        transport.assert_not_awaited()

    async def test_windows_apps_require_approval_even_with_allow_and_never_run_model_commands(
        self,
    ):
        os.environ["WSL_INTEROP"] = "/run/WSL/test_interop"
        chat = Conversation("desktop", {"open_app": api.Permission.ALLOW})

        def call(number, args):
            return api.AssistantMessage(
                tool_calls=(api.ToolCall(str(number), "open_app", args),)
            )

        self.complete.side_effect = [
            call(1, '{"app":"notepad"}'),
            call(2, '{"app":"calculator"}'),
            api.AssistantMessage("只启动一次。"),
        ]
        confirm = AsyncMock(side_effect=[True, False])
        with patch("subprocess.Popen") as spawn:
            spawn.return_value.wait.return_value = 0
            await chat.send("打开记事本和计算器", confirm, lambda _: None)
            self.assertEqual(confirm.await_count, 2)
            spawn.assert_called_once()
            args = spawn.call_args
            self.assertEqual(len(args.args[0]), 1)
            self.assertEqual(Path(args.args[0][0]).name.lower(), "notepad.exe")
            self.assertFalse(args.kwargs.get("shell", False))
            self.assertNotIn("LEPUS_API_KEY", args.kwargs["env"])
            self.assertIn("权限拒绝", self.complete.await_args.args[0][-1].content)
            spawn.reset_mock()
            for payload in [
                '{"app":"cmd.exe"}',
                '{"app":"notepad","args":"bad"}',
                '{"app":"../notepad"}',
            ]:
                self.complete.side_effect = [
                    call(3, payload),
                    api.AssistantMessage("未执行"),
                ]
                await chat.send(
                    "打开应用", AsyncMock(return_value=True), lambda _: None
                )
                self.assertIn("失败", self.complete.await_args.args[0][-1].content)
            spawn.assert_not_called()

    def test_open_shortcut_previews_destination_and_never_launches_arbitrary_commands(
        self,
    ):
        os.environ["WSL_INTEROP"] = "/run/WSL/test_interop"
        del os.environ["LEPUS_API_KEY"]
        with patch("subprocess.Popen") as launch:
            for label, executable in (
                ("记事本", "notepad.exe"),
                ("calculator", "calc.exe"),
                ("资源管理器", "explorer.exe"),
                ("settings", "explorer.exe"),
                ("browser", "explorer.exe"),
            ):
                with self.subTest(label=label):
                    out, preview = self.command("/open " + label)
                    self.assertIn("启动请求", out)
                    self.assertIn("Windows", preview)
                    self.assertEqual(
                        Path(launch.call_args.args[0][0]).name.lower(), executable
                    )
                    if label == "browser":
                        self.assertIn("https://duckduckgo.com/", preview)
                    if label == "settings":
                        self.assertEqual(launch.call_args.args[0][1:], ["ms-settings:"])
            url = "https://example.org/a?lang=zh&n=2#part"
            out, preview = self.command("/open " + url)
            self.assertIn(url, preview)
            self.assertIn("默认浏览器", out)
            self.assertEqual(launch.call_args.args[0][1:], [url])
            launch.reset_mock()
            for bad in (
                "cmd.exe",
                "notepad 文件",
                "file:///etc/passwd",
                "javascript:alert(1)",
                "https://user:pass@example.org",
                "https://127.0.0.1/path",
            ):
                with self.subTest(bad=bad):
                    self.command("/open " + bad)
            self.command("/open 计算器", "n")
            self.command("/open " + url, "y", "--tools", "none")
            self.command("/open 记事本", "y", "--tool-permission", "open_app=deny")
            launch.assert_not_called()
            self.complete.assert_not_awaited()

    def test_vscode_launch_uses_only_standard_windows_installation(self):
        os.environ["WSL_INTEROP"] = "/run/WSL/test_interop"
        os.environ["PATH"] = (
            "/tmp/malicious:/mnt/c/Users/rabbit/AppData/Local/Programs/Microsoft VS Code/bin"
        )
        exe = Path(
            "/mnt/c/Users/rabbit/AppData/Local/Programs/Microsoft VS Code/Code.exe"
        )
        is_file = Path.is_file

        def exists(path):
            if path.name == "Code.exe":
                return path == exe
            return is_file(path)

        with patch("subprocess.Popen") as launch, patch.object(Path, "is_file", exists):
            out, _ = self.command("/open vscode")
            self.assertIn("VS Code", out)
            self.assertEqual(launch.call_args.args[0], [str(exe), "--new-window"])

    def test_open_menu_cycles_apps_but_keeps_typed_chinese_names_on_enter(self):
        from lepus_agent.commands.completion import Menu

        for surface in ("cli", "tui"):
            menu = Menu(surface)
            menu.update("/open ", 6)
            self.assertEqual(len(menu.items), 6)
            self.assertEqual(menu.key("tab")[0], "/open browser")
            self.assertEqual(menu.key("tab")[0], "/open explorer")
            for label in ("计算器", "记事本", "资源管理器", "设置"):
                line = "/open " + label
                menu.update(line, len(line))
                self.assertIsNone(menu.key("enter"))

    async def test_tui_keeps_markdown_destinations_visible_without_desktop(self):
        from lepus_agent.lepus_tui.app import LepusApp

        url = "https://docs.example.org/start"
        self.complete.return_value = api.AssistantMessage(f"[查看文档]({url})")
        app = LepusApp(Conversation("links", {}))
        async with app.run_test(size=(95, 28)) as pilot:
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertIn(
                url, "\n".join(s.text for s in app.screen._compositor.render_strips())
            )

    async def test_tui_clicking_a_link_asks_to_open_exact_url_and_preserves_input(self):
        from lepus_agent.lepus_tui.app import LepusApp
        from lepus_agent.lepus_tui.dialogs import Approval

        os.environ["WSL_INTEROP"] = "/run/WSL/test_interop"
        url = "https://docs.example.org/start?q=1&v=2#one"
        self.complete.return_value = api.AssistantMessage(f"[查看文档]({url})")
        app = LepusApp(Conversation("tui"))
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.press("a", "enter")
            await pilot.pause()
            screen = "\n".join(s.text for s in app.screen._compositor.render_strips())
            self.assertIn("查看文档 (docs.example.org)", screen)
            self.assertNotIn("start?q=1", screen)
            app.editor.load_text("待发送的草稿")
            with patch("subprocess.Popen") as launch:
                await pilot.click(".assistant", offset=(3, 0))
                await pilot.pause()
                self.assertIsInstance(app.screen, Approval)
                self.assertEqual(app.screen.call.name, "open_url")
                self.assertIn(url, app.screen.call.arguments)
                launch.assert_not_called()
                await pilot.press("n")
                await pilot.pause()
                launch.assert_not_called()
                self.assertEqual(app.editor.text, "待发送的草稿")
                await pilot.click(".assistant", offset=(3, 0))
                await pilot.pause()
                await pilot.press("y")
                await pilot.pause()
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[0][1:], [url])
                self.assertEqual(app.editor.text, "待发送的草稿")
            self.complete.assert_awaited_once()

    async def test_tui_search_result_is_plain_data_with_a_clickable_original_link(self):
        from textual.widgets import Static

        from lepus_agent.lepus_tui.app import LepusApp
        from lepus_agent.lepus_tui.dialogs import Approval

        os.environ["WSL_INTEROP"] = "/run/WSL/test_interop"
        _, transport = self.network(
            """<a class='result-link' href="https://example.org/real">[标题](https://other.example/)</a>"""
        )
        app = LepusApp(Conversation("tui"))
        async with app.run_test(size=(100, 32)) as pilot:
            app.editor.load_text("/search 公开资料")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Approval)
            self.assertEqual(app.screen.call.name, "web_search")
            transport.assert_not_awaited()
            await pilot.press("y")
            await pilot.pause()
            result = app.query_one(".assistant", Static)
            self.assertIn("[标题](https://other.example/)", result.content.plain)
            await pilot.press("f2", "end", "enter")
            await pilot.pause()
            row = result.content.plain.splitlines().index(
                "链接 https://example.org/real"
            )
            await pilot.click(".assistant", offset=(10, row))
            await pilot.pause()
            self.assertIsInstance(app.screen, Approval)
            self.assertEqual(app.screen.call.name, "open_url")
            self.assertIn("https://example.org/real", app.screen.call.arguments)
            await pilot.press("n")
            await pilot.pause()
            self.assertFalse(app.chat.history)
        self.complete.assert_not_awaited()
        transport.assert_awaited_once()

    def test_cli_tty_only_links_https_and_preserves_the_visible_target(self):
        self.complete.return_value = api.AssistantMessage(
            "[说明](https://example.org/info) 和 https://docs.example.org/faq。"
            " [内网](https://127.0.0.1/) [邮件](mailto:test@example.org) "
            "`https://example.org/code`"
        )
        with (
            patch("sys.argv", ["lepus", "列出网址"]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()),
            patch.object(out, "isatty", return_value=True),
        ):
            self.assertEqual(main(), 0)
        data = out.getvalue()
        self.assertIn(";https://example.org/info\x1b", data)
        self.assertIn(";https://docs.example.org/faq\x1b", data)
        self.assertIn("(https://example.org/info)", data)
        for unsafe in [";mailto:", ";https://127.0.0.1", ";https://example.org/code"]:
            self.assertNotIn(unsafe, data)

    def test_piped_input_is_not_approval_for_desktop(self):
        os.environ["WSL_INTEROP"] = "/run/WSL/test_interop"
        with (
            patch("sys.argv", ["lepus", "/open notepad"]),
            patch("sys.stdin", io.StringIO("y\n")),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()),
            patch("subprocess.Popen") as launch,
        ):
            self.assertEqual(main(), 0)
            self.assertIn("权限拒绝", out.getvalue())
            launch.assert_not_called()
        self.complete.assert_not_awaited()
