"""Send an explicit argv to an isolated workspace. No shell interpolation."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .backend import exchange
from .review import stage
from .snapshot import snapshot


@dataclass(frozen=True)
class SandboxResult:
    exit_code: int
    output: str
    truncated: bool
    changes: tuple[str, ...] = ()
    notice: str = ""


async def run_sandbox(
    argv: Sequence[str],
    *,
    workspace: Path,
    home: Path,
    timeout: float = 15,
    files: list[str] | None = None,
) -> SandboxResult:
    """Run an approved command on a copy and stage eligible edits for local review."""
    return await run_job(
        argv,
        workspace=workspace,
        home=home,
        timeout=timeout,
        files=files,
        event_id=None,
    )


async def run_job(
    argv: Sequence[str],
    *,
    workspace: Path,
    home: Path,
    timeout: float,
    files: list[str] | None,
    event_id: int | None,
) -> SandboxResult:
    if (
        not isinstance(argv, (tuple, list))
        or not 1 <= len(argv) <= 64
        or not all(isinstance(a, str) and "\0" not in a for a in argv)
        or not argv[0].strip()
        or sum(len(a.encode()) for a in argv) > 16384
    ):
        raise ValueError("请提供 1～64 个命令参数，总长度不超过 16 KiB")
    if type(timeout) not in (float, int) or not 0 < timeout <= 30:
        raise ValueError("沙箱超时必须大于 0 且不超过 30 秒")
    root = workspace.resolve(strict=True)
    if home.is_symlink():
        raise ValueError("资料路径不能使用符号链接")
    profile = home.resolve()
    sources = await snapshot(root, profile, files)
    request = json.dumps(
        {
            "argv": list(argv),
            "files": {name: source.text for name, source in sources.items()},
            "executable": [
                name for name, source in sources.items() if source.mode & 0o100
            ],
        },
        ensure_ascii=False,
    ).encode()
    raw = await exchange(request, timeout)
    try:
        data = json.loads(raw)
        code, output, truncated = data["exit_code"], data["output"], data["truncated"]
        if (
            type(code) is not int
            or not -127 <= code <= 255
            or type(truncated) is not bool
            or not isinstance(output, str)
            or len(output) > 65536
        ):
            raise ValueError
        output = "".join(c if c.isprintable() or c in "\t\n" else "�" for c in output)
    except ValueError, KeyError, TypeError, RecursionError:
        raise ValueError("沙箱响应无效") from None
    changes, notice = (), ""
    if code == 0 and not truncated:
        edits = data.get("changes")
        if not isinstance(edits, dict):
            notice = "未保留变更，输出包含链接、非文本或超出限额"
        elif edits:
            try:
                changes = stage(root, profile, sources, edits, event_id)
            except ValueError as exc:
                notice = f"未保留变更，{exc}"
    return SandboxResult(code, output, truncated, changes, notice)
