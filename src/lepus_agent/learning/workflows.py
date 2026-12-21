"""Read only the authorized tool calls of a completed, still-valid task."""

import json
import sqlite3

from lepus_agent.tools.base import ToolCall

from .lineage import invalid_skill_turns


def demonstrated_calls(
    db: sqlite3.Connection, project: str, number: int
) -> tuple[ToolCall, ...]:
    row = db.execute(
        f"""SELECT t.turn_id FROM task_checkpoints t
        JOIN turns a ON a.turn_id=t.turn_id AND a.workspace=t.workspace
        WHERE t.number=? AND t.workspace=? AND t.status='completed'
        AND NOT EXISTS(SELECT 1 FROM {invalid_skill_turns(db)} i WHERE i.turn_id=t.turn_id)""",
        (number, project),
    ).fetchone()
    if not row:
        raise ValueError(f"任务 #{number} 不存在、未完成或来源已失效")
    calls = tuple(
        ToolCall(**call)
        for (batch,) in db.execute(
            """SELECT json_extract(m.value,'$.tool_calls') FROM turns t,json_each(t.messages) m
        WHERE t.turn_id=? AND json_extract(m.value,'$.role')='assistant' ORDER BY m.key""",
            row,
        )
        for call in json.loads(batch)
    )
    receipts = list(
        db.execute(
            """SELECT tool_name,tool_call_id,kind FROM run_events
        WHERE turn_id=? AND kind IN ('tool.succeeded','tool.denied','tool.failed','tool.cancelled','task.loop_detected')
        ORDER BY id""",
            row,
        )
    )
    if receipts != [(call.name, call.id, "tool.succeeded") for call in calls]:
        raise ValueError(f"任务 #{number} 包含失败、拒绝、循环或缺失的工具凭据")
    return calls
