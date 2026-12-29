"""Pure classification of user statements. Routing neither grants rights nor writes data."""

import json
import re
from dataclasses import dataclass, field
from hashlib import sha256

from lepus_agent.shared.lexical import normalize

from .sources import sensitive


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

_NEGATIVE = re.compile(
    r"不要|不应该|并非|不再|禁止|别学|请勿|不许|\b(?:not|never|don't)\b"
)


def teachable(prompt: str) -> bool:
    """Screen the whole source, including qualifiers outside a selected quote."""
    if not 6 <= len(prompt.encode()) <= 2048 or sensitive(prompt):
        return False
    text = " ".join(normalize(prompt).split()).strip(" 。.!")
    return len(text) >= 6 and not any(
        pattern.search(text)
        for pattern in (
            _UNCERTAIN,
            _ONE_OFF,
            _PERMISSION,
            _RETRY,
            _DEFECT,
            _INCIDENT,
            _NEGATIVE,
        )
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
        if _NEGATIVE.search(text):
            return _UNKNOWN
        if steps := procedure_steps(text):
            return Classification(
                "skill", "procedure", sha256(json.dumps(steps).encode()).hexdigest()
            )
    return _UNKNOWN


# Only direct user follow-ups can make a claim about a prior result.
_CORRECTION = re.compile(
    r"^(?:(?:你|你刚才|上次|刚才|这里|这一步|这个结果|上一步|(?:第\s*\d+\s*步))?(?:还是|又|仍然)?"
    r"(?:不对(?=$|[\s.,!:。]|应该|要|请)|有误|错了|写错了|搞错了|漏了|漏掉了|弄错了|没有按)|"
    r"纠正(?:一下)?[,: ]|我说的是|我说过|我已经说过|不是.{1,100}(?:而是|应该)|"
    r"(?:wrong|incorrect|correction|that's wrong|that is wrong|you missed|i meant|still wrong)\b)"
)
_RETRY_REQUEST = re.compile(
    r"^(?:请)?(?:重试|再试一次|重新执行|重来|再来一次|再跑一次|retry|try again|run again)[.!。 ,]*$"
)
_VERIFICATION = re.compile(
    r"^(?:(?:我(?:已|刚)?(?:运行|跑了?)?)?(?:测试|验证|验收|检查)(?:结果)?[ :]*"
    r"(?:全部|已|仍然)?(通过|成功|失败|不通过|没通过|没有通过|未通过|未成功)了?"
    r"|(?:tests?|verification|checks?)\s+(passed|failed))(?=$|[\s.,!:。])"
)


def _signal(prompt: str) -> str | None:
    text = normalize(prompt)
    if _RETRY_REQUEST.fullmatch(text):
        return "retry"
    if text.endswith(("?", "吗", "么")):
        return None
    if match := _VERIFICATION.match(text):
        passed = match[1] in {"通过", "成功"} or match[2] == "passed"
        return "reported_pass" if passed else "reported_fail"
    if match := _CORRECTION.match(text):
        if not text[match.end() :].strip(" .,!:。"):
            return "retry"
        return "correction"
    return None


@dataclass(frozen=True)
class Observation:
    prompt: str = field(repr=False)
    signal: str | None
    user: Classification

    @classmethod
    def read(cls, prompt: str) -> Observation:
        signal = _signal(prompt)
        return cls(
            prompt, signal, classify_user(prompt, correction=signal == "correction")
        )
