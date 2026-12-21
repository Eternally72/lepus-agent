"""An append-only project release history. An earlier version never reactivates implicitly."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.application.migrations import open_state, validate_home
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction

from .evaluation import latest
from .store import Workflow, load


@dataclass(frozen=True)
class WorkflowRelease:
    number: int
    workflow: Workflow
    evaluation: int
    previous: int | None


def _head(db, project, name):
    return db.execute(
        "SELECT max(number) FROM workflow_releases WHERE workspace=? AND name=?",
        (project, name),
    ).fetchone()[0]


def _find(
    db: sqlite3.Connection, project: str, number: int | None
) -> WorkflowRelease | None:
    row = db.execute(
        """SELECT candidate,evaluation,previous FROM workflow_releases
        WHERE workspace=? AND number=?""",
        (project, number),
    ).fetchone()
    if row:
        candidate, report, previous = row
        item = load(db, project, candidate)
        proof = latest(db, candidate)
        if (
            item.state == "approved"
            and proof
            and proof.passed
            and proof.number == report
            and proof.digest == item.digest
        ):
            return WorkflowRelease(number, item, report, previous)
    return None


def _active(db, project):
    rows = db.execute(
        """SELECT max(number) FROM workflow_releases WHERE workspace=?
        GROUP BY name ORDER BY name""",
        (project,),
    )
    return [release for (key,) in rows if (release := _find(db, project, key))]


def active_workflows(*, home: Path, workspace: Path) -> list[WorkflowRelease]:
    validate_home(home)
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 37:
            return []
        with new_transaction(db, write=False):
            return _active(db, str(workspace.resolve()))


def is_current(release: WorkflowRelease, *, home: Path, workspace: Path) -> bool:
    """Recheck only the selected release between asynchronous read operations."""
    project = str(workspace.resolve())
    validate_home(home)
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 37:
            return False
        with new_transaction(db, write=False):
            return (
                _head(db, project, release.workflow.name) == release.number
                and _find(db, project, release.number) == release
            )


def _release(db, project, item, report, previous, rollback_of=None):
    number = db.execute(
        """INSERT INTO workflow_releases(workspace,name,candidate,evaluation,previous,rollback_of)
        VALUES(?,?,?,?,?,?)""",
        (project, item.name, item.number, report, previous, rollback_of),
    ).lastrowid
    return WorkflowRelease(number, item, report, previous)


def publish_workflow(
    number: int, *, evaluation: int, approved: bool = False, home: Path, workspace: Path
) -> WorkflowRelease:
    if approved is not True or type(evaluation) is not int:
        raise ValueError("请明确批准指定评测的发布")
    project = str(workspace.resolve())
    with open_state(home) as db, new_transaction(db, write=True):
        item = load(db, project, number)
        report = latest(db, number)
        if (
            item.state != "approved"
            or not report
            or report.number != evaluation
            or not report.passed
            or item.digest != report.digest
        ):
            raise ValueError("候选无效或缺少对应的最新通过评测")
        if db.execute(
            """SELECT 1 FROM workflow_releases r JOIN workflow_candidates c ON c.number=r.candidate
            WHERE r.workspace=? AND r.name=? AND c.version>=?""",
            (project, item.name, item.version),
        ).fetchone():
            raise ValueError("该版本或更高版本已发布，不能重复发布")
        prior = _find(db, project, _head(db, project, item.name))
        if not prior and len(_active(db, project)) >= 8:
            raise ValueError("每个项目最多同时启用 8 个工作流")
        return _release(db, project, item, evaluation, prior.number if prior else None)


def _target(db, project, release):
    if type(release) is not int or not 0 < release < 1 << 63:
        raise ValueError("发布编号无效")
    current = _find(db, project, release)
    if not current or _head(db, project, current.workflow.name) != release:
        raise ValueError("该发布已失效或不是当前版本")
    target = _find(db, project, current.previous)
    if not target or target.workflow.name != current.workflow.name:
        raise ValueError("没有仍获授权的上一版本")
    return target


def workflow_rollback_target(
    release: int, *, home: Path, workspace: Path
) -> WorkflowRelease:
    validate_home(home)
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 37:
            raise ValueError("当前项目没有已发布的工作流")
        with new_transaction(db, write=False):
            return _target(db, str(workspace.resolve()), release)


def rollback_workflow(
    release: int, *, approved: bool = False, home: Path, workspace: Path
) -> WorkflowRelease:
    if approved is not True:
        raise ValueError("请明确批准指定发布编号的回退")
    project = str(workspace.resolve())
    with open_state(home) as db, new_transaction(db, write=True):
        target = _target(db, project, release)
        return _release(
            db, project, target.workflow, target.evaluation, target.previous, release
        )
