"""Approved Windows launches. Model tools cannot supply shell commands or paths."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from threading import Thread

from .base import Tool, ToolDefinition, ToolExecutionError
from .web import link_url

APPS = {
    "browser": "默认浏览器",
    "explorer": "文件资源管理器",
    "notepad": "记事本",
    "calculator": "计算器",
    "settings": "Windows 设置",
    "vscode": "VS Code",
}
START_PAGE = "https://duckduckgo.com/"


def available() -> bool:
    return sys.platform == "win32" or (
        sys.platform == "linux" and bool(os.getenv("WSL_INTEROP"))
    )


def _windows() -> Path:
    if not available():
        raise ValueError("需要 Windows 或启用 Windows 互操作的 WSL")
    return (
        Path(os.environ["SystemRoot"])
        if sys.platform == "win32"
        else Path("/mnt/c/Windows")
    )


def _vscode(windows: Path) -> Path:
    # Never run a 'code' script from the current project or a shell alias.
    folders = [windows.parent / "Program Files/Microsoft VS Code"]
    if sys.platform == "win32":
        if local := os.getenv("LOCALAPPDATA"):
            folders.append(Path(local) / "Programs/Microsoft VS Code")
    else:
        for entry in os.get_exec_path():
            folder = Path(entry)
            if folder.full_match(
                "/mnt/c/Users/*/AppData/Local/Programs/Microsoft VS Code/bin"
            ):
                folders.append(folder.parent)
    for folder in folders:
        exe = folder / "Code.exe"
        if exe.is_file() and not exe.is_symlink():
            return exe
    raise ValueError("未找到 Windows 版 VS Code，请检查标准安装目录和 Windows PATH")


def _launch(program: Path, *arguments: str) -> None:
    # Avoid inheriting the CLI's model credentials, terminal and project directory.
    keep = (
        {"WSL_INTEROP", "WSL_DISTRO_NAME"}
        if sys.platform != "win32"
        else {
            "SystemRoot",
            "WINDIR",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "TEMP",
            "TMP",
            "ProgramData",
            "ProgramFiles",
            "HOMEDRIVE",
            "HOMEPATH",
            "USERNAME",
        }
    )
    try:
        child = subprocess.Popen(
            [str(program), *arguments],
            cwd=program.parent,
            env={k: os.environ[k] for k in keep if k in os.environ},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=sys.platform != "win32",
        )
    except OSError:
        raise ToolExecutionError(
            "无法启动应用，请检查 Windows 安装和 WSL 互操作设置"
        ) from None
    # A GUI process may live longer than this turn. Reap it without waiting for its window.
    Thread(target=child.wait, daemon=True).start()


def _wsl_login(url: str) -> bool:
    # Explorer can silently drop long OAuth URLs. Launch the registered
    # protocol handler and pass the URL as data, never PowerShell source.
    program = _windows() / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run(
            [
                str(program),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                '$ErrorActionPreference = "Stop"; Start-Process -FilePath ([Console]::In.ReadToEnd())',
            ],
            check=False,
            input=url.encode("ascii"),
            cwd=program.parent,
            env={
                k: os.environ[k]
                for k in ("WSL_INTEROP", "WSL_DISTRO_NAME")
                if k in os.environ
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=7,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


async def open_login_page(url: str) -> bool:
    """User-initiated login, separate from tools available to the model."""
    if (
        not url.startswith("https://auth.openai.com/api/accounts/authorize?")
        or not url.isascii()
        or not url.isprintable()
        or " " in url
    ):
        raise ValueError("登录地址无效")
    return await asyncio.to_thread(_open_browser, url)


def _open_browser(url: str) -> bool:
    if sys.platform == "win32":
        try:
            os.startfile(url)
            return True
        except OSError:
            return False
    if available():
        return _wsl_login(url)
    program = "/usr/bin/open" if sys.platform == "darwin" else "/usr/bin/xdg-open"
    keep = {
        "HOME",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "XAUTHORITY",
        "DBUS_SESSION_BUS_ADDRESS",
        "LANG",
    }
    try:
        child = subprocess.Popen(
            [program, url],
            cwd="/",
            env={
                "PATH": os.defpath,
                **{k: v for k, v in os.environ.items() if k in keep},
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    Thread(target=child.wait, daemon=True).start()
    return True


def _open_app(app: str) -> str:
    if not isinstance(app, str) or app not in APPS:
        raise ValueError("只能打开列表中的应用：" + "、".join(APPS))
    windows = _windows()
    explorer = windows / "explorer.exe"
    match app:
        case "notepad":
            _launch(windows / "System32/notepad.exe")
        case "calculator":
            _launch(windows / "System32/calc.exe")
        case "settings":
            _launch(explorer, "ms-settings:")
        case "explorer":
            _launch(explorer)
        case "browser":
            _launch(explorer, START_PAGE)
        case "vscode":
            _launch(_vscode(windows), "--new-window")
    return f"已向 Windows 提交启动请求：{APPS[app]}。无法确认窗口状态。"


def _open_url(url: str) -> str:
    destination = link_url(url)
    _launch(_windows() / "explorer.exe", destination)
    return f"已请求 Windows 默认浏览器打开 {destination}，没有读取网页或确认加载结果。"


def desktop_tools() -> tuple[Tool, ...]:
    if not available():
        return ()
    return (
        Tool(
            ToolDefinition(
                "open_app",
                "仅在用户明确要求时启动 Windows 应用。仅启动，不能操控窗口。"
                + "、".join(f"{k}={v}" for k, v in APPS.items()),
                {
                    "type": "object",
                    "properties": {"app": {"type": "string", "enum": list(APPS)}},
                    "required": ["app"],
                    "additionalProperties": False,
                },
            ),
            _open_app,
            effect="desktop",
            final_answer_on_limit=True,
        ),
        Tool(
            ToolDefinition(
                "open_url",
                "仅在用户明确要求打开网址时，在其 Windows 默认浏览器中打开一条 HTTPS 链接。提供链接或查资料时不要调用。",
                {
                    "type": "object",
                    "properties": {"url": {"type": "string", "maxLength": 2048}},
                    "required": ["url"],
                    "additionalProperties": False,
                },
            ),
            _open_url,
            effect="desktop",
            final_answer_on_limit=True,
        ),
    )
