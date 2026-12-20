"""Shared file access for project instructions and workspace tools."""

import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO


def _relative_path(root: Path, profile: Path, path: str) -> Path:
    if not isinstance(path, str) or not path or Path(path).is_absolute():
        raise ValueError("请使用工作目录内的相对文件路径")
    target = (root / path).resolve(strict=True)
    if not target.is_relative_to(root) or target == root:
        raise ValueError("只能读取工作目录内的文件")
    relative = target.relative_to(root)
    check_workspace_path(root, profile, relative)
    return relative


def check_workspace_path(root: Path, profile: Path, relative: Path) -> None:
    """Check an already resolved or link-free path against shared exclusions."""
    if relative.anchor or ".." in relative.parts:
        raise ValueError("只能访问工作目录内的相对路径")
    if any(
        part == ".git"
        or part == ".env"
        or (part.startswith(".env.") and part != ".env.example")
        for part in relative.parts
    ):
        raise ValueError("此文件属于凭据或 Git 内部数据")
    if ".lepus" in relative.parts or (root / relative).is_relative_to(profile):
        raise ValueError("请通过会话和记忆接口访问个人资料")


@contextmanager
def open_workspace_directory(
    root: Path, profile: Path, relative: Path
) -> Iterator[int | Path]:
    """Open a directory for scandir without following links in any component."""
    check_workspace_path(root, profile, relative)
    if (
        os.scandir in os.supports_fd
        and os.open in os.supports_dir_fd
        and hasattr(os, "O_NOFOLLOW")
    ):
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open(root, flags)
            stack.callback(os.close, fd)
            for part in relative.parts:
                fd = os.open(part, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            yield fd
    else:
        directory = root
        for part in relative.parts:
            directory = directory / part
            if directory.is_symlink() or directory.is_junction():
                raise ValueError("不能访问链接目录")
        if directory.resolve(strict=True) != directory:
            raise ValueError("目录路径发生变化")
        yield directory


@contextmanager
def open_workspace_file(
    root: Path, profile: Path, path: str
) -> Iterator[tuple[Path, BinaryIO]]:
    """Open a regular file under the resolved workspace and profile boundaries."""
    relative = _relative_path(root, profile, path)
    with open_regular_file(root, relative) as file:
        yield relative, file


@contextmanager
def open_regular_file(root: Path, relative: Path) -> Iterator[BinaryIO]:
    """Open a caller-authorized path without following replacement links."""
    if not relative.parts or relative.anchor or ".." in relative.parts:
        raise ValueError("文件路径必须位于指定目录内")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with ExitStack() as stack:
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
            # Open each component of the checked path without following replacement links.
            dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory = os.open(root, dir_flags)
            stack.callback(os.close, directory)
            for part in relative.parts[:-1]:
                directory = os.open(part, dir_flags, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(relative.name, flags | os.O_NOFOLLOW, dir_fd=directory)
        else:
            fd = os.open(root / relative, flags)
        source = stack.enter_context(os.fdopen(fd, "rb"))
        info = os.fstat(fd)
        target = (root / relative).resolve(strict=True)
        if target != root / relative or not os.path.samestat(info, target.stat()):
            raise ValueError("读取时文件路径发生变化")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("只能读取普通文本文件")
        yield source
