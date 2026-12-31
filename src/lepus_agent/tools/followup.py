"""An exact preview for one delayed check or a local reminder. The host owns persistence."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from lepus_agent.learning.sources import sensitive
from lepus_agent.schedules.calendar import Daily, validate_limit

from .base import Tool, ToolCall, ToolDefinition, ToolExecutionError

_MAX_MINUTES = 365 * 24 * 60


@dataclass(frozen=True)
class Followup:
    task: str = field(repr=False)
    due: datetime
    label: str
    trigger: str
    reminder: bool
    calendar: Daily | None = None
    max_runs: int | None = None


def _request(
    start: datetime,
    /,
    *,
    task: str,
    mode: str = "check",
    delay_minutes: int | None = None,
    at: str | None = None,
    repeat: dict | None = None,
) -> Followup:
    if mode not in ("check", "reminder"):
        raise ValueError("只能安排一次只读检查或本地提醒")
    reminder = mode == "reminder"
    if (
        not isinstance(task, str)
        or not task.strip()
        or len(task) > 1200
        or not task.replace("\n", "").isprintable()
        or sensitive(task)
    ):
        raise ValueError("请提供不含凭据的跟进任务，最多 1200 个字符")
    task = task.strip()
    if sum(v is not None for v in (delay_minutes, at, repeat)) != 1:
        raise ValueError("请选择一种跟进时间")
    if repeat is not None:
        if (
            not reminder
            or not isinstance(repeat, dict)
            or repeat.keys() - {"days", "clock", "zone", "max_runs"}
            or repeat.get("days") not in ("daily", "weekdays")
        ):
            raise ValueError("只有本地提醒能按日历重复")
        calendar = Daily(
            repeat.get("clock"),
            repeat.get("zone", "local"),
            repeat["days"] == "weekdays",
        )
        limit = repeat.get("max_runs")
        validate_limit(limit, recurring=True)
        due = datetime.fromtimestamp(calendar.occurrence(start.timestamp()), UTC)
        return Followup(
            task,
            due,
            calendar.describe(limit),
            f"repeat:{calendar.pack()}",
            True,
            calendar,
            limit,
        )
    if delay_minutes is not None:
        if type(delay_minutes) is not int or not 1 <= delay_minutes <= _MAX_MINUTES:
            raise ValueError("延迟应为 1 分钟至 365 天的整数分钟")
        due = start + timedelta(minutes=delay_minutes)
        return Followup(
            task, due, f"确认后 {delay_minutes} 分钟", f"in:{delay_minutes}", reminder
        )
    if not isinstance(at, str) or len(at) > 50:
        raise ValueError("请提供带时区的 ISO 时间")
    when = datetime.fromisoformat(at)
    if when.utcoffset() is None:
        raise ValueError("请提供带时区的 ISO 时间")
    if not timedelta() < when - start <= timedelta(days=365):
        raise ValueError("跟进时间须在未来 365 天内")
    return Followup(
        task, when, when.isoformat(sep=" "), when.astimezone(UTC).isoformat(), reminder
    )


def followup_tool(
    save: Callable[[Followup], int],
    access: str,
    now: Callable[[], float],
) -> Tool:
    asked: set[tuple[str, str]] = set()

    def parse(**arguments) -> Followup:
        return _request(datetime.fromtimestamp(now(), UTC), **arguments)

    def preview(call: ToolCall) -> str:
        proposal = parse(**json.loads(call.arguments))
        key = proposal.task, proposal.trigger
        if key in asked:
            raise ToolExecutionError("本轮已询问相同的跟进，未重复安排。请勿再次申请。")
        asked.add(key)
        if proposal.reminder:
            once = "" if proposal.calendar else "仅一次 · "
            return (
                f"本地提醒 · {once}{proposal.label}\n到点只投递至 /inbox，不调用模型或读取文件。"
                "需要 /runtime start 或手动调度。\n\n提醒内容\n" + proposal.task
            )
        return (
            f"仅一次 · {proposal.label}\n只读范围 · {access}\n"
            "由 /runtime start、/schedule watch 或 /schedule run 触发，使用当时的模型和配额。"
            "结果送到 /inbox。\n\n跟进内容\n" + proposal.task
        )

    def schedule(**arguments) -> str:
        proposal = parse(**arguments)
        number = save(proposal)
        kind = "本地提醒" if proposal.reminder else "跟进计划"
        return (
            f"已提交{kind} #{number} · {proposal.label}。最新状态见 /schedule show {number}。"
            "需要 /runtime start、/schedule watch 或到时运行 /schedule run。"
            f"结果见 /inbox，取消用 /schedule cancel {number}。"
        )

    return Tool(
        ToolDefinition(
            "schedule_followup",
            "申请定时跟进或本地提醒，须用户确认。只需提醒时用 mode=reminder，task 写提醒正文，到时不调用模型。"
            "默认 mode=check 另开只读会话，任务应自包含，不能联网、修改文件或再安排跟进。"
            "delay_minutes、at、repeat 三选一。仅明确要求重复提醒时用 reminder 和 repeat。工具不启动调度器。",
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
                    "repeat": {
                        "type": "object",
                        "properties": {
                            "days": {"type": "string", "enum": ["daily", "weekdays"]},
                            "clock": {
                                "type": "string",
                                "description": "24 小时制 HH:MM",
                            },
                            "zone": {
                                "type": "string",
                                "description": "IANA 时区名，省略用本机时区",
                            },
                            "max_runs": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 10000,
                                "description": "提醒次数，省略持续至取消",
                            },
                        },
                        "required": ["days", "clock"],
                        "additionalProperties": False,
                    },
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
