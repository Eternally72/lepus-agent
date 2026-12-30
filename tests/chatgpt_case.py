"""No OpenAI account or outbound connection. A real browser callback with local test tokens."""

import asyncio
import base64
import hashlib
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa


def fields(query):
    return {key: v for key, (v,) in parse_qs(query, keep_blank_values=True).items()}


async def callback(redirect, **params):
    url = urlsplit(redirect)
    reader, writer = await asyncio.open_connection("127.0.0.1", url.port)
    try:
        writer.write(
            f"GET {url.path}?{urlencode(params)} HTTP/1.1\r\nHost: {url.netloc}\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            )
        )
        await writer.drain()
        return await asyncio.wait_for(reader.read(), 2)
    finally:
        writer.close()
        await writer.wait_closed()


class ChatGPTCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public = jwt.algorithms.RSAAlgorithm.to_jwk(
            cls.key.public_key(), as_dict=True
        )
        cls.public.update(kid="test", alg="RS256", use="sig")

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.work = self.root / "fiction"
        self.work.mkdir()
        self.enterContext(
            patch.dict(
                os.environ,
                {"HOME": str(self.root), "USERPROFILE": str(self.root)},
                clear=True,
            )
        )
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", None))
        self.authorizations = []
        self.requests = []
        self.issued = "oaiapp_test"
        self.claims = {}
        self.token_fields = {}
        self.grant_error = None
        self.extra = {}
        self.callback_fields = {}
        self.scope = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"

        async def send(transport, request):
            self.requests.append(request)
            return await self.serve(request)

        self.enterContext(
            patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", send)
        )

    async def browser(self, url):
        u = urlsplit(url)
        self.assertEqual(
            u.scheme + "://" + u.netloc + u.path,
            "https://auth.openai.com/api/accounts/authorize",
        )
        query = fields(u.query)
        self.authorizations.append(query)
        redirect = query["redirect_uri"]
        self.assertRegex(redirect, r"^http://127\.0\.0\.1:\d+/auth/callback$")
        self.assertEqual(query["code_challenge_method"], "S256")
        self.assertEqual(query["response_type"], "code")
        self.assertEqual(query["resource"], "https://api.openai.com/v1")
        self.assertEqual(set(query["scope"].split()), set(self.scope.split()))
        reply = {"code": "fixture-code", "state": query["state"]}
        if query["client_id"] == "dynamic_agent_client":
            self.assertEqual(query["agent_name_hint"], "Lepus")
            reply["client_id"] = self.issued
        else:
            self.assertEqual(query["client_id"], self.issued)
            self.assertNotIn("agent_name_hint", query)
        doc = await callback(redirect, **(reply | self.callback_fields))
        self.assertNotIn(b"fixture-code", doc)

    def token(self, form):
        query = self.authorizations[-1]
        self.assertEqual(form["client_id"], self.issued)
        self.assertNotIn("client_secret", form)
        self.assertEqual(form["resource"], query["resource"])
        self.assertEqual(form["code"], "fixture-code")
        self.assertEqual(form["redirect_uri"], query["redirect_uri"])
        digest = hashlib.sha256(form["code_verifier"].encode("ascii")).digest()
        self.assertEqual(
            base64.urlsafe_b64encode(digest).decode().rstrip("="),
            query["code_challenge"],
        )
        now = int(time.time())
        claims = {
            "iss": "https://auth.openai.com",
            "aud": self.issued,
            "sub": "fictional-user",
            "email": "person@example.com",
            "iat": now,
            "exp": now + 3600,
            "nonce": query["nonce"],
        } | self.claims
        identity = jwt.encode(
            claims, self.key, algorithm="RS256", headers={"kid": "test"}
        )
        return httpx2.Response(
            200,
            json={
                "access_token": "access-private",
                "id_token": identity,
                "refresh_token": "refresh-private",
                "scope": self.scope,
                "expires_in": 3600,
                "token_type": "Bearer",
            }
            | self.token_fields,
        )

    async def serve(self, request):
        url = str(request.url)
        if url in self.extra:
            return self.extra[url](request)
        if url == "https://auth.openai.com/api/accounts/oauth/token":
            return self.token(fields(request.content.decode("ascii")))
        if url == "https://auth.openai.com/.well-known/jwks.json":
            return httpx2.Response(200, json={"keys": [self.public]})
        raise AssertionError("unexpected HTTP request to " + request.url.host)
