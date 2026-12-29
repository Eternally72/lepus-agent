"""Ground a choice or its retraction in an explicit subject and value."""

import re
from collections.abc import Callable, Iterable

from lepus_agent.shared.lexical import normalize

from .claims import Claim, qualified_choice, tentative_quote
from .provenance import Evidence
from .store import Memory

_CHOICE = re.compile(
    r"我(?:在|为)(?P<subject>[\w.-]{1,80}?)(?:主动|自己)?(?:选择了?|首选|偏好)\s*"
    r"(?P<value>[\w.+/-]{1,60}?)\s*作为(?P<attribute>[\w-]{1,40})[。！]?"
)
_ENGLISH_CHOICE = re.compile(
    r"I (?:chose|choose|prefer) (?P<value>[\w.+/-]{1,60}) as (?:my |the )?"
    r"(?P<attribute>[\w -]{1,40}?) (?:for|in) (?P<subject>[\w .-]{1,80}?)[.!]?",
    re.IGNORECASE,
)

_RETRACTION = re.compile(
    r"(?P<cue>(?:(?:我(?:要|得)?)?(?:更正|纠正)(?:一下)?|(?:之前|上次)我说得不对)[，,:：]\s*)?"
    r"(?:我(?:在|为))?(?P<subject>[\w.-]{1,80}?)(?:项目|那边|工作区)?(?:使用|用|选择了?)\s*"
    r"(?P<value>[\w.+/-]{1,60}?)\s*(?:是|属于)(?:团队|项目|公司|组长|主管)(?:的)?(?:要求的?|规定的?|定的)"
    r"(?P<denial>[，,]\s*(?:我没有决定权|(?:不代表|并非|并?不是)我(?:的)?(?:个人)?(?:偏好|选择|选的)))?[。！]?"
)
_MANDATE = re.compile(
    r"(?P<subject>[\w.-]{1,80}?)(?:项目)?(?:统一|强制)(?:要求|规定)(?:使用|用)\s*"
    r"(?P<value>[\w.+/-]{1,60}?)[。，；]\s*(?:之前|上次)我说这(?:个)?是(?:自己|我个人)的选择"
    r"[，,]说错了[。！]?"
)


_ENGLISH_RETRACTION = re.compile(
    r"Correction[:,]\s+I (?:use|used|chose) (?P<value>[\w.+/-]{1,60}) (?:for|in) "
    r"(?P<subject>[\w .-]{1,80}?) (?:because (?:my|the) (?:team|company) required it|"
    r"as (?:a )?(?:team|project) requirement)(?:, not (?:by choice|my (?:personal )?preference))?[.!]?",
    re.IGNORECASE,
)


_TEAM_CORRECTION = re.compile(
    r"(?:我(?:得|要)?改口|上次我说错了|更正一下)[，,]\s*(?P<subject>[\w.-]{1,80}?)"
    r"(?:当时|那会儿)?(?:是)?(?:大家|团队|公司)(?:统一|强制)(?:定了|指定|决定|要求)(?:要)?(?:使用|用)\s*"
    r"(?P<value>[\w.+/-]{1,60}?)(?:[，,]\s*(?:个人喜欢不喜欢跟这事儿没关系|"
    r"(?:跟|和)我(?:的)?(?:个人)?喜好无关|不是我(?:自己)?(?:的选择|选的)))?[。！]?"
)
_ENGLISH_MANDATE = re.compile(
    r"I (?:was wrong|got (?:that|it) wrong(?: earlier)?) about (?P<subject>[\w -]{1,80})[.,] "
    r"(?:the|my) (?:team|company) (?:made me use|required me to use|mandated) "
    r"(?P<value>[\w.+/-]{1,60}?)(?:, (?:it was(?:n't| not) my (?:personal )?(?:decision|choice)|"
    r"not (?:my choice|by choice)))?[.!]?",
    re.IGNORECASE,
)


