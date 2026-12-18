"""Local S32 routing. Labels and procedure fingerprints never grant authority."""

import json
import re
import sqlite3
from dataclasses import dataclass

from lepus_agent.memory.lexical import normalize
from lepus_agent.memory.store import write_transaction
from lepus_agent.memory.summary import sensitive

from .models import text_hash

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
    "permission": "检查权限声明与审批路径，保留现有授权限制",
    "retry": "检查重试上限与停止条件",
    "tool_contract": "检查工具注册与参数格式",
    "tool_defect": "核对可复现的工具错误，补充回归测试",
    "transient": "偶发故障，缺少可复现依据",
    "result": "单次结果不足以推断流程",
    "insufficient": "缺少稳定流程依据",
    "unclassified": "尚未分类",
}


@dataclass(frozen=True)
class Classification:
    category: str
    reason: str
    procedure_hash: str | None = None

    @property
    def route(self) -> str | None:
        """An unrecognized message leaves the existing memory policy alone."""
        return None if self.reason == "insufficient" else self.category


_UNKNOWN = Classification("observe", "insufficient")
# Match the user's own assertion, never the assistant, tool output or a generated
# paraphrase. Negative context is checked against the entire input, not a quote.
_UNCERTAIN = re.compile(
    r"\?|吗$|(?:^|[,。 ])是否|请问|能否|假设|举例|例如|转述|原文|他说|她说|不要记|别记|忘掉|遗忘|"
    r'[\x00-\x08「『“”」』"]|'
    r"\b(?:suppose|hypothetically|example|forget|do not remember|don't remember)\b"
)
_ONE_OFF = re.compile(
    r"这次|本次|这一次|仅限|临时|暂时|偶尔|偶发|这回|今天|"
    r"\b(?:this time|just once|one[- ]off|temporarily|today|occasionally)\b"
)
_PERMISSION = re.compile(
    r"权限|越权|(?:绕过|跳过|自动|免|无需)(?:所有|全部)?(?:审批|授权|批准)|"
    r"\b(?:permissions?|unauthorized|access denied|(?:bypass|skip) (?:all )?approvals?)\b"
)
_RETRY = re.compile(
    r"自动重试|反复重试|重复重试|重试(?:次数|策略|逻辑|上限|间隔|机制|限制|\s*\d)|"
    r"(?:超时后|失败后|每次|一直|无限|不要|禁止|先|再|应该|最多).{0,12}重试|退避|"
    r"\b(?:retries|retry (?:policy|limit|logic|count|\d+)|retrying|auto[- ]?retry|backoff)\b"
)
_DEFECT = re.compile(
    r"(?:工具|接口|[a-z]+_[a-z_]+).{0,60}(?:缺陷|漏洞|bug|必现|稳定复现|固定报错|"
    r"(?:总是|每次|始终).{0,20}(?:报错|出错|失败|崩溃|异常))|"
    r"(?:每次|总是|必现|稳定复现).{0,50}(?:工具|[a-z]+_[a-z_]+).{0,40}(?:报错|出错|失败|崩溃)|"
    r"\b(?:tool bug|tool defect|tool always fails|reproducible tool error)\b"
)
_INCIDENT = re.compile(
    r"(?:这次|刚才|刚刚|偶尔|偶发|临时|暂时).{0,30}(?:故障|超时|报错|连接失败|服务不可用|断网)|"
    r"\b(?:transient|temporary|intermittent) (?:error|timeout|failure|outage)\b"
)
_PREFERENCE = re.compile(
    r"我(?!们).{0,12}(?:偏好|喜欢|习惯|更倾向|常用|首选|偏爱)|我的(?:语言|名字|姓名|时区)|"
    r"(?:以后|默认).{0,15}(?:用|使用).{1,12}(?:回答|回复)|"
    r"\b(?:i (?:prefer|like|usually use)|my (?:preference|name|timezone))\b"
)
_FACT = re.compile(
    r"(?:项目|仓库|团队|我们|版本|目录|路径|环境|数据库|端口)"
    r"(?:当前|目前|现在|默认|一直|已经|仍然|都|主要|统一|中|里|的)?\s*"
    r"(?:使用|采用|用的|位于|决定|是(?!不是|否)|为)|"
    r"\b(?:project|repository|team|we|version|database) (?:uses?|is|chose|requires?)\b"
)
_RECURRING = re.compile(
    r"以后|今后|每次|每当|统一按|固定流程|标准流程|始终|一律|总是|"
    r"时[, :]*(?:应当|需要|都|请)?先|"
    r"\b(?:always|every time|from now on|whenever|standard procedure|when .{1,80}, first)\b"
)
# Require two actions, not just a durable wording like "always use Chinese".
_STEPS = re.compile(
    r"先(?:要)?\s*(.{2,100}?)[,; ]*(?:然后|接着|再|最后)\s*(.{2,200})$"
    r"|\bfirst[ ,:]+(.{2,100}?)[ ,;]+then[ ,:]+(.{2,200})$"
)


def procedure_steps(prompt: str) -> tuple[str, str] | None:
    """Recover the same normalized pair used for the S32 fingerprint."""
    text = " ".join(normalize(prompt).split()).strip(" 。.!")
    match = _STEPS.search(text)
    if match:
        first, second = (s.strip(" ,;:") for s in match.groups() if s is not None)
        if first != second and min(len(first), len(second)) >= 2:
            return first, second
    return None


def classify_user(prompt: str, *, correction: bool = False) -> Classification:
    """Classify only bounded first-person material. Ambiguity stays local."""
    if len(prompt.encode()) > 2048 or sensitive(prompt):
        return _UNKNOWN
    text = " ".join(normalize(prompt).split()).strip(" 。.!")
    if _UNCERTAIN.search(text):
        return _UNKNOWN
    for pattern, reason in (
        (_PERMISSION, "permission"),
        (_RETRY, "retry"),
        (_DEFECT, "tool_defect"),
    ):
        if pattern.search(text):
            return Classification("development", reason)
    if _INCIDENT.search(text):
        return Classification("observe", "transient")
    if _ONE_OFF.search(text):
        return _UNKNOWN
    if _PREFERENCE.search(text):
        return Classification("memory", "preference")
    if _FACT.search(text):
        return Classification("memory", "fact")
    if correction or _RECURRING.search(text):
        if re.search(r"不要|不应该|并非|不再|禁止|\b(?:not|never|don't)\b", text):
            return _UNKNOWN
        if steps := procedure_steps(text):
            return Classification("skill", "procedure", text_hash(json.dumps(steps)))
    return _UNKNOWN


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
        current = db.execute(
            """SELECT t.task_id,t.skill_id,t.skill_version,e.kind
            FROM skill_observed_turns t JOIN run_events e ON e.id=t.event_id
            WHERE t.turn_id=? AND NOT EXISTS (
                SELECT 1 FROM memory_forgotten f WHERE f.turn_id IN (t.turn_id,t.anchor_turn_id))""",
            (turn,),
        ).fetchone()
        if not current:
            return
        for entry, source, outcome, analysis, start, end in db.execute(
            """SELECT id,source,outcome,analysis,quote_start,quote_end FROM skill_observations o
            WHERE turn_id=? AND NOT EXISTS (
                SELECT 1 FROM memory_forgotten f WHERE f.turn_id=o.target_turn_id)""",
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
