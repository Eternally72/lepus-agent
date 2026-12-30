import asyncio
import os
import socket
import unittest
from unittest.mock import patch

from lepus_agent.provider.base import ProviderError
from lepus_agent.provider.chatgpt.accounts import load
from lepus_agent.provider.chatgpt.oauth import sign_in
from tests.chatgpt_case import ChatGPTCase


class LoginTests(ChatGPTCase, unittest.IsolatedAsyncioTestCase):
    async def test_wsl_opens_login_with_the_default_browser_and_keeps_the_url_as_data(
        self,
    ):
        from lepus_agent.tools.desktop import open_login_page

        url = "https://auth.openai.com/api/accounts/authorize?state=once&redirect_uri=http%3A%2F%2F127.0.0.1"
        with (
            patch.dict(
                os.environ, WSL_INTEROP="/run/WSL/test", LEPUS_API_KEY="private"
            ),
            patch("sys.platform", "linux"),
            patch("subprocess.Popen") as explorer,
            patch("subprocess.run") as launch,
        ):
            launch.return_value.returncode = 0
            self.assertTrue(await open_login_page(url))
            explorer.assert_not_called()
            request = launch.call_args
            self.assertIn("powershell.exe", request.args[0][0].lower())
            self.assertNotIn(url, str(request.args))
            self.assertEqual(request.kwargs["input"], url.encode("ascii"))
            self.assertFalse(request.kwargs.get("shell", False))
            self.assertNotIn("LEPUS_API_KEY", request.kwargs["env"])
            launch.return_value.returncode = 1
            self.assertFalse(await open_login_page(url))
            launch.reset_mock()
            with self.assertRaises(ValueError):
                await open_login_page(
                    "https://auth.openai.com.example.org/api/accounts/authorize?"
                )
            launch.assert_not_called()

    async def test_sign_in_uses_only_the_process_https_proxy_and_honors_no_proxy(self):
        import httpx2

        from lepus_agent.provider.chatgpt.catalog import models
        from tests.test_chatgpt_selection import MODELS

        proxy = "http://proxy.example:8080"
        os.environ.update(
            HTTPS_PROXY=proxy,
            NO_PROXY="api.openai.com",
            HTTP_PROXY="bad",
            SSL_CERT_FILE="/untrusted.pem",
        )
        self.extra[MODELS] = lambda r: httpx2.Response(
            200, json={"models": [{"slug": "plan", "visibility": "list"}]}
        )
        with patch("httpx2.AsyncClient", wraps=httpx2.AsyncClient) as client:
            account = await sign_in(self.home, self.browser)
            self.assertEqual(client.call_args.kwargs.get("proxy"), proxy)
            self.assertFalse(client.call_args.kwargs["trust_env"])
            self.assertFalse(client.call_args.kwargs["follow_redirects"])
            await models(self.home, account.client_id)
            self.assertIsNone(client.call_args.kwargs.get("proxy"))
            os.environ["https_proxy"] = "unsupported://user:private@proxy.example"
            with self.assertRaisesRegex(ProviderError, "代理") as error:
                await sign_in(self.home, self.browser, account.client_id)
            self.assertNotIn("private", str(error.exception))

    async def test_sign_in_uses_issued_client_and_persists_only_in_the_given_profile(
        self,
    ):
        account = await sign_in(self.home, self.browser)
        self.assertTrue(account.authorized)
        self.assertEqual(account.client_id, self.issued)
        self.assertNotIn("private", repr(account))
        self.assertEqual(load(self.home).accounts[0].subject, "fictional-user")
        self.assertEqual(self.authorizations[0]["client_id"], "dynamic_agent_client")
        self.assertRegex(
            self.authorizations[0]["ext_agent_host_id"], r"^urn:uuid:[a-f0-9-]{36}$"
        )
        self.assertFalse((self.home / ".env").exists())
        self.assertFalse((self.home / "state.db").exists())
        private_file = self.home / ".env.chatgpt.json"
        if os.name == "posix":
            self.assertEqual(private_file.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("fixture-code", private_file.read_text())
        self.assertNotIn("code_verifier", private_file.read_text())

    async def test_rejects_bad_tokens_without_persisting_secrets(self):
        for claims in (
            {"iss": "https://example.org"},
            {"aud": "wrong"},
            {"nonce": "wrong"},
            {"exp": 1},
            {"sub": ""},
            {"azp": "wrong"},
        ):
            with self.subTest(claims=claims), self.assertRaises(ProviderError):
                self.claims = claims
                await sign_in(self.home, self.browser)
        self.claims = {}
        for fields in (
            {"access_token": ""},
            {"access_token": "bad\nheader"},
            {"refresh_token": 1},
            {"expires_in": -1},
            {"id_token": "invalid"},
        ):
            with self.subTest(fields=fields), self.assertRaises(ProviderError):
                self.token_fields = fields
                await sign_in(self.home, self.browser)
        self.token_fields = {}
        with (
            patch.dict(self.public, {"kid": "wrong"}),
            self.assertRaises(ProviderError),
        ):
            await sign_in(self.home, self.browser)
        self.assertEqual(load(self.home).accounts, [])
        self.assertNotIn("private", (self.home / ".env.chatgpt.json").read_text())

    async def test_invalid_or_declined_callback_never_exchanges_the_code(self):
        for bad in (
            {"state": "wrong"},
            {"client_id": "dynamic_agent_client"},
            {"client_id": ""},
            {"error": "access_denied"},
            {"code": ""},
        ):
            self.callback_fields = bad
            with self.subTest(bad=bad), self.assertRaises(ProviderError):
                await sign_in(self.home, self.browser)
        self.assertEqual(self.requests, [])
        self.assertEqual(len({q["state"] for q in self.authorizations}), 5)
        self.assertEqual(len({q["ext_agent_host_id"] for q in self.authorizations}), 1)

    async def test_returning_user_cannot_replace_another_identity_or_client(self):
        expected = await sign_in(self.home, self.browser)
        self.callback_fields["client_id"] = "oaiapp_unknown"
        with self.assertRaises(ProviderError):
            await sign_in(self.home, self.browser, self.issued)
        self.callback_fields.clear()
        self.claims["sub"] = "other"
        with self.assertRaises(ProviderError):
            await sign_in(self.home, self.browser, self.issued)
        self.assertEqual(load(self.home).find(self.issued), expected)
        self.claims.clear()
        self.token_fields["access_token"] = "new-access"
        await sign_in(self.home, self.browser, self.issued)
        self.assertEqual(load(self.home).find(self.issued).access_token, "new-access")
        self.assertEqual(len(load(self.home).accounts), 1)
        self.assertNotIn("prompt", self.authorizations[-1])

    async def test_granted_scope_comes_from_exchange_and_new_consent_is_explicit(self):
        self.token_fields["scope"] = "openid"
        first = await sign_in(self.home, self.browser)
        self.assertFalse(first.authorized)
        self.assertNotIn("prompt", self.authorizations[-1])
        self.token_fields.clear()
        renewed = await sign_in(self.home, self.browser, first.client_id)
        self.assertTrue(renewed.authorized)
        self.assertEqual(self.authorizations[-1]["prompt"], "consent")

    async def test_cancel_closes_listener_and_does_not_log_in(self):
        started = asyncio.Event()

        async def wait(url):
            from urllib.parse import parse_qs, urlsplit

            nonlocal port
            port = urlsplit(parse_qs(urlsplit(url).query)["redirect_uri"][0]).port
            started.set()

        port = None
        task = asyncio.create_task(sign_in(self.home, wait))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))
            listener.listen()
        self.assertFalse(self.requests)

    async def test_untrusted_files_are_rejected_before_a_browser_opens(self):
        self.home.mkdir()
        file = self.home / ".env.chatgpt.json"
        file.write_text('{"host_id": false, "accounts":[]}')
        file.chmod(0o600)
        with self.assertRaises(ValueError):
            await sign_in(self.home, self.browser)
        if os.name == "posix":
            file.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "权限"):
                await sign_in(self.home, self.browser)
            file.unlink()
            file.symlink_to(self.work / "missing")
            with self.assertRaisesRegex(ValueError, "链接"):
                await sign_in(self.home, self.browser)
        self.assertEqual(self.authorizations, [])

    async def test_tampered_or_different_signing_key_cannot_issue_a_session(self):
        from cryptography.hazmat.primitives.asymmetric import rsa

        with (
            patch.object(
                self,
                "key",
                rsa.generate_private_key(public_exponent=65537, key_size=2048),
            ),
            self.assertRaises(ProviderError),
        ):
            await sign_in(self.home, self.browser)
        self.assertFalse(load(self.home).accounts)

    async def test_expired_code_restarts_once_with_the_issued_client_and_new_state(
        self,
    ):
        import httpx2

        from tests.chatgpt_case import fields

        url = "https://auth.openai.com/api/accounts/oauth/token"
        tokens = []

        def expire(req):
            form = fields(req.content.decode())
            tokens.append(form)
            if len(tokens) == 1:
                return httpx2.Response(400, json={"error": "invalid_grant"})
            return self.token(form)

        self.extra[url] = expire
        await sign_in(self.home, self.browser)
        first, second = self.authorizations
        self.assertNotEqual(first["state"], second["state"])
        self.assertNotEqual(first["nonce"], second["nonce"])
        self.assertNotEqual(first["code_challenge"], second["code_challenge"])
        self.assertEqual(second["client_id"], self.issued)
        self.assertEqual(len(tokens), 2)
        self.assertEqual(len(load(self.home).accounts), 1)