# Each construction binds a subject, an attribute and a literal choice. No
# inference from a lone product mention, a model-assigned topic or an obligation.
_SELF_PICK = re.compile(
    r"(?P<subject>[\w.-]{1,80}?)(?:这边|那边)?的(?P<attribute>[\w-]{1,40}?)"
    r"是我(?:自己|亲自)(?:挑|选|定)的[，,](?:试了几[个种款]后)?"
    r"我(?:更喜欢|偏爱|最中意|选了?)\s*(?P<value>[\w.+/-]{1,60}?)[。！]?"
)
_FREE_CHOICE = re.compile(
    r"(?:做|在)(?P<subject>[\w.-]{1,80}?)时(?:没人|没有人)限制我用哪(?:款|种|个)"
    r"(?P<attribute>[\w-]{1,40})[，,]我(?:自己)?(?:最中意的|最喜欢的|首选的)"
    r"(?:还)?是\s*(?P<value>[\w.+/-]{1,60}?)[。！]?"
)
_OWN_DECISION = re.compile(
    r"(?:轮到|在)(?P<subject>[\w.-]{1,80}?)了?[，,](?P<attribute>[\w-]{1,40}?)"
    r"我(?:又|也)?按(?:自己|个人)(?:的)?(?:喜好|偏好)(?:定|选)了?\s*"
    r"(?P<value>[\w.+/-]{1,60}?)[。！]?"
)
_PURPOSE_PICK = re.compile(
    r"(?:换到|转到|在)(?P<subject>[\w.-]{1,80}?)(?:后|时)[，,]"
    r"我(?:试过好?几种方案[，,])?(?:最后|最终)?(?:还是)?(?:自己|亲自)(?:选|挑|定)了\s*"
    r"(?P<value>[\w.+/-]{1,60}?)\s*(?:来做|用于|作为)(?P<attribute>[\w-]{1,40})[。！]?"
)
_FOR_PROJECT = re.compile(
    r"(?:For|On|In) (?P<subject>[\w -]{1,80}?),? I (?:personally )?(?:picked|chose|selected|went with) "
    r"(?P<value>[\w.+/-]{1,60}) (?:myself )?(?:as|for) (?:my |the )?"
    r"(?P<attribute>[\w -]{1,40}?)(?:, after trying (?:several |some )?alternatives)?[.!]?",
    re.IGNORECASE,
)
_MY_CALL = re.compile(
    r"(?P<subject>[\w -]{1,80}?) was my call(?: too)?, (?:and )?I (?:went with|picked|chose) "
    r"(?P<value>[\w.+/-]{1,60}) (?:as|for) (?:my |the )?"
    r"(?P<attribute>[\w -]{1,40}?)(?: again)?[.!]?",
    re.IGNORECASE,
)
_PERSONAL_PICK = re.compile(
    r"(?:Nobody|No one) chose for me (?:on|in|for) (?P<subject>[\w -]{1,80})[.,] "
    r"My (?:personal )?(?:pick|choice) for (?:the |my )?(?P<attribute>[\w -]{1,40}?) "
    r"(?:is|was) (?P<value>[\w.+/-]{1,60}?)[.!]?",
    re.IGNORECASE,
)


_FIRST_PERSON = re.compile(
    r"\bI (?:personally |ultimately |finally )?(?:picked|chose|selected|settled on|opted for|went with) "
    r"(?P<value>[\w.+/-]{1,60}?)(?=[\s,.!?]|$)|"
    r"我(?:亲自|自己|个人|最终|还是)*(?:挑了|选了|选用|选定|选择了?)\s*(?P<zh>[\w.+/-]{1,60})(?=\s|[，。！]|$)",
    re.IGNORECASE,
)
_OTHER_VOICE = re.compile(
    r"""[:："'“”「」;；]|同事|团队|别人|据说|这次|临时|曾经|仅限|"""
    r"\b(?:someone|colleague|coworker|team|said|told|thought|might|would|only|during|previously|until)\b",
    re.IGNORECASE,
)


def _subject(name: str) -> str:
    # A project with and without its suffix is still one source of preference.
    name = normalize(name)
    return name.removesuffix("项目") or name


