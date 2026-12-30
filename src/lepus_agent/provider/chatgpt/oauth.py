"""Public-client token exchange and verification for ChatGPT plan access."""

import asyncio
import time
from collections.abc import Callable
from pathlib import Path

import httpx2
import jwt

from lepus_agent.provider.base import ProviderError, TransientProviderError

from . import transport
from .accounts import Account, edit
from .callback import ISSUER, ShowLogin, authorize

TOKEN_URL = ISSUER + "/api/accounts/oauth/token"


class InvalidGrant(ProviderError):
    """The refresh grant can no longer be used."""


def _check_status(response):
    if response.is_success:
        return
    if response.status_code in (400, 401, 403):
        try:
            code = response.json().get("error")
            if isinstance(code, dict):
                code = code.get("code")
        except ValueError, AttributeError:
            code = None
        if code in (
            "invalid_grant",
            "invalid_refresh_token",
            "token_expired",
            "refresh_token_expired",
            "refresh_token_invalidated",
            "refresh_token_reused",
        ):
            raise InvalidGrant("ChatGPT 授权已失效，请使用 /login 重新登录")
    raise ProviderError("ChatGPT 授权未完成，请稍后重试或使用 /login 重新登录")


async def _identity(http, token, client_id, nonce):
    header = jwt.get_unverified_header(token)
    kid = header["kid"]
    if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
        raise ValueError
    keys = await http.get(ISSUER + "/.well-known/jwks.json")
    keys.raise_for_status()
    (key,) = [
        k
        for k in keys.json()["keys"]
        if k.get("kid") == kid
        and k.get("kty") == "RSA"
        and k.get("alg", "RS256") == "RS256"
        and k.get("use", "sig") == "sig"
    ]
    public_key = jwt.PyJWK.from_dict(key, algorithm="RS256").key
    # A freshly issued ID token can arrive just before its iat/nbf. Wait
    # locally so expiry stays strict and a rotating grant is exchanged once.
    for delay in (0, 0.5, 1, 2, 4):
        if delay:
            await asyncio.sleep(delay)
        try:
            claims = jwt.decode(
                token,
                public_key,
                algorithms=["RS256"],
                audience=client_id,
                issuer=ISSUER,
                options={"require": ["iss", "sub", "aud", "exp", "iat"]},
            )
            break
        except jwt.ImmatureSignatureError:
            continue
    else:
        raise ProviderError(
            "ChatGPT 登录凭据尚未生效，请核对系统时间后使用 /login 重新登录"
        )
    if (nonce and claims.get("nonce") != nonce) or claims.get(
        "azp", client_id
    ) != client_id:
        raise ValueError
    if not claims["sub"] or (
        isinstance(claims["aud"], list)
        and len(claims["aud"]) > 1
        and "azp" not in claims
    ):
        raise ValueError
    return claims


async def exchange(form: dict, previous: Account | None, nonce: str | None) -> Account:
    client_id = form["client_id"]
    try:
        async with transport.client(ISSUER) as http:
            response = await http.post(TOKEN_URL, data=form)
            _check_status(response)
            received_at = time.time()
            body = response.json()
            refresh = nonce is None and previous is not None
            if refresh and "id_token" not in body:
                claims = {"sub": previous.subject, "email": previous.email}
                identity = previous.id_token
            else:
                identity = body["id_token"]
                claims = await _identity(http, identity, client_id, nonce)
            if previous and previous.subject != claims["sub"]:
                raise ProviderError(
                    "登录身份与所选 ChatGPT 账户不符，请使用 /login new 添加账户"
                )
            if (
                body.get("token_type", "Bearer").lower() != "bearer"
                or not body["access_token"]
                or type(body["expires_in"]) != int
                or body["expires_in"] <= 0
            ):
                raise ValueError
            return Account(
                client_id,
                claims["sub"],
                claims.get("email", ""),
                body.get("scope", previous.scopes if refresh else ""),
                received_at + body["expires_in"],
                body["access_token"],
                body.get("refresh_token", previous.refresh_token if refresh else ""),
                identity,
            )
    except httpx2.HTTPError:
        raise TransientProviderError(
            "无法连接 ChatGPT 授权服务，请检查网络和终端 HTTPS 代理后使用 /login 重试"
        ) from None
    except (
        jwt.PyJWTError,
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        OverflowError,
    ):
        raise ProviderError("ChatGPT 登录身份校验失败，请重新登录") from None


async def sign_in(
    home: Path,
    show: ShowLogin,
    client_id: str | None = None,
    *,
    on_callback: Callable[[], None] | None = None,
) -> Account:
    with edit(home) as profile:
        previous = profile.find(client_id) if client_id else None
    nonce, form = await authorize(
        show,
        profile.host_id,
        client_id,
        consent=bool(previous and previous.access_token and not previous.authorized),
    )
    for attempt in range(2):
        if on_callback:
            on_callback()
        try:
            account = await exchange(form, previous, nonce)
            break
        except InvalidGrant:
            if attempt:
                raise
            # A stale authorization code cannot be replayed. Restart once with
            # the issued client and a fresh one-time challenge.
            nonce, form = await authorize(show, profile.host_id, form["client_id"])
    with edit(home) as current:
        saved = next(
            (a for a in current.accounts if a.client_id == account.client_id), None
        )
        if current.host_id != profile.host_id or saved != previous:
            raise ProviderError("ChatGPT 账户已变更，请重新选择账户")
        if saved:
            current.update_grant(account)
        else:
            current.accounts.append(account)
    return account
