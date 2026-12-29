"""Canonical read-only operations shared by discovery and replay."""

import hashlib
import json
from dataclasses import dataclass

from ..base import ToolCall
from ..files import listing_path

_DEFAULTS = {
    "list_files": {"path": ".", "limit": 100},
    "read_file": {"start_line": 1, "end_line": None},
    "search_files": {"path": ".", "limit": 100},
    "search_text": {"path": ".", "limit": 30, "pattern": "*"},
}
READ_OPERATIONS = tuple(_DEFAULTS)


@dataclass(frozen=True)
class WorkflowStep:
    name: str
    arguments: str


def describe_steps(steps: tuple[WorkflowStep, ...]) -> str:
    """Local review only. Model-facing descriptions omit all stored arguments."""
    return "\n".join(
        f"{i}. {step.name} {step.arguments}" for i, step in enumerate(steps, 1)
    )


def canonical(calls: tuple[ToolCall, ...]) -> tuple[WorkflowStep, ...]:
    steps = []
    for call in calls:
        if call.name not in _DEFAULTS:
            raise ValueError("仅接受读取、列目录与搜索文件的工作流")
        args = _DEFAULTS[call.name] | json.loads(call.arguments)
        if call.name == "list_files":
            args["path"] = listing_path(args["path"])
        if call.name == "read_file" and args["end_line"] is None:
            args["end_line"] = args["start_line"] + 79
        steps.append(
            WorkflowStep(
                call.name,
                json.dumps(args, ensure_ascii=False, sort_keys=True, allow_nan=False),
            )
        )
    if not 2 <= len(steps) <= 6 or len(set(steps)) != len(steps):
        raise ValueError("每个示例需要 2 至 6 个不重复的只读步骤")
    return tuple(steps)


def fingerprint(steps: tuple[WorkflowStep, ...]) -> str:
    payload = json.dumps([(s.name, s.arguments) for s in steps])
    return hashlib.sha256(payload.encode()).hexdigest()
