"""Local desktop adapters. Only fixed labels and aggregate counts leave Lepus."""

import asyncio
import base64
import os
import subprocess
import sys
from pathlib import Path

from lepus_agent.schedules.alerts import DesktopNotice

# No PowerShell interpolation. The message travels as UTF-8 data on stdin.
_BALLOON = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
if (-not [System.Windows.Forms.SystemInformation]::UserInteractive) { exit 1 }
$text = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadToEnd()))
$icon = New-Object System.Windows.Forms.NotifyIcon
try {
    $icon.Icon = [System.Drawing.SystemIcons]::Information
    $icon.Text = 'Lepus'
    $icon.Visible = $true
    $icon.ShowBalloonTip(5000, 'Lepus', $text, [System.Windows.Forms.ToolTipIcon]::Info)
    Start-Sleep -Milliseconds 3500
} finally {
    $icon.Dispose()
}
"""
_MAC = """on run args
display notification (item 1 of args) with title "Lepus"
end run"""


def _post(body: str) -> bool:
    stdin = b""
    flags = 0
    if sys.platform == "win32" or sys.platform == "linux" and os.getenv("WSL_INTEROP"):
        if sys.platform == "win32":
            root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
            flags = subprocess.CREATE_NO_WINDOW
            keep = {
                "SystemRoot",
                "WINDIR",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "TEMP",
                "TMP",
                "ProgramFiles",
                "ProgramData",
            }
        else:
            root = Path("/mnt/c/Windows")
            keep = {"WSL_INTEROP", "WSL_DISTRO_NAME"}
        program = root / "System32/WindowsPowerShell/v1.0/powershell.exe"
        args = [
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-Command",
            _BALLOON,
        ]
        stdin = base64.b64encode(body.encode())
    elif sys.platform == "darwin":
        program = Path("/usr/bin/osascript")
        args = ["-e", _MAC, body]
        keep = {"HOME", "LANG", "TMPDIR"}
    elif sys.platform == "linux":
        program = Path("/usr/bin/notify-send")
        args = ["--app-name=Lepus", "Lepus", body]
        keep = {
            "HOME",
            "LANG",
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "XDG_RUNTIME_DIR",
            "XAUTHORITY",
            "DBUS_SESSION_BUS_ADDRESS",
        }
    else:
        return False
    if not program.is_absolute():
        return False
    try:
        result = subprocess.run(
            [str(program), *args],
            cwd=program.parent,
            env={key: os.environ[key] for key in keep if key in os.environ},
            input=stdin,
            timeout=8,
            check=False,
            creationflags=flags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    return result.returncode == 0


async def send(notice: DesktopNotice) -> bool:
    label = f"收到 {notice.count} 条新通知"
    if notice.reviews:
        label += f"，其中 {notice.reviews} 条需确认"
    return await asyncio.to_thread(_post, label + "。打开 Lepus，输入 /inbox 查看。")


async def probe() -> str:
    try:
        accepted = await asyncio.to_thread(_post, "这是一条测试通知。")
    except subprocess.TimeoutExpired:
        return "未收到系统回执，请检查桌面通知设置。"
    if accepted:
        return "测试通知已提交给系统，请检查桌面通知与免打扰设置。"
    return "桌面通知服务不可用。请检查图形桌面、系统通知或 WSL 互操作设置。"