def _tagged_choice(item: Memory) -> Claim | None:
    """Bind roles in any order, only when each label is a literal part of the same choice."""
    text = item.content.rstrip(".!。！")
    if _OTHER_VOICE.search(text) or re.search(r"[。!！?？]|\.\s", text):
        return None
    picks = list(_FIRST_PERSON.finditer(text))
    if len(picks) != 1:
        return None
    value = picks[0]["value"] or picks[0]["zh"]
    labels = set(item.aliases)
    if normalize(value) not in labels:
        return None
    line = normalize(text)
    subjects, fields = set(), set()
    for name in labels - {normalize(value)}:
        literal = re.escape(name)
        if re.match(
            rf"(?:(?:at|on|in|for) (?:the )?|(?:我)?在){literal}(?=[\s,，]|项目|我|时)",
            line,
        ):
            subjects.add(_subject(name))
        elif re.search(
            rf"(?:\b(?:for|as) (?:the |my |our )?{literal}(?!\w)|(?:作为|用作|的){literal})",
            line,
        ):
            fields.add(name)
    if len(subjects) == len(fields) == 1:
        return Claim(subjects.pop(), fields.pop(), value)
    return None


def stated_choice(text: str, *, record: Memory | None = None) -> Claim | None:
    """An independent, complete user choice. Stored summaries also need matching aliases."""
    match = (
        _CHOICE.fullmatch(text)
        or _ENGLISH_CHOICE.fullmatch(text)
        or _SELF_PICK.fullmatch(text)
        or _FREE_CHOICE.fullmatch(text)
        or _OWN_DECISION.fullmatch(text)
        or _PURPOSE_PICK.fullmatch(text)
        or _FOR_PROJECT.fullmatch(text)
        or _MY_CALL.fullmatch(text)
        or _PERSONAL_PICK.fullmatch(text)
    )
    if (
        record
        and match
        and not {
            normalize(match["subject"]),
            _subject(match["subject"]),
        }.intersection(record.aliases)
    ):
        return None
    # In this exact construction the negation applies only to external control.
    if match and match.re is _FREE_CHOICE:
        text = re.sub("没有?人限制我", "", text, count=1)
    if qualified_choice(text) or tentative_quote(text, text):
        return None
    if not match:
        return _tagged_choice(record) if record else None
    return Claim(
        _subject(match["subject"]), normalize(match["attribute"]), match["value"]
    )


def personal_choice(item: Memory) -> Claim | None:
    if item.kind not in ("preference", "decision") or item.declared:
        return None
    return stated_choice(item.content, record=item)


def retraction(text: str) -> tuple[str, str] | None:
    match = (
        _RETRACTION.fullmatch(text)
        or _MANDATE.fullmatch(text)
        or _TEAM_CORRECTION.fullmatch(text)
        or _ENGLISH_MANDATE.fullmatch(text)
        or _ENGLISH_RETRACTION.fullmatch(text)
    )
    if match and match.re is _RETRACTION and not (match["cue"] or match["denial"]):
        return None
    return (_subject(match["subject"]), match["value"]) if match else None


def inference_signal(item: Memory) -> str:
    """A grounded choice uses the user's attribute, retaining the original tag in L0."""
    if not item.signal or not (choice := personal_choice(item)):
        return item.signal
    if normalize(item.signal.partition("=")[2]) != normalize(choice.value):
        return ""
    return f"{choice.attribute}={choice.value}"


_REASON = (
    r"(?:(?:我(?:的|自己)?)?(?:个人)?(?:偏好|选择|选的)|(?:团队|公司)的?(?:要求|规定))"
)
_MOTIVATION = re.compile(
    r"(?:我(?:在|为))?(?P<subject>[\w.-]{2,80}?)(?:项目|那边|工作区)?(?:使用|用|选择了?)\s*"
    r"(?P<value>[\w.+/-]{1,60}?)\s*(?:是|算|属于|代表)(?:是)?"
    rf"{_REASON}(?:还是{_REASON})?(?:吗|么)?\??"
)


def motivation(query: str) -> tuple[str, str] | None:
    """A specific project's rationale can't be supplied by a general preference."""
    if match := _MOTIVATION.fullmatch(query):
        return match["subject"], match["value"]
    return None


