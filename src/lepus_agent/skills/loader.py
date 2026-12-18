"""Read SKILL.md as data. No includes, command expansion or script execution."""

from collections.abc import Iterator
from io import StringIO
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO

from markdown_it import MarkdownIt
from markdown_it.token import Token

from .frontmatter import SkillFormatError, read_frontmatter
from .models import RuleKind, SkillDocument, SkillRule, SkillSection

MAX_SKILL_BYTES = 256 * 1024

_HEADINGS: dict[RuleKind, tuple[str, ...]] = {
    "prerequisite": (
        "适用条件",
        "前置条件",
        "使用场景",
        "prerequisites",
        "when to use",
        "requirements",
    ),
    "step": (
        "步骤",
        "执行流程",
        "操作步骤",
        "steps",
        "procedure",
        "instructions",
        "workflow",
    ),
    "constraint": ("约束", "限制", "禁止事项", "constraints", "restrictions"),
    "verification": (
        "验收",
        "验收条件",
        "验证",
        "完成条件",
        "verification",
        "validation",
        "checks",
    ),
    "pitfall": ("避坑经验", "注意事项", "常见错误", "pitfalls", "common mistakes"),
    "fallback": ("替代方案", "失败处理", "fallback", "fallbacks", "alternatives"),
}
_KINDS = {title: kind for kind, titles in _HEADINGS.items() for title in titles}


def _rules(
    lines: list[str],
    offset: int,
    start: int,
    end: int,
    tokens: list[Token],
    kind: RuleKind,
) -> Iterator[SkillRule]:
    """Split only a standalone list. Nested lists and code stay with their parent."""
    while start < end and not lines[start].strip():
        start += 1
    if start == end:
        return
    blocks = [t for t in tokens if t.level == 0 and t.map]
    spans = [(start, end)]
    if len(blocks) == 1 and blocks[0].type in ("ordered_list_open", "bullet_list_open"):
        items = [
            t.map
            for t in tokens
            if t.type == "list_item_open" and t.level == 1 and t.map
        ]
        # Markdown reference definitions can be invisible in the token stream.
        if (
            items
            and items[0][0] == start
            and not any(line.strip() for line in lines[items[-1][1] : end])
        ):
            spans = [(a, b) for a, b in items]
    for first, stop in spans:
        while stop > first and not lines[stop - 1].strip():
            stop -= 1
        yield SkillRule(
            offset + first + 1, offset + stop, "".join(lines[first:stop]), kind
        )


def _sections(body: str, lines: list[str], offset: int) -> Iterator[SkillSection]:
    # MarkdownIt maps use zero-based, end-exclusive lines within the body.
    # Slice the original lines to retain formatting, indentation and CRLF.
    tokens = MarkdownIt("commonmark").disable("inline").parse(body)
    headings = [
        (i, token.map[0])
        for i, token in enumerate(tokens)
        if token.type == "heading_open" and token.level == 0 and token.map
    ]
    # A heading-free preamble is a section of its own.
    boundaries = [(-1, 0), *headings, (len(tokens), len(lines))]
    for (i, start), (next_i, stop) in pairwise(boundaries):
        text = "".join(lines[start:stop])
        if not text.strip():
            continue
        if i < 0:
            title, level, content = "", 0, 0
        else:
            title = tokens[i + 1].content
            level = int(tokens[i].tag[1:])
            content = tokens[i].map[1]
        kind = _KINDS.get(title.casefold().rstrip(":：").strip(), "other")
        rules = tuple(
            _rules(lines, offset, content, stop, tokens[i + 1 : next_i], kind)
        )
        yield SkillSection(offset + start + 1, offset + stop, text, title, level, rules)


def parse_skill(source: str, *, directory_name: str | None = None) -> SkillDocument:
    """Parse an in-memory document, optionally checking its enclosing directory."""
    if not isinstance(source, str) or "\x00" in source:
        raise SkillFormatError("SKILL.md 必须是不含空字符的 UTF-8 文本")
    try:
        size = len(source.encode("utf-8"))
    except UnicodeEncodeError:
        raise SkillFormatError("SKILL.md 包含无效的 UTF-8 文本") from None
    if size > MAX_SKILL_BYTES:
        raise SkillFormatError(f"SKILL.md 不能超过 {MAX_SKILL_BYTES} 字节")
    lines = StringIO(source, newline="").readlines()
    fields, offset = read_frontmatter(lines, directory_name)
    body = "".join(lines[offset:])
    if not body.strip():
        raise SkillFormatError("SKILL.md 缺少 Markdown 正文")
    sections = tuple(_sections(body, lines[offset:], offset))
    return SkillDocument(source, fields, body, sections)


def load_skill(path: Path) -> SkillDocument:
    """Read a single SKILL.md in a caller-selected skill directory."""
    path = path.absolute()
    if path.name != "SKILL.md" or path.is_symlink() or not path.is_file():
        raise SkillFormatError("请提供普通文件 SKILL.md")
    with path.open("rb") as stream:
        return parse_skill(read_source(stream), directory_name=path.parent.name)


def read_source(stream: BinaryIO) -> str:
    """Bound the read before decoding, preserving line endings for hashing."""
    data = stream.read(MAX_SKILL_BYTES + 1)
    if len(data) > MAX_SKILL_BYTES:
        raise SkillFormatError(f"SKILL.md 不能超过 {MAX_SKILL_BYTES} 字节")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise SkillFormatError("SKILL.md 必须使用 UTF-8 编码") from None
