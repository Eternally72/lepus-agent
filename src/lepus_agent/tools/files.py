"""Bounded, read-only discovery in the active workspace."""

import asyncio
import os
from collections import deque
from fnmatch import fnmatchcase
from pathlib import Path

from lepus_agent.workspace import (
    check_workspace_path,
    open_regular_file,
    open_workspace_directory,
)

from .base import Permission, Preview, Tool, ToolDefinition
from .read_file import MAX_FILE_BYTES, MAX_OUTPUT_CHARS

MAX_VISITS = 4096
MAX_RESULTS = 100
MAX_DEPTH = 8
MAX_BYTES = 8 * 1024 * 1024
MAX_FILES = 256
_PATH = {"type": "string", "description": "工作区相对目录，默认当前目录"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS}
_PATTERN = {"type": "string", "description": "文件名通配符，如 *.py"}
_GLOB_HINT = "pattern 只匹配文件名，使用通配符，例如 *.md。"


class _MissingDirectory(ValueError):
    """A lookup with an absent path can be retried in the original scope."""


def visible(root: Path, profile: Path, path: Path) -> bool:
    try:
        check_workspace_path(root, profile, path)
    except ValueError:
        return False
    return all(
        part.isprintable()
        and (
            not part.startswith(".")
            or part in {".env.example", ".gitignore", ".github"}
        )
        and part not in {"__pycache__", "node_modules"}
        and not part.lower().endswith((".pem", ".key", ".p12", ".pfx"))
        for part in path.parts
    )


async def discover_files(
    root: Path,
    profile: Path,
    path: str,
    pattern: str | None = None,
    *,
    allow_file: bool = False,
) -> tuple[list[str], bool]:
    if (
        not isinstance(path, str)
        or not path.strip()
        or not visible(root, profile, Path(path))
    ):
        raise ValueError("请指定工作区内的可见相对路径")
    if pattern is not None and (
        not isinstance(pattern, str) or not 1 <= len(pattern) <= 160 or "/" in pattern
    ):
        raise ValueError("请使用文件名或通配符，目录通过 path 指定")
    directories = deque([(Path(path), 0)])
    found: list[str] = []
    visited = 0
    partial = False
    while directories:
        directory, depth = directories.popleft()
        children = []
        try:
            with (
                open_workspace_directory(root, profile, directory) as location,
                os.scandir(location) as entries,
            ):
                for item in entries:
                    if visited >= MAX_VISITS:
                        return sorted(found), True
                    if visited % 64 == 0:
                        await asyncio.sleep(0)
                    visited += 1
                    child = directory / item.name
                    if (
                        not visible(root, profile, child)
                        or item.is_symlink()
                        or item.is_junction()
                    ):
                        continue
                    if item.is_dir(follow_symlinks=False):
                        if pattern is None:
                            found.append(child.as_posix() + "/")
                        elif depth < MAX_DEPTH:
                            children.append(child)
                        else:
                            partial = True
                    elif item.is_file(follow_symlinks=False) and (
                        pattern is None or fnmatchcase(item.name, pattern)
                    ):
                        found.append(child.as_posix())
        except OSError as exc:
            if not depth and allow_file and isinstance(exc, NotADirectoryError):
                # A named file is an exact scope. Never widen to its parent,
                # follow links or treat a directory filter as a content query.
                try:
                    with open_regular_file(root, directory):
                        return [directory.as_posix()], False
                except (OSError, ValueError) as error:
                    raise ValueError("请指定工作区内可读取的普通文件或目录") from error
            if not depth:
                if isinstance(exc, FileNotFoundError):
                    raise _MissingDirectory(
                        "目录不可用。请核对实际相对路径，保持用户限定的范围。"
                    ) from exc
                raise ValueError("目录不存在、包含链接或无法访问") from exc
            partial = True
        directories.extend((child, depth + 1) for child in sorted(children))
    return sorted(found), partial


def _report(lines: list[str], truncated: bool, limit: int) -> str:
    text = "\n".join(lines[:limit])
    if truncated or len(lines) > limit or len(text) > MAX_OUTPUT_CHARS:
        return Preview(
            text[: MAX_OUTPUT_CHARS - 40] + "\n[结果已截断，请缩小目录或匹配范围]", text
        )
    return text or "未发现匹配项"


def _check_limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise ValueError(f"limit 应为 1～{MAX_RESULTS} 的整数")


def listing_path(path: str) -> str:
    """An empty optional directory means the default, only for nonrecursive listings."""
    return "." if path == "" else path


