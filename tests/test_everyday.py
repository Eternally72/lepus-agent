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
            self.assertEqual(call.name, "web_search")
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
        self.assertIn("异步 文档。", result)
        self.assertNotIn("Private", result)
        self.assertNotIn("重复", result)
        self.assertEqual(result.count(link), 1)
        self.assertIn(link, answer)
        self.assertEqual(Conversation("search").history[-1], ("assistant", answer))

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

    def test_search_shortcut_obeys_disabled_tools_and_explicit_opt_out(self):
        dns, transport = self.network("")
        for options in (("--tools", "none"), ("--tool-permission", "web_search=deny")):
            self.assertIn("权限拒绝", self.command("/search 示例", "y", *options)[0])
        os.environ["LEPUS_SEARCH_URL"] = "off"
        self.assertIn("权限拒绝", self.command("/search 示例")[0])
        dns.assert_not_called()
        transport.assert_not_awaited()
