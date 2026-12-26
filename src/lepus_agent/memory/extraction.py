"""Decode a single extraction response without accessing the database or history."""

import json
import re

from lepus_agent.shared.lexical import normalize

from .choices import enduring_change
from .claims import (
    qualified_choice,
    tentative_quote,
    whole_statement,
)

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


def decode_response(text: str) -> object:
    # Unwrap only a complete block. Never search prose for a parseable fragment.
    block = _JSON_FENCE.fullmatch(text.strip(" \t\r\n"))
    return json.loads(block[1] if block else text)
