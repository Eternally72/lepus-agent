"""A short-lived journal of accepted model responses and completed tool calls."""

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from time import time

from lepus_agent.application.migrations import open_state, validate_home
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.sessions.history import decode_message, encode_message
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction
from lepus_agent.tools.base import ToolCall, ToolResult

from .checkpoints import RETENTION
from .history import ToolReceipt, _progress

MAX_BYTES = 2 * 1024 * 1024
UNAVAILABLE = "当前项目没有可恢复的该任务，可能已经完成、放弃或过期"


class TaskPaused(ValueError):
    def __init__(self, number: int):
        self.number = number
        super().__init__(f"任务 #{number} 已暂停。输入 /task resume {number} 继续。")


def task_target(number: int, *, home: Path, workspace: Path) -> tuple[str, int]:
    """Locate the conversation before acquiring its exclusive writer lock."""
    if type(number) is not int or not 1 <= number < 1 << 63:
        raise ValueError("请输入有效任务编号")
    validate_home(home)
    with open_readonly(home) as db:
        if db is not None and schema_version(db) >= 33:
            row = db.execute(
                """SELECT e.session_id,t.last_event FROM task_checkpoints t
                   JOIN task_snapshots s USING(turn_id) JOIN run_events e ON e.id=t.last_event
                   WHERE t.number=? AND t.workspace=? AND s.expires>?""",
                (number, str(workspace.resolve()), time()),
            ).fetchone()
            if row:
                return row
    raise ValueError(UNAVAILABLE)


def request_pause(number: int, *, home: Path, workspace: Path) -> None:
    """Let the current operation finish. No cancellation or lock stealing."""
    task_target(number, home=home, workspace=workspace)
    with open_state(home) as db, new_transaction(db, write=True):
        if not db.execute(
            """UPDATE task_snapshots SET pause_requested=1 WHERE turn_id=(
                 SELECT turn_id FROM task_checkpoints WHERE number=? AND workspace=?
                 AND status IN ('running','waiting'))""",
            (number, str(workspace.resolve())),
        ).rowcount:
            raise ValueError("任务未在运行")


