"""Reconcile user-facing answers with the tools that actually ran."""

import re
import sqlite3
from dataclasses import replace
from pathlib import Path

from lepus_agent.core.loop import TurnResult
from lepus_agent.learning.teaching import TOOL
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.schedules.store import turn_followups
from lepus_agent.shared.links import destinations
from lepus_agent.tasks.verification import claims_release
from lepus_agent.tools import ToolResult
from lepus_agent.tools.search import RESULT_LINK


def _answer(result: TurnResult, text: str) -> TurnResult:
    final = result.messages[-1]
    if result.answer == text or not isinstance(final, AssistantMessage):
        return result
    return replace(
        result,
        answer=text,
        messages=(
            *result.messages[:-1],
            replace(final, content=text, reasoning_content=None),
        ),
    )


def with_file_status(result: TurnResult) -> TurnResult:
    """This restricted task has exactly one tool. No read means no verified report."""
    if result.verification != "none":
        return result
    return replace(
        _answer(result, "本次没有读取变更文件，已暂停计划。请检查后恢复。"), unmet=True
    )


def with_learning_status(result: TurnResult, *, deferred: bool) -> TurnResult:
    """These tools can only suggest. Preserve unrelated results in the same reply."""
    names = {
        call.name
        for msg in result.messages
        if isinstance(msg, AssistantMessage)
        for call in msg.tool_calls
    }
    lesson = deferred or TOOL in names
    workflow = "workflow_propose" in names
    if not (lesson or workflow):
        return result
    notices = []
    keep = []
    for part in re.split(r"(?<=[。！？])|(?<=[.!?])(?=\s)|(?<=\n)", result.answer):
        if (
            workflow
            and re.search(r"工作流|\bworkflow\b", part, re.IGNORECASE)
            and claims_release(part)
        ):
            notices.append("本轮未发布工作流。请用 /workflow list 查看候选。")
        elif (
            lesson
            and re.search(r"技能|\bskill\b", part, re.IGNORECASE)
            and claims_release(part, creation=True)
        ):
            notices.append("本轮未发布技能。请用 /learn proposals all 核对学习进度。")
        else:
            keep.append(part)
    if not notices:
        return result
    parts = ["".join(keep).strip(), *dict.fromkeys(notices)]
    return _answer(result, "\n\n".join(filter(None, parts)))


def with_followup_status(
    result: TurnResult, db: sqlite3.Connection, workspace: Path, turn_id: str
) -> TurnResult:
    """Recheck saved plans on resume. A tool receipt can predate cancellation."""
    if not any(
        call.name == "schedule_followup"
        for msg in result.messages
        if isinstance(msg, AssistantMessage)
        for call in msg.tool_calls
    ):
        return result
    plans = turn_followups(db, workspace, turn_id)
    states = {
        "active": "已登记",
        "paused": "已暂停",
        "cancelled": "已取消",
        "finished": "已结束",
    }
    lines = [
        f"{'提醒' if p.kind == 'reminder' else '跟进'} #{p.number} {states[p.status]} · "
        + (p.calendar.describe(p.max_runs) + " · " if p.calendar else "")
        + f"/schedule show {p.number}"
        for p in plans
    ]
    if not plans:
        lines.append("本轮未登记跟进。")
    if any(p.status == "active" for p in plans):
        lines.append(
            "用 /runtime start 开启后台调度，或保持 /schedule watch 运行。到点也可执行 /schedule run。结果见 /inbox。"
        )
    return _answer(result, result.answer + "\n\n" + "\n".join(lines))


def with_search_links(result: TurnResult) -> TurnResult:
    searches: set[str] = set()
    links: dict[str, None] = {}
    for message in result.messages:
        if isinstance(message, AssistantMessage):
            searches = {c.id for c in message.tool_calls if c.name == "web_search"}
        elif isinstance(message, ToolResult) and message.tool_call_id in searches:
            for match in RESULT_LINK.finditer(message.content):
                links[match[1]] = None

    final = result.messages[-1]
    if (
        not links
        or not isinstance(final, AssistantMessage)
        or any(url in links for url in destinations(result.answer))
    ):
        return result
    # These are results, not a claim that the model verified or cited the pages.
    suffix = "\n".join(f"- <{url}>" for url in list(links)[:3])
    return _answer(result, f"{result.answer}\n\n搜索链接\n\n{suffix}")
