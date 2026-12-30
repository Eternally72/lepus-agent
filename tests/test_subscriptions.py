"""Exercise two independent subscription adapters through the real public entrances."""

import io
import os
import unittest
from contextlib import asynccontextmanager, chdir, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent import api
from lepus_agent.cli import main
from lepus_agent.commands.completion import Menu
from lepus_agent.commands.dispatch import render_report
from lepus_agent.commands.models import manage_model
from lepus_agent.commands.registry import help_text, parse
from lepus_agent.commands.setup import ModelSetup
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.provider import selection, subscriptions
from lepus_agent.provider.subscriptions import Account, Model
from lepus_agent.terminal import Conversation


class FixtureService:
    """Deliberately overlap account IDs and models to detect cross-provider reuse."""

    output_parameter = "max_tokens"

    def __init__(self, key, *, usage=True):
        self.key = key
        self.name = key.title()
        self.authorization_endpoint = f"https://{key}.invalid/auth"
        self.resource = f"https://{key}.invalid/api"
        self.usage_url = f"https://{key}.invalid/usage" if usage else None
        self.saved = []
        self.logins = []
        self.calls = []
        self.catalog = [Model("shared", "Shared"), Model("small", "Small")]

    def accounts(self, home):
        return list(self.saved)

    async def sign_in(self, home, show, account_id, *, on_callback):
        self.logins.append(account_id)
        await show(self.authorization_endpoint + "?state=test-state")
        on_callback()
        if not account_id:
            account_id = f"private-account-{len(self.saved) + 1}"
            self.saved.append(Account(account_id, "u***@fixture.invalid", True, True))
        index = next(i for i, a in enumerate(self.saved) if a.id == account_id)
        self.saved[index] = replace(self.saved[index], authorized=True, signed_in=True)
        return self.saved[index]

    async def sign_out(self, home, account_id):
        i = next(i for i, a in enumerate(self.saved) if a.id == account_id)
        self.saved[i] = replace(self.saved[i], authorized=False, signed_in=False)
        return True

    async def models(self, home, account_id):
        return self.catalog

    @asynccontextmanager
    async def connect(self, home, account_id, model, *, background):
        self.calls.append((account_id, model, background))
        yield self

    async def complete(self, messages, *, tools=()):
        self.calls.append("query")
        return api.AssistantMessage(f"{self.name} 收到")


class Profiles:
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.home.mkdir()
        self.enterContext(chdir(self.root))
        self.enterContext(
            patch.dict(
                os.environ,
                {"HOME": str(self.root), "USERPROFILE": str(self.root)},
                clear=True,
            )
        )
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", None))
        self.api_config = self.home / ".env"
        self.original = "LEPUS_API_KEY=private-key\nLEPUS_BASE_URL=https://third.invalid\nLEPUS_MODEL=api-model\n"
        self.api_config.write_text(self.original)
        self.north = FixtureService("north")
        self.south = FixtureService("south", usage=False)
        self.registry = self.enterContext(
            patch.object(
                subscriptions, "_builtins", return_value=(self.north, self.south)
            )
        )
        self.browser = self.enterContext(
            patch("lepus_agent.tools.desktop._open_browser", return_value=True)
        )


