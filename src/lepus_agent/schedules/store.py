"""Persist schedules separately from their individual Agent turns."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from lepus_agent.application.migrations import open_state
from lepus_agent.schedules.runtime import may_claim
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction


@dataclass(frozen=True)
class Schedule:
    number: int
    status: str
    next_at: datetime | None
    interval_seconds: int | None
    followup: bool = False


_COLUMNS = "number,status,next_at,interval_seconds"
_FIELDS = _COLUMNS + ",followup_key IS NOT NULL"


def _fields(db: sqlite3.Connection) -> str:
    return _FIELDS if schema_version(db) >= 66 else _COLUMNS + ",0"


def _plan(row) -> Schedule:
    number, status, due, interval, followup = row
    return Schedule(
        number,
        status,
        datetime.fromtimestamp(due, UTC) if due is not None else None,
        interval,
        bool(followup),
    )


def create_schedule(
    prompt: str,
    *,
    at: datetime,
    home: Path,
    workspace: Path,
    interval_seconds: int | None = None,
) -> Schedule:
    if (
        not isinstance(prompt, str)
        or not prompt.strip()
        or len(prompt.encode()) > 65536
    ):
        raise ValueError("计划问题不能为空或超过 64 KiB")
    if not isinstance(at, datetime) or at.utcoffset() is None:
        raise ValueError("请提供带时区的触发时间，例如 2030-03-01T08:30+08:00")
    if interval_seconds is not None and (
        type(interval_seconds) is not int or not 60 <= interval_seconds <= 365 * 86400
    ):
        raise ValueError("执行间隔应为 1 分钟至 365 天之间的整数秒")
    try:
        at = at.astimezone(UTC)
        datetime.fromtimestamp(at.timestamp() + (interval_seconds or 0), UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("触发时间超出范围") from exc
    with open_state(home) as db, new_transaction(db, write=True):
        row = db.execute(
            f"""INSERT INTO schedules(workspace,prompt,status,next_at,interval_seconds)
                VALUES (?,?,'active',?,?) RETURNING {_FIELDS}""",
            (str(workspace.resolve()), prompt, at.timestamp(), interval_seconds),
        ).fetchone()
        return _plan(row)


def save_followup(
    db: sqlite3.Connection,
    workspace: Path,
    turn_id: str,
    task: str,
    due: datetime,
    key: str,
    access: str,
) -> int:
    """Persist a confirmed one-shot request once, including across turn recovery."""
    with new_transaction(db, write=True):
        row = db.execute(
            """INSERT INTO schedules(workspace,prompt,status,next_at,followup_turn,
                                     followup_key,followup_access)
               VALUES (?,?,'active',?,?,?,?)
               ON CONFLICT(workspace,followup_turn,followup_key) WHERE followup_turn IS NOT NULL
               DO NOTHING RETURNING number""",
            (str(workspace), task, due.timestamp(), turn_id, key, access),
        ).fetchone()
        if row is None:
            raise ValueError("本轮已创建相同的跟进，未重复安排。请查看 /schedule list")
        return row[0]


def turn_followups(
    db: sqlite3.Connection, workspace: Path, turn_id: str
) -> list[Schedule]:
    return [
        _plan(row)
        for row in db.execute(
            f"SELECT {_FIELDS} FROM schedules WHERE workspace=? AND followup_turn=? ORDER BY number",
            (str(workspace), turn_id),
        )
    ]


def list_schedules(*, home: Path, workspace: Path) -> list[Schedule]:
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 34:
            return []
        return [
            _plan(row)
            for row in db.execute(
                f"SELECT {_fields(db)} FROM schedules WHERE workspace=? ORDER BY number DESC",
                (str(workspace.resolve()),),
            )
        ]


def due_plans(db: sqlite3.Connection, project: str, cutoff: float) -> list[int]:
    """Materialize the queue before dispatch so no query stays open while waiting."""
    return [
        n
        for (n,) in db.execute(
            """SELECT number FROM schedules WHERE workspace=? AND status='active'
           AND next_at<=? ORDER BY next_at,number""",
            (project, cutoff),
        )
    ]


def claim(
    db: sqlite3.Connection,
    project: str,
    number: int,
    now: float,
    *,
    runtime_id: str | None = None,
) -> tuple[str, str, str | None] | None:
    """Advance and record the slot together before making any external request."""
    with new_transaction(db, write=True):
        if runtime_id is not None and not may_claim(db, project, runtime_id):
            return None
        item = db.execute(
            """SELECT prompt,next_at,interval_seconds,followup_access FROM schedules
                WHERE workspace=? AND number=?
                AND status='active' AND next_at<=?""",
            (project, number, now),
        ).fetchone()
        if not item:
            return None
        prompt, due, interval, access = item
        if interval:
            # Another task may have taken several periods since the initial scan.
            due += ((now - due) // interval) * interval
            db.execute(
                "UPDATE schedules SET next_at=? WHERE number=?",
                (due + interval, number),
            )
        else:
            db.execute(
                "UPDATE schedules SET status='finished',prompt=NULL,next_at=NULL WHERE number=?",
                (number,),
            )
        session = uuid4().hex
        db.execute(
            """INSERT INTO schedule_runs(schedule_number,due_at,session_id,status)
                      VALUES (?,?,?,'running')""",
            (number, due, session),
        )
        db.execute(
            "INSERT INTO schedule_notices(workspace,session_id) VALUES(?,?)",
            (project, session),
        )
        return prompt, session, access


def validate_number(number: int) -> None:
    if type(number) is not int or not 0 < number < 1 << 63:
        raise ValueError("请输入有效计划编号")


def _change(number: int, status: str, home: Path, workspace: Path) -> Schedule:
    validate_number(number)
    with open_state(home) as db, new_transaction(db, write=True):
        row = db.execute(
            f"""UPDATE schedules SET status=:status,
                   prompt=CASE WHEN :status!='cancelled' THEN prompt END,
                   next_at=CASE WHEN :status!='cancelled' THEN next_at END
                WHERE number=:number AND workspace=:workspace
                  AND status IN ('active','paused') AND status!=:status
                RETURNING {_FIELDS}""",
            {"status": status, "number": number, "workspace": str(workspace.resolve())},
        ).fetchone()
        if not row:
            raise ValueError("当前项目没有该计划或状态已变化，请查看 /schedule list")
        return _plan(row)


def pause_schedule(number: int, *, home: Path, workspace: Path) -> Schedule:
    return _change(number, "paused", home, workspace)


def resume_schedule(number: int, *, home: Path, workspace: Path) -> Schedule:
    return _change(number, "active", home, workspace)


def cancel_schedule(number: int, *, home: Path, workspace: Path) -> Schedule:
    return _change(number, "cancelled", home, workspace)


def schedule_detail(
    number: int, *, home: Path, workspace: Path
) -> tuple[Schedule, str | None]:
    validate_number(number)
    with open_readonly(home) as db:
        if db is not None and schema_version(db) >= 34:
            row = db.execute(
                f"SELECT {_fields(db)},prompt FROM schedules WHERE number=? AND workspace=?",
                (number, str(workspace.resolve())),
            ).fetchone()
            if row:
                return _plan(row[:-1]), row[-1]
    raise ValueError("当前项目没有该计划")
