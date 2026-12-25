"""Read-only Git queries in the active workspace. No shell or user-supplied flags."""

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

from .base import Permission, Preview, Tool, ToolDefinition
from .files import visible
from .read_file import MAX_OUTPUT_CHARS

_MAX_BYTES = 512 * 1024
_OPTIONS = (
    "--no-pager",
    "--no-optional-locks",
    "--literal-pathspecs",
    "--git-dir=.git",
    "--work-tree=.",
    "-c",
    "core.fsmonitor=false",
    "-c",
    f"core.hooksPath={os.devnull}",
    "-c",
    "core.untrackedCache=false",
    "-c",
    "core.quotePath=false",
)


async def _run(root: Path, *args: str) -> bytes:
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    # Poll a nonblocking pipe so cancellation can reap the child even on
    # runtimes where the asyncio child watcher can't signal the event loop.
    with subprocess.Popen(  # noqa: ASYNC220
        ["git", *_OPTIONS, *args],
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            fd = process.stdout.fileno()
            os.set_blocking(fd, False)
            output = bytearray()
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    chunk = None
                if chunk:
                    output.extend(chunk)
                    if len(output) > _MAX_BYTES:
                        raise ValueError("Git 输出过大，请缩小变更范围")
                elif chunk == b"" and process.poll() is not None:
                    if process.returncode:
                        raise ValueError("Git 无法读取当前仓库或文件")
                    return bytes(output)
                else:
                    await asyncio.sleep(0.01)
        finally:
            if process.poll() is None:
                process.kill()


def git_available(root: Path) -> bool:
    """Recognize a local repository without starting Git or walking up the tree."""
    repo = root / ".git"
    return (
        repo.is_dir(follow_symlinks=False)
        and not repo.is_junction()
        and (repo / "config").is_file(follow_symlinks=False)
        and (repo / "HEAD").is_file(follow_symlinks=False)
        and not (repo / "commondir").exists(follow_symlinks=False)
        and shutil.which("git", path=os.defpath) is not None
    )


async def _git(root: Path, *args: str) -> bytes:
    if not git_available(root):
        raise ValueError("需要安装 Git，并在普通 Git 仓库的根目录运行")
    try:
        async with asyncio.timeout(5):
            # Git may invoke a clean filter even during status. Inspect names
            # only and refuse extra config sources before touching the index.
            keys = await _run(
                root,
                "config",
                "--file",
                ".git/config",
                "--no-includes",
                "--name-only",
                "--list",
                "-z",
            )
            if any(
                key.lower().startswith(
                    (
                        b"filter.",
                        b"include.",
                        b"includeif.",
                        b"extensions.worktreeconfig",
                    )
                )
                for key in keys.split(b"\0")
            ):
                raise ValueError("此仓库配置了外部过滤器或附加配置，无法只读检查")
            return await _run(root, *args)
    except OSError:
        raise ValueError("请检查 Git 安装与仓库权限") from None


def _trim(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return Preview(text[: MAX_OUTPUT_CHARS - 20] + "\n[Git 输出已截断]", text)


def _allowed(root: Path, profile: Path, path: Path) -> bool:
    if not path.parts or not visible(root, profile, path):
        return False
    target = root
    for part in path.parts:
        target /= part
        if target.is_symlink() or target.is_junction():
            return False
    return not target.exists() or target.is_file()


def git_tools(root: Path, profile: Path) -> tuple[Tool, ...]:
    async def git_status() -> str:
        data = await _git(
            root,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--no-renames",
            "--ignore-submodules=all",
        )
        lines = []
        length = 0
        for n, entry in enumerate(data.split(b"\0")):
            if n % 64 == 0:
                await asyncio.sleep(0)
            if entry and _allowed(root, profile, Path(os.fsdecode(entry[3:]))):
                lines.append(entry.decode("utf-8", "replace"))
                length += len(lines[-1]) + 1
                if length > MAX_OUTPUT_CHARS + 1:
                    break
        return _trim("\n".join(lines)) or "未发现可见变更"

    async def git_diff(path: str, staged: bool = False) -> str:
        if not isinstance(path, str) or not path.strip() or type(staged) is not bool:
            raise ValueError("请提供相对文件路径和布尔值 staged")
        relative = Path(path)
        if not _allowed(root, profile, relative):
            raise ValueError("只能查看工作区内单个可见文件的差异")
        data = await _git(
            root,
            "diff",
            "--raw",
            "-z",
            "--patch",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-color",
            "--ignore-submodules=all",
            *(("--cached",) if staged else ()),
            "--",
            relative.as_posix(),
        )
        if not data:
            return "该文件没有对应差异"
        # Even a literal Git pathspec may select a deleted directory. Check the
        # complete raw header before returning any patch text.
        header, _, patch = data.partition(b"\0\0")
        mode, _, name = header.partition(b"\0")
        if (
            name != os.fsencode(relative.as_posix())
            or not mode.startswith(b":")
            or not patch
            or any(
                value not in (b"000000", b"100644", b"100755")
                for value in mode[1:].split()[:2]
            )
        ):
            raise ValueError("只能查看单个普通文件的差异")
        return _trim(patch.decode("utf-8", "replace"))

    return (
        Tool(
            ToolDefinition(
                "git_status",
                "列出当前 Git 仓库的可见变更，使用短状态码。",
                {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            ),
            git_status,
            Permission.ALLOW,
            final_answer_on_limit=True,
            effect="read",
        ),
        Tool(
            ToolDefinition(
                "git_diff",
                "查看单个相对路径的 Git 差异，staged 为真时查看暂存区。",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "staged": {"type": "boolean"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            ),
            git_diff,
            Permission.ALLOW,
            final_answer_on_limit=True,
            effect="read",
        ),
    )
