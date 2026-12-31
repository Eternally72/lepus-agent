"""Accept bounded local input separately from the conversational command parser."""

from pathlib import Path
from typing import TextIO

from lepus_agent.schedules.incoming import MAX_EVENT_BYTES, enqueue_event, event_status

HELP = """/event send 来源 唯一标识 正文   提交给已登记的事件来源
/event status 编号   查看回执及收件箱编号
先用 /schedule on-event 来源 登记，脚本可将 UTF-8 正文通过标准输入传给 lepus event send 来源 唯一标识。"""


def _read(stream: TextIO | None) -> str:
    if stream is None or stream.isatty():
        raise ValueError("请提供事件正文，脚本可通过标准输入传入")
    # A payload that starts with a slash or a CLI option is still just text.
    binary = getattr(stream, "buffer", None)
    if binary is None:
        return stream.read(MAX_EVENT_BYTES + 1)
    data = binary.read(MAX_EVENT_BYTES + 1)
    if len(data) > MAX_EVENT_BYTES:
        raise ValueError("事件内容不能超过 16 KiB")
    try:
        return data.decode("utf-8")
    except UnicodeError as exc:
        raise ValueError("请使用 UTF-8 提交事件") from exc


def manage(
    home: Path, workspace: Path, line: str, *, stdin: TextIO | None = None
) -> str:
    tokens = line.split(maxsplit=4)
    match tokens:
        case ["/event"]:
            return HELP
        case ["/event", "status", raw] if (
            raw.removeprefix("#").isdecimal() and len(raw) <= 20
        ):
            item = event_status(
                int(raw.removeprefix("#")), home=home, workspace=workspace
            )
        case ["/event", "send", topic, key, *words]:
            body = words[0] if words else _read(stdin)
            item = enqueue_event(topic, key, body, home=home, workspace=workspace)
        case _:
            raise ValueError(HELP)
    state = {
        "queued": "已排队",
        "cancelled": "已取消",
        "running": "分析中",
        "received": "已送达",
        "completed": "已完成",
        "failed": "执行失败",
        "interrupted": "执行中断",
        "blocked": "额度不足",
    }.get(item.status, item.status)
    parts = [f"事件 #{item.number}", f"计划 #{item.schedule_number}", state]
    if item.duplicate:
        parts.append("未重复入队")
    if item.notice_number:
        parts.append(f"/inbox {item.notice_number}")
    elif item.paused:
        parts.append(f"来源已暂停 · /schedule resume {item.schedule_number}")
    elif item.status == "queued":
        if tokens[1] == "status":
            parts.append("用 /runtime status 检查调度，或 /schedule run 处理队列")
        else:
            parts.append(f"/event status {item.number}")
    return " · ".join(parts)
