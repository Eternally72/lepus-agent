"""Associate each claimed occurrence with its first committed task, even after a crash."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from lepus_agent.observability.scope import scope_key
from lepus_agent.schedules.store import validate_number
from lepus_agent.sessions.history import read_answer
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.locks import lock_held
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction


def dispatch_lock(workspace: Path) -> str:
    return "schedules-" + scope_key(str(workspace.resolve()))


@dataclass(frozen=True)
class ScheduleRun:
    schedule_number: int
    due_at: datetime
    status: str
    task_number: int | None


# A user can reopen the generated conversation later. Only the original turn
# belongs to this occurrence, even if the worker died before recording its exit.
_JOIN = """FROM schedule_runs r JOIN schedules s ON s.number=r.schedule_number
    LEFT JOIN task_checkpoints t ON t.workspace=s.workspace AND t.turn_id=(
        SELECT e.turn_id FROM run_events e WHERE e.session_id=r.session_id AND e.kind='turn.started'
        ORDER BY e.id LIMIT 1)"""


def finish(db: sqlite3.Connection, number: int, session: str, status: str) -> None:
    with new_transaction(db, write=True):
        if (
            status != "completed"
            and db.execute(
                f"SELECT 1 {_JOIN} WHERE r.session_id=? AND t.status='completed'",
                (session,),
            ).fetchone()
        ):
            status = "completed"
        db.execute(
            "UPDATE schedule_runs SET status=? WHERE session_id=?", (status, session)
        )
        if status != "completed":
            db.execute(
                "UPDATE schedules SET status='paused' WHERE number=? AND status='active'",
                (number,),
            )


def recover(db: sqlite3.Connection, project: str) -> None:
    """Only the project lock holder can conclude that a former worker died."""
    stale = db.execute(
        """SELECT s.number,r.session_id FROM schedule_runs r
        JOIN schedules s ON s.number=r.schedule_number WHERE s.workspace=? AND r.status='running'""",
        (project,),
    ).fetchall()
    for number, session in stale:
        finish(db, number, session, "interrupted")


def list_schedule_runs(
    number: int, *, home: Path, workspace: Path, limit: int = 10
) -> list[ScheduleRun]:
    validate_number(number)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("执行记录数量应为 1～100")
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 34:
            return []
        rows = db.execute(
            f"""SELECT r.due_at,r.status,t.number,t.status {_JOIN}
            WHERE s.workspace=? AND s.number=? ORDER BY r.due_at DESC LIMIT ?""",
            (str(workspace.resolve()), number, limit),
        )
        result = []
        for due, state, task, task_state in rows:
            if state == "running":
                if task_state == "completed":
                    state = "completed"
                elif not lock_held(home, dispatch_lock(workspace)):
                    state = "interrupted"
            result.append(
                ScheduleRun(number, datetime.fromtimestamp(due, UTC), state, task)
            )
        return result


def schedule_result(
    number: int, *, home: Path, workspace: Path, task_number: int | None = None
) -> str:
    """Read a specific answer without copying the conversation into the schedule."""
    validate_number(number)
    if task_number is not None:
        validate_number(task_number)
    with open_readonly(home) as db:
        if db is not None and schema_version(db) >= 34:
            row = db.execute(
                f"""SELECT t.turn_id {_JOIN}
                WHERE s.workspace=? AND s.number=? AND (? IS NULL OR t.number=?)
                ORDER BY r.due_at DESC LIMIT 1""",
                (str(workspace.resolve()), number, task_number, task_number),
            ).fetchone()
            if row and row[0] is not None:
                answer = read_answer(db, workspace, row[0])
                if answer is not None:
                    return answer
    raise ValueError("当前项目的这次计划执行没有已保存的回答")


def has_work(home: Path, workspace: Path, cutoff: float) -> bool:
    """Do not construct an SDK client or create a profile while idle."""
    project = str(workspace.resolve())
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 34:
            return False
        return (
            db.execute(
                """SELECT 1 FROM schedules WHERE workspace=? AND status='active' AND next_at<=?
                UNION ALL SELECT 1 FROM schedule_runs r JOIN schedules s ON r.schedule_number=s.number
                    WHERE s.workspace=? AND r.status='running' LIMIT 1""",
                (project, cutoff, project),
            ).fetchone()
            is not None
        )
