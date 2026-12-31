"""An exact preview for a single delayed check or local reminder. The host owns persistence."""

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
    save: Callable[[str, datetime, str, bool], int],
    access: str,
    now: Callable[[], float],
) -> Tool:
    asked: set[tuple[str, str]] = set()

    def parse(*, mode="check", **arguments):
        if mode not in ("check", "reminder"):
            raise ValueError("只能安排一次只读检查或本地提醒")
        task, when = _request(**arguments)
        start = datetime.fromtimestamp(now(), UTC)
        if isinstance(when, timedelta):
            delay = arguments["delay_minutes"]
            return (
                task,
                start + when,
                f"确认后 {delay} 分钟",
                f"in:{delay}",
                mode == "reminder",
            )
        if not timedelta() < when - start <= timedelta(days=365):
            raise ValueError("跟进时间须在未来 365 天内")
        return (
            task,
            when,
            when.isoformat(sep=" "),
            when.astimezone(UTC).isoformat(),
            mode == "reminder",
        )

    def preview(call: ToolCall) -> str:
        task, _, label, key, reminder = parse(**json.loads(call.arguments))
        if (task, key) in asked:
            raise ToolExecutionError("本轮已询问相同的跟进，未重复安排。请勿再次申请。")
        asked.add((task, key))
        if reminder:
            return (
                f"本地提醒 · 仅一次 · {label}\n到点只投递至 /inbox，不调用模型或读取文件。"
                "需要 /runtime start 或手动调度。\n\n提醒内容\n" + task
            )
        return (
            f"仅一次 · {label}\n只读范围 · {access}\n"
            "由 /runtime start、/schedule watch 或 /schedule run 触发，使用当时的模型和配额。"
            "结果送到 /inbox。\n\n跟进内容\n" + task
        )

    def schedule(**arguments) -> str:
        task, due, label, key, reminder = parse(**arguments)
        number = save(task, due, key, reminder)
        kind = "本地提醒" if reminder else "跟进计划"
        return (
            f"已提交{kind} #{number} · {label}。最新状态见 /schedule show {number}。"
            "需要 /runtime start、/schedule watch 或到时运行 /schedule run。"
            f"结果见 /inbox，取消用 /schedule cancel {number}。"
        )

    return Tool(
        ToolDefinition(
            "schedule_followup",
            "申请一次有明确时间的跟进，须用户确认。只需提醒时用 mode=reminder，task 写提醒正文，到时不调用模型。"
            "默认 mode=check 另开只读会话，任务应自包含，不能联网、修改文件或再安排跟进。"
            "delay_minutes 与 at 只选一个。工具不启动调度器。",
            {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "maxLength": 1200},
                    "mode": {"type": "string", "enum": ["reminder", "check"]},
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
