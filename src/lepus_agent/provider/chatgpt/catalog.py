"""Discover account models and persist the selected conversation provider."""

from pathlib import Path

import httpx2

from lepus_agent.provider.base import ProviderError, TransientProviderError

from .. import selection
from ..subscriptions import Model
from . import transport
from .callback import RESOURCE
from .errors import plan_error
from .session import access_token


async def models(home: Path, client_id: str) -> list[Model]:
    token = await access_token(home, client_id)
    async with transport.client(RESOURCE) as http:
        try:
            response = await http.get(
                RESOURCE + "/models", headers={"Authorization": f"Bearer {token}"}
            )
        except httpx2.HTTPError:
            raise TransientProviderError("无法连接 ChatGPT 获取模型列表") from None
    if not response.is_success:
        try:
            code = response.json()["error"]["code"]
        except KeyError, TypeError, ValueError:
            code = None
        raise plan_error(code, response.status_code)
    try:
        visible = {}
        for item in response.json()["models"]:
            if item.get("visibility") != "list":
                continue
            slug = item["slug"]
            name = item.get("display_name") or slug
            if (
                slug
                and slug.isprintable()
                and not any(c.isspace() for c in slug)
                and name.isprintable()
            ):
                visible.setdefault(slug, Model(slug, name))
    except ValueError, KeyError, AttributeError, TypeError:
        raise ProviderError("ChatGPT 模型列表格式无效") from None
    if not visible:
        raise ProviderError("此账户当前没有可选的 ChatGPT 模型")
    return list(visible.values())


def select_model(home: Path, client_id: str, model: Model) -> None:
    from .subscription import CHATGPT

    current = selection.load(home).active
    selection.select_model(home, CHATGPT, client_id, model.slug, expected=current)


def select_api(home: Path) -> None:
    selection.select_api(home, expected=selection.load(home).active)
