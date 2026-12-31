"""Persist schedules separately from their individual Agent turns."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import time

from lepus_agent.application.migrations import open_state
from lepus_agent.learning.sources import sensitive
from lepus_agent.schedules.calendar import Daily, validate_limit
from lepus_agent.schedules.incoming import validate_topic
from lepus_agent.schedules.watch import WatchedFile, inspect_file
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction
from lepus_agent.tools import ToolPolicy


@dataclass(frozen=True)
class Schedule:
    number: int
    status: str
    next_at: datetime | None
    interval_seconds: int | None
    followup: bool = False
    kind: str = "agent"
    calendar: Daily | None = None
    max_runs: int | None = None
    remaining: int | None = None
    topic: str | None = None


_COLUMNS = "number,status,next_at,interval_seconds"
_PREVIOUS = _COLUMNS + ",followup_key IS NOT NULL"
_KINDS = _PREVIOUS + ",kind,calendar"
_LIMITED = _KINDS + ",max_runs,remaining"
_FIELDS = _LIMITED + ",topic"


def _fields(db: sqlite3.Connection) -> str:
    version = schema_version(db)
    if version >= 76:
        return _FIELDS
    if version >= 74:
        return _LIMITED + ",NULL"
    if version >= 70:
        return _KINDS + ",NULL,NULL,NULL"
    return (
        _PREVIOUS if version >= 66 else _COLUMNS + ",0"
    ) + ",'agent',NULL,NULL,NULL,NULL"


def _plan(row) -> Schedule:
    (
        number,
        status,
        due,
        interval,
        followup,
        kind,
        calendar,
        max_runs,
        remaining,
        topic,
    ) = row
    return Schedule(
        number,
        status,
        datetime.fromtimestamp(due, UTC) if due is not None else None,
        interval,
        bool(followup),
        kind,
        Daily.load(calendar),
        max_runs,
        remaining,
        topic,
    )


def create_schedule(
    prompt: str,
    *,
    at: datetime,
    home: Path,
    workspace: Path,
    interval_seconds: int | None = None,
    calendar: Daily | None = None,
    review: bool = False,
    max_runs: int | None = None,
) -> Schedule:
    if type(review) is not bool:
        raise ValueError("review 应为布尔值")
    return _create(
        prompt,
        at,
        home,
        workspace,
        interval_seconds,
        calendar,
        "review" if review else "agent",
        max_runs=max_runs,
    )


def create_reminder(
    text: str,
    *,
    at: datetime,
    home: Path,
    workspace: Path,
    interval_seconds: int | None = None,
    calendar: Daily | None = None,
    max_runs: int | None = None,
) -> Schedule:
    """Store a local message. It will never enter a model conversation."""
    return _create(
        text,
        at,
        home,
        workspace,
        interval_seconds,
        calendar,
        "reminder",
        max_runs=max_runs,
    )


def create_event_trigger(
    topic: str,
    *,
    home: Path,
    workspace: Path,
    max_runs: int | None = None,
    question: str | None = None,
) -> Schedule:
    """Explicitly opt in to model analysis. Without a question delivery stays local."""
    validate_topic(topic)
    kind = "event_notice"
    if question is not None:
        if (
            not isinstance(question, str)
            or not question.strip()
            or len(question) > 1200
            or not question.isprintable()
            or sensitive(question)
        ):
            raise ValueError("事件问题须为 1 至 1200 字的单行文本，请勿包含凭据")
        kind = "event_task"
        if max_runs is None:
            max_runs = 1
    validate_limit(max_runs, recurring=True)
    project = str(workspace.resolve())
    with open_state(home) as db, new_transaction(db, write=True):
        row = db.execute(
            f"""
            INSERT INTO schedules(workspace,status,kind,topic,max_runs,remaining,prompt)
            VALUES(?,'active',?,?,?,?,?) ON CONFLICT DO NOTHING RETURNING {_FIELDS}
        """,
            (project, kind, topic, max_runs, max_runs, question),
        ).fetchone()
        if not row:
            raise ValueError("这个来源已有计划，请先查看 /schedule list")
        return _plan(row)


def create_file_watch(
    path: str,
    *,
    at: datetime,
    home: Path,
    workspace: Path,
    interval_seconds: int = 300,
    question: str | None = None,
    max_runs: int | None = None,
    policy: ToolPolicy | None = None,
) -> Schedule:
    """Start with the current contents as baseline. Only a future change can trigger."""
    if type(interval_seconds) is not int:
        raise ValueError("请指定监控间隔")
    watched = inspect_file(path, workspace, home, policy)
    return _create(
        question if question is not None else path,
        at,
        home,
        workspace,
        interval_seconds,
        None,
        "file_task" if question is not None else "file_notice",
        watched,
        max_runs=max_runs,
    )


def _create(
    prompt: str,
    at: datetime,
    home: Path,
    workspace: Path,
    interval_seconds: int | None,
    calendar: Daily | None,
    kind: str,
    watched: WatchedFile | None = None,
    *,
    max_runs: int | None = None,
) -> Schedule:
    validate_limit(
        max_runs, recurring=calendar is not None or interval_seconds is not None
    )
    if calendar is not None and (
        not isinstance(calendar, Daily) or interval_seconds is not None
    ):
        raise ValueError("日历计划和固定间隔不能同时使用")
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
        due = calendar.occurrence(at.timestamp()) if calendar else at.timestamp()
        datetime.fromtimestamp(due + (interval_seconds or 0), UTC)
        if calendar:
            calendar.occurrence(due, inclusive=False)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("触发时间超出范围") from exc
    with open_state(home) as db, new_transaction(db, write=True):
        row = db.execute(
            f"""INSERT INTO schedules(workspace,prompt,status,next_at,interval_seconds,kind,calendar,max_runs,remaining)
                VALUES (?,?,'active',?,?,?,?,?,?) RETURNING {_FIELDS}""",
            (
                str(workspace.resolve()),
                prompt,
                due,
                interval_seconds,
                kind,
                calendar.pack() if calendar else None,
                max_runs,
                max_runs,
            ),
        ).fetchone()
        if watched:
            db.execute(
                "INSERT INTO schedule_files(number,path,root,digest) VALUES(?,?,?,?)",
                (row[0], watched.snapshot.path, watched.root, watched.digest),
            )
        return _plan(row)


def save_followup(
    db: sqlite3.Connection,
    workspace: Path,
    turn_id: str,
    task: str,
    due: datetime,
    key: str,
    access: str | None,
    *,
    calendar: Daily | None = None,
    max_runs: int | None = None,
) -> int:
    """Only local reminders can recur. A recovery cannot re-arm a past request."""
    if access is not None and calendar is not None:
        raise ValueError("模型只能申请一次只读跟进")
    validate_limit(max_runs, recurring=calendar is not None)
    with new_transaction(db, write=True):
        row = db.execute(
            """INSERT INTO schedules(workspace,prompt,status,next_at,followup_turn,
                                     followup_key,followup_access,kind,calendar,max_runs,remaining)
               VALUES (?,?,'active',?,?,?,?,?,?,?,?)
               ON CONFLICT(workspace,followup_turn,followup_key) WHERE followup_turn IS NOT NULL
               DO NOTHING RETURNING number""",
            (
                str(workspace),
                task,
                due.timestamp(),
                turn_id,
                key,
                access or "{}",
                "reminder" if access is None else "agent",
                calendar.pack() if calendar else None,
                max_runs,
                max_runs,
            ),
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


def validate_number(number: int) -> None:
    if type(number) is not int or not 0 < number < 1 << 63:
        raise ValueError("请输入有效计划编号")


def _change(number: int, status: str, home: Path, workspace: Path) -> Schedule:
    validate_number(number)
    project = str(workspace.resolve())
    with open_state(home) as db, new_transaction(db, write=True):
        if status == "active" and (
            pending := db.execute(
                """SELECT t.number FROM schedule_runs r JOIN schedules s ON s.number=r.schedule_number
                JOIN run_events e ON e.session_id=r.session_id AND e.kind='turn.started'
                JOIN task_checkpoints t ON t.turn_id=e.turn_id
                JOIN task_snapshots c ON c.turn_id=t.turn_id
                WHERE s.number=? AND s.workspace=? AND r.status='review'
                AND (c.expires>? OR t.status IN ('running','waiting')) LIMIT 1""",
                (number, project, time()),
            ).fetchone()
        ):
            raise ValueError(
                f"上次执行还在等待确认。请先 /task resume {pending[0]} 或 /task discard {pending[0]}"
            )
        row = db.execute(
            f"""UPDATE schedules SET status=:status,
                   prompt=CASE WHEN :status!='cancelled' THEN prompt END,
                   next_at=CASE WHEN :status!='cancelled' THEN next_at END
                WHERE number=:number AND workspace=:workspace
                  AND status IN ('active','paused') AND status!=:status
                RETURNING {_FIELDS}""",
            {"status": status, "number": number, "workspace": project},
        ).fetchone()
        if not row:
            raise ValueError("当前项目没有该计划或状态已变化，请查看 /schedule list")
        if status == "cancelled":
            db.execute("DELETE FROM schedule_files WHERE number=?", (number,))
            db.execute(
                "UPDATE incoming_events SET body=NULL WHERE schedule_number=? AND body IS NOT NULL",
                (number,),
            )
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
                plan, prompt = _plan(row[:-1]), row[-1]
                if plan.kind == "file_task" and prompt:
                    (path,) = db.execute(
                        "SELECT path FROM schedule_files WHERE number=?", (number,)
                    ).fetchone()
                    prompt = f"{path} · {prompt}"
                return plan, prompt
    raise ValueError("当前项目没有该计划")
