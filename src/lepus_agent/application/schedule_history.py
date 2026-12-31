"""Associate each claimed occurrence with its first committed task, even after a crash."""

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import time

from lepus_agent.observability.scope import scope_key
from lepus_agent.schedules.dispatch import WorkMode, eligibility
from lepus_agent.schedules.store import validate_number
from lepus_agent.schedules.watch import acknowledge
from lepus_agent.sessions.history import read_answer
from lepus_agent.storage.database import STATE_FILE, open_readonly
from lepus_agent.storage.locks import lock_held
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction

from .migrations import open_state, validate_home


def dispatch_lock(workspace: Path) -> str:
    return "schedules-" + scope_key(str(workspace.resolve()))


@dataclass(frozen=True)
class ScheduleRun:
    schedule_number: int
    due_at: datetime
    status: str
    task_number: int | None
    outcome: str | None = None


# A user can reopen the generated conversation later. Only the original turn
# belongs to this occurrence, even if the worker died before recording its exit.
_OCCURRENCE = """JOIN schedules s ON s.number=r.schedule_number
    LEFT JOIN task_checkpoints t ON t.workspace=s.workspace AND t.turn_id=(
        SELECT e.turn_id FROM run_events e WHERE e.session_id=r.session_id AND e.kind='turn.started'
        ORDER BY e.id LIMIT 1)
    LEFT JOIN run_events last ON last.id=t.last_event
    LEFT JOIN task_snapshots checkpoint ON checkpoint.turn_id=t.turn_id"""
_JOIN = "FROM schedule_runs r " + _OCCURRENCE


def finish(db: sqlite3.Connection, number: int, session: str, status: str) -> None:
    with new_transaction(db, write=True):
        task = db.execute(
            f"SELECT t.status,last.kind,last.detail {_JOIN} WHERE r.session_id=?",
            (session,),
        ).fetchone()
        if task and task[0] == "completed":
            status = "completed"
        elif task and task[1:] == ("task.paused", "ReviewRequired"):
            status = "review"
        accepted = bool(task and task[0] == "completed" and task[2] is None)
        watched = acknowledge(db, session, accepted)
        db.execute(
            "UPDATE schedule_runs SET status=? WHERE session_id=?", (status, session)
        )
        if status != "completed" or (watched and not accepted):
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


def _run(
    home, workspace, number, due, state, task, task_state, outcome, expires
) -> ScheduleRun:
    if state == "review":
        if task_state in {"completed", "discarded", "expired"}:
            state = task_state
        elif task_state not in {"running", "waiting"} and (
            expires is None or expires <= time()
        ):
            state = "expired"
    if state == "running":
        if task_state == "completed":
            state = "completed"
        elif not lock_held(home, dispatch_lock(workspace)):
            state = "interrupted"
    return ScheduleRun(
        number,
        datetime.fromtimestamp(due, UTC),
        state,
        task,
        (outcome or "answered") if task_state == "completed" else None,
    )


def belongs_to_plan(number: int, *, home: Path, workspace: Path) -> bool:
    """Only a schedule's original task should leave the current chat selected."""
    with open_readonly(home) as db:
        return bool(
            db
            and schema_version(db) >= 34
            and db.execute(
                f"SELECT 1 {_JOIN} WHERE t.number=? AND s.workspace=?",
                (number, str(workspace.resolve())),
            ).fetchone()
        )


def claimed_run(
    db: sqlite3.Connection, home: Path, workspace: Path, session: str
) -> ScheduleRun:
    """Resolve this claim, even if a concurrent local delivery has completed since."""
    row = db.execute(
        f"""SELECT s.number,r.due_at,r.status,t.number,t.status,last.detail,checkpoint.expires {_JOIN}
        WHERE s.workspace=? AND r.session_id=?""",
        (str(workspace), session),
    ).fetchone()
    return _run(home, workspace, *row)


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
            f"""SELECT r.due_at,r.status,t.number,t.status,last.detail,checkpoint.expires {_JOIN}
            WHERE s.workspace=? AND s.number=? ORDER BY r.due_at DESC LIMIT ?""",
            (str(workspace.resolve()), number, limit),
        )
        return [_run(home, workspace, number, *row) for row in rows]


@dataclass(frozen=True)
class ScheduleNotice:
    number: int
    run: ScheduleRun
    unread: bool
    answer: str | None = field(default=None, repr=False)
    event_text: str | None = field(default=None, repr=False)


# Walk the small, project-local index before resolving individual task receipts.
_NOTICES = f"""SELECT n.number,n.unread,t.turn_id,r.session_id,r.schedule_number,
              r.due_at,r.status,t.number,t.status,last.detail,checkpoint.expires
              FROM schedule_notices n CROSS JOIN schedule_runs r ON r.session_id=n.session_id
              {_OCCURRENCE}
              WHERE n.workspace=? AND s.workspace=n.workspace"""


