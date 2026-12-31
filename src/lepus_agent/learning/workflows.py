"""Read only the authorized tool calls of a completed, still-valid task."""

import json
import sqlite3
from dataclasses import dataclass
from hashlib import sha256

from lepus_agent.shared.lexical import normalize
from lepus_agent.storage.migration import schema_version
from lepus_agent.tools.base import ToolCall
from lepus_agent.tools.workflows.steps import WorkflowStep, canonical, fingerprint

from .lineage import invalid_skill_turns
from .observation import classify_user, procedure_steps
from .sources import UserSource, sensitive
from .teaching import TOOL, from_turn, requested_outline, selected


@dataclass(frozen=True)
class Example:
    source: UserSource
    task_id: str

    def binding(self) -> str:
        s = self.source
        return sha256(
            json.dumps(
                [self.task_id, s.workspace, s.session_id, s.turn_id, s.text]
            ).encode()
        ).hexdigest()


def example(db: sqlite3.Connection, project: str, number: int) -> Example:
    """Require an observed task with no correction or negative outcome."""
    # Do not revive a rejected demonstration via another attempt of the same task.
    veto = (
        """ AND NOT EXISTS (
        SELECT 1 FROM learning_rejected_tasks r
        WHERE r.task_id=o.task_id AND r.workspace=t.workspace AND r.session_id=o.session_id
        )"""
        if schema_version(db) >= 73
        else ""
    )
    row = db.execute(
        """SELECT o.task_id, o.turn_id, o.session_id FROM task_checkpoints t
           JOIN skill_observed_turns o USING(workspace,turn_id)
           WHERE t.workspace=? AND t.number=? AND t.status='completed'
        AND NOT EXISTS(SELECT 1 FROM run_events e
            WHERE e.turn_id=t.turn_id AND e.kind='turn.completed' AND e.detail='unmet')
           AND NOT EXISTS (
            SELECT 1 FROM skill_observed_turns r
            JOIN skill_observations f ON f.target_turn_id=r.turn_id
            WHERE r.task_id=o.task_id AND r.workspace=t.workspace AND r.session_id=o.session_id
            AND (f.source='correction' OR f.outcome='reported_fail'))
           AND NOT EXISTS (
            SELECT 1 FROM skill_usage u WHERE u.turn_id=t.turn_id AND u.feedback='unhelpful')"""
        + veto,
        (project, number),
    ).fetchone()
    if row and (source := UserSource.load(db, project, row[1], session_id=row[2])):
        return Example(source, row[0])
    raise ValueError("任务未经观察、已被纠正或来源失效")


