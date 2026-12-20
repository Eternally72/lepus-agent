"""The only workspace data that crosses the isolation boundary."""

import asyncio
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.workspace import open_regular_file

from ..files import discover_files, visible

MAX_FILE = 1 << 20
MAX_FILES = 512
MAX_TOTAL = 8 << 20
_PRIVATE = {
    "id_rsa",
    "id_ed25519",
    "id_dsa",
    "id_ecdsa",
    "credentials",
    "secrets",
    "passwd",
}


@dataclass(frozen=True)
class Source:
    text: str
    mode: int


def permitted(root: Path, profile: Path, name: str) -> bool:
    path = Path(name)
    return (
        bool(path.parts)
        and name == path.as_posix()
        and "\\" not in name
        and visible(root, profile, path)
        and all(
            not part.startswith(".")
            and part.lower().split(".", 1)[0] not in _PRIVATE
            and not part.lower().endswith(
                (".sqlite", ".sqlite3", ".db", ".jks", ".kdbx")
            )
            for part in path.parts
        )
    )


def read_source(root: Path, name: str) -> Source:
    with open_regular_file(root, Path(name)) as source:
        info = os.fstat(source.fileno())
        mode = stat.S_IMODE(info.st_mode)
        if info.st_nlink != 1 or mode > 0o777 or info.st_size > MAX_FILE:
            raise ValueError("不支持链接、特殊权限或超大文件")
        raw = source.read(MAX_FILE + 1)
    return Source(checked_text(raw), mode)


def checked_text(raw: bytes) -> str:
    if re.search(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", raw):
        raise ValueError("拒绝复制私钥")
    if b"\0" in raw or len(raw) > MAX_FILE:
        raise ValueError("只支持 1 MiB 以内的 UTF-8 文本")
    return raw.decode("utf-8")


async def snapshot(
    root: Path, profile: Path, files: list[str] | None
) -> dict[str, Source]:
    if files is None:
        names, partial = await discover_files(root, profile, ".", "*")
        if partial:
            raise ValueError("工作区无法完整遍历，请用 files 指定输入文件")
    elif isinstance(files, list) and all(isinstance(n, str) for n in files):
        names = sorted(set(files))
    else:
        raise ValueError("files 应为工作区相对文件名列表")
    sources = {}
    total = 0
    for index, name in enumerate(names):
        if index % 32 == 0:
            await asyncio.sleep(0)
        try:
            if not permitted(root, profile, name):
                raise ValueError("受保护路径")
            source = read_source(root, name)
        except OSError, ValueError:
            if files is not None:
                raise ValueError("指定的输入文件不可读、受保护或不是普通文本") from None
            continue
        sources[name] = source
        total += len(source.text.encode())
        if len(sources) > MAX_FILES or total > MAX_TOTAL:
            raise ValueError("工作区超出 512 个文件或 8 MiB，请用 files 指定输入文件")
    return sources
