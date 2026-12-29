"""Prepare the minimal directory tree needed for a pair of offline trials."""

import json
from pathlib import Path

from ..base import Permission
from ..files import discover_files, file_tools
from ..permissions import ToolPolicy
from ..read_file import read_file_tool
from ..sandbox.snapshot import MAX_FILES, snapshot
from .discovery import WorkflowSuggestion
from .store import Workflow


def allowed(
    item: Workflow | WorkflowSuggestion, policy: ToolPolicy, tools: dict
) -> bool:
    # The dynamic wrapper cannot turn an omitted optional tool into a grant.
    return bool(item.steps) and all(
        step.name in tools
        and policy.permission_for(tools[step.name]) == Permission.ALLOW
        and policy.optional_permission(step.name) in (None, Permission.ALLOW)
        for step in item.steps
    )


def local_tools(root: Path, profile: Path) -> dict:
    return {
        t.definition.name: t
        for t in (read_file_tool(root, profile), *file_tools(root, profile))
    }


async def inputs(item: Workflow, root: Path, profile: Path) -> dict[str, str | None]:
    tree = {}
    bodies = set()
    for step in item.steps:
        args = json.loads(step.arguments)
        name = args["path"]
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or not name.isprintable():
            raise ValueError("只允许项目内的可见路径")
        if step.name == "read_file":
            bodies.add(path.as_posix())
            continue
        if path.parts:
            tree[path.as_posix()] = None
        names, partial = await discover_files(
            root,
            profile,
            name,
            args.get("pattern"),
            allow_file=step.name == "search_text",
        )
        if partial:
            raise ValueError("目录无法完整遍历，请缩小范围")
        if step.name == "search_text":
            bodies.update(names)
        for found in names:
            tree[found.removesuffix("/")] = None if found.endswith("/") else ""
        if len(tree) > MAX_FILES:
            raise ValueError("评测目录过大，请缩小范围")
    if len(tree.keys() | bodies) > MAX_FILES:
        raise ValueError("评测目录过大，请缩小范围")
    sources = await snapshot(root, profile, sorted(bodies))
    tree.update({name: source.text for name, source in sources.items()})
    return tree
