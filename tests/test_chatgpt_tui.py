import asyncio
import unittest
from contextlib import chdir
from unittest.mock import patch

import httpx2
from textual.widgets import OptionList

from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.lepus_tui.models import ModelChoices
from lepus_agent.terminal import Conversation
from tests.chatgpt_case import ChatGPTCase
from tests.test_chatgpt_selection import MODELS


class AppTests(ChatGPTCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.work))
        self.extra[MODELS] = lambda r: httpx2.Response(
            200,
            json={
                "models": [
                    {"slug": "plan-b", "display_name": "Plan B", "visibility": "list"},
                    {"slug": "plan-a", "display_name": "Plan A", "visibility": "list"},
                ]
            },
        )
        self.extra["https://auth.openai.com/api/accounts/oauth/revoke"] = lambda r: (
            httpx2.Response(200)
        )

    async def wait_for_login_result(self, app, pilot):
        # An idle UI may still be waiting for the loopback callback or model list.
        async with asyncio.timeout(8):
            while not isinstance(app.screen, ModelChoices):
                await pilot.pause()
            await pilot.pause()

    async def test_first_run_can_log_in_select_and_sign_out_without_a_turn(self):
        async def open_page(url):
            self.task = asyncio.create_task(self.browser(url))
            return True

        app = LepusApp(Conversation(None))
        with patch("lepus_agent.tools.desktop.open_login_page", open_page):
            async with app.run_test(size=(72, 24)) as pilot:
                await pilot.click("#setup-subscription")
                await pilot.pause()
                await self.task
                await self.wait_for_login_result(app, pilot)
                self.assertIn("已启用 ChatGPT 套餐", app.screen.title_text)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIs(app.focused, app.editor)
                self.assertEqual(app.chat.model, "plan-b")
                self.assertFalse(app.status.display)
                self.assertIn("ChatGPT", app.query_one("#welcome").content.plain)
                self.assertTrue(app.plan_usage.display)
                self.assertEqual(app.plan_usage.region.y, app.hints.region.y)
                self.assertLessEqual(
                    app.plan_usage.region.right, app.hints.region.right
                )
                self.assertIn("管理用量", str(app.plan_usage.content))
                self.assertEqual(app.chat.history, [])
                app.editor.load_text("/usage")
                await pilot.press("enter")
                self.assertIn("https://chatgpt.com/settings/usage", app.screen.text)
                await pilot.press("escape")
                app.editor.load_text("/model chatgpt")
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.screen.query_one(OptionList).highlighted, 0)
                await pilot.press("down", "enter")
                await pilot.pause()
                self.assertIs(app.focused, app.editor)
                self.assertEqual(app.chat.model, "plan-a")
                app.editor.load_text("/logout")
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsNone(app.chat.settings)
                self.assertIn("/login", str(app.status.content))
                self.assertEqual(app.chat.history, [])
                self.assertNotIn("private", app.export_screenshot())
        self.assertFalse((self.home / ".env").exists())

    async def test_login_replaces_an_active_api_and_the_next_turn_uses_chatgpt(self):
        import json

        from lepus_agent.config import Settings
        from tests.test_chatgpt_responses import response, text_item
        from tests.test_chatgpt_selection import RESPONSES

        self.home.mkdir()
        config = self.home / ".env"
        original = "LEPUS_BASE_URL=https://elsewhere.example\nLEPUS_MODEL=devin/swe-2\nLEPUS_API_KEY=api-private\n"
        config.write_text(original)
        self.extra[RESPONSES] = lambda r: httpx2.Response(
            200,
            text=response(text_item("你好")),
            headers={"Content-Type": "text/event-stream"},
        )
        app = LepusApp(Conversation(None))
        self.assertEqual(app.chat.model, "devin/swe-2")
        with patch("lepus_agent.tools.desktop.open_login_page", self.browser):
            async with app.run_test(size=(82, 24)) as pilot:
                app.editor.load_text("/login")
                await pilot.press("enter")
                await self.wait_for_login_result(app, pilot)
                self.assertIn("已启用 ChatGPT 套餐", app.screen.title_text)
                self.assertEqual(Settings.load().model, "plan-b")
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.chat.model, "plan-b")
                self.assertIn("plan-b", app.query_one("#welcome").content.plain)
                self.assertNotIn("devin", app.query_one("#welcome").content.plain)
                app.editor.load_text("你好")
                await pilot.press("enter")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(str(self.requests[-1].url), RESPONSES)
                self.assertEqual(
                    json.loads(self.requests[-1].content)["model"], "plan-b"
                )
                self.assertEqual(app.chat.history[-1][1], "你好")
                app.editor.load_text("未发送")
                self.assertTrue(await pilot.click("#current-model"))
                await pilot.pause()
                self.assertIn("plan-b", app.screen.title_text)
                await pilot.press("escape")
                await pilot.pause()
                self.assertEqual(app.editor.text, "未发送")
                self.assertTrue(app.editor.has_focus)
                self.assertNotIn("api-private", app.export_screenshot())
        self.assertEqual(config.read_text(), original)

    async def test_escape_in_the_login_window_closes_the_port_and_keeps_api_selected(
        self,
    ):
        import socket
        from urllib.parse import parse_qs, urlsplit

        self.home.mkdir()
        (self.home / ".env").write_text(
            "LEPUS_BASE_URL=https://elsewhere.example\nLEPUS_MODEL=old\nLEPUS_API_KEY=api-private\n"
        )
        app = LepusApp(Conversation(None))
        with patch(
            "lepus_agent.tools.desktop.open_login_page", return_value=False
        ) as launch:
            async with app.run_test(size=(38, 14)) as pilot:
                app.editor.load_text("/login")
                await pilot.press("enter")
                await pilot.pause()
                launch.assert_called_once()
                params = parse_qs(urlsplit(launch.call_args.args[0]).query)
                port = urlsplit(params["redirect_uri"][0]).port
                self.assertNotIn("api-private", app.export_screenshot())
                rendered = "\n".join(
                    s.text for s in app.screen._compositor.render_strips()
                )
                self.assertIn("复制登录链接", rendered)
                self.assertIn("Esc", rendered)
                self.assertTrue(await pilot.click("#copy-login"))
                self.assertEqual(app.clipboard, launch.call_args.args[0])
                launch.return_value = True
                await pilot.click("#open-login")
                await pilot.pause()
                self.assertEqual(launch.await_count, 2)
                self.assertEqual(launch.call_args.args[0], app.clipboard)
                self.assertFalse(app.screen.query_one("#login-page").display)
                await pilot.press("escape")
                await pilot.pause()
                self.assertIsNone(app.turn)
                self.assertIs(app.focused, app.editor)
                self.assertEqual(app.chat.model, "old")
                with socket.socket() as listener:
                    listener.bind(("127.0.0.1", port))
                self.assertFalse(self.requests)
                self.assertFalse(app.chat.history)

    async def test_model_list_failure_shows_current_api_and_recovers_without_login(
        self,
    ):
        self.home.mkdir()
        (self.home / ".env").write_text(
            "LEPUS_BASE_URL=https://elsewhere.example\nLEPUS_MODEL=old\nLEPUS_API_KEY=api-private\n"
        )
        available = self.extra[MODELS]
        self.extra[MODELS] = lambda r: httpx2.Response(503)
        app = LepusApp(Conversation(None))
        with patch("lepus_agent.tools.desktop.open_login_page", self.browser):
            async with app.run_test(size=(85, 20)) as pilot:
                app.editor.load_text("/login")
                await pilot.press("enter")
                await self.wait_for_login_result(app, pilot)
                self.assertIn("尚未切换", app.screen.title_text)
                self.assertIn("/model chatgpt", app.screen.title_text)
                self.assertIn("当前模型 · old", app.screen.title_text)
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.chat.model, "old")
                self.extra[MODELS] = available
                self.assertTrue(await pilot.click("#current-model"))
                await pilot.pause()
                self.assertIn("切换到 ChatGPT", app.screen.options[0])
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn("已启用 ChatGPT 套餐", app.screen.title_text)
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.chat.model, "plan-b")
                self.assertEqual(len(self.authorizations), 1)
                self.assertFalse(app.chat.history)

    async def test_insecure_login_file_blocks_startup_requests_without_crashing_ui(
        self,
    ):
        self.home.mkdir()
        (self.home / ".env.chatgpt.json").write_text("broken")
        app = LepusApp(Conversation(None))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertIn("授权文件", str(app.status.content))
            self.assertFalse(self.requests)
            self.assertIs(app.focused, app.editor)

    async def test_narrow_account_menu_keeps_actions_visible_and_links_to_usage(self):
        from textual.widgets import Static

        from lepus_agent.lepus_tui.models import ModelChoices
        from lepus_agent.provider.chatgpt.errors import USAGE_URL

        app = LepusApp(Conversation(None))
        async with app.run_test(size=(38, 14)) as pilot:
            await pilot.press("escape")
            await app.push_screen(
                ModelChoices(
                    "ChatGPT #1",
                    [f"Model {i}" for i in range(20)],
                    0,
                    usage_url=USAGE_URL,
                )
            )
            await pilot.pause()
            await pilot.press("end")
            await pilot.pause()
            title = app.screen.query_one(".title", Static).content
            self.assertNotIn("https://", str(title))
            self.assertIn("管理用量", str(title))
            self.assertTrue(
                any(
                    span.style.link == "https://chatgpt.com/settings/usage"
                    for span in title.spans
                )
            )
            rendered = "\n".join(s.text for s in app.screen._compositor.render_strips())
            self.assertIn("Model 19", rendered)
            self.assertIn("Esc", rendered)