class Journal:
    """Use one journal across attempts, retaining the logical model step numbers."""

    def __init__(self, db: sqlite3.Connection, turn_id: str):
        self.db = db
        self.turn_id = turn_id
        self.number, self.prompt, payload, self.spent, last = db.execute(
            """SELECT number,prompt,payload,spent,last_event FROM task_snapshots
               JOIN task_checkpoints USING(turn_id) WHERE turn_id=?""",
            (turn_id,),
        ).fetchone()
        self.data = json.loads(payload)
        self.batches = self.data.setdefault("batches", [])
        self.replayed = self.data.get("replayed", 0)
        self.capture: Callable[[], dict] | None = None
        _, self.receipts = _progress(db, turn_id, last)

    def uncertain(self) -> tuple[ToolCall, ToolReceipt] | None:
        """Serial dispatch leaves at most one started call without a result."""
        if self.has_pending_calls():
            step = len(self.batches)
            call = self.reply(step).tool_calls[len(self.batches[-1]["results"])]
            receipt = self.receipts.get((step, call.id))
            if receipt and receipt.needs_confirmation:
                return call, receipt
        return None

    def has_pending_calls(self) -> bool:
        if not self.batches:
            return False
        last = self.batches[-1]
        return len(last["results"]) < len(last["reply"]["tool_calls"])

    def check_receipts(self) -> None:
        if any(r.change == "uncertain" for r in self.receipts.values()):
            raise ValueError("请先通过 /sandbox check 核对写回结果")
        if pending := self.uncertain():
            tool = pending[1].tool
            raise ValueError(
                f"{tool} 执行结果未知。请核对后输入 /task resolve {self.number} done 或 skip，避免重复执行。"
            )

    @classmethod
    def restore(
        cls,
        db: sqlite3.Connection,
        workspace: Path,
        session: str,
        number: int,
        *,
        expected_event: int | None = None,
    ):
        row = db.execute(
            """SELECT t.turn_id,t.last_event FROM task_checkpoints t JOIN task_snapshots s USING(turn_id)
               JOIN run_events e ON e.id=t.last_event
               WHERE t.number=? AND t.workspace=? AND e.session_id=? AND s.expires>?""",
            (number, str(workspace.resolve()), session, time()),
        ).fetchone()
        if not row:
            raise ValueError(UNAVAILABLE)
        if expected_event is not None and row[1] != expected_event:
            raise ValueError("确认期间任务已变化，请重新查看 /tasks")
        return cls(db, row[0])

    def boundary(self) -> None:
        """A stop request can never interrupt a tool in progress."""
        if self.db.execute(
            "SELECT pause_requested FROM task_snapshots WHERE turn_id=?",
            (self.turn_id,),
        ).fetchone()[0]:
            raise TaskPaused(self.number)

    def save_usage(self, used: int) -> None:
        """Join the same transaction as the project and session reservations."""
        self.db.execute(
            "UPDATE task_snapshots SET spent=? WHERE turn_id=?", (used, self.turn_id)
        )

    def save(self) -> None:
        if self.capture:
            self.data["sources"] = self.capture()
        payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
        if len(payload.encode()) + len(self.prompt.encode()) > MAX_BYTES:
            raise ValueError("任务暂存内容超过 2 MiB 限制")
        with new_transaction(self.db, write=True):
            self.db.execute(
                "UPDATE task_snapshots SET payload=?,expires=? WHERE turn_id=?",
                (payload, time() + RETENTION, self.turn_id),
            )
        self.boundary()

    def reply(self, step: int) -> AssistantMessage | None:
        if step <= len(self.batches):
            return decode_message(self.batches[step - 1]["reply"])
        return None

    def accepted(self, reply: AssistantMessage, replayed: int) -> None:
        self.data["replayed"] = replayed
        self.batches.append({"reply": encode_message(reply), "results": []})
        self.save()

    def reuse(self, step: int, index: int, call: ToolCall) -> ToolResult | None:
        results = self.batches[step - 1]["results"]
        if index < len(results):
            return decode_message(results[index])
        self.boundary()
        receipt = self.receipts.get((step, call.id))
        if receipt and receipt.effect != "read":
            # A crash may separate the durable success event and the result text.
            content = {
                "succeeded": "上次工具调用已成功，原始回执缺失，请勿重复执行。",
                "confirmed": "用户已核对该操作完成，请勿重复执行。",
                "skipped": "用户已核对并跳过该操作，请勿重复执行。",
                "denied": "用户拒绝了该操作。",
                "failed": "工具输入无效，操作失败。",
            }.get(receipt.outcome)
            if content is None:
                raise ValueError("请先核对上次操作结果")
            result = ToolResult(call.id, content)
            self.finished(result)
            return result
        # An interrupted model may reissue a completed effect using another ID.
        for (prior, identifier), receipt in self.receipts.items():
            if (
                prior >= step
                or receipt.tool != call.name
                or receipt.effect == "read"
                or receipt.outcome not in {"succeeded", "confirmed", "skipped"}
            ):
                continue
            for old, saved in zip(
                self.reply(prior).tool_calls,
                self.batches[prior - 1]["results"],
                strict=True,
            ):
                if old.id == identifier and _same_arguments(old, call):
                    result = ToolResult(call.id, saved["content"])
                    self.finished(result)
                    return result
        return None

    def finished(self, result: ToolResult) -> None:
        # A timeout or handler exception cannot prove that the write failed.
        if failed := self.db.execute(
            """SELECT t.last_event FROM task_checkpoints t JOIN run_events e ON e.id=t.last_event
               WHERE t.turn_id=? AND e.kind='tool.failed'
               AND e.detail IN ('execution_error','timeout')""",
            (self.turn_id,),
        ).fetchone():
            _, self.receipts = _progress(self.db, self.turn_id, failed[0])
            self.check_receipts()
        self.batches[-1]["results"].append(encode_message(result))
        self.save()


def _same_arguments(old: ToolCall, new: ToolCall) -> bool:
    try:
        return json.dumps(json.loads(old.arguments), sort_keys=True) == json.dumps(
            json.loads(new.arguments), sort_keys=True
        )
    except ValueError:
        return False
