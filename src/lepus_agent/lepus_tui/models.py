"""Transient account screens. Never put the login URL or credentials in a chat widget."""

from pathlib import Path
from typing import ClassVar

from rich.style import Style
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static

from lepus_agent.commands.models import login_title, welcome
from lepus_agent.provider.base import ProviderError
from lepus_agent.provider.subscriptions import Account, Subscription, login_url
from lepus_agent.tools import desktop


def usage_link(url: str) -> Text:
    return Text("管理用量", Style(link=url, underline=True))


class ModelChoices(ModalScreen[int | None]):
    BINDINGS: ClassVar = [("escape", "dismiss", "取消")]

    def __init__(
        self,
        title: str,
        options: list[str],
        selected: int,
        *,
        usage_url: str | None = None,
    ):
        super().__init__()
        self.title_text = title
        self.usage_url = usage_url
        self.options = options
        self.selected = selected

    def compose(self) -> ComposeResult:
        title = Text(self.title_text)
        if self.usage_url:
            title.append("\n").append(usage_link(self.usage_url))
        with Vertical(classes="panel many" if len(self.options) > 4 else "panel"):
            yield Static(title, markup=False, classes="title")
            yield OptionList(*self.options, markup=False)
            yield Static(
                "↑ ↓ 选择  Enter 确认  Esc 返回"
                if len(self.options) > 1
                else "Enter 确认",
                classes="hint",
            )

    def on_mount(self):
        choices = self.query_one(OptionList)
        choices.highlighted = self.selected
        choices.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected):
        self.dismiss(event.option_index)


class SubscriptionLogin(ModalScreen[Account | Exception | None]):
    BINDINGS: ClassVar = [("escape", "dismiss", "取消")]

    def __init__(self, service: Subscription, home: Path, account_id: str | None):
        super().__init__()
        self.home = home
        self.service = service
        self.account_id = account_id
        self.url = ""

    def compose(self):
        with Vertical(classes="panel"):
            yield Static(login_title(self.service), classes="title", markup=False)
            yield Static("正在准备本机登录…", id="login-state", markup=False)
            with VerticalScroll(id="login-page"):
                yield Static("", id="login-url", markup=False)
            with Horizontal(id="login-actions"):
                yield Button("打开浏览器", id="open-login", compact=True)
                yield Button("复制登录链接", id="copy-login", compact=True)
            yield Static("请勿分享链接    Esc 取消", classes="hint")

    def on_mount(self):
        self.run_worker(self._login())

    async def _show(self, url):
        self.url = login_url(url, self.service)
        self.query_one("#login-url", Static).update(url)
        self.query_one("#login-page").display = False
        self.query_one("#login-actions").display = True
        self.query_one("#copy-login", Button).label = "复制登录链接"
        await self._open_browser()

    def _received(self):
        self.url = ""
        self.query_one("#login-page").display = False
        self.query_one("#login-actions").display = False
        self.query_one("#login-url", Static).update("")
        self.query_one("#login-state", Static).update(
            f"已收到浏览器回调，正在验证 {self.service.name} 账户…"
        )

    async def _open_browser(self):
        if not self.url:
            return
        button = self.query_one("#open-login", Button)
        button.disabled = True
        status = self.query_one("#login-state", Static)
        status.update("正在打开浏览器…")
        url = self.url
        opened = await desktop.open_login_page(url)
        if not self.is_mounted or url != self.url:
            return
        self.query_one("#login-page").display = not opened
        status.update(
            f"请在浏览器完成授权，成功后自动切换到 {self.service.name} 套餐。"
            if opened
            else "未能打开浏览器。请重试或复制下方链接，在本机浏览器完成授权。"
        )
        button.disabled = False
        button.label = "重新打开" if opened else "打开浏览器"
        button.focus()

    def on_button_pressed(self, event: Button.Pressed):
        if not self.url:
            return
        if event.button.id == "open-login":
            self.run_worker(self._open_browser())
        elif event.button.id == "copy-login":
            self.app.copy_to_clipboard(self.url)
            event.button.label = "已请求复制"

    async def _login(self):
        try:
            result = await self.service.sign_in(
                self.home, self._show, self.account_id, on_callback=self._received
            )
        except (ProviderError, ValueError, OSError) as exc:
            self.dismiss(exc)
        else:
            self.dismiss(result)


class ModelPrompts:
    def __init__(self, app: App):
        self.app = app

    async def choose(self, title, options, selected=0, *, usage_url=None):
        return await self.app.push_screen_wait(
            ModelChoices(title, options, selected, usage_url=usage_url)
        )

    async def login(self, service, home, account_id):
        result = await self.app.push_screen_wait(
            SubscriptionLogin(service, home, account_id)
        )
        if isinstance(result, Exception):
            raise result
        return result

    async def welcome(self, service):
        await self.choose(welcome(service), ["知道了"], usage_url=service.usage_url)
