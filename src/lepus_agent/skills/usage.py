"""Project-scoped skill evidence. Tool and turn completion imply no user rating."""

import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from time import time
from typing import Literal

from lepus_agent.events import RunEvent
from lepus_agent.storage.transaction import write_transaction

type Feedback = Literal["helpful", "unhelpful"]


def record_usage(db: sqlite3.Connection, workspace: str, event: RunEvent) -> None:
    """Project a newly inserted event in the caller's transaction, never across an await."""
    if event.kind in ("turn.completed", "turn.failed", "turn.cancelled"):
        status = event.kind.removeprefix("turn.")
        if status == "failed" and event.detail in ("TimeoutError", "ProviderTimeout"):
            status = "timeout"
        db.execute(
            """UPDATE skill_usage SET turn_status=?,finished_at=?
               WHERE workspace=? AND session_id=? AND turn_id=? AND turn_status='unknown'""",
            (status, event.timestamp, workspace, event.session_id, event.turn_id),
        )
        return
    if event.skill_id is None:
        # E.g. no match or an ignored shortlist: no version to attribute evidence to.
        return

    bindings = asdict(event) | {"workspace": workspace}
    if event.kind in ("skill.selected", "skill.skipped"):
        db.execute(
            """INSERT INTO skill_usage(turn_id,workspace,session_id,skill_id,skill_version,
                      trigger,selection_reason,selected_step,skip_reason,created_at)
               SELECT :turn_id,:workspace,:session_id,id,:skill_version,:skill_trigger,
                      CASE WHEN :kind='skill.selected' THEN :detail END,
                      CASE WHEN :kind='skill.selected' THEN :step END,
                      CASE WHEN :kind='skill.skipped' THEN :detail END,:timestamp
               FROM skills WHERE id=:skill_id AND workspace IN ('',:workspace)
               ON CONFLICT(turn_id) DO UPDATE SET skip_reason=excluded.skip_reason
               WHERE skill_usage.workspace=excluded.workspace AND skill_usage.session_id=excluded.session_id
                 AND skill_usage.skill_id=excluded.skill_id AND skill_usage.skill_version=excluded.skill_version
                 AND excluded.skip_reason IS NOT NULL AND skill_usage.loaded_step IS NULL
                 AND skill_usage.turn_status='unknown'""",
            bindings,
        )
    elif event.kind == "skill.loaded":
        db.execute(
            """UPDATE skill_usage SET loaded_step=:step
               WHERE workspace=:workspace AND session_id=:session_id AND turn_id=:turn_id
                 AND skill_id=:skill_id AND skill_version=:skill_version
                 AND loaded_step IS NULL AND skip_reason IS NULL AND turn_status='unknown'""",
            bindings,
        )


@dataclass(frozen=True)
class SkillUsage:
    turn_id: str
    session_id: str
    skill_id: int
    skill_version: int
    content_hash: str
    trigger: str
    selection_reason: str | None
    selected_step: int | None
    loaded_step: int | None
    skip_reason: str | None
    turn_status: str
    created_at: float
    finished_at: float | None
    feedback: Feedback | None
    feedback_at: float | None
    tools_started: int
    tools_succeeded: int
    tools_failed: int
    tools_denied: int
    tools_cancelled: int


# Limit the working set before aggregating the corresponding tool events.
_QUERY = """WITH recent AS (
    SELECT * FROM skill_usage WHERE workspace=:workspace
      AND (:turn_id IS NULL OR turn_id=:turn_id)
      AND (:session_id IS NULL OR session_id=:session_id)
    ORDER BY created_at DESC,turn_id LIMIT :limit
    )
    SELECT u.turn_id,u.session_id,u.skill_id,u.skill_version,v.content_hash,u.trigger,
    u.selection_reason,u.selected_step,u.loaded_step,u.skip_reason,u.turn_status,
    u.created_at,u.finished_at,u.feedback,u.feedback_at,
    COUNT(*) FILTER (WHERE e.kind='tool.started'),
    COUNT(*) FILTER (WHERE e.kind='tool.succeeded'),
    COUNT(*) FILTER (WHERE e.kind='tool.failed'),
    COUNT(*) FILTER (WHERE e.kind='tool.denied'),
    COUNT(*) FILTER (WHERE e.kind='tool.cancelled')
    FROM recent u JOIN skill_versions v ON v.skill_id=u.skill_id AND v.version=u.skill_version
    LEFT JOIN run_events e
      ON e.turn_id=u.turn_id AND e.session_id=u.session_id AND e.step>=u.loaded_step
     AND e.tool_name!='skill_view'
    GROUP BY u.turn_id ORDER BY u.created_at DESC,u.turn_id"""


class SkillUsageStore:
    def __init__(self, db: sqlite3.Connection, workspace: Path):
        self.db = db
        self.workspace = str(workspace.resolve())

    def get(self, turn_id: str) -> SkillUsage:
        if not isinstance(turn_id, str) or not turn_id:
            raise ValueError("请提供有效轮次 ID")
        row = self.db.execute(
            _QUERY,
            {
                "workspace": self.workspace,
                "turn_id": turn_id,
                "session_id": None,
                "limit": 1,
            },
        ).fetchone()
        if row is None:
            raise ValueError("当前项目未找到这条技能使用记录")
        return SkillUsage(*row)

    def list(
        self, *, session_id: str | None = None, limit: int = 20
    ) -> list[SkillUsage]:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("查询数量须在 1～200 之间")
        rows = self.db.execute(
            _QUERY,
            {
                "workspace": self.workspace,
                "turn_id": None,
                "session_id": session_id,
                "limit": limit,
            },
        )
        return [SkillUsage(*row) for row in rows]

    def set_feedback(self, turn_id: str, feedback: Feedback | None) -> SkillUsage:
        """Explicit human feedback only. None clears a prior rating."""
        if feedback not in ("helpful", "unhelpful", None):
            raise ValueError("反馈须为 helpful、unhelpful 或 None")
        with write_transaction(self.db):
            item = self.get(turn_id)
            if item.loaded_step is None or item.turn_status != "completed":
                raise ValueError("只能评价实际加载且已完成对话的技能")
            if feedback != item.feedback:
                self.db.execute(
                    """UPDATE skill_usage SET feedback=?,feedback_at=?
                       WHERE workspace=? AND turn_id=?""",
                    (feedback, time() if feedback else None, self.workspace, turn_id),
                )
            return self.get(turn_id)
