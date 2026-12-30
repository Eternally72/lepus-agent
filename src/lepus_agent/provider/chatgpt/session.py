"""Keep each renewable grant together, including across multiple CLI processes."""

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import httpx2

from lepus_agent.provider.base import ProviderError
from lepus_agent.storage.locks import try_exclusive_lock

from . import transport
from .accounts import Account, load, save
from .callback import ISSUER, RESOURCE
from .oauth import InvalidGrant, exchange


@asynccontextmanager
async def _locked(home: Path):
    until = time.monotonic() + 30
    while True:
        with try_exclusive_lock(home, "chatgpt") as acquired:
            if acquired:
                yield load(home)
                return
        if time.monotonic() >= until:
            raise ProviderError("ChatGPT 账户正由其他终端更新，请稍后重试")
        await asyncio.sleep(0.05)


def _require_access(account: Account) -> None:
    if not account.access_token:
        raise ProviderError("请使用 /login 登录 ChatGPT，或用 /model api 切换到 API")
    if not account.authorized:
        raise ProviderError(
            "未启用 ChatGPT 套餐用量，请使用 /login 重新授权或 /setup 配置 API"
        )


async def access_token(
    home: Path, client_id: str, *, model: str | None = None, background: bool = False
) -> str:
    async with _locked(home) as profile:
        account = profile.find(client_id)
        _require_access(account)
        # Browsing a new account's catalog is allowed before activating it.
        # A long-running inference client, however, must honor later switches.
        if model is not None:
            active = profile.active
            if not active or active.client_id != client_id:
                raise ProviderError("当前账户已切换，请通过 /model 确认后再试")
            expected = active.model
            if background and active.background != "same":
                expected = None if active.background == "off" else active.background
            if model != expected:
                raise ProviderError("模型已切换或停用，请通过 /model 确认后再试")
        if account.expires_at > time.time() + 60:
            return account.access_token
        if not account.refresh_token:
            raise ProviderError("ChatGPT 授权已过期，请使用 /login 重新登录")
        try:
            updated = await exchange(
                {
                    "client_id": client_id,
                    "resource": RESOURCE,
                    "grant_type": "refresh_token",
                    "refresh_token": account.refresh_token,
                },
                account,
                None,
            )
        except InvalidGrant:
            profile.update_grant(_cleared(account))
            save(home, profile)
            raise
        profile.update_grant(updated)
        save(home, profile)
        _require_access(updated)
        return updated.access_token


def _cleared(account: Account) -> Account:
    return replace(
        account, access_token="", refresh_token="", id_token="", scopes="", expires_at=0
    )


async def sign_out(home: Path, client_id: str) -> bool:
    """Remove local tokens even if the remote revocation can't be confirmed."""
    async with _locked(home) as profile:
        account = profile.find(client_id)
        if not account.access_token:
            return True
        try:
            if not account.refresh_token:
                return False
            form = {
                "token": account.refresh_token,
                "token_type_hint": "refresh_token",
                "client_id": client_id,
            }
            async with transport.client(ISSUER, timeout=5) as http:
                for delay in (0, 0.4):
                    if delay:
                        await asyncio.sleep(delay)
                    try:
                        response = await http.post(
                            ISSUER + "/api/accounts/oauth/revoke", data=form
                        )
                    except httpx2.HTTPError:
                        continue
                    if response.status_code < 500:
                        return response.status_code == 200
                return False
        except ProviderError:
            return False
        finally:
            profile.update_grant(_cleared(account))
            save(home, profile)
