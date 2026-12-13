"""Bounded YAML frontmatter for a single text skill."""

import re
from typing import Any

import yaml

MAX_FRONTMATTER_BYTES = 16 * 1024
MAX_YAML_DEPTH = 32
_INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")


class SkillFormatError(ValueError):
    """A SKILL.md document cannot be used as supplied."""


class _SkillLoader(yaml.SafeLoader):
    """Keep extensions as data, rejecting ambiguous keys and recursive aliases."""

    _depth = 0

    def compose_node(self, parent, index):
        event = self.peek_event()
        line = event.start_mark.line + 2
        if isinstance(event, yaml.AliasEvent):
            raise SkillFormatError(f"第 {line} 行不支持 YAML 别名")
        if event.tag is not None:
            raise SkillFormatError(f"第 {line} 行不支持显式 YAML 标签")
        if self._depth >= MAX_YAML_DEPTH:
            raise SkillFormatError(f"第 {line} 行 YAML 嵌套过深")
        self._depth += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1

    def compose_scalar_node(self, anchor):
        node = super().compose_scalar_node(anchor)
        # Escaped values become actual characters only after YAML decoding.
        if _INVALID_TEXT.search(node.value):
            raise SkillFormatError(f"第 {node.start_mark.line + 2} 行包含无效字符")
        # Preserve ordinary names like "on" and date-like version labels.
        if (
            node.value.lower() in {"on", "off", "yes", "no"}
            or node.tag == "tag:yaml.org,2002:timestamp"
        ):
            node.tag = self.DEFAULT_SCALAR_TAG
        return node

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            line = key_node.start_mark.line + 2
            if not isinstance(key, str):
                raise SkillFormatError(f"第 {line} 行 YAML 键必须为字符串")
            if key in result:
                raise SkillFormatError(f"第 {line} 行存在重复的 YAML 键")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def validate_name(name: object) -> None:
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 64
        or name.lower() != name
        or not all(part.isalnum() for part in name.split("-"))
    ):
        raise SkillFormatError("name 须为 1～64 个小写字母或数字，可用单个连字符分隔")


def _validate(fields: dict[str, Any], directory_name: str | None) -> None:
    name = fields.get("name")
    validate_name(name)
    if directory_name is not None and name != directory_name:
        raise SkillFormatError("name 必须与技能目录名一致")
    for key, limit in (("description", 1024), ("compatibility", 500)):
        if key == "compatibility" and key not in fields:
            continue
        value = fields.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise SkillFormatError(f"{key} 须为 1～{limit} 个字符的非空文本")
    for key in ("license", "allowed-tools"):
        if key in fields and not isinstance(fields[key], str):
            raise SkillFormatError(f"{key} 必须为字符串")
    if "metadata" in fields and not isinstance(fields["metadata"], dict):
        raise SkillFormatError("metadata 必须为映射")


def read_frontmatter(
    lines: list[str], directory_name: str | None
) -> tuple[dict[str, Any], int]:
    """Return validated fields and the zero-based start of the Markdown body."""
    if not lines or lines[0].removeprefix("\ufeff").rstrip() != "---":
        raise SkillFormatError("SKILL.md 首行必须是 YAML 起始分隔符 ---")
    for end in range(1, len(lines)):
        # An indented --- can belong to a YAML block scalar.
        if lines[end].rstrip() == "---":
            break
    else:
        raise SkillFormatError("缺少 YAML 结束分隔符 ---")
    header = "".join(lines[1:end])
    if len(header.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
        raise SkillFormatError(f"YAML 元数据不能超过 {MAX_FRONTMATTER_BYTES} 字节")
    try:
        fields = yaml.load(header, Loader=_SkillLoader)
    except SkillFormatError:
        raise
    except (yaml.YAMLError, ValueError, OverflowError) as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f"第 {mark.line + 2} 行" if mark else ""
        raise SkillFormatError(f"{location}YAML 元数据格式无效") from None
    if not isinstance(fields, dict):
        raise SkillFormatError("YAML 元数据必须为映射")
    _validate(fields, directory_name)
    return fields, end + 1
