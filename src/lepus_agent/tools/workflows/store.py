"""Persist consent, references and identity. Never copy the demonstration transcript."""

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.application.migrations import open_state, validate_home
from lepus_agent.learning.workflows import demonstration, example
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction

from .steps import WorkflowStep

_SELECT = "SELECT number,name,version,state,digest,tasks FROM workflow_candidates WHERE workspace=?"


@dataclass(frozen=True)
class Workflow:
    number: int
    name: str
    version: int
    state: str
    digest: str
    tasks: tuple[int, ...]
    steps: tuple[WorkflowStep, ...]


def _learn(
    db: sqlite3.Connection, project: str, tasks: tuple[int, ...]
) -> tuple[tuple[WorkflowStep, ...], str]:
    if (
        not 2 <= len(tasks) <= 8
        or any(type(n) is not int or not 0 < n < 1 << 63 for n in tasks)
        or len(set(tasks)) != len(tasks)
    ):
        raise ValueError("请指定 2 至 8 个不同的任务编号")
    steps, digest = demonstration(db, project, tasks[0])
    if any(demonstration(db, project, n)[0] != steps for n in tasks[1:]):
        raise ValueError("任务的工具顺序或参数不一致")
    if schema_version(db) >= 62:
        for task, binding in db.execute(
            """SELECT task,binding FROM workflow_samples WHERE workspace=?
            AND task IN (SELECT value FROM json_each(?))""",
            (project, json.dumps(tasks)),
        ):
            if example(db, project, task).binding() != binding:
                raise ValueError("工作流示例的来源已变更")
    return steps, digest


def _load(db: sqlite3.Connection, project: str, row: tuple) -> Workflow:
    number, name, version, state, digest, ids = row
    tasks = tuple(json.loads(ids))
    steps = ()
    if state in {"pending", "approved"}:
        try:
            steps, current = _learn(db, project, tasks)
            if current != digest:
                raise ValueError
        except ValueError, TypeError, KeyError, RecursionError:
            steps, state = (), "invalid"
    return Workflow(number, name, version, state, digest, tasks, steps)


def list_workflows(*, home: Path, workspace: Path) -> list[Workflow]:
    project = str(workspace.resolve())
    validate_home(home)
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 36:
            return []
        with new_transaction(db, write=False):
            return candidates(db, project)


def candidates(
    db: sqlite3.Connection, project: str, *, pending: bool = False
) -> list[Workflow]:
    if schema_version(db) < 36:
        return []
    query = (
        _SELECT + (" AND state='pending'" if pending else "") + " ORDER BY number DESC"
    )
    current = (_load(db, project, row) for row in db.execute(query, (project,)))
    return [item for item in current if not pending or item.state == "pending"]


def propose_workflow(
    name: str,
    tasks: Sequence[int],
    *,
    authorized: bool = False,
    home: Path,
    workspace: Path,
) -> Workflow:
    if authorized is not True:
        raise ValueError("必须明确授权选定任务用于学习")
    with open_state(home) as db, new_transaction(db, write=True):
        return propose(db, str(workspace.resolve()), name, tuple(tasks))


def validate_name(name: str) -> None:
    if not isinstance(name, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,31}", name):
        raise ValueError(
            "请用小写字母开头的工具名，最多 32 位，可含数字、下划线和连字符"
        )


def propose(
    db: sqlite3.Connection, project: str, name: str, ids: tuple[int, ...]
) -> Workflow:
    validate_name(name)
    steps, digest = _learn(db, project, ids)
    for row in db.execute(
        _SELECT + " AND digest=? AND state IN ('pending','approved')",
        (project, digest),
    ):
        if _load(db, project, row).steps:
            raise ValueError(f"该流程已有候选 #{row[0]}")
    version = db.execute(
        "SELECT coalesce(max(version),0)+1 FROM workflow_candidates WHERE workspace=? AND name=?",
        (project, name),
    ).fetchone()[0]
    number = db.execute(
        """INSERT INTO workflow_candidates(workspace,name,version,digest,tasks)
        VALUES(?,?,?,?,?)""",
        (project, name, version, digest, json.dumps(ids)),
    ).lastrowid
    return Workflow(number, name, version, "pending", digest, ids, steps)


def load(db: sqlite3.Connection, project: str, number: int) -> Workflow:
    if type(number) is not int or not 0 < number < 1 << 63:
        raise ValueError("候选编号无效")
    row = db.execute(_SELECT + " AND number=?", (project, number)).fetchone()
    if not row:
        raise ValueError("当前项目没有该候选")
    return _load(db, project, row)


def _change(number: int, state: str, home: Path, workspace: Path) -> Workflow:
    project = str(workspace.resolve())
    with open_state(home) as db, new_transaction(db, write=True):
        item = load(db, project, number)
        eligible = (
            {"pending", "approved", "invalid"} if state == "revoked" else {"pending"}
        )
        if item.state not in eligible:
            raise ValueError("候选状态已变化或来源已失效")
        db.execute(
            "UPDATE workflow_candidates SET state=? WHERE number=?", (state, number)
        )
        return load(db, project, number)


def review_workflow(
    number: int, *, approve: bool, home: Path, workspace: Path
) -> Workflow:
    if type(approve) is not bool:
        raise ValueError("请明确接受或拒绝候选")
    return _change(number, "approved" if approve else "rejected", home, workspace)


def revoke_workflow(number: int, *, home: Path, workspace: Path) -> Workflow:
    return _change(number, "revoked", home, workspace)
