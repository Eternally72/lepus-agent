"""Command-line prompts for the shared model selector. No history or echo of credentials."""

import asyncio
import sys

from lepus_agent.commands.models import manage_model, welcome
from lepus_agent.provider.subscriptions import login_url
from lepus_agent.tools.desktop import open_login_page

from .setup import interactive


async def show_login(url: str) -> None:
    opened = await open_login_page(url)
    message = "请在浏览器完成登录，若未打开请访问" if opened else "请在本机浏览器打开"
    print(
        f"{message}\n{url}\n授权成功后自动切换到订阅模型 · Ctrl+C 取消",
        file=sys.stderr,
        flush=True,
    )


class _Prompts:
    async def choose(self, title, options, selected=0, *, usage_url=None):
        print(title, file=sys.stderr)
        if usage_url:
            print("管理用量", usage_url, file=sys.stderr)
        for i, label in enumerate(options, 1):
            print(f"  {i}  {label}", file=sys.stderr)
        while True:
            print(
                f"选择 [{selected + 1}] · q 取消 › ",
                file=sys.stderr,
                end="",
                flush=True,
            )
            answer = sys.stdin.readline()
            if not answer or answer.strip().lower() == "q":
                return None
            value = answer.strip()
            if not value:
                return selected
            if value.isdecimal() and len(value) < 9 and 0 < int(value) <= len(options):
                return int(value) - 1

    async def login(self, service, home, account_id):
        print(f"登录 {service.name} · 使用订阅额度", file=sys.stderr)

        async def show(url):
            await show_login(login_url(url, service))

        def received():
            print(
                f"已收到浏览器回调，正在验证 {service.name} 账户…",
                file=sys.stderr,
                flush=True,
            )

        return await service.sign_in(home, show, account_id, on_callback=received)

    async def welcome(self, service):
        print(welcome(service), file=sys.stderr)


def configure_model(home, request) -> bool:
    if not interactive():
        raise ValueError("请在交互终端管理模型和订阅账户")
    result = asyncio.run(manage_model(home, request, _Prompts()))
    print(result or "已取消模型选择", file=sys.stderr)
    return result is not None
