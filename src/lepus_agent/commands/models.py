"""Subscription and API selection shared by both terminal interfaces."""

from pathlib import Path
from typing import Protocol

from lepus_agent.config import Settings, config_file, profile_home
from lepus_agent.provider import selection, subscriptions
from lepus_agent.provider.base import ProviderError
from lepus_agent.provider.selection import Plan
from lepus_agent.provider.subscriptions import Account, Subscription

from .personal import prepare_home
from .registry import Request


class ModelUI(Protocol):
    async def choose(
        self,
        title: str,
        options: list[str],
        selected: int = 0,
        *,
        usage_url: str | None = None,
    ) -> int | None: ...
    async def login(
        self, service: Subscription, home: Path, account_id: str | None
    ) -> Account | None: ...
    async def welcome(self, service: Subscription) -> None: ...


def login_title(service: Subscription) -> str:
    return f"Continue with {service.name}"


def setup_title() -> str:
    options = subscriptions.providers()
    return login_title(options[0]) if len(options) == 1 else "登录订阅账户 · 选择服务商"


def usage(service: Subscription) -> str:
    link = f" · 管理用量 {service.usage_url}" if service.usage_url else ""
    return f"{service.name} 套餐{link}"


def welcome(service: Subscription) -> str:
    return (
        f"已启用 {service.name} 套餐。符合条件的请求会使用套餐额度或点数。\n"
        f"用 /model {service.key} 更换模型，/model api 切回 API。后台模型默认关闭。"
    )


def _label(
    service: Subscription,
    accounts: list[Account],
    account: Account,
    active: Plan | None,
) -> str:
    label = f"{service.name} #{accounts.index(account) + 1}"
    if account.label:
        label += " · " + account.label
    if not account.authorized:
        label += " · 未授权" if account.signed_in else " · 已退出"
    if active and active.matches(service, account.id):
        label += " · 当前"
    return label


def _account(accounts: list[Account], number: str) -> Account:
    if number.isdecimal() and len(number) < 9 and 0 < int(number) <= len(accounts):
        return accounts[int(number) - 1]
    raise ValueError("账户编号无效，使用 /login 登录或 /login new 添加账户")


async def _service(
    ui: ModelUI, active: Plan | None, *, logout: bool = False
) -> Subscription | None:
    if logout and active:
        return active.provider
    options = subscriptions.providers()
    if len(options) == 1:
        return options[0]
    selected = next(
        (i for i, s in enumerate(options) if active and active.service == s.key), 0
    )
    index = await ui.choose(
        "选择要退出的订阅服务" if logout else "选择订阅服务",
        [s.name if logout else login_title(s) for s in options],
        selected,
    )
    return options[index] if index is not None else None


async def _login(
    home: Path,
    ui: ModelUI,
    service: Subscription,
    argument: str,
    active: Plan | None,
    *,
    choose_account: bool = False,
) -> str | None:
    accounts = service.accounts(home)
    account = None
    if argument and argument != "new":
        account = _account(accounts, argument)
    elif not argument and len(accounts) == 1 and not choose_account:
        account = accounts[0]
    elif not argument and accounts:
        choices = [_label(service, accounts, a, active) for a in accounts]
        current = next(
            (
                i
                for i, a in enumerate(accounts)
                if active and active.matches(service, a.id)
            ),
            0,
        )
        index = await ui.choose(
            login_title(service), choices + ["添加账户或工作区"], current
        )
        if index is None:
            return None
        if index < len(accounts):
            account = accounts[index]
    if (
        account
        and not account.authorized
        and active
        and active.matches(service, account.id)
    ):
        selection.suspend(home, service, account.id)
        active = selection.load(home).active
    result = await ui.login(service, home, account.id if account else None)
    if result is None:
        return None
    if not result.authorized:
        raise ValueError(
            f"已登录，但未授权使用 {service.name} 套餐。请用 /login 重新授权或 /setup 配置 API。"
        )
    return await _choose_model(home, ui, service, result, active, automatic=True)


async def _choose_model(
    home: Path,
    ui: ModelUI,
    service: Subscription,
    account: Account,
    active: Plan | None,
    *,
    automatic: bool = False,
) -> str | None:
    plan = Plan(service.key, account.id)
    try:
        choices = await service.models(home, account.id)
        if not choices:
            raise ProviderError("此账户当前没有可选的模型")
    except ProviderError as exc:
        if not automatic or not plan.account(home).authorized:
            raise
        raise ProviderError(
            f"{service.name} 已登录，尚未切换模型。{exc}\n用 /model {service.key} 重试。"
        ) from None
    current = active if active and active.matches(service, account.id) else None
    selected = next(
        (i for i, m in enumerate(choices) if current and m.slug == current.model), 0
    )
    if not automatic:
        selected = await ui.choose(
            _label(service, service.accounts(home), account, active)
            + f" · 选择模型\n确认后使用 {service.name} 套餐或点数",
            [m.name if m.name == m.slug else f"{m.name} · {m.slug}" for m in choices],
            selected,
        )
        if selected is None:
            return None
    if home != profile_home():
        raise ValueError("资料目录已变更，请重新打开终端")
    prepare_home(home)
    model = choices[selected]
    selection.select_model(home, service, account.id, model.slug, expected=active)
    if service.key not in selection.load(home).welcomed:
        await ui.welcome(service)
        with selection.edit(home) as updated:
            if service.key not in updated.welcomed:
                updated.welcomed.append(service.key)
    return (
        f"已切换到 {service.name} · {model.name}    /model 更换模型\n{usage(service)}"
    )


