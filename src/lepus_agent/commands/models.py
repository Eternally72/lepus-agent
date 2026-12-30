"""Local model selection shared by the line terminal and the full-screen UI."""

from dataclasses import replace
from pathlib import Path
from typing import Protocol

from lepus_agent.config import Settings, config_file, profile_home
from lepus_agent.provider.chatgpt.accounts import (
    Account,
    Profile,
    Selection,
    edit,
    load,
)
from lepus_agent.provider.chatgpt.catalog import models, select_api, select_model
from lepus_agent.provider.chatgpt.errors import USAGE_URL

from .personal import prepare_home
from .registry import Request

CONTINUE = "Continue with ChatGPT"
USAGE = f"ChatGPT 套餐 · 管理用量 {USAGE_URL}"
WELCOME = (
    "已启用 ChatGPT 套餐。符合条件的请求会使用套餐额度或点数。\n"
    "后台模型默认关闭。用 /model background 设置，或 /consolidate 手动整理记忆。\n"
    + USAGE
)


class ModelUI(Protocol):
    async def choose(
        self, title: str, options: list[str], selected: int = 0
    ) -> int | None: ...
    async def login(self, home: Path, client_id: str | None) -> Account | None: ...
    async def welcome(self) -> None: ...


def _label(profile: Profile, account: Account) -> str:
    index = profile.accounts.index(account) + 1
    name, _, host = account.email.partition("@")
    email = f" · {name[:1]}***@{host}" if host else ""
    status = (
        ""
        if account.authorized
        else " · 未授权"
        if account.access_token
        else " · 已退出"
    )
    current = (
        " · 当前"
        if profile.active and profile.active.client_id == account.client_id
        else ""
    )
    return f"ChatGPT #{index}{email}{status}{current}"


def _account(profile: Profile, number: str) -> Account:
    if (
        number.isdecimal()
        and len(number) < 9
        and 0 < int(number) <= len(profile.accounts)
    ):
        return profile.accounts[int(number) - 1]
    raise ValueError("账户编号无效，使用 /login 查看账户或 /login new 添加")


async def _login(home: Path, ui: ModelUI, argument: str):
    profile = load(home)
    client_id = None
    if argument and argument != "new":
        client_id = _account(profile, argument).client_id
    elif not argument and profile.accounts:
        choices = [_label(profile, a) for a in profile.accounts]
        current = (
            profile.accounts.index(profile.find(profile.active.client_id))
            if profile.active
            else 0
        )
        index = await ui.choose(CONTINUE, choices + ["添加账户或工作区"], current)
        if index is None:
            return None
        if index < len(profile.accounts):
            client_id = profile.accounts[index].client_id
    account = await ui.login(home, client_id)
    if account is None:
        return None
    if not account.authorized:
        raise ValueError(
            "已登录，但未授权使用 ChatGPT 套餐。请用 /login 重新授权或 /setup 配置 API。"
        )
    return await _choose_model(home, ui, account)


async def _choose_model(home: Path, ui: ModelUI, account: Account) -> str | None:
    profile = load(home)
    choices = await models(home, account.client_id)
    active = profile.active
    current = active.model if active and active.client_id == account.client_id else None
    selected = next((i for i, m in enumerate(choices) if m.slug == current), 0)
    index = await ui.choose(
        _label(profile, account) + " · 选择模型\n确认后使用 ChatGPT 套餐或点数",
        [m.name if m.name == m.slug else f"{m.name} · {m.slug}" for m in choices],
        selected,
    )
    if index is None:
        return None
    if home != profile_home():
        raise ValueError("资料目录已变更，请重新打开终端")
    prepare_home(home)
    select_model(home, account.client_id, choices[index])
    if not profile.welcomed:
        await ui.welcome()
        with edit(home) as updated:
            updated.welcomed = True
    return f"已选择 {choices[index].name} · {USAGE}"


async def _logout(home: Path, ui: ModelUI, argument: str) -> str | None:
    from lepus_agent.provider.chatgpt.session import sign_out

    profile = load(home)
    if argument:
        account = _account(profile, argument)
    elif profile.active:
        account = profile.find(profile.active.client_id)
    else:
        signed = [a for a in profile.accounts if a.access_token]
        if not signed:
            return "当前没有已登录的 ChatGPT 账户"
        i = await ui.choose("退出 ChatGPT", [_label(profile, a) for a in signed])
        if i is None:
            return None
        account = signed[i]
    confirmed = await sign_out(home, account.client_id)
    message = "已在本机退出 ChatGPT"
    if not confirmed:
        message += "。未能确认远端撤销，请到 ChatGPT 设置中断开应用连接"
    if profile.active and profile.active.client_id == account.client_id:
        message += "。使用 /login 重新登录或 /model api 切换到 API"
    return message


def _background_name(active: Selection) -> str:
    return {"off": "已关闭", "same": "跟随对话"}.get(
        active.background, active.background
    )


async def _background(
    home: Path, ui: ModelUI, profile: Profile, mode: str
) -> str | None:
    active = profile.active
    if not active or not profile.using_plan:
        raise ValueError("请先通过 /login 登录并选择一个 ChatGPT 模型")
    if mode not in ("", "off", "same"):
        raise ValueError("使用 /model background 选择模型，或追加 off、same")
    if not mode:
        options = {"off": "关闭后台模型", "same": "跟随对话模型 · " + active.model}
        for model in await models(home, active.client_id):
            options[model.slug] = f"{model.name} · {model.slug}"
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
    with edit(home) as current:
        if current.active != active or not current.find(active.client_id).authorized:
            raise ValueError("账户已变更，请重新选择后台模型")
        current.active = replace(active, background=mode)
    return "ChatGPT 后台模型 · " + _background_name(current.active)


async def manage_model(home: Path, request: Request, ui: ModelUI) -> str | None:
    if home != profile_home():
        raise ValueError("资料目录已变更，请重新打开终端")
    arg = request.argument
    if request.name == "/login":
        return await _login(home, ui, arg)
    if request.name == "/logout":
        return await _logout(home, ui, arg)
    profile = load(home)
    active = profile.active
    if not arg:
        title = "模型设置"
        options = {}
        if active:
            account = profile.find(active.client_id)
            title = _label(profile, account)
            if account.authorized:
                options["chatgpt"] = "选择 ChatGPT 模型"
            if profile.using_plan:
                title += f" · {active.model}\n{USAGE}"
                options["background"] = "后台模型 · " + _background_name(active)
        options["login"] = "登录或切换 ChatGPT 账户" if profile.accounts else CONTINUE
        options["api"] = "使用已配置的 API Key"
        selection = await ui.choose(title, list(options.values()))
        if selection is None:
            return None
        arg = list(options)[selection]
    if arg.split()[:1] == ["background"]:
        return await _background(
            home, ui, profile, arg.removeprefix("background").strip()
        )
    if arg == "api":
        settings = Settings.load(config_file(), terminal=True)
        select_api(home)
        return f"已切换到 API · {settings.model}，由对应服务计费"
    if arg == "chatgpt" and active:
        account = profile.find(active.client_id)
        if account.authorized:
            return await _choose_model(home, ui, account)
    if arg in ("chatgpt", "login"):
        return await _login(home, ui, "")
    raise ValueError("用法 /model [api|chatgpt|background]")
