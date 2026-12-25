"""Constrain a few unambiguous personal questions to approved L0 statements."""

import re
from dataclasses import dataclass

from lepus_agent.shared.lexical import match_query, normalize, terms

from .claims import tentative_quote
from .coverage import destination_of
from .identifiers import IDENTIFIER
from .store import Memory

_DESTINATIONS = re.compile(
    r"(?:which|what) (?:cities|countries|places) (?:did i (?:visit|travel to|go to)|have i (?:visited|been to))\??"
    r"|我(?:都|曾经)?(?:去过|去了|到访过)哪些(?:地方|城市|国家)\??"
)
_READING = re.compile(
    r"(?:which|what) (?:[\w-]+ )?(?:books?|novels?) (?:am|was) i (?:currently )?reading\??"
    r"|我(?:最近|目前|现在)?(?:在|正在)(?:读|阅读|看)(?:什么|哪本|哪些)书\??"
)
_READING_NOW = re.compile(
    r"^(?i:i(?:[’']m| am| was) (?:currently |now |still )?reading )"
    r'(?:"|“|[A-Z]|\b(?:the |a )?(?:book|novel)\b)|'
    r"^我(?:最近|现在|目前)?(?:正在|在)(?:阅读|读|看)(?:《|一本|那本|这本)"
)
# Retrieval may also use less structured sentences already approved in full.
_VISIT = re.compile(
    r"^(?i:(?:last \w+[, ]+|yesterday,? )?I(?: (?:went to|visited|travell?ed to)|"
    r"(?: have|[’']ve) been to) )[A-Z][\w’-]*(?!\w)"
)
_WHY = re.compile(
    r"why did i (?:decide to )?(?P<action>join|start|open|leave|choose|pick|create|move to) "
    r"(?:(?:the|a|an|my) )?(?P<subject>[\w -]{2,60})\??"
)
_ZH_WHY = re.compile(
    r"(?:我(?:当初|最初|当时)?(?:为什么|为何)|(?:为什么|为何)我)(?:要|决定)?"
    r"(?P<action>加入|离开|选择|开办|创办|成立|开始|参加|搬到)了?(?P<subject>[\w-]{2,32})\??"
)
_IDEAL = re.compile(
    r"(?:what (?:did i want|would i like) my ideal |what would my ideal )"
    r"(?P<subject>[\w -]{2,40}?) (?:to )?(?:look like|have|include)\??"
    r"|我理想的(?P<zh>[\w-]{2,24})(?:是什么样的?|有哪些特点|需要什么)\??"
)
_FEATURE = re.compile(
    r"\b(?:my ideal|i want|i['’]m after|i prefer|i (?:even )?found [\w -]+ with)\b|"
    r"我(?:理想的|想要|希望|喜欢|偏好)"
)
_ACTIONS = {
    "join": "join joined joining",
    "start": "start started starting",
    "open": "open opened opening",
    "leave": "leave left leaving",
    "choose": "choose chose choosing",
    "pick": "pick picked picking",
    "create": "create created creating",
    "move to": "move moved moving",
}
_REASON = re.compile(
    r"\b(?:because|since|so (?:that )?i|in order to|due to|thanks to|"
    r"(?:led|pushed|inspired|motivated) me|gave me (?:the )?(?:push|idea)|reason)\b|['’]cause\b"
)


def _phrase(subject: str) -> str:
    # The index uses the same tokenization. Never pass user FTS syntax through.
    return '"' + " ".join(terms(subject)) + '"'


@dataclass(frozen=True)
class PersonalLookup:
    intent: str
    match: str
    subject: str = ""
    action: str = ""

    @classmethod
    def parse(cls, query: str) -> PersonalLookup | None:
        if _DESTINATIONS.fullmatch(query):
            return cls(
                "destinations",
                match_query("visited traveled travelled trip 去过 去了 到访 游览")
                + ' OR "been to" OR "went to"',
            )
        if _READING.fullmatch(query):
            return cls("reading", match_query("reading 在读 阅读 在看"))
        if (ideal := _IDEAL.fullmatch(query)) and not IDENTIFIER.search(query):
            subject = (ideal["subject"] or ideal["zh"]).strip()
            if not terms(subject) or re.search(r"\b(?:and|or)\b|以及|或者", subject):
                return None
            cues = match_query("ideal want after prefer found 理想 想要 希望 喜欢 偏好")
            return cls("features", f"{_phrase(subject)} AND ({cues})", subject)
        if (why := _ZH_WHY.fullmatch(query)) and not IDENTIFIER.search(query):
            subject, action = why["subject"], why["action"]
            if not terms(subject) or re.search("以及|或者|并且", subject):
                return None
            reasons = match_query("因为 由于 为了 原因 所以 于是 促使")
            return cls("reason", f"{_phrase(subject)} AND ({reasons})", subject, action)
        if (why := _WHY.fullmatch(query)) and not IDENTIFIER.search(query):
            subject = why["subject"].strip()
            if not terms(subject) or re.search(r"\b(?:and|or)\b", subject):
                return None
            action = why["action"]
            reasons = match_query(
                "because since so order due thanks led pushed inspired motivated gave reason cause"
            )
            match = f"{_phrase(subject)} AND ({match_query(_ACTIONS[action])}) AND ({reasons})"
            return cls("reason", match, subject, action)
        return None

    @property
    def subject_match(self) -> str:
        return _phrase(self.subject)

    def _explains(self, text: str, linked: bool) -> bool:
        if self.action not in _ACTIONS:
            return bool(
                re.search(
                    rf"我(?:当时|当初|最初|就|才|最终)?(?:决定)?{self.action}了?{re.escape(self.subject)}",
                    text,
                )
                and (linked or re.search("因为|由于|为了|原因|所以|于是|促使", text))
            )
        verbs = "|".join(_ACTIONS[self.action].split())
        action = re.search(
            rf"\b(?:i(?:['’]m| am| decided to| wanted to| wanna)?|me (?:to|the push to)(?: finally)?) (?:{verbs})\b",
            text,
        )
        if not action or not (linked or _REASON.search(text)):
            return False
        # A second project mentioned in the explanation is not the action's object.
        obj = _REASON.split(text[action.end() :], maxsplit=1)[0]
        return bool(re.match(rf"[^,;.!?]{{0,48}}\b{re.escape(self.subject)}\b", obj))

    def accepts(self, item: Memory, *, linked: bool = False) -> bool:
        if tentative_quote(item.content, item.content):
            return False
        if self.intent == "features":
            text = normalize(item.content)
            return bool(
                (self.subject in item.aliases or self.subject in text)
                and _FEATURE.search(text)
            )
        if self.intent == "reason":
            text = normalize(item.content)
            if re.search(r'\b(?:said|told|says|wrote)\b|[“"「]|[他她]说|据说', text):
                return False
            return any(
                self._explains(part, linked)
                for part in re.split(r"[。！？!?；;]|(?<=\.)\s+", text)
            )
        if item.kind == "plan":
            return False
        if self.intent == "reading":
            return bool(_READING_NOW.match(item.content))
        return bool(destination_of(item.content) or _VISIT.match(item.content))
