"""Workspace-scoped controls for a local scheduler. Process ownership is a file lock."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from lepus_agent.application.migrations import open_state, validate_home
from lepus_agent.observability.scope import scope_key
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.locks import lock_held
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction


@dataclass(frozen=True)
class RuntimeStatus:
    state: str
    wake_at: datetime | None = None
    heartbeat: datetime | None = None
    busy: bool = False
    active_plans: int = 0
    paused_plans: int = 0
    unread: int = 0
    next_at: datetime | None = None
    queued_events: int = 0


def worker_lock(workspace: Path) -> str:
    return "personal-" + scope_key(str(workspace.resolve()))


def runtime_status(*, home: Path, workspace: Path) -> RuntimeStatus:
    """Reading status must not initialize a profile, upgrade it or start anything."""
    validate_home(home)
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 34:
            return RuntimeStatus("stopped")
        project = str(workspace.resolve())
        with new_transaction(db, write=False):
            active, paused, due = db.execute(
                """SELECT count(*) FILTER (WHERE status='active'),
                          count(*) FILTER (WHERE status='paused'),
                          min(next_at) FILTER (WHERE status='active')
                   FROM schedules WHERE workspace=? AND status IN ('active','paused')""",
                (project,),
            ).fetchone()
            unread = 0
            if schema_version(db) >= 65:
                unread = db.execute(
                    """SELECT count(*) FROM schedule_notices n JOIN schedule_runs r USING(session_id)
                       WHERE n.workspace=? AND n.unread=1 AND r.status!='running'""",
                    (project,),
                ).fetchone()[0]
            queued = 0
            if schema_version(db) >= 76:
                queued = db.execute(
                    """SELECT count(*) FROM incoming_events i JOIN schedules s
                    ON i.schedule_number=s.number WHERE s.workspace=? AND i.body IS NOT NULL""",
                    (project,),
                ).fetchone()[0]
            row = None
            if schema_version(db) >= 69:
                row = db.execute(
                    "SELECT desired,wake_at,phase,heartbeat FROM schedule_runtime WHERE workspace=?",
                    (project,),
                ).fetchone()
    desired, wake, phase, heartbeat = row or ("stop", None, "stopped", None)
    awake = None
    busy = phase == "busy"
    if phase != "stopped":
        if not lock_held(home, worker_lock(workspace)):
            phase, busy = "interrupted", False
        elif desired == "stop":
            phase = "stopping"
        elif desired == "sleep":
            phase = "sleeping"
            awake = datetime.fromtimestamp(wake, UTC) if wake is not None else None
        elif phase == "sleeping":
            phase = "waking"
    return RuntimeStatus(
        phase,
        awake,
        datetime.fromtimestamp(heartbeat, UTC) if heartbeat is not None else None,
        busy,
        active,
        paused,
        unread,
        datetime.fromtimestamp(due, UTC) if due is not None else None,
        queued,
    )


def _control(
    home: Path, workspace: Path, desired: str, wake: float | None = None
) -> RuntimeStatus:
    validate_home(home)
    if not lock_held(home, worker_lock(workspace)):
        raise ValueError("当前项目没有运行中的助理，请先执行 /runtime start")
    with open_state(home) as db, new_transaction(db, write=True):
        changed = db.execute(
            """UPDATE schedule_runtime SET desired=?,wake_at=?
               WHERE workspace=? AND phase!='stopped' AND desired!='stop'""",
            (desired, wake, str(workspace.resolve())),
        )
        if not changed.rowcount:
            raise ValueError("助理正在启动或停止，请稍后查看 /runtime status")
    return runtime_status(home=home, workspace=workspace)


def sleep_runtime(
    *, home: Path, workspace: Path, until: datetime | None = None
) -> RuntimeStatus:
    if until is not None and (
        not isinstance(until, datetime) or until.utcoffset() is None
    ):
        raise ValueError("唤醒时间需要包含时区")
    return _control(home, workspace, "sleep", until.timestamp() if until else None)


def wake_runtime(*, home: Path, workspace: Path) -> RuntimeStatus:
    return _control(home, workspace, "run")


def stop_runtime(*, home: Path, workspace: Path) -> RuntimeStatus:
    return _control(home, workspace, "stop")


def register(db: sqlite3.Connection, project: str, instance: str, now: float) -> None:
    with new_transaction(db, write=True):
        db.execute(
            """INSERT INTO schedule_runtime(workspace,instance,desired,phase,heartbeat)
            VALUES(?,?,'run','idle',?)
            ON CONFLICT(workspace) DO UPDATE SET instance=excluded.instance,desired='run',
                wake_at=NULL,phase='idle',heartbeat=excluded.heartbeat""",
            (project, instance, now),
        )


def report(
    db: sqlite3.Connection, project: str, instance: str, phase: str, now: float
) -> None:
    with new_transaction(db, write=True):
        db.execute(
            """UPDATE schedule_runtime SET phase=?,heartbeat=?
               WHERE workspace=? AND instance=?""",
            (phase, now, project, instance),
        )


def instruction(
    db: sqlite3.Connection, project: str, instance: str, now: float
) -> tuple[str, float | None]:
    row = db.execute(
        "SELECT desired,wake_at FROM schedule_runtime WHERE workspace=? AND instance=?",
        (project, instance),
    ).fetchone()
    if not row:
        return "stop", None
    desired, wake = row
    if desired == "sleep" and wake is not None and wake <= now:
        # A newer manual sleep or stop must win against a concurrent timed wake.
        with new_transaction(db, write=True):
            db.execute(
                """UPDATE schedule_runtime SET desired='run',wake_at=NULL
                   WHERE workspace=? AND instance=? AND desired='sleep' AND wake_at<=?""",
                (project, instance, now),
            )
            return db.execute(
                "SELECT desired,wake_at FROM schedule_runtime WHERE workspace=? AND instance=?",
                (project, instance),
            ).fetchone() or ("stop", None)
    return desired, wake


def may_claim(db: sqlite3.Connection, project: str, instance: str) -> bool:
    """Called inside the same write transaction as advancing the due occurrence."""
    return bool(
        db.execute(
            "SELECT 1 FROM schedule_runtime WHERE workspace=? AND instance=? AND desired='run'",
            (project, instance),
        ).fetchone()
    )


def registered(home: Path, workspace: Path, instance: str) -> bool:
    """Verify that our child acquired the lease, not just another simultaneous start."""
    with open_readonly(home) as db:
        return bool(
            db
            and schema_version(db) >= 69
            and db.execute(
                "SELECT 1 FROM schedule_runtime WHERE workspace=? AND instance=? AND phase!='stopped'",
                (str(workspace.resolve()), instance),
            ).fetchone()
        )
