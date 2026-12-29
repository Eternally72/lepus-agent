"""Explicit terminal commands. Never forward demonstrations to the model."""

from pathlib import Path

from ..permissions import ToolPolicy
from .discovery import suggest_workflows
from .evaluation import WorkflowEvaluation, evaluate_workflow, workflow_evaluation
from .releases import (
    WorkflowRelease,
    active_workflows,
    publish_workflow,
    rollback_workflow,
    workflow_rollback_target,
)
from .steps import describe_steps
from .store import (
    Workflow,
    list_workflows,
    propose_workflow,
    review_workflow,
    revoke_workflow,
)

_USAGE = (
    "/workflow discover [建议码] · list · propose 名称 任务编号 任务编号 --authorize · show|approve|reject|revoke 候选编号\n"
    "/workflow evaluate 候选编号 · publish 候选编号 评测编号 --confirm · active · rollback 发布编号 [--confirm]"
)
_STATE = {
    "pending": "待审",
    "approved": "审核已通过",
    "rejected": "已拒绝",
    "revoked": "已撤销",
    "invalid": "来源失效",
}


def _label(item: Workflow) -> str:
    sources = " ".join(f"#{n}" for n in item.tasks)
    return f"#{item.number} {item.name} v{item.version} · {_STATE[item.state]} · 来源任务 {sources}"


def _show(item: Workflow) -> str:
    return "\n".join(filter(None, (_label(item), describe_steps(item.steps))))


def _number(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit() or len(raw) > 19:
        raise ValueError("请填写数字编号")
    return int(raw)


def _report(report: WorkflowEvaluation) -> str:
    status = (
        "通过"
        if report.passed
        else {"running": "未完成", "invalid": "失效", "mismatch": "输出不一致"}.get(
            report.outcome, "失败"
        )
    )
    return f"评测 #{report.number} · {status} · 工具调用 {report.baseline_calls} → {report.candidate_calls}"


def _release(release: WorkflowRelease) -> str:
    previous = f" · 可核对上一发布 #{release.previous}" if release.previous else ""
    return (
        f"发布 #{release.number} · {_label(release.workflow)} · 评测 #{release.evaluation}"
        + previous
    )


def workflow_preview(home: Path, release: int) -> str:
    for active in active_workflows(home=home, workspace=Path.cwd()):
        if type(release) is int and active.number == release:
            return f"发布 #{release}\n" + _show(active.workflow)
    return "未找到有效发布，请拒绝该调用"


async def workflow_command(home: Path, line: str, policy: ToolPolicy) -> str:
    scope = {"home": home, "workspace": Path.cwd()}
    _, *parts = line.split()
    match parts:
        case []:
            return _USAGE
        case ["discover"]:
            rows = []
            for item in suggest_workflows(**scope):
                steps = " → ".join(s.name for s in item.steps)
                tasks = " ".join(map(str, item.tasks))
                rows.append(
                    f"{steps} · /workflow discover {item.code}\n/workflow propose 名称 {tasks} --authorize"
                )
            return "\n".join(rows) or "暂无重复的只读操作"
        case ["discover", code]:
            for item in suggest_workflows(**scope):
                if item.code == code:
                    tasks = " ".join(map(str, item.tasks))
                    return f"{describe_steps(item.steps)}\n/workflow propose 名称 {tasks} --authorize"
            raise ValueError("建议已变化，请重新执行 /workflow discover")
        case ["list"]:
            return (
                "\n".join(map(_label, list_workflows(**scope)))
                or "暂无工具候选 · " + _USAGE
            )
        case ["propose", name, *tasks]:
            if not tasks or tasks[-1] != "--authorize":
                raise ValueError(
                    "请仅在授权使用这些任务的工具调用与参数时追加 --authorize"
                )
            return _show(
                propose_workflow(
                    name, [_number(i) for i in tasks[:-1]], authorized=True, **scope
                )
            )
        case ["show", key]:
            number = _number(key)
            for item in list_workflows(**scope):
                if item.number == number:
                    lines = [_show(item)]
                    if report := workflow_evaluation(number, **scope):
                        lines.append(_report(report))
                    lines.extend(
                        _release(r)
                        for r in active_workflows(**scope)
                        if r.workflow.number == number
                    )
                    return "\n".join(lines)
            raise ValueError("当前项目没有该候选")
        case ["evaluate", key]:
            return _report(
                await evaluate_workflow(_number(key), policy=policy, **scope)
            )
        case ["active"]:
            return (
                "\n".join(map(_release, active_workflows(**scope)))
                or "暂无已发布工作流"
            )
        case ["publish", key, report, "--confirm"]:
            return _release(
                publish_workflow(
                    _number(key), evaluation=_number(report), approved=True, **scope
                )
            )
        case ["rollback", key]:
            target = workflow_rollback_target(_number(key), **scope)
            return f"回退预览 · 发布 #{target.number}\n{_show(target.workflow)}\n确认回退请使用 /workflow rollback {key} --confirm"
        case ["rollback", key, "--confirm"]:
            return _release(rollback_workflow(_number(key), approved=True, **scope))
        case ["approve" | "reject" as action, key]:
            return _label(
                review_workflow(_number(key), approve=action == "approve", **scope)
            )
        case ["revoke", key]:
            return _label(revoke_workflow(_number(key), **scope))
        case _:
            raise ValueError(_USAGE)
