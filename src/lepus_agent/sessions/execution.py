"""Private execution evidence, independent of replay windows and optional diagnostics."""

import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import time

from lepus_agent.events import RunEvent, RunEvents
from lepus_agent.learning.sources import sensitive
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.transaction import write_transaction
from lepus_agent.tools.base import Preview, ToolResult


@dataclass(frozen=True)
class ExecutionEntry:
    session_id: str
    turn_id: str
    parent_call: str
    attempt: int
    step: int | None
    recorded_at: float
    role: str
    status: str | None
    tool: str | None
    call_id: str | None
    arguments: str | None = field(repr=False)
    content: str | None = field(repr=False)
    redacted: bool


def entries(
    db: sqlite3.Connection, workspace: str, turn_id: str
) -> tuple[ExecutionEntry, ...]:
    return tuple(
        ExecutionEntry(*r[:-1], bool(r[-1]))
        for r in db.execute(
            """SELECT session_id,turn_id,parent_call,attempt,step,recorded_at,role,status,tool,call_id,arguments,content,redacted
       FROM execution_evidence WHERE workspace=? AND turn_id=? ORDER BY id""",
            (workspace, turn_id),
        )
    )


def read_execution(
    turn_id: str, *, home: Path, workspace: Path
) -> tuple[ExecutionEntry, ...]:
    with open_readonly(home) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='execution_evidence'"
            ).fetchone()
        ):
            return ()
        return entries(db, str(workspace.resolve()), turn_id)


@dataclass(frozen=True)
class Execution:
    db: sqlite3.Connection
    workspace: str
    session_id: str
    turn_id: str
    attempt: int
    parent: str = ""

    def child(self, call_id: str, task: str):
        sub = replace(self, parent=call_id)
        sub.add("user", content=task)
        return sub

    def add(
        self,
        role,
        step=None,
        *,
        status=None,
        tool=None,
        call_id=None,
        arguments=None,
        content=None,
    ):
        def unsafe(value):
            return value and sensitive(value.replace('"', "").replace("'", ""))

        hidden = bool(unsafe(content) or unsafe(arguments))
        with write_transaction(self.db):
            self.db.execute(
                """INSERT INTO execution_evidence
                (workspace,session_id,turn_id,parent_call,attempt,step,recorded_at,role,status,tool,call_id,arguments,content,redacted)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    self.workspace,
                    self.session_id,
                    self.turn_id,
                    self.parent,
                    self.attempt,
                    step,
                    time(),
                    role,
                    status,
                    tool,
                    call_id,
                    None if hidden else arguments,
                    None if hidden else content,
                    hidden,
                ),
            )

    def observe(self, events: RunEvents) -> RunEvents:
        def emit(e: RunEvent):
            if events.sink:
                events.sink(e)
            if e.kind.startswith(("tool.", "turn.", "task.")):
                self.add(
                    "status",
                    e.step,
                    status=e.kind,
                    tool=e.tool_name,
                    call_id=e.tool_call_id,
                )

        return replace(events, sink=emit)

    def message(self, step: int, msg: AssistantMessage | ToolResult):
        with write_transaction(self.db):
            if isinstance(msg, ToolResult):
                self.add(
                    "tool",
                    step,
                    call_id=msg.tool_call_id,
                    content=msg.content.original
                    if isinstance(msg.content, Preview)
                    else msg.content,
                )
                return
            if msg.content:
                self.add("assistant", step, content=msg.content)
            for call in msg.tool_calls:
                self.add(
                    "call",
                    step,
                    tool=call.name,
                    call_id=call.id,
                    arguments=call.arguments,
                )
