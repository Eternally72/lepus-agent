"""Group S32 evidence for review without copying conversation text or granting access."""

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass

from lepus_agent.learning import teaching
from lepus_agent.learning.lineage import rejected_demonstrations
from lepus_agent.learning.observation import classify_user, procedure_steps
from lepus_agent.learning.sources import UserSource
from lepus_agent.storage.transaction import write_transaction

from .models import text_hash
from .observations import SCOPED_EVIDENCE
from .policy import SkillPolicy
from .store import SkillRegistry

# A task, not a row, is the unit of evidence. Use commit order rather than
# timestamps. Only later reports about the same target version can corroborate
# a procedure. A new correction supersedes the earlier instruction on that task.
_EVIDENCE = (
    SCOPED_EVIDENCE
    + """
, activity AS (
    SELECT t.session_id,t.task_id,t.event_id,t.turn_id,target.turn_id AS target,
           target.skill_id,target.skill_version,o.source,o.analysis,o.quote_start,o.quote_end,
           o.category,o.reason,o.procedure_hash,
           max(t.event_id) FILTER (WHERE o.source='correction') OVER task AS corrected,
           max(t.event_id) FILTER (WHERE o.outcome='reported_pass') OVER task AS passed,
           max(t.event_id) FILTER (WHERE o.outcome IN ('reported_fail','unhelpful')) OVER task AS failed
    FROM evidence o JOIN scope t USING(turn_id)
    JOIN scope target ON target.turn_id=o.target_turn_id AND target.task_id=t.task_id
                     AND target.session_id=t.session_id
    WHERE o.source IN ('statement','correction','verification','feedback')
    WINDOW task AS (PARTITION BY t.task_id,target.skill_id,target.skill_version)
)
SELECT a.*,m.kind AS mark,m.procedure_hash AS marked,json_extract(h.messages,'$[0].content') AS prompt,
       (SELECT count(*) FROM turns p WHERE p.workspace=h.workspace
           AND p.session_id=h.session_id AND p.id<=h.id) AS number
FROM activity a JOIN turns h ON h.turn_id=a.turn_id
LEFT JOIN skill_admission_marks m ON m.turn_id=a.turn_id
WHERE a.category='skill' AND (a.corrected IS NULL OR a.corrected=a.event_id)
  AND h.workspace=:workspace AND h.session_id=a.session_id AND json_extract(h.messages,'$[0].role')='user'
  AND (:turn IS NULL OR a.turn_id=:turn)
ORDER BY a.event_id DESC"""
)


@dataclass(frozen=True)
class Evidence:
    task_id: str
    session_id: str
    turn_id: str
    target_turn_id: str
    number: int
    correction: bool
    passed: bool
    failed: bool
    mark: str | None


@dataclass(frozen=True)
class Procedure:
    key: str
    fingerprint: str
    steps: tuple[str, ...]
    skill_id: int | None
    version: int | None
    evidence: tuple[Evidence, ...]
    topic: str = ""

    @property
    def sessions(self) -> int:
        return len({item.session_id for item in self.evidence})

    def decision(self, *, new: bool) -> tuple[bool, str]:
        """S33 trial thresholds apply only to suggestions, never to publishing."""
        if any(item.mark == "priority" for item in self.evidence):
            return True, "用户标记为低频高价值"
        required = 5 if new else 3
        if self.sessions >= 2:
            checked = {
                item.session_id for item in self.evidence if item.mark == "verified"
            }
            reports = {item.session_id for item in self.evidence if item.passed}
            if checked and len(checked | reports) >= 2:
                return True, "人工核验且另一会话有独立验证"
            fixes = [item for item in self.evidence if item.correction]
            if len(fixes) >= 3 and len({item.session_id for item in fixes}) >= 2:
                return True, "跨会话重复纠正同一流程"
            if len(self.evidence) >= required:
                return True, "跨会话重复使用同一流程"
        return False, f"常规门槛为 {required} 个独立任务，覆盖至少 2 个会话"


