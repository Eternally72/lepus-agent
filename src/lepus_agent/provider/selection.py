"""One active subscription for all terminals, independent of provider credentials."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from lepus_agent.storage import private_json
from lepus_agent.storage.locks import exclusive_lock

from . import subscriptions
from .base import ProviderError
from .subscriptions import Account, Subscription

FILENAME = ".env.subscription.json"


@dataclass(frozen=True)
class Plan:
    service: str
    account_id: str = field(repr=False)
    # A signed-out account stays selected so a request cannot silently bill an API key.
    model: str | None = None
    background: str = "off"

    def __post_init__(self):
        values = [self.service, self.account_id, self.background]
        if self.model is not None:
            values.append(self.model)
        elif self.background != "off":
            raise ValueError("未选择对话模型，不能启用后台模型")
        if not all(
            isinstance(v, str) and v.strip() and v.isprintable() for v in values
        ):
            raise ValueError("订阅模型选择无效")

    @property
    def provider(self) -> Subscription:
        return subscriptions.provider(self.service)

    def matches(self, service: Subscription, account_id: str) -> bool:
        return (self.service, self.account_id) == (service.key, account_id)

    def account(self, home: Path) -> Account:
        for account in self.provider.accounts(home):
            if account.id == self.account_id:
                return account
        raise ValueError("找不到已选择的订阅账户，请使用 /login 或 /model api")

    def require_authorized(self, home: Path) -> None:
        if not self.account(home).authorized:
            raise ValueError(
                f"{self.provider.name} 未登录或未授权，请使用 /login 或 /model api"
            )

    def model_for(self, *, background: bool) -> str | None:
        if not background or self.background == "same":
            return self.model
        return None if self.background == "off" else self.background


@dataclass
class Preferences:
    active: Plan | None = None
    welcomed: list[str] = field(default_factory=list)

    def switch(self, expected: Plan | None, plan: Plan | None) -> None:
        if self.active != expected:
            raise ValueError("另一终端已切换账户或模型，请用 /model 重新选择")
        self.active = plan


def load(home: Path) -> Preferences:
    data = private_json.read(home / FILENAME, "订阅设置文件")
    if data is None:
        # A pre-registry installation kept this choice alongside the OAuth registration.
        from .chatgpt.subscription import legacy_preferences

        return legacy_preferences(home)
    try:
        active = data["active"]
        welcomed = data["welcomed"]
        if not isinstance(welcomed, list) or not all(
            isinstance(k, str) for k in welcomed
        ):
            raise ValueError
        return Preferences(Plan(**active) if active is not None else None, welcomed)
    except ValueError, TypeError, KeyError:
        raise ValueError("订阅设置文件无效，请检查本地资料目录") from None


@contextmanager
def edit(home: Path):
    with exclusive_lock(home, "subscription", busy="其他终端正在切换订阅，请稍后重试"):
        prefs = load(home)
        before = asdict(prefs)
        yield prefs
        if (after := asdict(prefs)) != before:
            private_json.write(home / FILENAME, after)


def select_model(
    home: Path,
    service: Subscription,
    account_id: str,
    model: str,
    *,
    expected: Plan | None,
) -> None:
    background = (
        expected.background
        if expected and expected.matches(service, account_id)
        else "off"
    )
    _apply(home, Plan(service.key, account_id, model, background), expected)


def set_background(home: Path, current: Plan, mode: str) -> Plan:
    changed = replace(current, background=mode)
    _apply(home, changed, current)
    return changed


def _apply(home: Path, plan: Plan, expected: Plan | None) -> None:
    with edit(home) as current:
        current.switch(expected, plan)
        plan.require_authorized(home)


def select_api(home: Path, *, expected: Plan | None) -> None:
    with edit(home) as prefs:
        prefs.switch(expected, None)


def suspend(home: Path, service: Subscription, account_id: str) -> None:
    """Never restore an old background grant when signing in again."""
    active = load(home).active
    if active and active.matches(service, account_id) and active.model is not None:
        with edit(home) as prefs:
            if prefs.active and prefs.active.matches(service, account_id):
                prefs.active = replace(prefs.active, model=None, background="off")


def check_request(home: Path, plan: Plan, model: str, *, background: bool) -> None:
    """Recheck the requested role even when the client outlives a terminal switch."""
    try:
        current = load(home).active
        if not current or not current.matches(plan.provider, plan.account_id):
            raise ProviderError("当前订阅或账户已切换，请通过 /model 确认后再试")
        if not current.account(home).authorized:
            raise ProviderError("订阅授权已失效，请使用 /login 重新登录")
        if current.model_for(background=background) != model:
            raise ProviderError("模型已切换或停用，请通过 /model 确认后再试")
    except OSError, ValueError:
        raise ProviderError("无法确认当前订阅，请检查 /model 或重新 /login") from None
