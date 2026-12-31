"""Per-project opt-in and delivery receipts for content-free desktop notices."""

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from lepus_agent.application.migrations import open_state, validate_home
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction

from .calendar import Daily, resolve_zone
from .runtime import may_claim

logger = logging.getLogger(__name__)
_RETRY = (30, 120)
_COOLDOWN = 30


@dataclass(frozen=True)
class DesktopNotice:
    count: int
    reviews: int


type NotificationSink = Callable[[DesktopNotice], Awaitable[bool]]


@dataclass(frozen=True)
class NotificationStatus:
    enabled: bool = False
    pending: int = 0
    quiet: tuple[str, str, str] | None = None
    failures: int = 0
    last_result: str | None = None

    @property
    def quiet_zone_available(self) -> bool:
        if self.quiet:
            try:
                resolve_zone(self.quiet[2])
            except ValueError:
                return False
        return True

    @property
    def suspended(self) -> bool:
        return self.failures > len(_RETRY)


_ELIGIBLE = """FROM schedule_notices n JOIN schedule_runs r USING(session_id)
   WHERE n.workspace=? AND n.unread=1 AND n.announced=0 AND n.number>?
   AND r.status!='running'"""


def notification_status(*, home: Path, workspace: Path) -> NotificationStatus:
    validate_home(home)
    project = str(workspace.resolve())
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 75:
            return NotificationStatus()
        with new_transaction(db, write=False):
            row = db.execute(
                "SELECT enabled,since,quiet_from,quiet_until,zone,failures,last_result FROM notification_settings WHERE workspace=?",
                (project,),
            ).fetchone()
            if not row:
                return NotificationStatus()
            pending = db.execute(
                "SELECT count(*) " + _ELIGIBLE, (project, row[1])
            ).fetchone()[0]
            return NotificationStatus(
                bool(row[0]),
                pending if row[0] else 0,
                row[2:5] if row[2] else None,
                row[5],
                row[6],
            )


def set_notifications(
    enabled: bool, *, home: Path, workspace: Path
) -> NotificationStatus:
    if type(enabled) is not bool:
        raise ValueError("桌面通知设置需要布尔值")
    project = str(workspace.resolve())
    with open_state(home) as db, new_transaction(db, write=True):
        db.execute(
            """INSERT INTO notification_settings(workspace,enabled,since)
               VALUES(?,?,(SELECT coalesce(max(number),0) FROM schedule_notices))
               ON CONFLICT(workspace) DO UPDATE SET enabled=excluded.enabled,
                   failures=0,retry_at=NULL,last_result=NULL,
                   since=CASE WHEN enabled=0 THEN excluded.since ELSE since END""",
            (project, enabled),
        )
    return notification_status(home=home, workspace=workspace)


def set_quiet_hours(
    start: str | None,
    end: str | None,
    *,
    zone: str = "local",
    home: Path,
    workspace: Path,
) -> NotificationStatus:
    """Respect [start,end) in local wall time, including nights across midnight."""
    if start is not None or end is not None:
        Daily(start, zone)
        Daily(end, zone)
        if start == end:
            raise ValueError("免打扰的开始和结束时间不能相同")
    project = str(workspace.resolve())
    with open_state(home) as db, new_transaction(db, write=True):
        db.execute(
            """
            INSERT INTO notification_settings(workspace,quiet_from,quiet_until,zone)
              VALUES(?,?,?,?)
            ON CONFLICT(workspace) DO UPDATE SET quiet_from=excluded.quiet_from,
              quiet_until=excluded.quiet_until,zone=excluded.zone
        """,
            (project, start, end, zone if start else None),
        )
    return notification_status(home=home, workspace=workspace)


def _quiet(stamp: float, start: str | None, end: str | None, zone: str | None) -> bool:
    if start is None:
        return False
    # If a profile moves to a machine without that zone, stay quiet until
    # its clock can be evaluated again. Inbox delivery is independent.
    try:
        wall = (
            datetime.fromtimestamp(stamp, UTC)
            .astimezone(resolve_zone(zone))
            .strftime("%H:%M")
        )
    except ValueError, OverflowError, OSError:
        return True
    if start < end:
        return start <= wall < end
    return wall >= start or wall < end


_PREFS = """SELECT since,quiet_from,quiet_until,zone,failures,retry_at FROM notification_settings
             WHERE workspace=? AND enabled=1"""


class Alerts:
    """The project worker owns delivery. A slow desktop must not block scheduling."""

    def __init__(
        self,
        db: sqlite3.Connection,
        project: str,
        instance: str,
        sink: NotificationSink | None,
    ):
        self.db = db
        self.project = project
        self.instance = instance
        self.sink = sink
        self.pending: asyncio.Task[None] | None = None

    def tick(self, stamp: float) -> None:
        if not self.sink or self.pending and not self.pending.done():
            return
        row = self.db.execute(_PREFS, (self.project,)).fetchone()
        if (
            not row
            or row[4] > len(_RETRY)
            or (row[5] is not None and row[5] - max(_RETRY) <= stamp < row[5])
            or _quiet(stamp, *row[1:4])
            or not self.db.execute(
                "SELECT 1 " + _ELIGIBLE + " LIMIT 1", (self.project, row[0])
            ).fetchone()
        ):
            return
        with new_transaction(self.db, write=True):
            if not may_claim(self.db, self.project, self.instance):
                return
            current = self.db.execute(_PREFS, (self.project,)).fetchone()
            if current != row:
                return
            entries = self.db.execute(
                "SELECT n.number,r.status " + _ELIGIBLE, (self.project, row[0])
            ).fetchall()
            if not entries:
                return
            self.db.executemany(
                "UPDATE schedule_notices SET announced=1 WHERE number=?",
                ((n,) for n, _ in entries),
            )
        notice = DesktopNotice(
            len(entries), sum(state == "review" for _, state in entries)
        )
        self.pending = asyncio.create_task(
            self._post(notice, tuple(n for n, _ in entries), stamp, row[4])
        )

    async def _post(
        self,
        notice: DesktopNotice,
        numbers: tuple[int, ...],
        stamp: float,
        failures: int,
    ) -> None:
        # The OS might have already accepted a message before a timeout or crash.
        # Only an explicit refusal permits a retry of the same batch.
        try:
            async with asyncio.timeout(10):
                response = await self.sink(notice)
            result = (
                "accepted"
                if response is True
                else "unavailable"
                if response is False
                else "unknown"
            )
        except asyncio.CancelledError:
            # A cancelled operation inside the callback need not cancel this task.
            if asyncio.current_task().cancelling():
                raise
            result = "unknown"
        except Exception:  # noqa: BLE001 - an optional OS callback cannot stop the worker
            result = "unknown"
        retry = result == "unavailable"
        delay = (
            (_RETRY[failures] if failures < len(_RETRY) else None)
            if retry
            else _COOLDOWN
        )
        try:
            with new_transaction(self.db, write=True):
                changed = self.db.execute(
                    """
                    UPDATE notification_settings SET failures=?,last_result=?,retry_at=?
                    WHERE workspace=? AND enabled=1 AND since<?
                """,
                    (
                        failures + 1 if retry else 0,
                        result,
                        stamp + delay if delay else None,
                        self.project,
                        min(numbers),
                    ),
                )
                if changed.rowcount and retry:
                    self.db.executemany(
                        "UPDATE schedule_notices SET announced=0 WHERE number=?",
                        ((n,) for n in numbers),
                    )
        except sqlite3.Error:
            logger.warning("桌面通知回执未能保存，原通知仍在收件箱")

    async def finish(self) -> None:
        if self.pending:
            await self.pending