class SubscriptionCommands(Profiles, unittest.TestCase):
    def cli(self, *args, answers="", status=0):
        stdin = io.StringIO(answers)
        stderr = io.StringIO()
        with (
            patch("sys.argv", ["lepus", *args]),
            patch("sys.stdin", stdin),
            patch.object(stdin, "isatty", return_value=True),
            patch.object(stderr, "isatty", return_value=True),
            redirect_stderr(stderr),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            code = main()
        output = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(code, status, output)
        for value in ("private-key", "private-account-", "ChatGPT", "chatgpt.com"):
            self.assertNotIn(value, output)
        return output

    def test_login_choose_model_background_and_switch_back_to_api(self):
        output = self.cli("login", answers="2\n")
        self.assertIn("选择订阅服务", output)
        self.assertIn("已启用 South", output)
        self.browser.assert_called_once_with(
            "https://south.invalid/auth?state=test-state"
        )
        self.assertFalse(self.north.logins)
        settings = api.Settings.load()
        self.assertEqual(settings.subscription.service, "south")
        self.assertEqual(settings.base_url, self.south.resource)
        self.assertEqual(settings.output_parameter, "max_tokens")
        self.assertEqual(settings.api_key, "")
        self.assertNotIn("private-account-", repr(settings))
        self.assertIsNone(settings.for_background())
        self.assertIn("South 收到", self.cli("确认账户"))
        self.assertIn("South 套餐", self.cli("/usage"))
        self.assertIn("small", self.cli("model", "south", answers="2\n"))
        self.cli("model", "background", "same")
        self.assertEqual(api.Settings.load().for_background().model, "small")
        self.cli("login", "north")
        self.assertEqual(api.Settings.load().subscription.service, "north")
        self.assertIsNone(api.Settings.load().for_background())
        self.assertIn(self.north.usage_url, self.cli("usage"))
        self.cli("logout", "south", "1")
        self.assertEqual(api.Settings.load().subscription.service, "north")
        self.assertFalse(self.south.saved[0].signed_in)
        self.cli("logout")
        with self.assertRaisesRegex(ValueError, "/login"):
            api.Settings.load()
        self.assertEqual(api.Settings.load(self.api_config).model, "api-model")
        self.cli("model", "api")
        self.assertEqual(api.Settings.load().model, "api-model")
        self.assertEqual(self.api_config.read_text(), self.original)
        state = self.home / selection.FILENAME
        self.assertNotIn("private-key", state.read_text())
        self.assertNotIn("test-state", state.read_text())
        if os.name == "posix":
            self.assertEqual(state.stat().st_mode & 0o777, 0o600)

    def test_setup_and_explicit_account_numbers_do_not_reuse_another_service(self):
        self.api_config.unlink()
        self.cli("setup", answers="1\n1\n")
        self.cli("model", "background", "same")
        self.cli("/login north new")
        settings = api.Settings.load()
        self.assertEqual(settings.subscription.account_id, "private-account-2")
        self.assertIsNone(settings.for_background())
        self.cli("/login north 1")
        self.assertEqual(self.north.logins, [None, None, "private-account-1"])
        self.assertFalse(self.south.logins)
        self.assertFalse(self.api_config.exists())

    def test_help_completion_and_cancellation_are_local(self):
        for name in ("/model", "/login", "/logout"):
            self.assertIn(name + " south", help_text("cli", topic=name))
            menu = Menu("tui", self.home)
            prompt = name + " so"
            menu.update(prompt, len(prompt))
            self.assertEqual([c.value for c in menu.items], ["south"])
        self.cli("/login", answers="q\n", status=1)
        self.assertFalse(self.north.logins or self.south.logins)
        self.assertFalse((self.home / selection.FILENAME).exists())
        self.assertEqual(api.Settings.load().model, "api-model")
        self.browser.assert_not_called()

    def test_missing_or_corrupt_provider_state_never_enables_implicit_api_billing(self):
        self.cli("login", "north")
        self.registry.return_value = (self.south,)
        with self.assertRaisesRegex(ValueError, "订阅服务"):
            api.Settings.load()
        self.assertEqual(api.Settings.load(self.api_config).model, "api-model")
        output = self.cli("model", answers="2\n")
        self.assertIn("当前订阅不可用", output)
        self.assertIsNone(api.Settings.load().subscription)
        path = self.home / selection.FILENAME
        for invalid in ("{}", "null", '{"active": {}, "welcomed": []}', "broken"):
            path.write_text(invalid)
            with self.assertRaisesRegex(ValueError, "订阅设置"):
                api.Settings.load()
        if os.name == "posix":
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "权限"):
                api.Settings.load()
            path.unlink()
            path.symlink_to(self.api_config)
            with self.assertRaisesRegex(ValueError, "链接"):
                api.Settings.load()

    def test_login_target_cannot_be_swapped_between_adapters(self):
        for url in (
            "https://north.invalid.example/auth?x=1",
            "https://south.invalid/auth?x=1",
            "https://north.invalid/auth/other?x=1",
            "https://north.invalid/auth?x=1\n",
            "http://north.invalid/auth?x=1",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                subscriptions.login_url(url, self.north)

    def test_duplicate_or_reserved_service_keys_cannot_shadow_commands(self):
        for key in ("api", "background", "login", "new", "south", "2", "two words"):
            self.north.key = key
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "服务标识"):
                subscriptions.providers()

    def test_one_unreadable_account_store_does_not_block_other_services(self):
        self.cli("login", "south")
        with patch.object(self.north, "accounts", side_effect=ValueError("bad state")):
            output = self.cli("model", answers="1\n2\n")
        self.assertIn("South", output)
        self.assertEqual(api.Settings.load().model, "small")

    def test_an_old_api_setup_cannot_replace_a_new_subscription(self):
        setup = ModelSetup()
        self.cli("login", "north")
        with self.assertRaisesRegex(ValueError, "另一终端"):
            setup.save("https://other.invalid", "other-model", "other-key")
        self.assertEqual(self.api_config.read_text(), self.original)
        self.assertEqual(api.Settings.load().subscription.service, "north")


