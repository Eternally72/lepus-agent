"""Read a single text skill without extracting archives or running package code."""

import os
import stat
import zlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from lepus_agent.workspace import open_workspace_file

from . import github
from .loader import MAX_SKILL_BYTES, read_source

MAX_ENTRIES = 2048
MAX_UNPACKED = 32 * 1024 * 1024


def _relative(name: str) -> str:
    if (
        not name
        or len(name) > 1024
        or not name.isprintable()
        or any(char in name for char in "\\:")
        or any(part in ("", ".", "..") for part in name.split("/"))
    ):
        raise ValueError("请使用安全的相对路径，不能含绝对路径、反斜线或越界路径")
    return name


@dataclass(frozen=True)
class InstallRequest:
    source: str
    scope: str = "project"
    ref: str | None = None
    subdir: str | None = None

    def __post_init__(self):
        if self.scope not in ("project", "global"):
            raise ValueError("安装范围应为 project 或 global")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("请提供安装来源")
        if self.subdir is not None:
            if not isinstance(self.subdir, str):
                raise ValueError("请指定包内子目录")
            _relative(self.subdir)
        if self.source.startswith("https://"):
            github.repository_url(
                self.source, self.ref if self.ref is not None else "HEAD"
            )
        else:
            if self.ref is not None:
                raise ValueError("--ref 仅适用于 GitHub 来源")
            if self.source not in (".", "./"):
                _relative(self.source.removeprefix("./").removesuffix("/"))

    @property
    def kind(self) -> str:
        if self.source.startswith("https://"):
            return "github"
        if self.source.lower().endswith(".zip"):
            return "zip"
        return "file" if Path(self.source).name == "SKILL.md" else "directory"

    async def fetch(self, workspace: Path, home: Path) -> tuple[bytes, str | None]:
        if self.kind == "github":
            return await github.download(self.source, self.ref or "HEAD")

        path = Path(self.source)
        if self.kind == "directory":
            path = path / (self.subdir or "") / "SKILL.md"
        elif self.kind == "file" and self.subdir is not None:
            raise ValueError("单份 SKILL.md 不支持指定子目录")
        limit = github.MAX_ARCHIVE_BYTES if self.kind == "zip" else MAX_SKILL_BYTES
        try:
            with open_workspace_file(workspace, home, str(path)) as (relative, file):
                if relative != path or os.fstat(file.fileno()).st_nlink != 1:
                    raise ValueError("安装来源不能使用链接")
                data = file.read(limit + 1)
        except OSError as exc:
            raise ValueError("无法读取指定目录、SKILL.md 或 ZIP") from exc
        if len(data) > limit:
            raise ValueError("安装来源超过大小限制")
        return data, None

    def read(self, data: bytes) -> tuple[str, str | None]:
        if self.kind not in ("zip", "github"):
            return read_source(BytesIO(data)), self.subdir
        try:
            with ZipFile(BytesIO(data)) as archive:
                return _read_archive(
                    archive, self.subdir, github_root=self.kind == "github"
                )
        except (
            BadZipFile,
            OSError,
            EOFError,
            NotImplementedError,
            zlib.error,
            UnicodeError,
        ) as exc:
            raise ValueError("无效或损坏的 ZIP 归档") from exc


def _read_archive(
    archive: ZipFile, subdir: str | None, *, github_root: bool
) -> tuple[str, str | None]:
    entries = archive.infolist()
    if len(entries) > MAX_ENTRIES or sum(e.file_size for e in entries) > MAX_UNPACKED:
        raise ValueError("ZIP 条目数或解压大小超过限制")
    seen = set()
    candidates = []
    root = None
    for entry in entries:
        path = _relative(entry.orig_filename.removesuffix("/"))
        mode = stat.S_IFMT(entry.external_attr >> 16)
        if mode not in (0, stat.S_IFREG, stat.S_IFDIR) or entry.flag_bits & 1:
            raise ValueError("ZIP 不允许链接、特殊文件或加密条目")
        if path.casefold() in seen:
            raise ValueError("ZIP 存在重复目标")
        seen.add(path.casefold())
        if github_root:
            wrapper, _, path = path.partition("/")
            if root is None:
                root = wrapper
            if wrapper != root:
                raise ValueError("GitHub 归档根目录不唯一")
        folder, _, name = path.rpartition("/")
        if (
            name == "SKILL.md"
            and not entry.is_dir()
            and (subdir is None or folder == subdir)
        ):
            candidates.append((entry, folder))
    if len(candidates) != 1:
        raise ValueError("ZIP 需要唯一的 SKILL.md，多项时请用 --subdir 指定子目录")
    entry, folder = candidates[0]
    if entry.file_size > MAX_SKILL_BYTES or entry.compress_type not in (
        ZIP_STORED,
        ZIP_DEFLATED,
    ):
        raise ValueError("SKILL.md 过大或压缩方式不受支持")
    with archive.open(entry) as file:
        return read_source(file), folder or None