def _steps(row: sqlite3.Row) -> tuple[str, str] | None:
    """Recover only the two steps that actually generated this fingerprint."""
    prompt = row["prompt"]
    correction = row["source"] == "correction"
    if not isinstance(prompt, str) or row["source"] not in {"statement", "correction"}:
        return None
    label = classify_user(prompt, correction=correction)
    if label.category != "skill":
        return None
    if row["analysis"] == "located" and correction:
        start, end = row["quote_start"], row["quote_end"]
        if not 0 <= start < end <= len(prompt):
            return None
        prompt = prompt[start:end]
        label = classify_user(prompt, correction=True)
    elif row["analysis"] != "local":
        return None
    if not label.procedure_hash or label.procedure_hash != row["procedure_hash"]:
        return None
    return procedure_steps(prompt)


def procedures(
    registry: SkillRegistry,
    *,
    turn_id: str | None = None,
    session_id: str | None = None,
) -> Iterator[Procedure]:
    """Project-wide, not limited to the last page of /learn observations."""
    cursor = registry.db.cursor()
    cursor.row_factory = sqlite3.Row
    groups = {}
    rejected = rejected_demonstrations(registry.db, registry.workspace)
    for row in cursor.execute(
        _EVIDENCE,
        {"workspace": registry.workspace, "session": session_id, "turn": turn_id},
    ):
        if row["reason"] in {"taught", "selected"}:
            source = UserSource(
                registry.workspace, row["session_id"], row["turn_id"], row["prompt"]
            )
            lookup = (
                teaching.from_turn if row["reason"] == "taught" else teaching.selected
            )
            lesson = lookup(registry.db, source)
            if not lesson or lesson.digest(source.text) != row["procedure_hash"]:
                continue
            fingerprint, topic, steps = lesson.digest(), lesson.topic, lesson.steps
        else:
            if not (steps := _steps(row)):
                continue
            fingerprint, topic = row["procedure_hash"], ""
        identity = (fingerprint, row["skill_id"], row["skill_version"], steps, topic)
        tasks = groups.setdefault(identity, {})
        tasks.setdefault(
            row["task_id"],
            Evidence(
                row["task_id"],
                row["session_id"],
                row["turn_id"],
                row["target"],
                row["number"],
                row["source"] == "correction",
                (row["passed"] or 0) > row["event_id"],
                (row["session_id"], row["task_id"]) in rejected
                or (row["failed"] or 0) >= row["event_id"],
                row["mark"] if row["marked"] == fingerprint else None,
            ),
        )
    for (fingerprint, skill, version, steps, topic), tasks in groups.items():
        key = text_hash(json.dumps([registry.workspace, fingerprint, skill, version]))[
            :16
        ]
        yield Procedure(
            key, fingerprint, steps, skill, version, tuple(tasks.values()), topic
        )


def mark(
    registry: SkillRegistry,
    session_id: str,
    turn_id: str,
    kind: str,
    *,
    policy: SkillPolicy,
) -> str:
    """An explicit human attestation for one observed workflow, never an approval."""
    labels = {
        "verified": "已人工核验",
        "priority": "已标记为低频高价值",
        "clear": "已撤销标记",
    }
    if kind not in labels:
        raise ValueError("请选择 verified、priority 或 clear")
    if kind != "clear" and not policy.observing:
        raise ValueError("请先开启技能观察 LEPUS_SKILL_LEARNING=review")
    db = registry.db
    with write_transaction(db):
        if kind == "clear":
            removed = db.execute(
                """DELETE FROM skill_admission_marks WHERE turn_id=? AND EXISTS (
                    SELECT 1 FROM skill_observed_turns WHERE turn_id=? AND session_id=? AND workspace=?)""",
                (turn_id, turn_id, session_id, registry.workspace),
            )
            if not removed.rowcount:
                raise ValueError("当前会话该轮没有可撤销的标记")
            return labels[kind]
        item = next(procedures(registry, turn_id=turn_id, session_id=session_id), None)
        if not item:
            raise ValueError(
                "该轮没有有效的流程候选，请查看 /learn observations here skill"
            )
        db.execute(
            """INSERT INTO skill_admission_marks(turn_id,procedure_hash,kind) VALUES (?,?,?)
            ON CONFLICT(turn_id) DO UPDATE SET kind=excluded.kind,procedure_hash=excluded.procedure_hash""",
            (turn_id, item.fingerprint, kind),
        )
    return f"{labels[kind]} · /learn proposal {item.key} · 未批准或发布任何变更"
