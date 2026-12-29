"""An exact preview for a single delayed check. The host owns persistence."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from lepus_agent.learning.sources import sensitive

from .base import Tool, ToolCall, ToolDefinition, ToolExecutionError

_MAX_MINUTES = 365 * 24 * 60


def _request(task: str, *, delay_minutes: int | None = None, at: str | None = None):
    if (
        not isinstance(task, str)
        or not task.strip()
        or len(task) > 1200
        or not task.replace("\n", "").isprintable()
        or sensitive(task)
    ):
        raise ValueError("请提供不含凭据的跟进任务，最多 1200 个字符")
    if (delay_minutes is None) == (at is None):
        raise ValueError("请选择一种跟进时间")
    if at is None:
        if type(delay_minutes) is not int or not 1 <= delay_minutes <= _MAX_MINUTES:
            raise ValueError("延迟应为 1 分钟至 365 天的整数分钟")
        return task.strip(), timedelta(minutes=delay_minutes)
    if not isinstance(at, str) or len(at) > 50:
        raise ValueError("请提供带时区的 ISO 时间")
    when = datetime.fromisoformat(at)
    if when.utcoffset() is None:
        raise ValueError("请提供带时区的 ISO 时间")
    return task.strip(), when


def followup_tool(
    save: Callable[[str, datetime, str], int],
    access: str,
    now: Callable[[], float],
) -> Tool:
    asked: set[tuple[str, str]] = set()

    def parse(**arguments):
        task, when = _request(**arguments)
        start = datetime.fromtimestamp(now(), UTC)
        if isinstance(when, timedelta):
            delay = arguments["delay_minutes"]
            return task, start + when, f"确认后 {delay} 分钟", f"in:{delay}"
        if not timedelta() < when - start <= timedelta(days=365):
            raise ValueError("跟进时间须在未来 365 天内")
        return task, when, when.isoformat(sep=" "), when.astimezone(UTC).isoformat()

    def preview(call: ToolCall) -> str:
        task, _, label, key = parse(**json.loads(call.arguments))
        if (task, key) in asked:
            raise ToolExecutionError("本轮已询问相同的跟进，未重复安排。请勿再次申请。")
        asked.add((task, key))
        return (
            f"仅一次 · {label}\n只读范围 · {access}\n"
            "由 /schedule watch 或 /schedule run 触发，使用当时的模型和配额。"
            "结果送到 /inbox。\n\n跟进内容\n" + task
        )

    def schedule(**arguments) -> str:
        task, due, label, key = parse(**arguments)
        number = save(task, due, key)
        return (
            f"已提交跟进计划 #{number} · {label}。最新状态见 /schedule show {number}。"
            "需要 /schedule watch 或到时运行 /schedule run。"
            f"结果见 /inbox，取消用 /schedule cancel {number}。"
        )

    return Tool(
        ToolDefinition(
            "schedule_followup",
            "单独请求一次有明确时间的只读跟进，逐次确认。任务应自包含，另开会话，"
            "不能联网、修改文件或继续安排跟进。delay_minutes 与 at 只选一个。",
            {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "maxLength": 1200},
                    "delay_minutes": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _MAX_MINUTES,
                    },
                    "at": {"type": "string", "description": "带时区的 ISO 时间"},
                },
                "required": ["task"],
                "additionalProperties": False,
            },
        ),
        schedule,
        standalone=True,
        approval_target=preview,
        effect="write",
        final_answer_on_limit=True,
    )
