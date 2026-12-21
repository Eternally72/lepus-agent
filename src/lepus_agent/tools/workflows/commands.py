"""Explicit terminal commands. Never forward demonstrations to the model."""

from pathlib import Path

from .store import (
    Workflow,
    list_workflows,
    propose_workflow,
    review_workflow,
    revoke_workflow,
)

_USAGE = "/workflow list · propose 名称 任务编号 任务编号 --authorize · show|approve|reject|revoke 候选编号"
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
    return "\n".join(
        [
            _label(item),
            *(
                f"{i}. {step.name} {step.arguments}"
                for i, step in enumerate(item.steps, 1)
            ),
        ]
    )


def _number(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit() or len(raw) > 19:
        raise ValueError("请填写数字编号")
    return int(raw)


async def workflow_command(home: Path, line: str) -> str:
    scope = {"home": home, "workspace": Path.cwd()}
    _, *parts = line.split()
    match parts:
        case []:
            return _USAGE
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
                    return _show(item)
            raise ValueError("当前项目没有该候选")
        case ["approve" | "reject" as action, key]:
            return _label(
                review_workflow(_number(key), approve=action == "approve", **scope)
            )
        case ["revoke", key]:
            return _label(revoke_workflow(_number(key), **scope))
        case _:
            raise ValueError(_USAGE)
