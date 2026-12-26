"""Line-oriented model setup, with no shell or chat history for credentials."""

import getpass
import sys
import warnings

from lepus_agent.commands.personal import WELCOME
from lepus_agent.commands.setup import BASE, KEY, MODEL, ModelSetup
from lepus_agent.config import service_url


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stderr.isatty()


def _line(prompt: str, current: str = "") -> str:
    default = f" [{current}]" if current else ""
    print(prompt + default + " › ", end="", flush=True, file=sys.stderr)
    value = sys.stdin.readline()
    if not value:
        raise EOFError
    return value.strip() or current


def configure(form: ModelSetup) -> bool:
    if not interactive():
        raise ValueError(
            "请在交互式终端运行 lepus setup，或设置三个 LEPUS 模型环境变量"
        )
    if form.error:
        raise ValueError(form.error)
    print(f"✦ Lepus · 模型配置    {form.path}", file=sys.stderr)
    print(
        "使用兼容 Chat Completions 的服务。仅保存到本机，Ctrl+C 取消。", file=sys.stderr
    )
    if form.locked:
        print(
            "沿用环境变量，不写入文件 · " + "、".join(sorted(form.locked)),
            file=sys.stderr,
        )
    if len(form.locked) == 3:
        form.save("", "", "")
        print(WELCOME, file=sys.stderr)
        return True
    try:
        base = form.base
        model = form.model
        while BASE not in form.locked:
            try:
                base = service_url(_line("Base URL（含服务要求的 /v1）", base))
                break
            except ValueError as exc:
                print(exc, file=sys.stderr)
        if MODEL not in form.locked:
            model = _line("Model · 模型 ID", model)
            while not model:
                model = _line("请输入模型 ID")
        key = ""
        if KEY not in form.locked:
            keep = form.has_key and base == form.base
            hint = "（回车保留）" if keep else "（输入隐藏）"
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                while True:
                    key = getpass.getpass(f"API Key{hint} › ").strip()
                    if key or keep:
                        break
        print(f"将使用 {base} · {model}", file=sys.stderr)
        if _line("保存到本机？[Y/n]").casefold() not in {"", "y", "yes", "是"}:
            return False
        form.save(base, model, key)
    except getpass.GetPassWarning:
        raise ValueError("当前终端无法隐藏输入，请改用 lepus-tui") from None
    except EOFError, KeyboardInterrupt:
        print("\n配置已取消", file=sys.stderr)
        return False
    print("配置已保存。可随时用 /setup 修改。\n" + WELCOME, file=sys.stderr)
    return True
