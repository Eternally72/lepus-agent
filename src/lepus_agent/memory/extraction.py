"""Decode a single extraction response without accessing the database or history."""

import json
import re
from dataclasses import dataclass
from typing import NamedTuple

from lepus_agent.learning.sources import locate_quote, sensitive
from lepus_agent.shared.lexical import normalize

from .boundaries import check_boundaries
from .choices import enduring_change, retraction, scoped_pick
from .claims import (
    Claim,
    atomic_quotes,
    bounded_statement,
    complete_quote,
    identify,
    qualified_choice,
    tentative_quote,
    topic_for_quote,
    whole_statement,
)
from .coverage import uncovered
from .measurements import measurement
from .store import KINDS, classify
from .taxonomy import suggested_domain

_JSON_FENCE = re.compile(
    r"```(?:json)?[ \t]*\r?\n(.*)\n[ \t]*```", re.IGNORECASE | re.DOTALL
)
_PERSONAL_CHOICE = re.compile(
    r"(?:(?:写代码|编程|开发|工作|阅读|开会|通勤)(?:时|的时候))?(?:我(?!们)|本人)"
    r"(?:个人|通常|平时|一直|比较|更|最|自己|也|都|(?:写代码|编程|工作|阅读|开会|通勤)时?|在[\w.-]{1,20}|为[\w.-]{1,20}){0,3}"
    r"(?:偏好|喜欢|选择|倾向|习惯|常用|希望|首选|更爱|优先|偏爱)"
    r"|\b(?:I\s+(?:usually\s+|always\s+)?(?:prefer|like|choose|chose|use)|my\s+(?:preference|favorite|choice))\b",
    re.IGNORECASE,
)


def personal_signal(signal: str, kind: str, evidence: str, prompt: str) -> str:
    if not signal or kind in ("constraint", "plan"):
        return ""
    # The extraction can quote an embedded statement, omitting its speaker
    # or a temporary condition. Require the full supporting sentence.
    if not whole_statement(prompt, evidence):
        return ""
    if kind == "preference" and enduring_change(evidence, signal):
        return signal
    if tentative_quote(prompt, evidence) or qualified_choice(evidence):
        return ""
    key, _, value = normalize(signal).partition("=")
    if key in {"interest", "passion", "hobby", "兴趣", "爱好"}:
        target = re.escape(value)
        if re.fullmatch(
            rf"(?:(?:i(?:['’]m| am) |still )?following my passion for {target}|"
            rf"i(?:['’]m| am) (?:passionate about|interested in) {target}|"
            rf"{target} is my (?:passion|hobby)|我(?:一直|特别)?(?:热爱|爱好){target})[.!。！]?",
            normalize(evidence),
        ):
            return signal
    exact = re.compile(r"(?<![a-z0-9_])" + re.escape(value) + r"(?![a-z0-9_])")
    for clause in re.split("[，,]", evidence):
        clause = clause.strip()
        clause = clause.removeprefix("现在")
        choice = _PERSONAL_CHOICE.match(clause)
        if choice and exact.search(normalize(clause[choice.end() :])):
            return signal
    return ""


def _text(value: object, limit: int) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value.strip()) <= limit
        or not value.isprintable()
        or sensitive(value)
    ):
        raise ValueError("候选文本无效")
    return value.strip()


class InvalidSource(ValueError):
    pass


class Entry(NamedTuple):
    content: str
    evidence: str
    kind: str
    topics: list[str]
    domain: str
    signal: str
    claim: Claim | None
    adjustment: str = ""


def _quotes(
    prompt: str, entries: list, semantic: bool
) -> tuple[list[tuple[str | None, str]], int]:
    """Anchor each quote first, so a skipped span cannot renumber later links."""
    quotes = []
    spans = []
    for item in entries:
        if not isinstance(item, dict):
            raise TypeError("候选格式无效")
        quote = _text(item.get("evidence"), 400)
        try:
            start, stop = locate_quote(prompt, quote, unique=semantic)
        except ValueError as exc:
            raise InvalidSource from exc
        if semantic and spans and start < spans[-1][1]:
            raise InvalidSource
        spans.append((start, stop))
        quotes.append(quote)
    if not semantic:
        return [(complete_quote(prompt, q), "") for q in quotes], 0

    checked, restored = check_boundaries(prompt, entries, spans)
    return [
        (_text(prompt[s.start : s.stop], 400), s.adjustment) if s else (None, "")
        for s in checked
    ], restored


