"""Explicit human decisions on live proposals, without generating or publishing."""

import json
from dataclasses import dataclass
from time import time

from lepus_agent.learning.review import review_one

from .policy import SkillPolicy
from .proposals import Proposal, describe_proposal, proposals
from .store import SkillRegistry


@dataclass(frozen=True)
class PendingReview:
    code: str
    details: str


def pending(registry: SkillRegistry) -> list[PendingReview]:
    return [
        PendingReview(item.snapshot(registry)[:20], describe_proposal(item))
        for item in proposals(registry, pending_only=True)
    ]


def accepted(registry: SkillRegistry) -> list[Proposal]:
    """Only approvals that still match the live evidence and target."""
    return [
        item
        for item in proposals(registry, include_waiting=True)
        if item.decision == "accept"
    ]


def review_list(registry: SkillRegistry) -> str:
    items = pending(registry)
    if not items:
        return "当前项目暂无待审技能提案"
    lines = [f"当前项目 · 待审 {len(items)} 项"]
    for item in items:
        lines.extend([item.details, f"审核码 {item.code}"])
    lines.append("采纳或拒绝   /learn review accept|reject 审核码")
    return "\n\n".join(lines)


def decide(
    registry: SkillRegistry, code: str, decision: str, *, policy: SkillPolicy
) -> str:
    if decision not in {"accept", "reject"}:
        raise ValueError("请选择 accept 或 reject")
    if decision == "accept" and not policy.observing:
        raise ValueError("采纳提案请先开启技能观察 LEPUS_SKILL_LEARNING=review")

    def live():
        for proposal in proposals(registry, pending_only=True):
            snapshot = proposal.snapshot(registry)
            yield snapshot[:20], (proposal, snapshot)

    with review_one(
        registry.db,
        code,
        live,
        stale="提案已处理或依据、目标已变化，请重新查看 /learn review",
    ) as (item, snapshot):
        registry.db.execute(
            """INSERT INTO skill_reviews(workspace,suggestion,snapshot,tasks,decision,reviewed_at)
               VALUES(?,?,?,?,?,?)""",
            (
                registry.workspace,
                item.suggestion,
                snapshot,
                json.dumps(sorted(item.tasks)),
                decision,
                time(),
            ),
        )
    result = "已采纳" if decision == "accept" else "已拒绝"
    return f"{result}提案 {item.procedure.key} · 未生成草稿、补丁或发布版本"
