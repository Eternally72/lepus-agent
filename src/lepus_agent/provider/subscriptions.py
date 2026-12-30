"""Built-in subscription adapters. The terminal never receives a bearer token."""

import re
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .base import ModelProvider


@dataclass(frozen=True)
class Account:
    id: str = field(repr=False)
    label: str
    authorized: bool
    signed_in: bool


@dataclass(frozen=True)
class Model:
    slug: str
    name: str


type ShowLogin = Callable[[str], Awaitable[None]]


class Subscription(Protocol):
    """Only trusted, installed code chooses login and inference destinations."""

    key: str
    name: str
    resource: str
    output_parameter: str
    authorization_endpoint: str
    usage_url: str | None

    def accounts(self, home: Path) -> list[Account]: ...

    async def sign_in(
        self,
        home: Path,
        show: ShowLogin,
        account_id: str | None,
        *,
        on_callback: Callable[[], None],
    ) -> Account: ...

    async def sign_out(self, home: Path, account_id: str) -> bool: ...
    async def models(self, home: Path, account_id: str) -> list[Model]: ...

    def connect(
        self, home: Path, account_id: str, model: str, *, background: bool
    ) -> AbstractAsyncContextManager[ModelProvider]: ...


def _builtins() -> tuple[Subscription, ...]:
    from .chatgpt.subscription import CHATGPT

    return (CHATGPT,)


def providers() -> tuple[Subscription, ...]:
    services = _builtins()
    # A service key is both a persisted identifier and a slash-command argument.
    used = {"api", "background", "login", "new"}
    for service in services:
        if service.key in used or not re.fullmatch("[a-z][a-z0-9-]*", service.key):
            raise ValueError("订阅服务标识无效或与其他服务、命令冲突")
        used.add(service.key)
    return services


def provider(key: str) -> Subscription:
    for item in providers():
        if key == item.key:
            return item
    raise ValueError(
        "找不到这个订阅服务，请用 /login 选择服务，或 /model api 切换到 API"
    )


def login_url(url: str, service: Subscription | None = None) -> str:
    """Check the registered endpoint exactly, including the path, before display or launch."""
    base, _, query = url.partition("?")
    allowed = (service,) if service else providers()
    if not (
        query
        and url.isascii()
        and url.isprintable()
        and " " not in url
        and base.startswith("https://")
        and "#" not in url
        and any(base == item.authorization_endpoint for item in allowed)
    ):
        raise ValueError("登录地址无效")
    return url