@dataclass
class Extraction:
    entries: list[Entry]
    repeated: int
    semantic: bool
    links: object
    skipped: list[int]
    supplemented: int
    restored: int


def decode_response(text: str) -> object:
    # Unwrap only a complete block. Never search prose for a parseable fragment.
    block = _JSON_FENCE.fullmatch(text.strip(" \t\r\n"))
    return json.loads(block[1] if block else text)


def parse(
    text: str, prompt: str, max_candidates: int, *, verbatim: bool = False
) -> Extraction:
    data = decode_response(text)
    if not isinstance(data, dict):
        raise TypeError("候选结果结构无效")
    semantic = "atoms" in data
    if semantic and "candidates" in data:
        raise ValueError("不能混合两种候选格式")
    entries = data.get("atoms" if semantic else "candidates")
    if not isinstance(entries, list) or len(entries) > max_candidates:
        raise ValueError("候选结果结构无效")
    result = []
    seen = set()
    repeated = 0
    evidence_list, restored = _quotes(prompt, entries, semantic)
    skipped = []
    for index, (item, (evidence, adjustment)) in enumerate(
        zip(entries, evidence_list, strict=True)
    ):
        if evidence is None:
            skipped.append(index)
            continue
        content = evidence if semantic or verbatim else _text(item.get("content"), 400)
        kind = item.get("kind")
        if (
            not semantic
            and kind in ("preference", "decision", "experience")
            and (bounded := bounded_statement(prompt, evidence))
        ):
            evidence = content = _text(bounded, 400)
        if not semantic and retraction(evidence):
            content = evidence
        labels = item.get("topics", [])
        if kind not in KINDS or not isinstance(labels, list) or len(labels) > 3:
            raise ValueError("候选来源或类型无效")
        domain, signal = classify(item.get("domain", ""), item.get("signal", ""))
        if sensitive(domain) or sensitive(signal):
            raise ValueError("候选包含敏感信息")
        topics = sorted({_text(t, 40) for t in labels})
        if semantic:
            # Do not carry a rejected neighbour into the index as an alias.
            statement = normalize(evidence)
            topics = [t for t in topics if normalize(t) in statement]
            if (
                domain
                and normalize(domain) in normalize(prompt)
                and normalize(domain) not in statement
            ):
                domain = ""
        if (
            not semantic
            and kind in ("preference", "decision")
            and (subject := scoped_pick(prompt, evidence))
        ):
            content = evidence = _text(prompt.strip(), 400)
            topics = [
                subject,
                *(t for t in topics if normalize(t) != normalize(subject)),
            ][:3]
        quotes = [evidence] if semantic else atomic_quotes(evidence, kind)
        for quote in quotes:
            split = quote != evidence
            tags = [t for t in topics if topic_for_quote(t, evidence, quote)]
            metric = measurement(quote, tags)
            body = quote if split or metric else content
            # A combined quote may split into an entry also returned on its own.
            key = (body, quote, kind)
            if key in seen:
                repeated += 1
                continue
            seen.add(key)
            result.append(
                Entry(
                    body,
                    quote,
                    kind,
                    tags,
                    suggested_domain(domain, quote),
                    "" if adjustment else personal_signal(signal, kind, quote, prompt),
                    None
                    if adjustment
                    else metric or identify(quote, body, None if split else item),
                    adjustment,
                )
            )
            if len(result) > max_candidates:
                raise ValueError("拆分后候选数量超过上限")
    if skipped and not result:
        raise InvalidSource
    original = len(result)
    # Respect an explicit semantic abstention. For a partial response the
    # legacy coverage check may only propose a different, uncovered statement.
    if (not semantic or result) and original < max_candidates:
        covered = {entry.evidence for entry in result}
        if semantic:
            covered.update(item["evidence"].strip() for item in entries)
        for quote, kind, tags in uncovered(prompt, covered):
            result.append(Entry(quote, quote, kind, tags, "", "", None))
            if len(result) == max_candidates:
                break
    return Extraction(
        result,
        repeated,
        semantic,
        data.get("links") if semantic else None,
        skipped,
        len(result) - original,
        restored,
    )
