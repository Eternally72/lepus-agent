import json
import os
import unittest

import httpx2

from lepus_agent.api import ProviderError, Settings, TextMessage, openai_provider
from lepus_agent.provider.chatgpt.accounts import load
from lepus_agent.provider.chatgpt.catalog import models, select_api, select_model
from lepus_agent.provider.chatgpt.oauth import sign_in
from lepus_agent.provider.chatgpt.session import sign_out
from tests.chatgpt_case import ChatGPTCase
from tests.test_chatgpt_responses import response, text_item

MODELS = "https://api.openai.com/v1/models"
RESPONSES = "https://api.openai.com/v1/responses"


class SelectionTests(ChatGPTCase, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.extra[MODELS] = lambda req: httpx2.Response(
            200,
            json={
                "models": [
                    {"slug": "plan-b", "display_name": "Plan B", "visibility": "list"},
                    {
                        "slug": "hidden",
                        "display_name": "Internal",
                        "visibility": "hide",
                    },
                    {"slug": "plan-a", "display_name": "Plan A", "visibility": "list"},
                ]
            },
        )
        self.api = {
            "LEPUS_MODEL": "third-party",
            "LEPUS_BASE_URL": "https://elsewhere.example/v1",
            "LEPUS_API_KEY": "never-in-plan",
        }
        self.account = await sign_in(self.home, self.browser)

    async def test_existing_registration_keeps_model_and_background_without_relogin(
        self,
    ):
        from lepus_agent.provider import selection
        from lepus_agent.provider.chatgpt.accounts import FILENAME

        path = self.home / FILENAME
        previous = json.loads(path.read_bytes())
        previous.update(
            active={
                "client_id": self.issued,
                "model": "plan-b",
                "background": "plan-a",
            },
            welcomed=True,
        )
        path.write_text(json.dumps(previous))
        original = path.read_bytes()
        count = len(self.requests)
        settings = Settings.load()
        self.assertEqual(settings.subscription.service, "chatgpt")
        self.assertEqual(settings.model, "plan-b")
        self.assertEqual(settings.for_background().model, "plan-a")
        self.assertIn("chatgpt", selection.load(self.home).welcomed)
        self.assertFalse((self.home / selection.FILENAME).exists())
        os.environ.update(self.api)
        select_api(self.home)
        self.assertEqual(Settings.load().model, "third-party")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(self.requests), count)
        self.assertNotIn("private", (self.home / selection.FILENAME).read_text())
        self.assertTrue(load(self.home).find(self.issued).authorized)

    async def test_grant_does_not_switch_provider_until_a_visible_model_is_selected(
        self,
    ):
        os.environ.update(self.api)
        choices = await models(self.home, self.issued)
        self.assertEqual(
            [(x.slug, x.name) for x in choices],
            [("plan-b", "Plan B"), ("plan-a", "Plan A")],
        )
        self.assertEqual(
            self.requests[-1].headers["Authorization"], "Bearer access-private"
        )
        self.assertEqual(Settings.load().model, "third-party")
        select_model(self.home, self.issued, choices[1])
        settings = Settings.load()
        self.assertEqual(settings.model, "plan-a")
        self.assertEqual(settings.subscription.account_id, self.issued)
        self.assertEqual(settings.api_key, "")
        self.assertEqual(settings.base_url, "https://api.openai.com/v1")
        self.assertIsNone(settings.price)
        self.assertNotIn("private", repr(settings))
        select_api(self.home)
        self.assertEqual(Settings.load().api_key, "never-in-plan")
        self.assertTrue(load(self.home).find(self.issued).authorized)

    async def test_real_sdk_calls_only_official_responses_and_stops_after_logout(self):
        import dataclasses

        from lepus_agent.skills.assessments import Configuration

        select_model(self.home, self.issued, (await models(self.home, self.issued))[0])
        os.environ.update(
            self.api,
            OPENAI_PROJECT_ID="other",
            OPENAI_ORG_ID="other",
            OPENAI_API_KEY="wrong-key",
            OPENAI_BASE_URL="https://bad.example",
        )
        settings = Settings.load()
        self.assertEqual(Configuration.freeze(settings).output_parameter, "responses")
        self.extra[RESPONSES] = lambda r: httpx2.Response(
            200,
            text=response(text_item("结果")),
            headers={"Content-Type": "text/event-stream"},
        )
        self.extra["https://auth.openai.com/api/accounts/oauth/revoke"] = lambda r: (
            httpx2.Response(200)
        )
        # Even code overriding a configured endpoint must not redirect a plan credential.
        async with openai_provider(
            dataclasses.replace(settings, base_url="https://bad.example")
        ) as provider:
            messages = [TextMessage("user", "测试")]
            answer = await provider.complete(messages)
            self.assertEqual(answer.content, "结果")
            req = self.requests[-1]
            self.assertEqual(str(req.url), RESPONSES)
            self.assertEqual(req.headers["authorization"], "Bearer access-private")
            self.assertNotIn("OpenAI-Organization", req.headers)
            self.assertNotIn("OpenAI-Project", req.headers)
            self.assertEqual(json.loads(req.content)["model"], "plan-b")
            await sign_out(self.home, self.issued)
            with self.assertRaisesRegex(ProviderError, "/login"):
                await provider.complete(messages)
        self.assertEqual(len(self.requests), 5)
        with self.assertRaisesRegex(ValueError, "/login"):
            Settings.load()
        select_api(self.home)
        self.assertEqual(Settings.load().model, "third-party")

    async def test_separate_registrations_even_with_identical_email_and_workspace(self):
        other = "oaiapp_other"
        self.issued = other
        self.token_fields["access_token"] = "second-grant"
        second = await sign_in(self.home, self.browser)
        self.assertEqual(second.email, self.account.email)
        self.assertEqual(len(load(self.home).accounts), 2)
        select_model(self.home, other, (await models(self.home, other))[0])
        self.assertEqual(
            self.requests[-1].headers["Authorization"], "Bearer second-grant"
        )
        self.assertEqual(Settings.load().subscription.account_id, other)
        choices = await models(self.home, self.account.client_id)
        self.assertEqual(
            self.requests[-1].headers["Authorization"], "Bearer access-private"
        )
        self.assertEqual(choices[0].slug, "plan-b")
        self.assertEqual(Settings.load().subscription.account_id, other)

    async def test_disabled_scope_never_fetches_models_and_no_redirect_is_followed(
        self,
    ):
        self.extra[MODELS] = lambda r: httpx2.Response(
            307, headers={"location": "https://bad.example"}, text="secret"
        )
        with self.assertRaisesRegex(ProviderError, "307"):
            await models(self.home, self.issued)
        self.token_fields["scope"] = "openid"
        await sign_in(self.home, self.browser, self.issued)
        count = len(self.requests)
        with self.assertRaisesRegex(ProviderError, "/login"):
            await models(self.home, self.issued)
        self.assertEqual(len(self.requests), count)

    async def test_api_price_and_parameters_do_not_affect_plan_or_explicit_files(self):
        select_model(self.home, self.issued, (await models(self.home, self.issued))[0])
        os.environ.update(
            LEPUS_OUTPUT_PARAMETER="bad",
            LEPUS_PRICES_CNY="invalid",
            LEPUS_BASE_URL="http://bad.local",
        )
        settings = Settings.load()
        self.assertEqual(settings.model, "plan-b")
        self.assertEqual(settings.output_parameter, "responses")
        for name in ("LEPUS_OUTPUT_PARAMETER", "LEPUS_PRICES_CNY", "LEPUS_BASE_URL"):
            del os.environ[name]
        api_file = self.root / "config.env"
        api_file.write_text("\n".join(f"{k}={v}" for k, v in self.api.items()))
        self.assertEqual(Settings.load(api_file).model, "third-party")
        os.environ["OPENAI_CUSTOM_HEADERS"] = "Authorization: Bearer something"
        with self.assertRaisesRegex(ProviderError, "OPENAI_CUSTOM_HEADERS"):
            async with openai_provider(settings):
                self.fail("Custom API authentication must not be reused")

    async def test_stale_client_cannot_keep_using_the_old_account_after_switching_to_api(
        self,
    ):
        os.environ.update(self.api)
        select_model(self.home, self.issued, (await models(self.home, self.issued))[0])
        settings = Settings.load()
        self.extra[RESPONSES] = lambda _: httpx2.Response(
            200,
            text=response(text_item("unexpected")),
            headers={"content-type": "text/event-stream"},
        )
        async with openai_provider(settings) as live:
            select_api(self.home)
            before = len(self.requests)
            with self.assertRaisesRegex(ProviderError, "已切换"):
                await live.complete([TextMessage("user", "不要发送")])
            self.assertEqual(len(self.requests), before)
