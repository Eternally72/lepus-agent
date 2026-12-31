"""Manage project alerts locally. No user message or credential goes to the desktop."""

from pathlib import Path

from lepus_agent.schedules.alerts import (
    notification_status,
    set_notifications,
    set_quiet_hours,
)
from lepus_agent.schedules.runtime import runtime_status

from .desktop_notifications import probe


async def manage(home: Path, workspace: Path, args: list[str]) -> str:
    scope = {"home": home, "workspace": workspace}
    match args:
        case ["test"]:
            return await probe()
        case [] | ["status"]:
            status = notification_status(**scope)
        case ["on" | "off" as state]:
            status = set_notifications(state == "on", **scope)
        case ["quiet", "off"]:
            status = set_quiet_hours(None, None, **scope)
        case ["quiet", start, end, *zone] if len(zone) <= 1:
            status = set_quiet_hours(
                start, end, zone=zone[0] if zone else "local", **scope
            )
        case _:
            raise ValueError(
                "用法 /notify status|on|off|test 或 /notify quiet 开始 结束 [时区]，取消用 /notify quiet off"
            )
    lines = ["桌面通知已开启" if status.enabled else "桌面通知已关闭"]
    if status.quiet:
        start, end, zone = status.quiet
        lines.append(
            f"免打扰 {start}–{end} · {'本机时区' if zone == 'local' else zone}"
        )
    else:
        lines.append("无免打扰时段")
    if status.enabled:
        lines += [f"待提示 {status.pending} 条 · 仅显示数量，内容见 /inbox"]
        if not status.quiet_zone_available:
            lines.append(
                "无法读取免打扰时区，已暂停桌面提示。请用 /notify quiet 重设时区。"
            )
        elif status.suspended:
            lines.append("桌面暂不可用，已暂停提示。检查系统通知后用 /notify on 重试")
        elif status.last_result == "unavailable":
            lines.append("桌面暂不可用，稍后重试")
        elif status.last_result == "unknown":
            lines.append("上次系统回执不明，不重复提示，内容仍在 /inbox")
        elif status.last_result == "accepted":
            lines.append("上次已提交给系统，能否显示取决于系统设置")
        if runtime_status(**scope).state in ("stopped", "interrupted", "stopping"):
            lines.append("请用 /runtime start 启动本项目的调度器")
    return "\n".join(lines)