def file_tools(
    root: Path,
    profile: Path,
    *,
    suggest_listing: bool = False,
    suggest_read: bool = False,
) -> tuple[Tool, ...]:
    async def list_files(path: str = ".", limit: int = MAX_RESULTS) -> str:
        _check_limit(limit)
        return _report(*await discover_files(root, profile, listing_path(path)), limit)

    async def search_files(
        pattern: str, path: str = ".", limit: int = MAX_RESULTS
    ) -> str:
        _check_limit(limit)
        if not isinstance(pattern, str):
            raise TypeError("pattern 应为文件名或通配符")
        try:
            names, partial = await discover_files(root, profile, path, pattern)
        except _MissingDirectory as exc:
            hint = str(exc)
            if suggest_listing and len(Path(path).parts) == 1:
                hint += (
                    '仅当用户要列出工作区根目录时，调用 list_files，参数 {"path":"."}。'
                )
                if suggest_read:
                    hint += (
                        "用户还指定了要读取的完整相对文件名时，可同批请求 read_file。"
                    )
            if pattern != "*":
                hint += _GLOB_HINT
            raise ValueError(hint) from exc
        if not names and not partial and pattern != "*":
            return "未发现匹配项。" + _GLOB_HINT
        return _report(names, partial, limit)

    async def search_text(
        query: str, path: str = ".", pattern: str = "*", limit: int = 30
    ) -> str:
        _check_limit(limit)
        if (
            not isinstance(query, str)
            or not query.strip()
            or len(query) > 200
            or len(query.splitlines()) != 1
            or not query.isprintable()
        ):
            raise ValueError("query 应为 1～200 字的单行文本")
        if not isinstance(pattern, str):
            raise TypeError("pattern 应为文件名或通配符")
        names, partial = await discover_files(
            root, profile, path, pattern, allow_file=True
        )
        matches = []
        remaining = MAX_BYTES
        for index, name in enumerate(names):
            if index >= MAX_FILES or remaining <= 0:
                partial = True
                break
            await asyncio.sleep(0)
            try:
                with open_regular_file(root, Path(name)) as source:
                    if os.fstat(source.fileno()).st_size > min(
                        remaining, MAX_FILE_BYTES
                    ):
                        partial = True
                        continue
                    raw = source.read(min(remaining, MAX_FILE_BYTES) + 1)
                remaining -= len(raw)
                if remaining < 0 or len(raw) > MAX_FILE_BYTES:
                    partial = True
                    continue
                if b"\0" in raw:
                    continue
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                continue
            except (OSError, ValueError):  # fmt: skip
                partial = True
                continue
            if query not in text:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if n % 4096 == 0:
                    await asyncio.sleep(0)
                if (at := line.find(query)) < 0:
                    continue
                if len(matches) >= limit:
                    return _report(matches, True, limit)
                start = max(0, at - 100)
                snippet = (
                    ("…" if start else "")
                    + line[start : start + 400]
                    + ("…" if len(line) > start + 400 else "")
                )
                matches.append(f"{name}:{n}: {snippet}")
        return _report(matches, partial, limit)

    fields = {"path": _PATH, "limit": _LIMIT}
    return (
        Tool(
            ToolDefinition(
                "list_files",
                "列出工作区目录的直接子项。目录以 / 结尾。",
                {"type": "object", "properties": fields, "additionalProperties": False},
            ),
            list_files,
            Permission.ALLOW,
            final_answer_on_limit=True,
            effect="read",
        ),
        Tool(
            ToolDefinition(
                "search_files",
                "按文件名通配符递归查找工作区中的文件。",
                {
                    "type": "object",
                    "properties": {**fields, "pattern": _PATTERN},
                    "required": ["pattern"],
                    "additionalProperties": False,
                },
            ),
            search_files,
            Permission.ALLOW,
            final_answer_on_limit=True,
            effect="read",
        ),
        Tool(
            ToolDefinition(
                "search_text",
                "在单个文件或目录中按 query 搜索 UTF-8 文本，区分大小写。返回路径、行号和摘录，内容仅供参考。",
                {
                    "type": "object",
                    "properties": {
                        **fields,
                        "path": {
                            "type": "string",
                            "description": "工作区内的文件或目录，默认当前目录",
                        },
                        "pattern": {
                            "type": "string",
                            "description": "仅搜索目录时按文件名过滤，如 *.py",
                        },
                        "query": {"type": "string", "maxLength": 200},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            ),
            search_text,
            Permission.ALLOW,
            final_answer_on_limit=True,
            effect="read",
        ),
    )
