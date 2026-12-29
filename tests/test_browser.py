"""Navigation, approval and isolation through the Agent's public interfaces."""

import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx2

from lepus_agent import api
from tests.test_general_tools import Scenario


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_without_approvals_neither_open_nor_back_can_be_offered(self):
        model = Scenario(("browser_back", {}))
        await api.run_agent(
            "检查当前项目",
            model,
            **self.scope,
            policy=api.ToolPolicy(api.tool_grants("browser")),
        )
        self.assertFalse({"browser_open", "browser_back"} & set(model.names[0]))
        self.assertIn("拒绝", model.results[0])

    async def test_unavailable_times_out_and_cancels_without_fetch_or_fallback(self):
        site = self.site("not reached")
        browser = api.TextBrowser()
        url = "https://docs.example/"

        async def blocked():
            await asyncio.sleep(10)

        with (
            patch(
                "lepus_agent.tools.browser.sandbox_status",
                return_value=api.SandboxStatus(False, "未隔离"),
            ),
            self.assertRaises(api.SandboxUnavailable),
        ):
            await browser.open(url)
        with patch("lepus_agent.tools.browser.sandbox_status", side_effect=blocked):
            with self.assertRaises(TimeoutError):
                await browser.open(url, timeout=0.01)
            task = asyncio.create_task(browser.open(url))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with self.assertRaises(ValueError):
            browser.back()
        site.assert_not_awaited()

    async def test_denied_web_permission_disables_both_browser_tools(self):
        p = Scenario(("browser_open", {"url": "https://docs.example/"}))
        confirm = AsyncMock(return_value=True)
        grants = api.tool_grants("browser", {"web_fetch": api.Permission.DENY})
        await api.run_agent(
            "查询", p, **self.scope, policy=api.ToolPolicy(grants, confirm)
        )
        self.assertFalse({"browser_open", "browser_back"} & set(p.names[0]))
        self.assertIn("拒绝", p.results[0])
        confirm.assert_not_awaited()

    async def test_agent_prompts_for_each_exact_url_and_preserves_history_on_denial(
        self,
    ):
        await self.enabled()
        site = self.site('<a href="/next">下一页</a>', "<p>结果</p>")
        start = ("browser_open", {"url": "https://docs.example/start"})
        follow = ("browser_open", {"url": "https://docs.example/next"})
        provider = Scenario(start, follow, follow, ("browser_back", {}))
        confirm = AsyncMock(side_effect=[True, False, True])
        policy = api.ToolPolicy(
            api.tool_grants("browser", {"browser_open": api.Permission.ALLOW}), confirm
        )
        await api.run_agent(
            "看看", provider, **self.scope, policy=policy, max_steps=6, record_runs=True
        )
        self.assertEqual(confirm.await_count, 3)
        self.assertIn("拒绝", provider.results[1])
        self.assertIn("结果", provider.results[2])
        self.assertEqual(provider.results[0], provider.results[3])
        self.assertEqual(site.await_count, 2)
        self.assertNotIn("docs.example", repr(api.read_run(number=1, **self.scope)))

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"home": self.work / "profile", "workspace": self.work}

    async def enabled(self):
        status = await api.sandbox_status()
        if not status.available:
            if os.getenv("LEPUS_REQUIRE_SANDBOX") == "1":
                self.fail(status.detail)
            self.skipTest(status.detail)

    def site(self, *pages):
        dns = self.enterContext(patch.object(asyncio.get_running_loop(), "getaddrinfo"))
        dns.return_value = [(2, 1, 6, "", ("93.184.216.34", 443))]
        http = self.enterContext(
            patch.object(httpx2.AsyncHTTPTransport, "handle_async_request")
        )
        http.side_effect = [
            httpx2.Response(
                200,
                headers={"Content-Type": "text/html"},
                stream=httpx2.ByteStream(page.encode()),
            )
            for page in pages
        ]
        return http

    async def test_isolated_browser_reads_and_follows_only_visible_same_origin_links(
        self,
    ):
        browser = api.TextBrowser()
        await self.enabled()
        site = self.site(
            """<title>手册</title><h1>目录</h1><a href="./intro">概述</a>
            <img src="https://other.example/img"><script>private</script>
            <a href="//other.example/details">外链</a><a href="file:///etc/passwd">local</a>
            <a href="/secret" hidden>private</a><meta http-equiv="refresh" content="0;url=/secret">""",
            "<main>第一章</main>",
        )
        page = await browser.open("https://docs.example/book/")
        self.assertEqual(page.title, "手册")
        self.assertIn("目录", page.text)
        self.assertNotIn("private", page.text)
        self.assertEqual(page.links, (("概述", "https://docs.example/book/intro"),))
        for url in (
            "https://other.example/details",
            "https://docs.example/secret",
            "file:///etc/passwd",
            "https://127.0.0.1",
        ):
            with self.assertRaises(ValueError):
                await browser.open(url)
        chapter = await browser.open(page.links[0][1])
        self.assertIn("第一章", chapter.text)
        self.assertEqual(browser.back(), page)
        with self.assertRaises(ValueError):
            browser.back()
        self.assertEqual(site.await_count, 2)
        self.assertFalse(self.scope["home"].exists())
