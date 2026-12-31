"""Shared CLI and TUI grammar. Only start and resume invoke the agent."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.application.task_lifecycle import discard_task

from .controls import record_task_feedback, resolve_task
from .report import render_impact, render_tasks
from .snapshots import request_pause, task_target

HELP = """/task start 问题  开始可恢复任务，未完成内容在本地暂存 24 小时
/tasks [编号]  查看进度和工具回执
/task impact 编号  查看关联的摘要、技能和工作流
/task feedback 编号 helpful|unhelpful|clear  评价本次结果，负面评价阻止该任务作为成功示范
/task pause 编号  请求在下一处安全边界暂停
/task resume 编号  回到原会话继续
/task resolve 编号 done|skip  核对未知操作已完成或跳过
/task discard 编号  清除暂存内容，保留已发生的操作"""


@dataclass(frozen=True)
class TaskRequest:
    prompt: str
    resume: int | None = None


async def task_command(
    home: Path, line: str, confirm: Callable[[str, str], Awaitable[bool]]
) -> str | TaskRequest:
    parts = line.split(maxsplit=2)
    if len(parts) == 1:
        return HELP
    if len(parts) != 3:
        raise ValueError(HELP)
    _, action, args = parts
    if action == "start":
        return TaskRequest(args)
    items = args.split()
    token = items[0].removeprefix("#")
    if (
        not token.isdecimal()
        or len(token) > 19
        or len(items) != (2 if action in {"resolve", "feedback"} else 1)
    ):
        raise ValueError(HELP)
    number = int(token)
    workspace = Path.cwd()
    if action == "impact":
        return render_impact(home, workspace, number)
    if action == "feedback":
        labels = {"helpful": "有帮助", "unhelpful": "无帮助", "clear": "已清除评价"}
        if items[1] not in labels:
            raise ValueError("用法 /task feedback 编号 helpful|unhelpful|clear")
        rating = items[1] if items[1] != "clear" else None
        record_task_feedback(number, rating, home=home, workspace=workspace)
        return (
            f"任务 #{number} · {labels[items[1]]} · 查看学习影响 /task impact {number}"
        )
    if action == "pause":
        request_pause(number, home=home, workspace=workspace)
        return f"已请求暂停任务 #{number}，当前操作会先完成。"
    if action == "resume":
        task_target(number, home=home, workspace=workspace)
        return TaskRequest("", number)
    if action == "discard":
        question = f"清除任务 #{number} 的暂存内容？已执行的操作不会撤回。"
    elif action == "resolve" and items[1] in ("done", "skip"):
        choice = "已完成" if items[1] == "done" else "跳过"
        question = f"已自行核对任务 #{number} 的未知操作，确认标记为{choice}？"
    else:
        raise ValueError(HELP)
    _, event = task_target(number, home=home, workspace=workspace)
    if not await confirm(question, render_tasks(home, workspace, number)):
        return "已取消，任务没有变化。"
    if action == "discard":
        discard_task(number, home=home, workspace=workspace, expected_event=event)
        return f"任务 #{number} 已放弃。"
    resolve_task(number, items[1], home=home, workspace=workspace, expected_event=event)
    return f"已记录核对结果。输入 /task resume {number} 继续。"