class SubscriptionFlow(Profiles, unittest.IsolatedAsyncioTestCase):
    async def test_same_ids_and_models_do_not_keep_old_clients_authorized(self):
        ui = AsyncMock()
        ui.login.side_effect = self.login
        await manage_model(self.home, parse("/login north", "cli"), ui)
        await manage_model(self.home, parse("/model background same", "cli"), ui)
        settings = api.Settings.load()
        async with (
            api.model_provider(settings) as first,
            api.model_provider(settings.for_background()) as job,
        ):
            await manage_model(self.home, parse("/login south", "cli"), ui)
            second = api.Settings.load()
            self.assertEqual(settings.model, second.model)
            self.assertEqual(
                settings.subscription.account_id, second.subscription.account_id
            )
            for client in (first, job):
                with self.assertRaisesRegex(api.ProviderError, "切换"):
                    await client.complete([])
            self.assertNotIn("query", self.north.calls)
            async with api.model_provider(second) as live:
                self.assertEqual((await live.complete([])).content, "South 收到")
        self.assertEqual(self.api_config.read_text(), self.original)

    async def login(self, service, home, account_id):
        return await service.sign_in(
            home, AsyncMock(), account_id, on_callback=lambda: None
        )

    async def test_failed_catalog_or_stale_choice_keeps_the_other_provider(self):
        ui = AsyncMock()
        ui.login.side_effect = self.login
        await manage_model(self.home, parse("/login north", "tui"), ui)
        old = api.Settings.load().subscription
        self.south.catalog = []
        with self.assertRaisesRegex(api.ProviderError, "/model south"):
            await manage_model(self.home, parse("/login south", "tui"), ui)
        self.assertEqual(api.Settings.load().subscription, old)
        self.south.catalog = self.north.catalog

        async def switch(*args):
            selection.select_api(self.home, expected=old)
            return 1

        ui.choose.side_effect = switch
        with self.assertRaisesRegex(ValueError, "另一终端"):
            await manage_model(self.home, parse("/model south", "tui"), ui)
        self.assertIsNone(api.Settings.load().subscription)

    async def test_a_stale_api_button_cannot_change_the_billing_source(self):
        ui = AsyncMock()
        ui.login.side_effect = self.login
        await manage_model(self.home, parse("/login north", "tui"), ui)

        async def switch(title, options, **kwargs):
            await manage_model(self.home, parse("/login south", "tui"), ui)
            return options.index("使用已配置的 API Key")

        ui.choose.side_effect = switch
        with self.assertRaisesRegex(ValueError, "另一终端"):
            await manage_model(self.home, parse("/model", "tui"), ui)
        self.assertEqual(api.Settings.load().subscription.service, "south")

    async def test_tui_uses_current_service_for_login_label_model_and_usage(self):
        self.api_config.unlink()
        app = LepusApp(Conversation(None))
        async with app.run_test(size=(78, 24)) as pilot:
            await pilot.click("#setup-subscription")
            await pilot.pause()
            self.assertIn("选择订阅服务", app.screen.title_text)
            self.assertIn("Continue with South", app.screen.options)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("已启用 North", app.screen.title_text)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("North · shared", app.query_one("#welcome").content.plain)
            self.assertTrue(app.plan_usage.display)
            self.assertIn(
                self.north.usage_url,
                render_report(self.home, parse("/usage", "tui"), None),
            )
            app.editor.load_text("/login south")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("已启用 South", app.screen.title_text)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("South · shared", app.query_one("#welcome").content.plain)
            self.assertFalse(app.plan_usage.display)
            self.assertFalse(app.chat.history)
            self.assertNotIn("North", app.export_screenshot())
            self.assertNotIn("chatgpt", app.export_screenshot().lower())
            self.assertNotIn("private-account-", app.export_screenshot())
            self.assertNotIn(
                self.north.usage_url,
                render_report(self.home, parse("/usage", "tui"), None),
            )
