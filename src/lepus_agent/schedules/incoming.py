"""Local event receipts. Only the receiving project can register a source."""

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from math import inf, nextafter
from pathlib import Path
from time import time

from lepus_agent.application.migrations import open_state, validate_home
from lepus_agent.learning.sources import sensitive
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction

MAX_EVENT_BYTES = 16 * 1024


@dataclass(frozen=True)
class EventReceipt:
    number: int
    schedule_number: int
    status: str
    notice_number: int | None = None
    duplicate: bool = False
    paused: bool = False


def validate_topic(topic: str) -> None:
    if not isinstance(topic, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,47}", topic):
        raise ValueError(
            "事件来源须以小写字母开头，使用小写字母、数字、短横线或下划线，最多 48 个字符"
        )


def _receipt(
    db: sqlite3.Connection, project: str, number: int, *, duplicate: bool = False
) -> EventReceipt:
    row = db.execute(
        """SELECT i.schedule_number,coalesce(r.status,CASE WHEN i.body IS NULL THEN 'cancelled' ELSE 'queued' END),
               CASE WHEN r.status!='running' THEN n.number END,
               s.status='paused' AND i.body IS NOT NULL
        FROM incoming_events i JOIN schedules s ON i.schedule_number=s.number
        LEFT JOIN schedule_runs r ON r.session_id=i.session_id
        LEFT JOIN schedule_notices n ON n.session_id=i.session_id
        WHERE s.workspace=? AND i.number=?""",
        (project, number),
    ).fetchone()
    if not row:
        raise ValueError("本项目没有该事件")
    return EventReceipt(number, *row[:3], duplicate=duplicate, paused=bool(row[3]))


def event_status(number: int, *, home: Path, workspace: Path) -> EventReceipt:
    validate_home(home)
    if type(number) is not int or not 0 < number < 1 << 63:
        raise ValueError("请输入有效事件编号")
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 76:
            raise ValueError("本项目没有该事件")
        return _receipt(db, str(workspace.resolve()), number)


def enqueue_event(
    topic: str,
    key: str,
    body: str,
    *,
    home: Path,
    workspace: Path,
    now: Callable[[], float] = time,
) -> EventReceipt:
    """Return after durable intake. Exact retries do not repeat a delivery."""
    validate_topic(topic)
    if not isinstance(key, str) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}", key
    ):
        raise ValueError("请提供稳定的事件标识，长度为 1 至 128 个字符")
    if not isinstance(body, str) or not body.strip():
        raise ValueError("事件内容不能为空")
    body = body.replace("\r\n", "\n")
    if (
        len(body) > MAX_EVENT_BYTES
        or not body.replace("\n", "").replace("\t", "").isprintable()
        or len(body.encode()) > MAX_EVENT_BYTES
    ):
        raise ValueError("请提交 16 KiB 以内、不含控制序列的 UTF-8 文本")
    if sensitive(body):
        raise ValueError("事件可能包含凭据，请先移除敏感内容")
    stamp = now()
    if type(stamp) not in (int, float):
        raise ValueError("无效的事件时间")
    try:
        datetime.fromtimestamp(stamp, UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("无效的事件时间") from exc
    project = str(workspace.resolve())
    event_key = sha256(json.dumps([project, topic, key]).encode()).hexdigest()
    digest = sha256(body.encode()).hexdigest()
    validate_home(home)
    missing = "本项目没有已启用的事件来源。请先用 /schedule on-event 登记"
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 76:
            raise ValueError(missing)
    with open_state(home) as db, new_transaction(db, write=True):
        prior = db.execute(
            "SELECT number,digest FROM incoming_events WHERE event_key=?", (event_key,)
        ).fetchone()
        if prior:
            if prior[1] != digest:
                raise ValueError("同一事件标识的内容与已接收版本不同")
            return _receipt(db, project, prior[0], duplicate=True)
        plan = db.execute(
            """SELECT number,remaining FROM schedules
             WHERE workspace=? AND topic=? AND status='active'""",
            (project, topic),
        ).fetchone()
        if not plan:
            raise ValueError(missing)
        number, remaining = plan
        count = db.execute(
            "SELECT count(*) FROM incoming_events WHERE schedule_number=? AND body IS NOT NULL",
            (number,),
        ).fetchone()[0]
        if remaining is not None and count >= remaining:
            raise ValueError("剩余触发次数已被排队事件占用")
        if count >= 256:
            raise ValueError("该来源已有 256 条待处理事件，请稍后重试")
        cursor = db.execute(
            """
            INSERT INTO incoming_events(schedule_number,event_key,digest,received_at,body)
            VALUES (?,?,?,?,?)
        """,
            (number, event_key, digest, stamp, body),
        )
        db.execute(
            "UPDATE schedules SET next_at=coalesce(next_at,?) WHERE number=?",
            (stamp, number),
        )
        return EventReceipt(cursor.lastrowid, number, "queued")


def batch_size(db: sqlite3.Connection, number: int) -> int:
    """Local receipts may drain in small batches. Model work gets one turn per pass."""
    return db.execute(
        """SELECT count(*) FROM (
        SELECT 1 FROM incoming_events WHERE schedule_number=? AND body IS NOT NULL
        ORDER BY number LIMIT 32)""",
        (number,),
    ).fetchone()[0]


def take(db: sqlite3.Connection, number: int, due: float) -> tuple[int, str, float]:
    first = db.execute(
        """SELECT number,body FROM incoming_events
         WHERE schedule_number=? AND body IS NOT NULL ORDER BY number LIMIT 1""",
        (number,),
    ).fetchone()
    if not first:
        raise ValueError("事件队列与计划不一致")
    # Timed schedules use (plan,due_at) as a unique slot. Event receipts keep
    # their original time. Break ties in queue order even after clock rollback.
    last = db.execute(
        "SELECT max(due_at) FROM schedule_runs WHERE schedule_number=?", (number,)
    ).fetchone()[0]
    if last is not None and due <= last:
        due = nextafter(last, inf)
    return (*first, due)


def acknowledge(db: sqlite3.Connection, number: int, event: int, session: str) -> None:
    db.execute(
        "UPDATE incoming_events SET body=NULL,session_id=? WHERE number=?",
        (session, event),
    )
    db.execute(
        """UPDATE schedules SET next_at=(
        SELECT received_at FROM incoming_events WHERE schedule_number=? AND body IS NOT NULL
        ORDER BY number LIMIT 1) WHERE number=? AND status='active'""",
        (number, number),
    )
