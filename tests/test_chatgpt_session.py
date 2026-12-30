import asyncio
import time
import unittest
from datetime import datetime
from unittest.mock import patch

import httpx2
import jwt

from lepus_agent.provider.base import ProviderError
from lepus_agent.provider.chatgpt.accounts import load
from lepus_agent.provider.chatgpt.oauth import sign_in
from lepus_agent.provider.chatgpt.session import access_token
from tests.chatgpt_case import ChatGPTCase, fields

TOKEN = "https://auth.openai.com/api/accounts/oauth/token"


class SessionTests(ChatGPTCase, unittest.IsolatedAsyncioTestCase):
    async def test_new_identity_is_verified_again_locally_without_reusing_the_refresh_token(
        self,
    ):
        self.token_fields["expires_in"] = 1
        account = await sign_in(self.home, self.browser)
        self.requests.clear()
        now = int(time.time())

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(now, tz)

        async def advance(seconds):
            nonlocal now
            now += seconds

        def renewal(**updates):
            claims = {
                "iss": "https://auth.openai.com",
                "aud": self.issued,
                "sub": account.subject,
                "iat": int(now) + 1,
                "exp": int(now) + 3600,
            } | updates
            identity = jwt.encode(
                claims, self.key, algorithm="RS256", headers={"kid": "test"}
            )
            return httpx2.Response(
                200,
                json={
                    "expires_in": 3600,
                    "access_token": "renewed",
                    "refresh_token": "rotated",
                    "id_token": identity,
                },
            )

        with (
            patch("jwt.api_jwt.datetime", Clock),
            patch("asyncio.sleep", side_effect=advance),
        ):
            for updates in (
                {"nbf": int(now) + 120},
                {"exp": int(now)},
                {"aud": "other"},
            ):
                with self.subTest(updates=updates):
                    self.extra[TOKEN] = lambda _, values=updates: renewal(**values)
                    with self.assertRaises(ProviderError):
                        await access_token(self.home, self.issued)
                    self.assertEqual(load(self.home).find(self.issued), account)
            self.requests.clear()
            self.extra[TOKEN] = lambda _: renewal()
            self.assertEqual(await access_token(self.home, self.issued), "renewed")
        self.assertEqual(load(self.home).find(self.issued).refresh_token, "rotated")
        self.assertEqual([r.method for r in self.requests], ["POST", "GET"])

    async def test_refresh_is_serialized_and_rotated_once(self):
        self.token_fields["expires_in"] = 15
        a = await sign_in(self.home, self.browser)
        requests = []

        def refresh(request):
            form = fields(request.content.decode())
            self.assertEqual(
                form,
                {
                    "client_id": a.client_id,
                    "refresh_token": "refresh-private",
                    "grant_type": "refresh_token",
                    "resource": "https://api.openai.com/v1",
                },
            )
            requests.append(request)
            return httpx2.Response(
                200,
                json={
                    "expires_in": 3600,
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                },
            )

        self.extra[TOKEN] = refresh

        async def delayed(transport, request):
            await asyncio.sleep(0.03)
            return await self.serve(request)

        with patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", delayed):
            tokens = await asyncio.gather(
                *(access_token(self.home, a.client_id) for _ in range(3))
            )
        self.assertEqual(tokens, ["new-access"] * 3)
        saved = load(self.home).find(self.issued)
        self.assertEqual(saved.refresh_token, "new-refresh")
        self.assertEqual(saved.id_token, a.id_token)
        self.assertTrue(saved.authorized)
        self.assertEqual(len(requests), 1)

    async def test_invalid_refresh_clears_grant_but_network_errors_preserve_it(self):
        self.token_fields["expires_in"] = 1
        account = await sign_in(self.home, self.browser)
        for status, code in [(503, "internal"), (302, "login"), (400, "invalid_grant")]:
            self.extra[TOKEN] = lambda request, status=status, code=code: (
                httpx2.Response(
                    status,
                    json={"error": code, "error_description": "secret-body"},
                    headers={"location": "https://elsewhere.example"},
                )
            )
            with self.assertRaises(ProviderError) as error:
                await access_token(self.home, account.client_id)
            self.assertNotIn("secret-body", str(error.exception))
            saved = load(self.home).find(account.client_id)
            if status != 400:
                self.assertEqual(saved, account)
            else:
                self.assertFalse(saved.authorized)
                self.assertEqual(
                    saved.refresh_token + saved.id_token + saved.access_token, ""
                )
        with self.assertRaisesRegex(ProviderError, "/login"):
            await access_token(self.home, account.client_id)
        self.assertEqual(len(self.requests), 5)

    async def test_sign_out_revokes_removes_credentials_and_reuses_registration(self):
        from lepus_agent.provider.chatgpt.session import sign_out

        account = await sign_in(self.home, self.browser)
        attempts = []

        def revoke(request):
            self.assertEqual(
                fields(request.content.decode()),
                {
                    "client_id": self.issued,
                    "token": "refresh-private",
                    "token_type_hint": "refresh_token",
                },
            )
            attempts.append(request)
            return httpx2.Response(502 if len(attempts) == 1 else 200)

        self.extra["https://auth.openai.com/api/accounts/oauth/revoke"] = revoke
        self.assertTrue(await sign_out(self.home, self.issued))
        self.assertEqual(len(attempts), 2)
        doc = (self.home / ".env.chatgpt.json").read_text()
        for secret in (account.access_token, account.id_token, account.refresh_token):
            self.assertNotIn(secret, doc)
        with self.assertRaisesRegex(ProviderError, "/login"):
            await access_token(self.home, account.client_id)
        await sign_in(self.home, self.browser, self.issued)
        self.assertEqual(self.authorizations[-1]["client_id"], account.client_id)
        self.assertEqual(
            self.authorizations[0]["ext_agent_host_id"],
            self.authorizations[1]["ext_agent_host_id"],
        )
        self.assertNotIn("id_token_hint", self.authorizations[-1])

    async def test_unconfirmed_remote_sign_out_still_disables_local_account(self):
        from lepus_agent.provider.chatgpt.session import sign_out

        await sign_in(self.home, self.browser)
        self.extra["https://auth.openai.com/api/accounts/oauth/revoke"] = lambda _: (
            httpx2.Response(403, text="redacted")
        )
        self.assertFalse(await sign_out(self.home, self.issued))
        self.assertFalse(load(self.home).find(self.issued).authorized)
