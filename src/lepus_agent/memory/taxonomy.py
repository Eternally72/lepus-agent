"""Local vocabulary for source-bound entities, fields and preference scopes."""

import re
from collections import defaultdict

from lepus_agent.learning.sources import sensitive
from lepus_agent.shared.lexical import normalize

from .claims import UNRESOLVED, assignment, replacement, sentences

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


def _literal_name(kind: str, label: str) -> str:
    # Only strip explicit type markers, never guess nicknames or abbreviations.
    if kind == "project":
        label = label.removesuffix("项目").removeprefix("project ").strip()
    if kind == "work" and label.startswith("《") and label.endswith("》"):
        label = label[1:-1].strip()
    return label


def supported_entities(quote, role, entities) -> tuple[tuple[str, str], ...]:
    """A name elsewhere in a card cannot label this particular quotation."""
    if role == "hypothesis" or not entities:
        return ()
    text = normalize(quote)
    proposed = defaultdict(set)
    for kind, name in entities:
        proposed[name].add(kind)
    result = []
    for name, kinds in proposed.items():
        if name in UNRESOLVED or not mentions(text, name):
            continue
        explicit = named_types(text, name)
        if explicit:
            result.extend((kind, name) for kind in sorted(kinds & explicit))
        elif len(kinds) == 1:
            result.append((next(iter(kinds)), name))
    return tuple(result)


def literal_project(text, proposed) -> tuple[str, str] | None:
    """Recover an omitted type marker only for a complete, named assignment."""
    if "项目" not in text and not text.startswith("project "):
        return None
    claim = replacement(text) or assignment(text)
    if not claim or claim.value not in proposed or not text.startswith(claim.entity):
        return None
    name = _literal_name("project", claim.entity)
    if (
        name == claim.entity
        or name in _GENERIC_NAMES
        or name in UNRESOLVED
        or not re.fullmatch(r"[\w-]{2,32}", name)
        or re.match(
            r"这个|那个|当前|之前|以前|上个|下个|我们|他们|公司|我|你|其他|一个", name
        )
        or sensitive(name)
    ):
        return None
    return name, claim.attribute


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
        literal = normalize(label)
        name = _literal_name(tag["type"], literal)
        if (
            len(name) >= 2
            and name not in _GENERIC_NAMES
            and name not in UNRESOLVED
            and not sensitive(label)
            and any(mentions(t, literal) and mentions(t, name) for t in texts)
        ):
            proposed[name].add(tag["type"])
    for text in (sentence for quote in texts for sentence in sentences(quote)):
        if len(proposed) >= 10:
            break
        if owner := literal_project(text, proposed):
            proposed[owner[0]].add("project")
    result = []
    for name, kinds in proposed.items():
        explicit = set().union(*(named_types(t, name) for t in texts))
        # The same spelling can identify both a project and a work. Bind each
        # explicit usage at its own source and leave bare mentions ambiguous.
        if explicit:
            result.extend((kind, name) for kind in sorted(explicit))
        elif len(kinds) == 1:
            result.append((next(iter(kinds)), name))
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
