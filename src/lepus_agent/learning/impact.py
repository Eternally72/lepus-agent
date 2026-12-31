"""An on-demand index of task provenance. Never open transcripts or run a tool."""

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.application.migrations import validate_home
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction


@dataclass(frozen=True)
class TaskLearningImpact:
    number: int
    feedback: str | None
    held: bool
    withdrawn: bool
    related_tasks: tuple[int, ...]
    summary_pending: bool
    summary_id: int | None
    skills: tuple[tuple[str, int], ...]
    workflows: tuple[int, ...]


# A rating applies to attempts of the same observed task. Summary grants belong
# only to the selected turn. A summary can omit facts even if its range covers it.
_TASK = """SELECT t.turn_id,t.feedback,
        EXISTS (SELECT 1 FROM learning_held_turns h WHERE h.turn_id=t.turn_id),
        EXISTS (SELECT 1 FROM skill_invalid_turns i WHERE i.turn_id=t.turn_id),
        q.turn_id IS NOT NULL, d.id
    FROM task_checkpoints t
    LEFT JOIN memory_summary_inputs m USING(workspace,turn_id)
    LEFT JOIN memory_inbox q ON q.turn_id=m.turn_id
    LEFT JOIN memory_digests d ON d.workspace=m.workspace AND d.session_id=m.session_id
        AND d.through_id>=m.id
    WHERE t.workspace=? AND t.number=? AND t.status='completed'"""


def _impact(db: sqlite3.Connection, project: str, number: int) -> TaskLearningImpact:
    selected = db.execute(_TASK, (project, number)).fetchone()
    if not selected:
        raise ValueError("当前项目没有这项已完成的任务")
    turn, feedback, held, withdrawn, pending, summary = selected
    related = db.execute(
        """SELECT t.number,t.turn_id FROM task_checkpoints t
        WHERE t.workspace=:project AND t.turn_id IN (
           SELECT :turn
           UNION ALL SELECT other.turn_id FROM skill_observed_turns a
           JOIN skill_observed_turns other USING(workspace,session_id,task_id)
           WHERE a.workspace=:project AND a.turn_id=:turn)
        ORDER BY t.number""",
        {"project": project, "turn": turn},
    ).fetchall()
    tasks = tuple(n for n, _ in related)
    turns = json.dumps([key for _, key in related])
    skills = tuple(
        db.execute(
            """SELECT DISTINCT 'project/'||s.name, s.version FROM learning_skill_sources i
        JOIN skills s ON s.id=i.skill_id AND s.version=i.version
        WHERE s.workspace=? AND i.turn_id IN (SELECT value FROM json_each(?))
        ORDER BY 1""",
            (project, turns),
        )
    )
    flows = tuple(
        n
        for (n,) in db.execute(
            """WITH affected(number) AS (
                SELECT value FROM json_each(:tasks)
                UNION ALL
                SELECT t.number FROM learning_skill_sources i
                JOIN skill_usage u ON u.skill_id=i.skill_id AND u.skill_version=i.version
                JOIN task_checkpoints t ON t.turn_id=u.turn_id AND t.workspace=u.workspace
                WHERE u.workspace=:project AND u.loaded_step IS NOT NULL
                  AND i.turn_id IN (SELECT value FROM json_each(:turns))
            )
            SELECT c.number FROM workflow_candidates c
            WHERE c.workspace=:project AND c.state IN ('pending','approved') AND EXISTS (
              SELECT 1 FROM json_each(c.tasks) WHERE value IN affected)
            ORDER BY c.number""",
            {"project": project, "tasks": json.dumps(tasks), "turns": turns},
        )
    )
    return TaskLearningImpact(
        number,
        feedback,
        bool(held),
        bool(withdrawn),
        tasks,
        bool(pending),
        summary,
        skills,
        flows,
    )


def task_learning_impact(
    number: int, *, home: Path, workspace: Path
) -> TaskLearningImpact:
    """List linked revisions and demonstration references, without changing a rating."""
    if type(number) is not int or not 0 < number < 1 << 63:
        raise ValueError("请输入有效任务编号")
    validate_home(home)
    with open_readonly(home) as db:
        if db is None:
            raise ValueError("当前项目还没有任务")
        if schema_version(db) < 77:
            raise ValueError("旧版资料库尚未升级，请先打开 /skills list")
        with new_transaction(db, write=False):
            return _impact(db, str(workspace.resolve()), number)
