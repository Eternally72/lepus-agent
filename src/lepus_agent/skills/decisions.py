"""Record and recheck project-local release judgments. No publication side effects."""

import json
from dataclasses import asdict, dataclass, replace
from time import time

from lepus_agent.storage.transaction import write_transaction

from .assessments import evaluation_evidence
from .generation import SkillCandidate
from .judgment import RULESET, ReleasePolicy, judge
from .management import plain
from .models import text_hash
from .store import SkillRegistry

_LABELS = {"eligible": "具备代批资格", "review": "待人工审核", "blocked": "阻止发布"}
_RECORDS = """SELECT d.id,d.generation_id,d.fingerprint,d.verdict,d.reports,d.reasons,d.policy
              FROM skill_release_decisions d JOIN skill_generations g ON d.generation_id=g.id
              WHERE g.workspace=?"""


@dataclass(frozen=True)
class ReleaseDecision:
    id: int
    generation_id: int
    fingerprint: str
    verdict: str
    reports: tuple[int, ...]
    reasons: tuple[str, ...]
    policy: str
    new_skill: bool = False

    @property
    def label(self) -> str:
        return f"判定 #{self.id} · 候选 #{self.generation_id} · {_LABELS[self.verdict]}"

    def describe(self) -> str:
        config = json.loads(self.policy)
        reports = "、".join(f"#{n}" for n in self.reports) or "暂无"
        hint = (
            f"复核、发布并启用   /learn rollout {self.id}"
            if self.verdict == "eligible" and config.get("learning") == "auto"
            else ""
        )
        if self.new_skill and self.verdict == "review":
            hint = f"预览并核对新技能   /learn publish decision/{self.id}"
        return plain(
            "\n".join(
                [
                    self.label,
                    f"审核策略 {config['approval']} · 判定规则 v{config['ruleset']} · 评估报告 {reports}",
                    *(f"- {reason}" for reason in self.reasons),
                    "本次仅判定资格，未发布、启用或改变维护权。",
                    *([hint] if hint else []),
                ]
            )
        )

    def values(self) -> tuple:
        return (
            self.generation_id,
            self.fingerprint,
            self.verdict,
            json.dumps(self.reports),
            json.dumps(self.reasons),
            self.policy,
        )


def _compute(
    registry: SkillRegistry, number: int, policy: ReleasePolicy
) -> tuple[ReleaseDecision, SkillCandidate]:
    if not policy.skills.observing:
        raise ValueError("发布判定要求启用技能和 LEPUS_SKILL_LEARNING=review")
    candidate, reports, proof = evaluation_evidence(registry, number)
    current = registry.get(candidate.target) if candidate.base else None
    findings = judge(candidate, current, reports, policy)
    # Review-only receipts from v21 remain readable but cannot authorize writes.
    authorization = {}
    if policy.skills.learning == "auto":
        authorization = {
            "learning": "auto",
            "activation_event": registry.db.execute(
                "SELECT max(id) FROM skill_enable_events WHERE skill_id=?",
                (current.id if current else None,),
            ).fetchone()[0],
        }
    snapshot = json.dumps(
        {
            **authorization,
            "ruleset": RULESET,
            "approval": policy.skills.approval,
            "activation": policy.skills.activation,
            "read_file": policy.read_file,
            "skill_view": policy.skill_view,
            "model_hash": text_hash(json.dumps(asdict(policy.model)))
            if policy.model
            else None,
        },
        sort_keys=True,
    )
    decision = ReleaseDecision(
        0,
        number,
        text_hash(json.dumps([proof, snapshot])),
        findings.verdict,
        tuple(r.id for r in reports),
        findings.reasons,
        snapshot,
        new_skill=candidate.base is None,
    )
    if current:
        registry._check_file(current)
    return decision, candidate


def _verified(row: tuple, decision: ReleaseDecision) -> ReleaseDecision:
    if row[1:] != decision.values():
        raise ValueError("报告、策略或判定记录已变化，请重新判定")
    return replace(decision, id=row[0])


def judge_release(
    registry: SkillRegistry, number: int, *, policy: ReleasePolicy
) -> ReleaseDecision:
    """Bind all reports and the current policy in one idempotent transaction."""
    with write_transaction(registry.db):
        decision, _ = _compute(registry, number, policy)
        row = registry.db.execute(
            _RECORDS + " AND d.generation_id=? AND d.fingerprint=?",
            (registry.workspace, number, decision.fingerprint),
        ).fetchone()
        if row:
            return _verified(row, decision)
        identifier = registry.db.execute(
            """INSERT INTO skill_release_decisions(
               generation_id,fingerprint,verdict,reports,reasons,policy,created_at
               ) VALUES(?,?,?,?,?,?,?)""",
            (*decision.values(), time()),
        ).lastrowid
        return replace(decision, id=identifier)


def _recheck(
    registry: SkillRegistry, number: int, policy: ReleasePolicy
) -> tuple[ReleaseDecision, SkillCandidate]:
    row = registry.db.execute(
        _RECORDS + " AND d.id=?", (registry.workspace, number)
    ).fetchone()
    if not row:
        raise ValueError("当前项目未找到该判定")
    decision, candidate = _compute(registry, row[1], policy)
    return _verified(row, decision), candidate


def load_decision(
    registry: SkillRegistry, number: int, *, policy: ReleasePolicy
) -> ReleaseDecision:
    return _recheck(registry, number, policy)[0]


def review_new(
    registry: SkillRegistry, number: int, *, policy: ReleasePolicy
) -> tuple[ReleaseDecision, SkillCandidate]:
    """Only a new project skill may use the manual creation path."""
    decision, candidate = _recheck(registry, number, policy)
    if decision.verdict != "review" or candidate.base is not None:
        raise ValueError("只能人工发布待审核的新建项目技能，不能覆盖现有技能")
    return decision, candidate


def require_eligible(
    registry: SkillRegistry, number: int, *, policy: ReleasePolicy
) -> SkillCandidate:
    """Recompute under the release transaction. Never trust a saved verdict alone."""
    with write_transaction(registry.db):
        decision, candidate = _recheck(registry, number, policy)
        if decision.verdict != "eligible":
            raise ValueError(decision.label)
        return candidate


def decision_list(registry: SkillRegistry, *, policy: ReleasePolicy) -> str:
    rows = registry.db.execute(
        _RECORDS + " ORDER BY d.id DESC", (registry.workspace,)
    ).fetchall()
    lines = []
    latest = {}
    for row in rows:
        try:
            if row[1] not in latest:
                latest[row[1]] = _compute(registry, row[1], policy)[0]
            lines.append(_verified(row, latest[row[1]]).label)
        except ValueError:
            lines.append(f"判定 #{row[0]} · 已失效")
    return plain("\n".join(lines)) or "当前项目暂无发布判定"
