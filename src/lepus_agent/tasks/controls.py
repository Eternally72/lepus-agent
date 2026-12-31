"""Manual decisions for stopped tasks. No model or tool can grant these."""

from pathlib import Path

from lepus_agent.application.migrations import open_state
from lepus_agent.events import RunEvent
from lepus_agent.sessions.events import append_event
from lepus_agent.sessions.locks import session_lock
from lepus_agent.storage.transaction import new_transaction

from .snapshots import Journal, task_target


def resolve_task(
    number: int,
    decision: str,
    *,
    home: Path,
    workspace: Path,
    expected_event: int | None = None,
) -> None:
    """Record a human check, never authorize a retry of the original request."""
    if decision not in ("done", "skip"):
        raise ValueError("核对结果应为 done 或 skip")
    session, _ = task_target(number, home=home, workspace=workspace)
    with (
        session_lock(home, session, workspace),
        open_state(home) as db,
        new_transaction(db, write=True),
    ):
        journal = Journal.restore(
            db, workspace, session, number, expected_event=expected_event
        )
        pending = journal.uncertain()
        if not pending:
            raise ValueError("没有需要核对的操作")
        call, receipt = pending
        if receipt.change == "uncertain":
            raise ValueError("请先通过 /sandbox check 核对写回结果")
        event = RunEvent(
            "task.confirmed" if decision == "done" else "task.skipped",
            session,
            journal.turn_id,
            step=receipt.step,
            tool_name=receipt.tool,
            tool_call_id=call.id,
        )
        position = append_event(db, event, workspace)
        db.execute(
            "UPDATE task_checkpoints SET last_event=?,status='paused' WHERE number=?",
            (position, number),
        )


def record_task_feedback(
    number: int, rating: str | None, *, home: Path, workspace: Path
) -> None:
    """Rate the result without changing the conversation, permissions or tool receipts."""
    if type(number) is not int or not 0 < number < 1 << 63:
        raise ValueError("请输入有效任务编号")
    if rating not in ("helpful", "unhelpful", None):
        raise ValueError("任务评价应为 helpful、unhelpful 或 None")
    with open_state(home) as db, new_transaction(db, write=True):
        if not db.execute(
            """UPDATE task_checkpoints SET feedback=? WHERE workspace=? AND number=?
               AND status='completed'""",
            (rating, str(workspace.resolve()), number),
        ).rowcount:
            raise ValueError("只能评价当前项目中已保存回答的任务")
