"""Compare demonstrated calls and their composition in separate offline processes."""

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.application.migrations import open_state, validate_home
from lepus_agent.learning.workflows import demonstrated_calls
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction

from ..permissions import ToolPolicy
from ..sandbox.isolated import run_worker
from .inputs import allowed, inputs, local_tools
from .store import load

_MODULES = (
    "workspace",
    "tools.base",
    "tools.files",
    "tools.read_file",
    "tools.workflows.runner",
)
_WORKER = Path(__file__).with_name("_guest.py")


@dataclass(frozen=True)
class WorkflowEvaluation:
    number: int
    candidate: int
    digest: str
    outcome: str
    baseline_calls: int
    candidate_calls: int

    @property
    def passed(self) -> bool:
        return self.outcome == "passed"


def latest(db: sqlite3.Connection, candidate: int) -> WorkflowEvaluation | None:
    row = db.execute(
        """SELECT number,candidate,digest,outcome,baseline_calls,candidate_calls
        FROM workflow_evaluations WHERE candidate=? ORDER BY number DESC LIMIT 1""",
        (candidate,),
    ).fetchone()
    return WorkflowEvaluation(*row) if row else None


def workflow_evaluation(
    number: int, *, home: Path, workspace: Path
) -> WorkflowEvaluation | None:
    validate_home(home)
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 37:
            return None
        with new_transaction(db, write=False):
            load(db, str(workspace.resolve()), number)
            return latest(db, number)


async def evaluate_workflow(
    number: int, *, policy: ToolPolicy, home: Path, workspace: Path
) -> WorkflowEvaluation:
    root = workspace.resolve()
    project = str(root)
    tools = local_tools(root, home.resolve())
    with open_state(home) as db, new_transaction(db, write=True):
        item = load(db, project, number)
        if item.state != "approved":
            raise ValueError("仅可评测审核已通过的有效候选")
        if db.execute(
            "SELECT 1 FROM workflow_releases WHERE candidate=?", (number,)
        ).fetchone():
            raise ValueError("已发布版本的评测已冻结")
        if not allowed(item, policy, tools):
            raise ValueError("当前权限不允许直接执行全部步骤")
        original = demonstrated_calls(db, project, item.tasks[0])
        ticket = db.execute(
            "INSERT INTO workflow_evaluations(candidate,digest) VALUES(?,?)",
            (number, item.digest),
        ).lastrowid
    outcome = "error"
    before = after = 0
    try:
        fixture = await inputs(item, root, home.resolve())

        async def trial(arm, calls):
            payload = {
                "arm": arm,
                "steps": [(c.name, json.loads(c.arguments)) for c in calls],
                "inputs": fixture,
            }
            return await run_worker(_WORKER, payload, 8, modules=_MODULES)

        baseline = await trial("baseline", original)
        candidate = await trial("candidate", item.steps)
        before, after = baseline["calls"], candidate["calls"]
        passed = (
            baseline["digest"] == candidate["digest"]
            and baseline["steps"] == candidate["steps"] == before == len(item.steps)
            and after == 1
        )
        outcome = "passed" if passed else "mismatch"
    finally:
        # A failed retry supersedes an earlier pass. Never hold a writer during I/O.
        with open_state(home) as db, new_transaction(db, write=True):
            current = load(db, project, number)
            if current != item or not allowed(current, policy, tools):
                outcome = "invalid"
            db.execute(
                """UPDATE workflow_evaluations SET outcome=?,baseline_calls=?,candidate_calls=?
                WHERE number=?""",
                (outcome, before, after, ticket),
            )
    return WorkflowEvaluation(ticket, number, item.digest, outcome, before, after)
