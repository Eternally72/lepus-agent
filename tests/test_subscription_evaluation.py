"""The real SDK and local grant state, with a synthetic login and Responses stream."""

import json
import unittest
from dataclasses import replace

import httpx2

from lepus_agent import api
from lepus_agent.provider.chatgpt.catalog import models, select_api, select_model
from lepus_agent.provider.chatgpt.oauth import sign_in
from lepus_agent.provider.runtime import subscription_search
from lepus_agent.tracing import Trace
from tests.chatgpt_case import ChatGPTCase
from tests.test_chatgpt_responses import response, text_item
from tests.test_chatgpt_selection import MODELS, RESPONSES


class EvaluationTests(ChatGPTCase, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.extra[MODELS] = lambda _: httpx2.Response(
            200,
            json={
                "models": [
                    {"slug": name, "visibility": "list"}
                    for name in ("daily", "experiment")
                ]
            },
        )
        await sign_in(self.home, self.browser)
        self.choices = await models(self.home, self.issued)
        select_model(self.home, self.issued, self.choices[0])
        self.settings = api.Settings.load(terminal=True)
        self.bodies = []
        self.status = 200

        def respond(req):
            self.bodies.append(json.loads(req.content))
            if self.status != 200:
                return httpx2.Response(
                    self.status,
                    json={
                        "error": {"code": "subscription_sharing_usage_limit_exceeded"}
                    },
                )
            return httpx2.Response(
                200,
                text=response(
                    text_item("B"), usage={"input_tokens": 40, "output_tokens": 4}
                ),
                headers={"Content-Type": "text/event-stream"},
            )

        self.extra[RESPONSES] = respond
        self.messages = [
            api.TextMessage("system", "Answer from the history"),
            api.TextMessage("user", "Which one?"),
        ]

    def evaluation(self, *, model="experiment", effort="low", settings=None):
        return api.memory_evaluation_provider(
            settings or self.settings, model=model, effort=effort
        )

    async def test_foreground_evaluation_leaves_daily_model_and_background_unchanged(
        self,
    ):
        for effort in ("low", "medium"):
            async with self.evaluation(effort=effort) as provider:
                self.assertEqual(provider.model, "experiment")
                self.assertIsNone(subscription_search(provider, Trace(None, "test")))
                reply = await provider.complete(self.messages)
                self.assertEqual(reply.content, "B")
                self.assertEqual(reply.usage.input_tokens, 40)
                self.assertEqual(self.bodies[-1]["model"], "experiment")
                self.assertEqual(self.bodies[-1]["reasoning"], {"effort": effort})
                self.assertFalse(self.bodies[-1]["store"])
                self.assertEqual(self.bodies[-1]["tools"], [])
        current = api.Settings.load(terminal=True)
        self.assertEqual(current.subscription, self.settings.subscription)
        self.assertEqual(current.model, "daily")
        self.assertIsNone(current.for_background())
        async with api.model_provider(current) as daily:
            await daily.complete(self.messages)
        self.assertEqual(self.bodies[-1]["model"], "daily")
        self.assertNotIn("reasoning", self.bodies[-1])

    async def test_refuse_unlisted_model_invalid_effort_background_and_api(self):
        for kw in (
            {"model": "other"},
            {"effort": "high"},
            {"settings": replace(self.settings, background_request=True)},
            {
                "settings": replace(
                    self.settings, subscription=None, api_key="never-send"
                )
            },
        ):
            with self.assertRaises((ValueError, api.ProviderError)):
                async with self.evaluation(**kw):
                    self.fail("unexpected connection")
        self.assertFalse(self.bodies)

    async def test_model_change_during_evaluation_stops_dispatch(self):
        async with self.evaluation() as provider:
            select_model(self.home, self.issued, self.choices[1])
            with self.assertRaises(api.ProviderError):
                await provider.complete(self.messages)
        self.assertFalse(self.bodies)

    async def test_limit_does_not_retry_and_api_switch_blocks_existing_connection(self):
        self.status = 429
        async with self.evaluation() as provider:
            with self.assertRaisesRegex(api.SubscriptionLimitExceeded, "额度"):
                await provider.complete(self.messages)
            select_api(self.home)
            with self.assertRaises(api.ProviderError):
                await provider.complete(self.messages)
        self.assertEqual(len(self.bodies), 1)

    async def test_personal_agent_and_memory_use_the_same_foreground_grant(self):
        async with api.evaluation_provider(
            self.settings, model="experiment", effort="low"
        ) as model:
            self.assertIsNone(subscription_search(model, Trace(None, "local")))
            await model.complete(self.messages)
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(self.bodies[0]["model"], "experiment")
        self.assertEqual(api.Settings.load(terminal=True).model, "daily")
