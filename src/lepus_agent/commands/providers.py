"""Bounded local suggestions. Never run a command to discover its arguments."""

import re
from collections.abc import Iterator
from pathlib import Path

from lepus_agent.application.migrations import validate_home
from lepus_agent.application.schedule_history import list_schedule_notices
from lepus_agent.config import environment, skill_policy
from lepus_agent.observability.history import list_runs
from lepus_agent.schedules.commands import run_summary
from lepus_agent.schedules.store import list_schedules
from lepus_agent.sessions.history import list_sessions
from lepus_agent.skills.store import list_references
from lepus_agent.tasks.history import list_tasks
from lepus_agent.tasks.report import task_summary
from lepus_agent.tools.plugins.store import list_plugins
from lepus_agent.tools.workflows.releases import active_workflows
from lepus_agent.tools.workflows.store import list_workflows

type Candidates = Iterator[tuple[str, str]]

_REF_ACTIONS = {
    "show",
    "history",
    "diff",
    "pending",
    "update",
    "apply",
    "discard",
    "enable",
    "disable",
    "rollback",
    "merge-preview",
    "pin",
    "unpin",
    "archive",
    "restore",
    "importance",
}


def arguments(
    home: Path, path: tuple[str, ...], surface: str, skill_activation: str | None
) -> Candidates:
    validate_home(home)
    workspace = Path.cwd()
    match path:
        case ("/login", key):
            from lepus_agent.provider.subscriptions import providers

            if any(s.key == key for s in providers()):
                yield "new", "添加账户或工作区"
        case ("/model", "background"):
            yield "off", "关闭后台模型"
            yield "same", "跟随对话模型"
        case ("$",):
            if (
                skill_policy(
                    environment(expected_home=home), skill_activation
                ).activation
                != "off"
            ):
                for ref, version, enabled, held in list_references(home, workspace):
                    if enabled and not held:
                        yield ref, f"调用技能 v{version}"

        case ("/plugin", "show" | "enable" | "disable" | "remove"):
            for plugin in list_plugins(home=home, workspace=workspace):
                if (
                    path[1] == "enable"
                    and plugin.enabled
                    or path[1] == "disable"
                    and not plugin.enabled
                ):
                    continue
                filename = "".join(c for c in plugin.filename if c.isprintable())
                yield (
                    str(plugin.number),
                    f"{filename} · {'已启用' if plugin.enabled else '停用'}",
                )
        case ("/workflow", "rollback"):
            for release in active_workflows(home=home, workspace=workspace):
                if release.previous:
                    yield str(release.number), f"工作流发布 · {release.workflow.name}"
        case ("/workflow", action) if action in {
            "show",
            "approve",
            "reject",
            "revoke",
            "evaluate",
            "publish",
        }:
            for item in list_workflows(home=home, workspace=workspace):
                if action in {"approve", "reject"} and item.state != "pending":
                    continue
                if action in {"evaluate", "publish"} and item.state != "approved":
                    continue
                if action == "revoke" and item.state not in {
                    "approved",
                    "pending",
                    "invalid",
                }:
                    continue
                yield str(item.number), f"工作流 · {item.name} v{item.version}"
        case ("/sessions",) if surface == "cli":
            for session in list_sessions(home, workspace):
                name = session.session_id
                if re.fullmatch(r"[\w.-]{1,64}", name) and not re.fullmatch(
                    r"[0-9a-f]{32}", name
                ):
                    yield name, f"会话 · {session.turns} 轮"
        case ("/runs" | "/usage" | "/context",):
            for run in list_runs(home=home, workspace=workspace, limit=40):
                yield str(run.number), f"运行 #{run.number} · {run.elapsed_ms:.0f} ms"
        case ("/event", "send"):
            for plan in list_schedules(home=home, workspace=workspace):
                if plan.topic and plan.status == "active":
                    yield (
                        plan.topic,
                        "仅本地" if plan.kind == "event_notice" else "发送给模型分析",
                    )
        case ("/inbox",):
            for notice in list_schedule_notices(home=home, workspace=workspace):
                yield str(notice.number), "未读 · " + run_summary(notice.run)
        case ("/schedule", "show" | "result" | "pause" | "resume" | "cancel"):
            labels = {"active": "已启用", "paused": "已暂停", "cancelled": "已取消"}
            for plan in list_schedules(home=home, workspace=workspace):
                if path[1] == "pause" and plan.status != "active":
                    continue
                if path[1] == "resume" and plan.status != "paused":
                    continue
                if path[1] == "cancel" and plan.status not in {"active", "paused"}:
                    continue
                if plan.topic:
                    kind = f"外部事件 · {plan.topic}"
                elif plan.interval_seconds or plan.calendar:
                    kind = "周期计划"
                else:
                    kind = "单次计划"
                yield str(plan.number), f"{kind} · {labels.get(plan.status, '已结束')}"
        case ("/skills",) | ("/learn", "edit" | "rules" | "generate" | "maintain"):
            for ref, version, enabled, held in list_references(home, workspace):
                if path[-1] != "maintain" or ref.startswith("project/"):
                    status = "示范已暂停" if held else "已启用" if enabled else "未启用"
                    yield ref, f"技能 v{version} · {status}"
        case ("/skills", action) if action in _REF_ACTIONS:
            for ref, version, enabled, held in list_references(home, workspace):
                if (action == "enable" and (enabled or held)) or (
                    action == "disable" and not enabled
                ):
                    continue
                yield ref, f"技能 v{version} · {'已启用' if enabled else '未启用'}"
        case ("/task", "feedback", number) if re.fullmatch(
            r"#?[1-9][0-9]{0,18}", number
        ):
            yield "helpful", "任务有帮助"
            yield "unhelpful", "任务无帮助，暂停使用这次示范"
            yield "clear", "清除本次任务评价"
        case ("/tasks",) | (
            "/task",
            "resume" | "pause" | "resolve" | "discard" | "feedback" | "impact",
        ):
            action = path[-1]
            for task in list_tasks(home=home, workspace=workspace, limit=40):
                if (
                    action == "/tasks"
                    or (action in ("feedback", "impact") and task.status == "completed")
                    or task.resumable
                    and (
                        (action == "pause" and task.action == "wait")
                        or (action == "resume" and task.action == "resume")
                        or (
                            action == "resolve"
                            and any(r.needs_confirmation for r in task.receipts)
                        )
                        or (action == "discard" and task.action != "wait")
                    )
                ):
                    yield str(task.number), task_summary(task)
