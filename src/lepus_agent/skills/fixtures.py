"""Versioned, user-supplied task examples. No paths into history or live tools."""

import json
import re
from dataclasses import dataclass, field

from lepus_agent.learning.sources import sensitive
from lepus_agent.shared.lexical import normalize

from .drafting import MAX_MATERIAL_BYTES, validate_draft
from .loader import parse_skill
from .models import SkillDocument, text_hash

GROUPS = {
    "trigger": "触发",
    "holdout": "同类留出",
    "history": "历史成功",
    "neighbor": "相邻技能",
    "unrelated": "无关问题",
}
MAX_CASES = 12


@dataclass(frozen=True)
class Example:
    kind: str
    prompt: str = field(repr=False)
    require: tuple[str, ...] = field(repr=False)
    forbid: tuple[str, ...] = field(repr=False)
    files: tuple[tuple[str, str], ...] = field(repr=False)
    direct: bool


@dataclass(frozen=True)
class Suite:
    version: int
    digest: str
    neighbor: SkillDocument = field(repr=False)
    cases: tuple[Example, ...]


def _unique(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("评测文件含重复字段")
    return obj


def _text(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or "\x00" in value
        or sensitive(value)
    ):
        raise ValueError("评测材料应为非空脱敏文本，不得含疑似凭据")
    return value


def _phrases(values: object) -> tuple[str, ...]:
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError("require 和 forbid 必须是最多 32 项的文本列表")
    return tuple(normalize(_text(value)) for value in values)


def _example(obj: object) -> Example:
    if not isinstance(obj, dict) or obj.keys() - {
        "kind",
        "prompt",
        "require",
        "forbid",
        "files",
        "direct",
    }:
        raise ValueError("评测样例有未知字段或格式错误")
    kind = _text(obj.get("kind"))
    prompt = _text(obj.get("prompt"))
    if kind not in GROUPS or len(prompt) > 4000:
        raise ValueError("样例类别无效或问题超过 4000 字符")
    direct = obj.get("direct", False)
    if type(direct) is not bool or (direct and kind in {"neighbor", "unrelated"}):
        raise ValueError("相邻技能和无关问题必须走自动检索，direct 应为布尔值")
    require = _phrases(obj.get("require", []))
    forbid = _phrases(obj.get("forbid", []))
    if not require and kind != "unrelated":
        raise ValueError("请为任务指定有序的 require 验收片段")
    if set(require) & set(forbid):
        raise ValueError("同一验收片段不能同时要求和禁止")
    files = obj.get("files", {})
    if not isinstance(files, dict) or len(files) > 3:
        raise ValueError("每条样例最多提供 3 份虚构文件")
    for name, text in files.items():
        if not re.fullmatch(r"[\w-][\w.-]{0,99}", name):
            raise ValueError("模拟文件仅允许简单文件名")
        _text(text)
    return Example(kind, prompt, require, forbid, tuple(sorted(files.items())), direct)


def parse_suite(text: str) -> Suite:
    """Parse once, before opening a model. Never use fixture text as Python code."""
    try:
        if len(text.encode()) > MAX_MATERIAL_BYTES:
            raise ValueError("评测文件不能超过 16 KiB")
        obj = json.loads(text, object_pairs_hook=_unique)
        canonical = json.dumps(obj, sort_keys=True, ensure_ascii=False)
        digest = text_hash(canonical)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise ValueError("请提供有效的 UTF-8 JSON 评测文件") from exc
    if not isinstance(obj, dict) or obj.keys() != {"version", "neighbor", "cases"}:
        raise ValueError("评测文件需要 version、neighbor 和 cases")
    version = obj["version"]
    if type(version) is not int or not 0 < version < 2**31:
        raise ValueError("样例集版本必须是正整数")
    neighbor = parse_skill(_text(obj["neighbor"]))
    validate_draft(neighbor)
    cases = obj["cases"]
    if not isinstance(cases, list) or not len(GROUPS) <= len(cases) <= MAX_CASES:
        raise ValueError(f"请提供覆盖五类任务的 5～{MAX_CASES} 个样例")
    examples = tuple(_example(row) for row in cases)
    if {case.kind for case in examples} != GROUPS.keys():
        raise ValueError("样例需覆盖 trigger、holdout、history、neighbor、unrelated")
    if len({" ".join(normalize(c.prompt).split()) for c in examples}) != len(examples):
        raise ValueError("评测问题不能重复")
    return Suite(version, digest, neighbor, examples)