def demonstrated_calls(
    db: sqlite3.Connection, project: str, number: int
) -> tuple[ToolCall, ...]:
    version = schema_version(db)
    approved = "AND t.feedback IS NOT 'unhelpful'" if version >= 73 else ""
    if version >= 77:
        approved = "AND NOT EXISTS (SELECT 1 FROM learning_held_turns h WHERE h.turn_id=t.turn_id)"
    row = db.execute(
        f"""SELECT t.turn_id FROM task_checkpoints t
        JOIN turns a ON a.turn_id=t.turn_id AND a.workspace=t.workspace
        WHERE t.number=? AND t.workspace=? AND t.status='completed' {approved}
        AND NOT EXISTS(SELECT 1 FROM run_events e
            WHERE e.turn_id=t.turn_id AND e.kind='turn.completed' AND e.detail='unmet')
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
    # Validate all receipts first. Host-only skill selection and teaching do
    # not execute inside the learned workflow and must never be replayed.
    if any(c.name == TOOL for c in calls):
        source = UserSource.load(db, project, row[0])
        if not source or not from_turn(db, source):
            raise ValueError("流程教学来源已失效")
    return tuple(c for c in calls if c.name not in ("skill_view", TOOL))


def demonstration(
    db: sqlite3.Connection, project: str, task: int
) -> tuple[tuple[WorkflowStep, ...], str]:
    steps = canonical(demonstrated_calls(db, project, task))
    return steps, fingerprint(steps)


def observed_reads(
    db: sqlite3.Connection, project: str, turn_id: str
) -> tuple[int, tuple[WorkflowStep, ...], str, Example] | None:
    """One gate for a model to attest the sequence and for local indexing."""
    row = db.execute(
        "SELECT number FROM task_checkpoints WHERE turn_id=? AND workspace=?",
        (turn_id, project),
    ).fetchone()
    if not row:
        return None
    task = row[0]
    try:
        steps, digest = demonstration(db, project, task)
        # A preview must be small enough for a human to inspect in full.
        if sum(len(s.arguments.encode()) for s in steps) > 2048 or any(
            sensitive(v) or not v.isprintable()
            for s in steps
            for v in json.loads(s.arguments).values()
            if isinstance(v, str)
        ):
            return None
        return task, steps, digest, example(db, project, task)
    except ValueError, TypeError, KeyError, RecursionError:
        return None


@dataclass(frozen=True)
class Support:
    """Only a reference to an independent example, never its text or arguments."""

    turn_id: str
    session_id: str
    task_id: str
    task: int
    tools: tuple[str, ...]
    binding: str


def checked(
    db: sqlite3.Connection, project: str, task: int, digest: str, binding: str
) -> tuple[Example, tuple[WorkflowStep, ...]]:
    observed = example(db, project, task)
    if observed.binding() != binding:
        raise ValueError("示范来源已变化")
    steps, current = demonstration(db, project, task)
    if current != digest:
        raise ValueError("示范步骤已变化")
    return observed, steps


def samples(db: sqlite3.Connection, project: str, digest: str) -> sqlite3.Cursor:
    """Newest observations first. Task identity is shared with skill admission."""
    return db.execute(
        """SELECT s.task,s.binding,o.task_id FROM workflow_samples s
           JOIN task_checkpoints t ON t.number=s.task AND t.workspace=s.workspace
           JOIN skill_observed_turns o ON o.turn_id=t.turn_id AND o.workspace=s.workspace
           WHERE s.workspace=? AND s.digest=? ORDER BY s.task DESC""",
        (project, digest),
    )


def corroborate(
    db: sqlite3.Connection, project: str, turns: tuple[str, ...]
) -> Support | None:
    """A witnessed read pattern can support a new proposal. It never supplies skill text."""
    if schema_version(db) < 62:
        return None
    rows = db.execute(
        """SELECT s.task,s.digest,s.binding FROM workflow_samples s
        JOIN task_checkpoints t ON t.number=s.task AND t.workspace=s.workspace
        WHERE s.workspace=? AND t.turn_id IN (SELECT value FROM json_each(?))
        AND NOT EXISTS (SELECT 1 FROM workflow_candidates w WHERE w.workspace=s.workspace
                    AND w.digest=s.digest AND w.state IN ('rejected','revoked'))
        AND (NOT EXISTS (SELECT 1 FROM run_events e WHERE e.turn_id=t.turn_id AND e.tool_name=?)
            OR (SELECT step FROM run_events e WHERE e.turn_id=t.turn_id
             AND e.tool_name=? AND e.kind='tool.succeeded') >
            (SELECT max(step) FROM run_events e WHERE e.turn_id=t.turn_id
             AND e.tool_name!=? AND e.kind='tool.succeeded'))
        ORDER BY s.task""",
        (project, json.dumps(turns), TOOL, TOOL, TOOL),
    )
    for task, digest, binding in rows:
        try:
            origin, steps = checked(db, project, task, digest, binding)
        except ValueError, TypeError, KeyError, RecursionError:
            continue
        lesson = from_turn(db, origin.source) or selected(db, origin.source)
        if not lesson or lesson.demonstrated_by != tuple(s.name for s in steps):
            continue
        for other, key in db.execute(
            """SELECT task,binding FROM workflow_samples WHERE workspace=? AND digest=?
            AND task<>? ORDER BY task""",
            (project, digest, task),
        ):
            try:
                peer, _ = checked(db, project, other, digest, key)
            except ValueError, TypeError, KeyError, RecursionError:
                continue
            source = peer.source
            if source.session_id == origin.source.session_id or normalize(
                lesson.topic
            ) not in normalize(source.text):
                continue
            stated = from_turn(db, source) or selected(db, source)
            if stated:
                if stated.digest() != lesson.digest():
                    continue
            elif requested_outline(source.text):
                # An unresolved list might be a different procedure.
                continue
            elif classify_user(source.text).category == "skill" and procedure_steps(
                source.text
            ) != tuple(map(normalize, lesson.steps)):
                continue
            proof = sha256(json.dumps([binding, digest, key]).encode()).hexdigest()
            return Support(
                source.turn_id,
                source.session_id,
                peer.task_id,
                other,
                lesson.demonstrated_by,
                proof,
            )
    return None