def list_schedule_notices(
    *,
    home: Path,
    workspace: Path,
    unread_only: bool = True,
    review_only: bool = False,
    limit: int = 20,
    before: int | None = None,
) -> list[ScheduleNotice]:
    """Newest first. A claim becomes visible only after its outcome is known."""
    if (
        type(unread_only) is not bool
        or type(review_only) is not bool
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        raise ValueError("通知数量应为 1～100，筛选选项应为布尔值")
    if before is not None:
        validate_number(before)
    validate_home(home)
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 65:
            return []
        query = _NOTICES + (" AND n.unread=1" if unread_only else "")
        if review_only:
            query += " AND r.status='review'"
        args = [str(workspace.resolve())]
        if before is not None:
            query += " AND n.number<?"
            args.append(before)
        rows = db.execute(query + " ORDER BY n.number DESC", args)
        result = []
        for number, unread, _, _, *values in rows:
            run = _run(home, workspace, *values)
            if run.status != "running" and (not review_only or run.status == "review"):
                result.append(ScheduleNotice(number, run, bool(unread)))
                if len(result) == limit:
                    break
        return result


def read_schedule_notice(
    number: int, *, home: Path, workspace: Path, mark_read: bool = False
) -> ScheduleNotice:
    """Read the original answer, never the latest reply or a previous success."""
    validate_number(number)
    if type(mark_read) is not bool:
        raise ValueError("mark_read 应为布尔值")
    missing = "当前项目没有这条可读通知"
    validate_home(home)
    if not (home / STATE_FILE).is_file():
        raise ValueError(missing)
    with open_state(home) if mark_read else open_readonly(home) as db:
        if db is None or schema_version(db) < 65:
            raise ValueError(missing)
        with new_transaction(db, write=mark_read):
            row = db.execute(
                _NOTICES + " AND n.number=?", (str(workspace.resolve()), number)
            ).fetchone()
            if not row:
                raise ValueError(missing)
            _, unread, turn, session, *values = row
            run = _run(home, workspace, *values)
            if run.status == "running":
                raise ValueError(missing)
            answer = _answer(db, workspace, turn, session, run.status)
            if mark_read and unread:
                db.execute(
                    "UPDATE schedule_notices SET unread=0 WHERE number=?", (number,)
                )
            event = None
            if schema_version(db) >= 76:
                event = db.execute(
                    """SELECT d.body FROM incoming_events i JOIN schedule_deliveries d USING(session_id)
                   WHERE i.session_id=?""",
                    (session,),
                ).fetchone()
            return ScheduleNotice(
                number,
                run,
                bool(unread) and not mark_read,
                answer,
                event[0] if event else None,
            )


def _answer(
    db, workspace: Path, turn: str | None, session: str, status: str
) -> str | None:
    if status in {"reminded", "changed", "inaccessible", "received"}:
        row = db.execute(
            "SELECT body FROM schedule_deliveries WHERE session_id=?", (session,)
        ).fetchone()
        return row[0] if row else None
    return read_answer(db, workspace, turn) if turn and status == "completed" else None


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
                f"""SELECT t.turn_id,r.session_id,r.status,t.status {_JOIN}
                WHERE s.workspace=? AND s.number=? AND (? IS NULL OR t.number=?)
                ORDER BY r.due_at DESC LIMIT 1""",
                (str(workspace.resolve()), number, task_number, task_number),
            ).fetchone()
            if row:
                turn, session, status, task_status = row
                answer = _answer(
                    db,
                    workspace,
                    turn,
                    session,
                    "completed" if task_status == "completed" else status,
                )
                if answer is not None:
                    return answer
    raise ValueError("当前项目的这次计划执行没有已保存的回答")


def has_work(
    home: Path,
    workspace: Path,
    cutoff: float,
    *,
    mode: WorkMode = "all",
) -> bool:
    """Do not construct an SDK client or create a profile while idle."""
    project = str(workspace.resolve())
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 34:
            return False
        eligible = eligibility(mode) if schema_version(db) >= 70 else ""
        due = db.execute(
            f"""SELECT 1 FROM schedules WHERE workspace=? AND status='active'
                 AND next_at<=?{eligible} LIMIT 1""",
            (project, cutoff),
        ).fetchone()
        if due or mode == "model":
            return bool(due)
        return (
            db.execute(
                """SELECT 1 FROM schedule_runs r JOIN schedules s ON r.schedule_number=s.number
               WHERE s.workspace=? AND r.status='running' LIMIT 1""",
                (project,),
            ).fetchone()
            is not None
        )