async def _models(
    home: Path, ui: ModelUI, service: Subscription, active: Plan | None
) -> str | None:
    accounts = service.accounts(home)
    saved = [a for a in accounts if a.authorized]
    if not saved:
        return await _login(home, ui, service, "", active)
    index = next(
        (i for i, a in enumerate(saved) if active and active.matches(service, a.id)),
        None,
    )
    if index is None and len(saved) > 1:
        index = await ui.choose(
            f"选择 {service.name} 账户",
            [_label(service, accounts, a, active) for a in saved],
        )
        if index is None:
            return None
    return await _choose_model(home, ui, service, saved[index or 0], active)


async def _logout(
    home: Path, ui: ModelUI, service: Subscription, argument: str, active: Plan | None
) -> str | None:
    accounts = service.accounts(home)
    if argument:
        account = _account(accounts, argument)
    elif active and active.service == service.key:
        account = active.account(home)
    else:
        signed = [a for a in accounts if a.signed_in]
        if not signed:
            return f"当前没有已登录的 {service.name} 账户"
        i = await ui.choose(
            f"退出 {service.name}",
            [_label(service, accounts, a, active) for a in signed],
        )
        if i is None:
            return None
        account = signed[i]
    selection.suspend(home, service, account.id)
    confirmed = await service.sign_out(home, account.id)
    message = f"已在本机退出 {service.name}"
    if not confirmed:
        message += f"。未能确认远端撤销，请到 {service.name} 设置中断开应用连接"
    if active and active.matches(service, account.id):
        message += "。使用 /login 重新登录或 /model api 切换到 API"
    return message


def _background_name(active: Plan) -> str:
    return {"off": "已关闭", "same": "跟随对话"}.get(
        active.background, active.background
    )


async def _background(
    home: Path, ui: ModelUI, active: Plan | None, mode: str
) -> str | None:
    if not active or not active.model:
        raise ValueError("请先通过 /login 登录并选择订阅模型")
    active.require_authorized(home)
    if mode not in ("", "off", "same"):
        raise ValueError("使用 /model background 选择模型，或追加 off、same")
    if not mode:
        options = {"off": "关闭后台模型", "same": "跟随对话模型 · " + active.model}
        for model in await active.provider.models(home, active.account_id):
            options.setdefault(model.slug, f"{model.name} · {model.slug}")
        selected = next(
            (i for i, key in enumerate(options) if key == active.background), 0
        )
        index = await ui.choose(
            "后台模型 · "
            + _background_name(active)
            + "\n启用后，自动记忆整理、技能观察和定时任务会使用该账户的套餐额度。",
            list(options.values()),
            selected,
        )
        if index is None:
            return None
        mode = list(options)[index]
    changed = selection.set_background(home, active, mode)
    return f"{active.provider.name} 后台模型 · {_background_name(changed)}"


async def _menu(home: Path, ui: ModelUI, active: Plan | None) -> str | None:
    title = "当前订阅不可用，请重新登录或选择其他服务" if active else "模型设置"
    options = {}
    usage_url = None
    if not active:
        try:
            api_model = Settings.load(config_file(), terminal=True).model
        except OSError, ValueError:
            pass
        else:
            title = f"当前使用 API · {api_model}"
    registered = False
    others = {}
    for service in subscriptions.providers():
        try:
            accounts = service.accounts(home)
        except OSError, ValueError:
            # Keep working providers accessible. Explicit use surfaces the error.
            continue
        registered |= bool(accounts)
        account = next(
            (a for a in accounts if active and active.matches(service, a.id)), None
        )
        if active and account:
            title = _label(service, accounts, account, active)
            if account.authorized:
                options[service.key] = f"选择 {service.name} 模型"
                if active.model:
                    title += f" · {active.model}"
                    usage_url = service.usage_url
                    options["background"] = "后台模型 · " + _background_name(active)
                continue
        if any(a.authorized for a in accounts):
            others[service.key] = f"切换到 {service.name} · 选择模型"
    options.update(others)
    options["login"] = "登录或切换订阅账户" if registered else setup_title()
    options["api"] = "使用已配置的 API Key"
    index = await ui.choose(title, list(options.values()), usage_url=usage_url)
    return list(options)[index] if index is not None else None


async def manage_model(home: Path, request: Request, ui: ModelUI) -> str | None:
    if home != profile_home():
        raise ValueError("资料目录已变更，请重新打开终端")
    active = selection.load(home).active
    arg = request.argument
    if request.name in ("/login", "/logout"):
        logout = request.name == "/logout"
        first, *rest = arg.split(maxsplit=1) or [""]
        if first and first != "new" and not first.isdecimal():
            service = subscriptions.provider(first)
            arg = rest[0] if rest else ""
        else:
            service = await _service(ui, active, logout=logout)
        if service is None:
            return None
        action = _logout if logout else _login
        return await action(home, ui, service, arg, active)
    if not arg:
        arg = await _menu(home, ui, active)
        if arg is None:
            return None
    if arg.split()[:1] == ["background"]:
        return await _background(
            home, ui, active, arg.removeprefix("background").strip()
        )
    if arg == "api":
        settings = Settings.load(config_file(), terminal=True)
        selection.select_api(home, expected=active)
        return f"已切换到 API · {settings.model}，由对应服务计费"
    if arg == "login":
        service = await _service(ui, active)
        if service is None:
            return None
        return await _login(home, ui, service, "", active, choose_account=True)
    return await _models(home, ui, subscriptions.provider(arg), active)
