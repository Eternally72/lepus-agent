"""Find a small set of independently reviewable statements left out of extraction."""

import re
from collections.abc import Iterator

from .claims import tentative_quote

# A local supplement has less context than the extractor. Abstain on quoted
# conversations, corrections, examples or requests to keep something private.
_AMBIGUOUS = re.compile(
    r"[\r\n：:\x60「」]|[。！？!?]\s*[”\"]|"
    r"不要|(?:别|不用|无需|不必|勿|不想|禁止)[^。！？]{0,24}(?:记|存|留|写)|"
    r"保密|私密|隐私|忘掉|忘记|遗忘|删除|撤回|说错|更正|纠正|"
    r"假如|如果|假设|虚构|示例|例子|用例|转述|引用|翻译|原话|[他她](?:还|又|曾)?说|"
    r"\b(?:forget|private|confidential|delete|ignore|correct(?:ion)?|wrong|example|sample|"
    r"quote[ds]?|wrote|said|says|told|translate|suppose|imagine|fictional|made (?:it|that) up|"
    r"if|never|do not|don['’]t|off the record|avoid (?:saving|storing|recording|remembering))\b",
    re.IGNORECASE,
)
_READING = re.compile(
    r"(?:我(?:最近|现在|目前)?(?:正在|在)(?:阅读|读|看)《(?P<zh>[^《》\n]{1,80})》|"
    r"(?:I am|I[’\']m) (?:currently |now |still )?reading "
    r'(?:"(?P<en>[^"\n]{1,80})"|“(?P<curly>[^“”\n]{1,80})”))[.!。！]?'
    r"(?=$| and (?:hoping|taking notes)\b)",
    re.IGNORECASE,
)
_TRIP = re.compile(
    r"(?i:(?:oh, |yesterday,? )?(?:I(?:[’']ve been to| have been to| visited| traveled to| travelled to)"
    r"|(?:I )?took a (?:short |long |weekend )?trip(?: last (?:week|month|year))? to) )"
    r"(?P<place>[A-Z][\w’-]*(?: [A-Z][\w’-]*){0,3})(?: yesterday| last (?:week|month|year))?"
    r"(?: to [\w '-]{1,64})?[.!]?"
)
_ZH_TRIP = re.compile(
    r"(?:(?:昨|前)天|上周|上个月|去年)?我(?:(?:昨|前)天|上周|上个月|去年)?"
    r"(?:去了|去过|到访了|游览了)(?P<place>[\u3400-\u9fff]{2,12})[。！]?"
)
_IDEAL = re.compile(
    r"(?:check (?:out )?)?(?P<description>my ideal (?P<subject>[\w -]{2,40}?) "
    r"(?:by|near|with|overlooking|has|would have) [\w '-]{2,80}[.!]?)",
    re.IGNORECASE,
)
_WHEN = re.compile(
    r"\b(?:yesterday|today|last (?:night|week|weekend|month|year|[a-z]+day)|"
    r"(?:days?|weeks?|months?|years?) ago|on [a-z]+ \d{1,2}(?:st|nd|rd|th)?)\b|"
    r"(?:昨|前|今)天|上(?:周|星期|个月)|去年|\d{1,2}月\d{1,2}日",
    re.IGNORECASE,
)
_MILESTONE = re.compile(
    r"(?:(?:yesterday|last (?:week|month|year)),? )?I (?:just |recently )?"
    r"(?:attended|joined|enrolled in|signed up for|completed|finished|adopted|bought) "
    r"(?P<activity>[^,;.!?]{2,128})[.!]?|"
    r"(?:(?:昨|前|今)天|上周|上个月|去年)?我(?:刚刚?|最近|昨天|上周)?"
    r"(?:参加|报名|完成|加入|领养|购买|买|读完)了(?P<zh>[\w《》]{2,48})[。！]?",
    re.IGNORECASE,
)
_TITLE = re.compile(r'"([^"]{1,80})"|“([^”]{1,80})”|《([^》]{1,80})》')


def _milestone(quote: str) -> str | None:
    """Require a named work or a time anchor with a concrete activity."""
    clause = re.split(r",? (?:and (?:it|I|they)\b|which |where )", quote, maxsplit=1)[0]
    match = _MILESTONE.fullmatch(clause)
    if not match:
        return None
    if _TITLE.search(clause):
        return clause
    if not _WHEN.search(clause):
        return None
    if match["zh"]:
        return clause if not match["zh"].startswith(("这", "那", "它")) else None
    activity = _WHEN.sub("", match["activity"]).strip()
    if re.match(
        r"(?:this|it|that|something|them|one|some|another|the same)\b",
        activity,
        re.IGNORECASE,
    ):
        return None
    if re.search(r'["“”]|\band\b', activity) or len(activity.split()) < 2:
        return None
    return clause


def destination_of(quote: str) -> str | None:
    """A completed visit, without inferring a destination from an alias alone."""
    if match := _TRIP.fullmatch(quote) or _ZH_TRIP.fullmatch(quote):
        return match["place"]
    return None


def safe_to_extend(text: str) -> bool:
    """Extra context must pass the same privacy checks as a local supplement."""
    return _AMBIGUOUS.search(text) is None


def uncovered(text: str, covered: set[str]) -> Iterator[tuple[str, str, list[str]]]:
    """Only whole, unique user statements. No generated content or inferred signal."""
    if not safe_to_extend(text):
        return
    for part in re.split(r"(?<=[。！？!?])|(?<=\.)\s+", text):
        quote = part.strip()
        if (
            not quote
            or not quote.isprintable()
            or len(quote) > 400
            or text.count(quote) != 1
            or any(span in quote or quote in span for span in covered)
            or tentative_quote(quote, quote)
        ):
            continue
        if match := _READING.match(quote):
            title = match[match.lastgroup].strip()
            if title:
                yield match[0], "experience", [title] if len(title) <= 40 else []
        elif place := destination_of(quote):
            if not re.search(r"\b(?:I|my)\b|我", text, re.IGNORECASE):
                continue
            yield quote, "event", [place] if len(place) <= 40 else []
        elif match := _IDEAL.fullmatch(quote):
            yield match["description"], "preference", [match["subject"]]
        elif event := _milestone(quote):
            yield event, "event", []
