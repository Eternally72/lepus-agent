"""Local vocabulary for source-bound entities, fields and preference scopes."""

import re
from collections import defaultdict

from lepus_agent.learning.sources import sensitive
from lepus_agent.shared.lexical import normalize

ENTITY_TYPES = ("project", "person", "place", "organization", "work")
_GENERIC_NAMES = frozenset(
    [
        "那里",
        "那边",
        "这里",
        "这边",
        "老家",
        "我家",
        "项目",
        "公司",
        "自己",
        "用户",
        "home",
        "there",
        "here",
        "user",
        "me",
        "work",
    ]
)
_ROLES = {"actor": {"person", "organization"}, "location": {"place", "organization"}}


def mentions(text: str, name: str) -> bool:
    return bool(re.search(r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])", text))


def named_types(text: str, name: str) -> set[str]:
    """Unambiguous naming forms only. Do not infer identity from surrounding topics."""
    hints = set()
    if f"《{name}》" in text:
        hints.add("work")
    if f"{name}项目" in text or re.search(
        r"\bproject\s+" + re.escape(name) + r"(?![a-z0-9_])", text
    ):
        hints.add("project")
    if f"{name}公司" in text:
        hints.add("organization")
    return hints


def matches_type(text: str, kind: str, name: str) -> bool:
    hints = named_types(text, name)
    return not hints or kind in hints


def entity_tags(tags, quotes):
    """Use the model's proposal only for literal names with a single consistent type."""
    if not isinstance(tags, list):
        return ()
    texts = [normalize(q) for q in quotes]
    proposed = defaultdict(set)
    for tag in tags[:10]:
        if not isinstance(tag, dict) or tag.get("type") not in ENTITY_TYPES:
            continue
        label = tag.get("name")
        if (
            not isinstance(label, str)
            or not label.isprintable()
            or not 2 <= len(label.strip()) <= 80
        ):
            continue
        name = normalize(label)
        if (
            name not in _GENERIC_NAMES
            and not sensitive(label)
            and any(mentions(t, name) for t in texts)
        ):
            proposed[name].add(tag["type"])
    result = []
    for name, kinds in proposed.items():
        explicit = set().union(*(named_types(t, name) for t in texts))
        choices = explicit or kinds
        if len(choices) == 1:
            result.append((next(iter(choices)), name))
    return tuple(result)


def compatible_fields(details, entities):
    by_name = {name: kind for kind, name in entities}
    return {
        key: value
        for key, value in details.items()
        if key not in _ROLES
        or (kind := by_name.get(normalize(value))) is None
        or kind in _ROLES[key]
    }


_AREAS = (
    (
        "软件测试",
        {"测试", "testing", "software testing"},
        re.compile(
            r"测试框架|单元测试|自动化测试|\b(?:test(?:ing)? framework|unit tests?|test suite)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "依赖管理",
        {"python", "tooling", "包管理", "dependency management", "package management"},
        re.compile(
            r"依赖管理|包管理器|\b(?:dependency|package) manage(?:r|ment)\b",
            re.IGNORECASE,
        ),
    ),
)


def suggested_domain(label: str, quote: str) -> str:
    """Require one unambiguous cue in this atom, never just a broad label."""
    matches = [
        name
        for name, aliases, cue in _AREAS
        if (not label or label in aliases) and cue.search(quote)
    ]
    return matches[0] if len(matches) == 1 else label


# Equivalences are local to a stated activity. A model's key alone cannot
# establish the scope, and ambiguous preferences must stay out of inference.
_THEME_KEYS = {
    "主题",
    "界面主题",
    "代码编辑器主题",
    "代码主题",
    "开发主题",
    "编辑器主题",
    "系统主题",
    "theme",
    "ui theme",
    "editor theme",
}
_THEME_CONTEXTS = {
    "开发主题": re.compile(
        r"开发环境|写代码|编程|编辑器|\b(?:coding|editor|ide)\b", re.IGNORECASE
    ),
    "系统主题": re.compile(
        r"操作系统|系统主题|桌面主题|\b(?:desktop|operating system)\b", re.IGNORECASE
    ),
}


def scoped_signal(signal: str, evidence: str, scope: object = None) -> str:
    key, _, value = signal.partition("=")
    if key in _THEME_KEYS:
        contexts = [
            label
            for label, pattern in _THEME_CONTEXTS.items()
            if pattern.search(evidence)
        ]
        if len(contexts) > 1:
            return ""
        if contexts:
            key = contexts[0]
        elif key in {
            "开发主题",
            "系统主题",
            "代码编辑器主题",
            "代码主题",
            "编辑器主题",
            "editor theme",
        }:
            return ""
    elif scope:
        if (
            not isinstance(scope, str)
            or scope not in evidence
            or not scope.isprintable()
            or "=" in scope
        ):
            return ""
        if scope not in key:
            key = f"{scope}·{key}"
    return f"{key}={value}" if len(key) <= 40 else ""
