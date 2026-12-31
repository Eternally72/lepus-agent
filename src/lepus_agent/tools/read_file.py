from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from lepus_agent.workspace import open_workspace_file

from .base import Permission, Preview, Tool, ToolDefinition

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_LINES = 200
MAX_OUTPUT_CHARS = 12_000


@dataclass(frozen=True)
class FileSnapshot:
    path: str
    data: bytes = field(repr=False)

    def reader(self) -> Tool:
        def load(path: str) -> tuple[Path, bytes]:
            if path != self.path:
                raise ValueError("本次只能读取触发通知的文件")
            return Path(path), self.data

        return _reader(load)


def read_file_tool(workspace: Path, home: Path) -> Tool:
    root = workspace.resolve()
    profile = home.resolve()

    def load(path: str) -> tuple[Path, bytes]:
        try:
            with open_workspace_file(root, profile, path) as (relative, source):
                return relative, source.read(MAX_FILE_BYTES + 1)
        except OSError as exc:
            raise ValueError("文件不存在或无法读取") from exc

    return _reader(load)


def fixture_reader(files: Mapping[str, str], reads: set[str]) -> Tool:
    """Expose the read_file contract with no filesystem access or fallback."""

    def load(path: str) -> tuple[Path, bytes]:
        if not isinstance(path, str) or path not in files:
            raise ValueError("评测样例未提供该文件")
        reads.add(path)
        return Path(path), files[path].encode()

    return _reader(load)


def _reader(load: Callable[[str], tuple[Path, bytes]]) -> Tool:
    def read_file(path: str, start_line: int = 1, end_line: int | None = None) -> str:
        if type(start_line) is not int or start_line < 1:
            raise ValueError("start_line 必须是从 1 开始的整数")
        if end_line is None:
            end_line = start_line + 79
        if (
            type(end_line) is not int
            or not start_line <= end_line < start_line + MAX_LINES
        ):
            raise ValueError("行范围无效，每次最多读取 200 行")
        relative, data = load(path)
        if len(data) > MAX_FILE_BYTES or b"\0" in data:
            raise ValueError("需要 2 MiB 以内的 UTF-8 文本文件")
        lines = data.decode("utf-8-sig").splitlines()
        if start_line > len(lines):
            return f"{relative} 共 {len(lines)} 行，此范围为空。"
        excerpt = "\n".join(
            f"{relative}:{n}: {lines[n - 1]}"
            for n in range(start_line, min(end_line, len(lines)) + 1)
        )
        if len(excerpt) > MAX_OUTPUT_CHARS:
            return Preview(excerpt[:MAX_OUTPUT_CHARS] + "\n[文件摘录已截断]", excerpt)
        return excerpt

    return Tool(
        ToolDefinition(
            "read_file",
            "按行读取工作目录内的 UTF-8 文本，返回可引用的相对路径和行号。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        read_file,
        Permission.ALLOW,
        final_answer_on_limit=True,
        effect="read",
    )
