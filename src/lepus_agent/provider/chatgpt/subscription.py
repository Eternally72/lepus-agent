"""Map ChatGPT registrations to the provider-neutral account and model interface."""

from pathlib import Path

from ..selection import Plan, Preferences
from ..subscriptions import Account
from . import accounts, catalog, oauth, session
from .callback import AUTHORIZE, RESOURCE
from .errors import USAGE_URL
from .responses import plan_provider


def _account(value: accounts.Account) -> Account:
    name, _, host = value.email.partition("@")
    hint = f"{name[:1]}***@{host}" if host else ""
    return Account(value.client_id, hint, value.authorized, bool(value.access_token))


class ChatGPTSubscription:
    key = "chatgpt"
    name = "ChatGPT"
    resource = RESOURCE
    output_parameter = "responses"
    authorization_endpoint = AUTHORIZE
    usage_url = USAGE_URL

    def accounts(self, home: Path) -> list[Account]:
        return [_account(a) for a in accounts.load(home).accounts]

    async def sign_in(self, home, show, account_id, *, on_callback):
        account = await oauth.sign_in(home, show, account_id, on_callback=on_callback)
        return _account(account)

    sign_out = staticmethod(session.sign_out)
    models = staticmethod(catalog.models)
    connect = staticmethod(plan_provider)


CHATGPT = ChatGPTSubscription()


def legacy_preferences(home: Path) -> Preferences:
    profile = accounts.load(home)
    old = profile.active
    active = (
        Plan(CHATGPT.key, old.client_id, old.model, old.background) if old else None
    )
    return Preferences(active, [CHATGPT.key] if profile.welcomed else [])
