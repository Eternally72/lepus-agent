"""Claim a due slot once, together with its local delivery or pending model work."""

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Literal
from uuid import uuid4

from lepus_agent.storage.transaction import new_transaction
from lepus_agent.tools.read_file import FileSnapshot

from . import incoming
from .calendar import Daily
from .runtime import may_claim
from .watch import Change

type WorkMode = Literal["all", "local", "model"]


def eligibility(mode: WorkMode, *, inspect_files: bool = False) -> str:
    """Keep readiness checks and batch selection on the same schedule kinds."""
    if mode == "model":
        return " AND kind IN ('agent','review','file_task','event_task')"
    if mode == "local":
        # A changed file needs a model, but an unchanged poll can advance locally.
        if inspect_files:
            return " AND kind IN ('reminder','file_notice','event_notice','file_task')"
        return " AND kind IN ('reminder','file_notice','event_notice')"
    return ""


@dataclass(frozen=True)
class Occurrence:
    session: str
    prompt: str | None = field(default=None, repr=False)
    access: str | None = field(default=None, repr=False)
    file: FileSnapshot | None = field(default=None, repr=False)
    data_only: bool = False


def due_plans(
    db: sqlite3.Connection, project: str, cutoff: float, mode: WorkMode
) -> list[tuple[int, str]]:
    """Never leave a cursor open over a model call."""
    rows = db.execute(
        f"""SELECT number,kind FROM schedules WHERE workspace=? AND status='active'
            AND next_at<=?{eligibility(mode, inspect_files=True)} ORDER BY next_at,number""",
        (project, cutoff),
    ).fetchall()
    return _expand_events(db, rows)


def _expand_events(
    db: sqlite3.Connection, rows: list[tuple[int, str]]
) -> list[tuple[int, str]]:
    due = []
    for number, kind in rows:
        count = incoming.batch_size(db, number) if kind == "event_notice" else 1
        due.extend([(number, kind)] * count)
    return due


def _advance(
    db: sqlite3.Connection,
    number: int,
    due: float,
    now: float,
    interval: int | None,
    packed: str | None,
) -> float:
    if calendar := Daily.load(packed):
        due = max(due, calendar.occurrence(now, previous=True))
        db.execute(
            "UPDATE schedules SET next_at=? WHERE number=?",
            (calendar.occurrence(now, inclusive=False), number),
        )
    elif interval:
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
    return due


def _record(
    db: sqlite3.Connection,
    project: str,
    number: int,
    due: float,
    session: str,
    status: str,
    body: str | None = None,
) -> None:
    db.execute(
        "INSERT INTO schedule_runs(schedule_number,due_at,session_id,status) VALUES (?,?,?,?)",
        (number, due, session, status),
    )
    db.execute(
        "INSERT INTO schedule_notices(workspace,session_id) VALUES(?,?)",
        (project, session),
    )
    if body is not None:
        db.execute(
            "INSERT INTO schedule_deliveries(session_id,body) VALUES(?,?)",
            (session, body),
        )


def claim(
    db: sqlite3.Connection,
    project: str,
    number: int,
    now: float,
    *,
    runtime_id: str | None = None,
    local_only: bool = False,
    change: Change | None = None,
    review_access: str | None = None,
) -> Occurrence | None:
    with new_transaction(db, write=True):
        if runtime_id is not None and not may_claim(db, project, runtime_id):
            return None
        item = db.execute(
            """SELECT prompt,next_at,interval_seconds,followup_access,kind,calendar,remaining FROM schedules
                WHERE workspace=? AND number=? AND status='active' AND next_at<=?""",
            (project, number, now),
        ).fetchone()
        if not item:
            return None
        prompt, due, interval, access, kind, packed, remaining = item
        if kind in ("file_task", "file_notice") and change is None:
            return None
        if local_only and (
            kind in {"agent", "review", "event_task"}
            or (kind == "file_task" and change.state == "changed")
        ):
            return None
        if kind in ("event_notice", "event_task"):
            event, body, due = incoming.take(db, number, due)
        else:
            due = _advance(db, number, due, now, interval, packed)
        if change and change.state == "unchanged":
            return None
        # A slot spends its allowance at claim, even if the provider later fails.
        # Polls without a new readable snapshot do not consume a delivery.
        if remaining is not None and (change is None or change.state == "changed"):
            db.execute(
                """UPDATE schedules SET remaining=remaining-1,
                    status=CASE WHEN remaining=1 THEN 'finished' ELSE status END,
                    next_at=CASE WHEN remaining>1 THEN next_at END,
                    prompt=CASE WHEN remaining>1 THEN prompt END
                    WHERE number=?""",
                (number,),
            )
        session = uuid4().hex
        if kind in ("event_notice", "event_task"):
            analyze = kind == "event_task"
            _record(
                db,
                project,
                number,
                due,
                session,
                "running" if analyze else "received",
                body,
            )
            incoming.acknowledge(db, number, event, session)
            request = (
                json.dumps({"question": prompt, "data": body}, ensure_ascii=False)
                if analyze
                else None
            )
            return Occurrence(session, request, data_only=analyze)
        if kind == "reminder":
            _record(db, project, number, due, session, "reminded", prompt)
            return Occurrence(session)
        if change:
            watched = change.current
            if not watched:
                db.execute(
                    "UPDATE schedules SET status='paused' WHERE number=?", (number,)
                )
                _record(
                    db,
                    project,
                    number,
                    due,
                    session,
                    "inaccessible",
                    "请检查文件路径、格式和读取权限。恢复计划后将重新检查。",
                )
                return Occurrence(session)
            path = watched.snapshot.path
            if kind == "file_notice":
                db.execute(
                    "UPDATE schedule_files SET digest=? WHERE number=?",
                    (watched.digest, number),
                )
                _record(
                    db,
                    project,
                    number,
                    due,
                    session,
                    "changed",
                    f"文件有新内容 · {path}",
                )
                return Occurrence(session)
            db.execute(
                "UPDATE schedule_files SET pending=?,pending_session=? WHERE number=?",
                (watched.digest, session, number),
            )
            _record(db, project, number, due, session, "running")
            return Occurrence(
                session,
                f"请先用 read_file 阅读本次变更的文件 {path}。\n{prompt}",
                file=watched.snapshot,
            )
        _record(db, project, number, due, session, "running")
        if kind == "review":
            if not review_access:
                raise ValueError("缺少计划审核范围")
            db.execute(
                "UPDATE schedule_runs SET review_access=? WHERE session_id=?",
                (review_access, session),
            )
        return Occurrence(session, prompt, access)


def deliver_local(
    db: sqlite3.Connection, project: str, instance: str, now: float
) -> None:
    """Only local reminders and event receipts may bypass a worker waiting for a provider.

    Never acquire the model dispatch lock, recover its in-flight turns, or
    read files here. claim rechecks sleep, stop and due time in its transaction.
    """
    due = db.execute(
        """SELECT number,kind FROM schedules WHERE workspace=? AND status='active'
           AND next_at<=? AND kind IN ('reminder','event_notice') ORDER BY next_at,number""",
        (project, now),
    ).fetchall()
    for number, _ in _expand_events(db, due):
        claim(db, project, number, now, runtime_id=instance, local_only=True)
