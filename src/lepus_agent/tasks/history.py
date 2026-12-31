"""Read durable progress without reopening a conversation or running a tool."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from time import time

from lepus_agent.observability.scope import scope_key
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.locks import lock_held
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction

from .evidence import Checkpoint, Evidence, ToolReceipt
from .verification import Verification, completion_outcome, verify


@dataclass(frozen=True)
class Task:
    number: int
    turn_id: str
    run_number: int | None
    status: str
    action: str
    step: int
    checkpoints: tuple[Checkpoint, ...]
    receipts: tuple[ToolReceipt, ...]
    resumable: bool = False
    expires_at: float | None = None
    feedback: str | None = None

    @property
    def verification(self) -> str:
        return verify(self.checkpoints, self.receipts).status

    @property
    def outcome(self) -> str:
        """Project what the evidence supports, including later sandbox decisions."""
        if self.status != "completed":
            return self.status
        return completion_outcome(
            self.verification, any(point.unmet for point in self.checkpoints)
        )

    @property
    def loop_period(self) -> int:
        return next((p.loop_period for p in self.checkpoints if p.loop_period), 0)


def _progress(db: sqlite3.Connection, turn: str, last: int):
    evidence = Evidence()
    for row in db.execute(
        """SELECT id,kind,step,timestamp,tool_name,tool_call_id,detail,
                  CASE WHEN w.revision IS NOT NULL THEN 'uncertain' ELSE r.state END
           FROM run_events
           LEFT JOIN sandbox_receipts r ON r.event_id=run_events.id
           LEFT JOIN sandbox_writes w ON w.revision=r.revision
           WHERE turn_id=? AND id<=?
             AND (kind LIKE 'turn.%' OR kind LIKE 'model.%' OR kind LIKE 'tool.%' OR kind LIKE 'task.%')
           ORDER BY id""",
        (turn, last),
    ):
        evidence.add(*row)
    return tuple(evidence.checkpoints), evidence.receipts


def current_verification(db: sqlite3.Connection, turn: str) -> Verification:
    """Read only this turn's receipts, including the latest sandbox review state."""
    if schema_version(db) < 32:
        return Verification()
    (last,) = db.execute(
        "SELECT last_event FROM task_checkpoints WHERE turn_id=?", (turn,)
    ).fetchone()
    points, receipts = _progress(db, turn, last)
    return verify(points, tuple(receipts.values()))


def _action(status: str, receipts: tuple[ToolReceipt, ...], resumable: bool) -> str:
    if status in {"running", "waiting"}:
        return "wait"
    for receipt in receipts:
        if resumable and receipt.needs_confirmation:
            return "review"
        if receipt.effect == "read" or receipt.outcome in {
            "denied",
            "skipped",
            "confirmed",
        }:
            continue
        if receipt.effect == "sandbox":
            if receipt.change in {"pending", "uncertain"}:
                return "review"
            if receipt.change != "applied":
                continue
        if receipt.outcome != "succeeded" or (status != "completed" and not resumable):
            return "review"
    if resumable:
        return "resume"
    return "done" if status == "completed" else "continue"


def _tasks(home: Path, workspace: Path, number: int | None, limit: int) -> list[Task]:
    project = str(workspace.resolve())
    with open_readonly(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_checkpoints'"
            ).fetchone()
        ):
            return []
        with new_transaction(db, write=False):
            expiry = (
                "(SELECT expires FROM task_snapshots WHERE turn_id=t.turn_id)"
                if schema_version(db) >= 33
                else "NULL"
            )
            feedback = "t.feedback" if schema_version(db) >= 73 else "NULL"
            rows = db.execute(
                f"""SELECT t.number,t.turn_id,t.status,t.step,t.last_event,
                     (SELECT max(r.number) FROM diagnostic_runs r
                       WHERE r.turn_id=t.turn_id AND r.workspace_key=?),t.lock_name,{expiry},{feedback}
                   FROM task_checkpoints t
                   WHERE t.workspace=? AND (? IS NULL OR t.number=?)
                   ORDER BY t.number DESC LIMIT ?""",
                (scope_key(project), project, number, number, limit),
            )
            result = []
            for (
                identifier,
                turn,
                status,
                step,
                last,
                run,
                lock_name,
                expires,
                rating,
            ) in rows:
                if status in {"running", "waiting"} and not lock_held(home, lock_name):
                    status = "interrupted"
                points, by_call = _progress(db, turn, last)
                receipts = tuple(by_call.values())
                resumable = expires is not None and expires > time()
                if (
                    expires is not None
                    and not resumable
                    and status not in {"running", "waiting"}
                ):
                    status = "expired"
                result.append(
                    Task(
                        identifier,
                        turn,
                        run,
                        status,
                        _action(status, receipts, resumable),
                        step,
                        points,
                        receipts,
                        resumable,
                        expires,
                        rating,
                    )
                )
            return result


def list_tasks(*, home: Path, workspace: Path, limit: int = 10) -> list[Task]:
    """Most recent tasks in one workspace, independent of optional diagnostics."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("任务数量应为 1～100")
    return _tasks(home, workspace, None, limit)


def read_task(*, home: Path, workspace: Path, number: int) -> Task | None:
    if type(number) is not int or not 1 <= number < 1 << 63:
        raise ValueError("请输入有效任务编号")
    return next(iter(_tasks(home, workspace, number, 1)), None)
