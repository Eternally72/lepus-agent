from pathlib import Path
from typing import ClassVar

from lepus_agent.storage.markdown import markdown_lock, replace_markdown

USER_FIELDS = ("称呼：", "语言：", "常用工具：", "回答偏好：")
USER_TEMPLATE = "\n".join(USER_FIELDS)


class MemoryStore:
    """Editable Markdown entries separated by a line containing §."""

    targets: ClassVar[dict[str, tuple[str, int]]] = {
        "memory": ("MEMORY.md", 2200),
        "user": ("USER.md", 1375),
    }
    separator = "\n§\n"

    def __init__(self, directory: Path):
        self.directory = directory

    def read(self, target: str, *, bounded: bool = False) -> str:
        filename, limit = self.targets[target]
        try:
            with (self.directory / filename).open(encoding="utf-8") as source:
                text = source.read(limit + 1 if bounded else -1)
        except FileNotFoundError:
            return ""
        if bounded and len(text.rstrip()) > limit:
            return text[:limit] + "\n[已截断]"
        if target == "user" and text.startswith(USER_FIELDS[0]):
            # Only interpret the starter form, never unrelated Markdown below it.
            lines = text.split("\n")
            form = lines[: len(USER_FIELDS)]
            if len(form) == len(USER_FIELDS) and all(
                line.startswith(key) for line, key in zip(form, USER_FIELDS)
            ):
                lines[: len(form)] = [
                    line for line in form if line.strip() not in USER_FIELDS
                ]
                text = "\n".join(lines)
        return text.strip()

    def update(
        self,
        target: str,
        action: str,
        content: str = "",
        old_text: str = "",
        *,
        expected: str | None = None,
    ) -> str:
        if target not in self.targets or action not in ("add", "replace", "remove"):
            raise ValueError("请选择 memory 或 user，以及 add、replace 或 remove")
        if not isinstance(content, str) or not isinstance(old_text, str):
            raise TypeError("content 和 old_text 必须是文本")
        content, old_text = content.strip(), old_text.strip()
        if action != "remove" and (not content or "§" in content.splitlines()):
            raise ValueError("content 不能为空或包含单独的 § 分隔行")
        if action != "add" and not old_text:
            raise ValueError("请用 old_text 指定要修改的完整条目")

        filename, limit = self.targets[target]
        path = self.directory / filename
        with markdown_lock(path):
            if expected is not None and self.read(target, bounded=True) != expected:
                raise ValueError("笔记已经变化，请重新查阅")
            text = self.read(target)
            entries = text.split(self.separator) if text else []
            if action == "add":
                if content in entries:
                    return "该条记忆已存在。"
                entries.append(content)
            else:
                if entries.count(old_text) != 1:
                    raise ValueError("old_text 必须与一个已有条目完整且唯一地匹配")
                index = entries.index(old_text)
                if action == "remove":
                    entries.pop(index)
                else:
                    if content != old_text and content in entries:
                        raise ValueError("替换后的条目已存在")
                    entries[index] = content
            updated = self.separator.join(entries)
            if len(updated) > limit:
                raise ValueError(f"{filename} 超过 {limit} 字符，请先精简已有条目")
            replace_markdown(path, updated)
        return f"已更新 {filename}。"