_MY_PREFERENCE = re.compile(
    r"(?:请问|还记得)?我(?:本人|自己)?(?:平时|通常|一般|一直|最)?喜欢([\u3400-\u9fff]{1,8})什么(?:呢|吗)?\??"
)
_WHY = re.compile(
    r"([\w.-]{2,48})项目(?:为什么|为何)(?:选用|使用|用|选择)了?\s*([\w.+/-]{1,60})\??"
)
_REQUIRED = re.compile(
    r"\s*(?:并?不是|并非)我(?:本人|自己|个人)?(?:选的|的选择|的偏好),"
    r"(?:而?是)(?:公司|团队|部门|项目组)(?:统一|强制)?(?:规定|指定|要求|决定)的?[。!]?"
)


def attribution(
    query: str,
) -> Callable[[Iterable[Evidence]], tuple[Evidence, ...]] | None:
    """Find verbatim first-person choices or a specific denial of choice.

    These are read-only comparisons. They do not authorize a new profile or
    an edit to a card that may contain unrelated statements.
    """
    if personal := _MY_PREFERENCE.fullmatch(query):
        predicate = re.compile(
            r"(?:^|,)我(?:本人|自己)?(?:平时|通常|一般|一直|现在|也|还|最)?"
            r"(?:不再|不)?喜欢" + re.escape(personal[1])
        )

        def own(statements):
            return tuple(
                s
                for s in statements
                if (text := normalize(s.quote)).startswith("我")
                and predicate.search(text)
                and not tentative_quote(text, text)
            )

        return own

    why = _WHY.fullmatch(query)
    target = why.groups() if why else motivation(query)
    if not target:
        return None
    subject, value = map(re.escape, target)
    prefix = re.compile(
        rf"^(?:我(?:在|为))?{subject}(?:项目)?(?:选用|使用|用|选择)了?\s*{value}(?![a-z0-9_])"
    )

    def mandate(statements):
        # Do not hide a more recent statement, or resolve a timestamp tie.
        matches = []
        for s in statements:
            text = normalize(s.quote)
            if match := prefix.match(text):
                matches.append((s, text[match.end() :]))
        if not matches or (
            len(matches) > 1 and matches[-1][0].stated_at == matches[-2][0].stated_at
        ):
            return ()
        span, reason = matches[-1]
        return (span,) if _REQUIRED.fullmatch(reason) else ()

    return mandate


def explains_choice(
    item: Memory, target: tuple[str, str], *, verbatim: bool = False
) -> bool:
    # A verified user quote can name its own project even without model aliases.
    choice = stated_choice(item.content) if verbatim else personal_choice(item)
    if choice:
        pair = (choice.entity, choice.value)
    elif not (pair := retraction(item.content)):
        if not verbatim or not (match := _RETRACTION.fullmatch(item.content)):
            return False
        pair = _subject(match["subject"]), match["value"]
    return (pair[0], normalize(pair[1])) == target


# A current preference and an explicit retirement of the old choice must
# belong to the same speaker and sentence. A contextual cue alone isn't a change.
def enduring_change(statement: str, signal: str) -> bool:
    value = normalize(signal).partition("=")[2]
    if not value:
        return False
    text = normalize(statement)
    head, _, tail = text.partition(",")
    if not re.fullmatch(
        r"(?:现在|从现在起|以后)?我(?:现在|以后)?(?:写代码|编程|工作|阅读|开会|通勤)?(?:时)?"
        r"(?:改成喜欢|改用|改为|改成|改为使用|改为偏好)[\w .+-]{1,48}[。！]?",
        head,
    ):
        return False
    if not re.search(r"(?<![a-z0-9_])" + re.escape(value) + r"(?![a-z0-9_])", head):
        return False
    if re.search(r"可能|临时|试试|他人|同事|不|暂时|也许|如果|朋友", head):
        return False
    if tail:
        return bool(
            value not in tail
            and re.fullmatch(
                r"(?:以前|之前|过去)的[\w .+-]{1,36}(?:不再用|已停用|不用)了?[。！]?",
                tail,
            )
        )
    return head.startswith(("从现在起我", "以后我", "我以后"))
