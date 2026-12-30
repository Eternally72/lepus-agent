"""Open the selected model without mixing API credentials and subscription grants."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from lepus_agent.config import Settings

from .base import ModelProvider
from .selection import Plan, check_request


class _BoundProvider:
    def __init__(self, settings: Settings, plan: Plan, provider: ModelProvider):
        self.settings = settings
        self.plan = plan
        self.provider = provider

    async def complete(self, messages, *, tools=()):
        settings = self.settings
        check_request(
            settings.home,
            self.plan,
            settings.model,
            background=settings.background_request,
        )
        return await self.provider.complete(messages, tools=tools)


@asynccontextmanager
async def model_provider(settings: Settings) -> AsyncIterator[ModelProvider]:
    plan = settings.subscription
    if plan is None:
        from .openai import api_provider

        async with api_provider(settings) as provider:
            yield provider
        return

    # Each adapter receives only its own opaque account ID. Neither the API
    # endpoint nor its secret can override the registered service's destination.
    check_request(
        settings.home, plan, settings.model, background=settings.background_request
    )
    async with plan.provider.connect(
        settings.home,
        plan.account_id,
        settings.model,
        background=settings.background_request,
    ) as provider:
        yield _BoundProvider(settings, plan, provider)
