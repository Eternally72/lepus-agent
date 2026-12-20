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


def pending(registry: SkillRegistry, *, show_ids: bool = True) -> list[PendingReview]:
    return [
        PendingReview(
            item.snapshot(registry)[:20], describe_proposal(item, show_ids=show_ids)
        )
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

    # Expensive classification and Markdown parsing happen without the
    # writer lock. Reject any intervening commit from another connection.
    def generation() -> tuple[int, int]:
        version = registry.db.execute("PRAGMA data_version").fetchone()[0]
        return version, registry.db.total_changes

    before = generation()
    items = proposals(registry, pending_only=True)

    def live():
        if generation() != before:
            raise ValueError("审核期间资料已变化，请重新查看 /learn review")
        for proposal in items:
            snapshot = proposal.snapshot(registry)
            if snapshot[:20] == code and proposal.ref:
                registry._check_file(registry.get(proposal.ref))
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
