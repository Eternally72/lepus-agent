"""Classify host outcomes and project a shared user observation into the skill ledger."""

import json
import sqlite3

from lepus_agent.learning.lineage import invalid_skill_turns
from lepus_agent.learning.observation import (
    Classification,
    classify_user,
    procedure_steps,
)
from lepus_agent.storage.transaction import write_transaction

from .models import text_hash

__all__ = [
    "CATEGORIES",
    "REASONS",
    "Classification",
    "classify_event",
    "classify_turn",
    "classify_user",
    "procedure_steps",
]

CATEGORIES = {
    "memory": "记忆线索",
    "skill": "技能候选",
    "development": "开发建议",
    "observe": "保留观察",
}
REASONS = {
    "fact": "项目事实，沿用记忆策略",
    "preference": "个人偏好，沿用记忆策略",
    "procedure": "明确的可复用步骤，待准入",
    "taught": "模型从用户原话选取的场景与步骤，待准入",
    "selected": "按用户明确请求核对的流程原话，待准入",
    "permission": "检查权限声明与审批路径，保留现有授权限制",
    "retry": "检查重试上限与停止条件",
    "tool_contract": "检查工具注册与参数格式",
    "tool_defect": "核对可复现的工具错误，补充回归测试",
    "transient": "偶发故障，缺少可复现依据",
    "result": "单次结果不足以推断流程",
    "insufficient": "缺少稳定流程依据",
    "unclassified": "尚未分类",
}


_UNKNOWN = Classification("observe", "insufficient")


def classify_event(source: str, outcome: str) -> Classification:
    """Use fixed host outcomes. A failed invocation alone is not a tool defect."""
    if outcome in {"denied", "skill_revoked"}:
        return Classification("development", "permission")
    if source == "tool" and outcome in {"unknown_tool", "invalid_arguments"}:
        return Classification("development", "tool_contract")
    if outcome == "step_limit":
        return Classification("development", "retry")
    if outcome in {"timeout", "provider_error", "execution_error"}:
        return Classification("observe", "transient")
    return Classification("observe", "result")


def classify_turn(
    db: sqlite3.Connection,
    turn: str,
    *,
    signal: str | None,
    user: Classification,
    prompt: str,
) -> None:
    """Classify only the freshly indexed turn, after optional S31 analysis."""
    with write_transaction(db):
        invalid = invalid_skill_turns(db)
        current = db.execute(
            f"""SELECT t.task_id,t.skill_id,t.skill_version,e.kind
            FROM skill_observed_turns t JOIN run_events e ON e.id=t.event_id
            WHERE t.turn_id=? AND NOT EXISTS (
                SELECT 1 FROM {invalid} f WHERE f.turn_id IN (t.turn_id,t.anchor_turn_id))""",
            (turn,),
        ).fetchone()
        if not current:
            return
        for entry, source, outcome, analysis, start, end in db.execute(
            f"""SELECT id,source,outcome,analysis,quote_start,quote_end FROM skill_observations o
            WHERE turn_id=? AND NOT EXISTS (
                SELECT 1 FROM {invalid} f WHERE f.turn_id=o.target_turn_id)""",
            (turn,),
        ):
            if source == "correction":
                label = user
                if user.category == "skill" and analysis != "local":
                    # A model can narrow the evidence, never supply instructions.
                    label = _UNKNOWN
                    if analysis == "located":
                        quote = classify_user(prompt[start:end], correction=True)
                        if quote.category == "skill":
                            label = quote
            else:
                label = classify_event(source, outcome)
            db.execute(
                """INSERT INTO skill_classifications(observation_id,category,reason,procedure_hash)
                VALUES(?,?,?,?) ON CONFLICT(observation_id) DO NOTHING""",
                (entry, label.category, label.reason, label.procedure_hash),
            )
        # A direct statement is independent of a correction. Never reintroduce
        # a duplicate or orphaned follow-up as a new piece of evidence.
        if signal is None and current[3] == "turn.completed" and user.route is not None:
            key = text_hash(json.dumps(current[:3]))
            db.execute(
                """INSERT INTO skill_classifications
                (statement_turn_id,statement_key,category,reason,procedure_hash)
                VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (turn, key, user.category, user.reason, user.procedure_hash),
            )
