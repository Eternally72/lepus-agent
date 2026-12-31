"""Bind once-approved follow-ups and intersect their read access at dispatch."""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.schedules.store import save_followup
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.tools import Permission, Tool, ToolPolicy
from lepus_agent.tools.followup import Followup, followup_tool

_READERS = {
    "read_file": "读文件",
    "list_files": "列目录",
    "search_files": "查文件名",
    "search_text": "搜正文",
    "git_status": "Git 状态",
    "git_diff": "Git 差异",
    "current_time": "时间",
    "memory_search": "检索记忆",
    "echo": "回显",
    "skill_view": "选择技能",
}


def _identity(workspace: Path) -> list[int]:
    root = workspace.stat()
    return [root.st_dev, root.st_ino]


def with_followup(
    tools: tuple[Tool, ...],
    policy: ToolPolicy,
    *,
    db: sqlite3.Connection,
    workspace: Path,
    turn_id: str,
    memory: MemoryPolicy,
    skills: SkillPolicy,
    now: Callable[[], float],
) -> tuple[Tool, ...]:
    if policy.optional_permission("schedule_followup") != Permission.ASK:
        return tools
    root = _identity(workspace)
    readers = sorted(
        t.definition.name
        for t in tools
        if t.definition.name in _READERS
        and policy.permission_for(t) == Permission.ALLOW
    )
    if (
        skills.activation == "auto"
        and policy.overrides.get("skill_view", Permission.ALLOW) == Permission.ALLOW
    ):
        readers.append("skill_view")
    access = json.dumps(
        {
            "tools": readers,
            "memory": memory.read,
            "profiles": memory.profiles,
            "raw": memory.retrieval.raw_recall,
            "skills": skills.activation,
            "root": root,
        }
    )
    memory_label = "自动读取记忆" if memory.read == "auto" else "不读记忆"
    skill_label = {"off": "不用技能", "explicit": "仅点名技能", "auto": "可自动选技能"}[
        skills.activation
    ]
    summary = (
        f"当前项目 · {memory_label} · {skill_label}\n"
        f"工具上限 · {'、'.join(_READERS[n] for n in readers) or '无'}。执行时再次核对权限。"
    )

    def save(plan: Followup) -> int:
        # Retried model calls may carry a fresh tool ID. A relative delay
        # also resolves to a different wall-clock instant on every attempt.
        if root != _identity(workspace):
            raise ValueError("项目目录已更换，请重新确认")
        key = hashlib.sha256(
            json.dumps([turn_id, plan.task, plan.trigger]).encode()
        ).hexdigest()
        return save_followup(
            db,
            workspace,
            turn_id,
            plan.task,
            plan.due,
            key,
            None if plan.reminder else access,
            calendar=plan.calendar,
            max_runs=plan.max_runs,
        )

    return (*tools, followup_tool(save, summary, now))


def restrict_followup(
    access: str,
    workspace: Path,
    policy: ToolPolicy,
    memory: MemoryPolicy,
    skills: SkillPolicy,
) -> tuple[ToolPolicy, MemoryPolicy, SkillPolicy]:
    """No approval callback, new capability, remote service or recursive scheduler."""
    match json.loads(access):
        case {
            "tools": list(names),
            "root": root,
            "profiles": bool(profiles),
            "raw": bool(raw),
            "memory": read,
            "skills": activation,
        } if root == _identity(workspace) and all(
            isinstance(n, str) and n in _READERS for n in names
        ):
            pass
        case _:
            raise ValueError("跟进项目或授权记录已变化")
    overrides = {"memory": Permission.DENY, "memory_write": Permission.DENY}
    for name in _READERS:
        # Built-ins are granted by default, other tools need an explicit grant at both times.
        default = (
            Permission.ALLOW
            if name in {"read_file", "memory_search", "echo", "skill_view"}
            else Permission.DENY
        )
        allowed = (
            name in names and policy.overrides.get(name, default) == Permission.ALLOW
        )
        overrides[name] = Permission.ALLOW if allowed else Permission.DENY
    read = min(read, memory.read, key=("off", "manual", "auto").index)
    activation = min(
        activation, skills.activation, key=("off", "explicit", "auto").index
    )
    retrieval = replace(
        memory.retrieval, raw_recall=memory.retrieval.raw_recall and raw
    )
    return (
        ToolPolicy(overrides),
        replace(
            memory,
            read=read,
            profiles=memory.profiles and profiles,
            retrieval=retrieval,
        ),
        replace(skills, activation=activation),
    )
