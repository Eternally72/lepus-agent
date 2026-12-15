"""Read a single text skill without extracting archives or running package code."""

import json
import os
import stat
import unicodedata
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from lepus_agent.workspace import open_workspace_file

from . import github
from .loader import MAX_SKILL_BYTES, read_source
from .models import text_hash

MAX_ENTRIES = 2048
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_UNPACKED = 32 * 1024 * 1024


def _relative(name: str) -> str:
    if (
        not name
        or len(name) > 1024
        or not name.isprintable()
        or any(char in name for char in "\\:")
        or any(not part or part.endswith((" ", ".")) for part in name.split("/"))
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

    def read(self, data: bytes, workspace: Path, home: Path) -> TextPackage:
        if self.kind in ("zip", "github"):
            with staging_directory(home) as tmp:
                # Only the trusted, fixed archive name is written. Never extract members.
                path = tmp / "source.zip"
                path.write_bytes(data)
                try:
                    with ZipFile(path) as archive:
                        return _read_archive(
                            archive,
                            self.subdir,
                            github_root=self.kind == "github",
                            archive_hash=sha256(data).hexdigest(),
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
        source = read_source(BytesIO(data))
        inventory = _Inventory()
        if self.kind == "directory":
            root = workspace / self.source / (self.subdir or "")
            _inventory_directory(root, home, inventory)
            if "SKILL.md" not in inventory.files:
                raise ValueError("检查期间技能目录已变化")
        else:
            inventory.add("SKILL.md", len(data), 0, directory=False)
        return TextPackage(source, self.subdir, tuple(inventory.files.values()))


@contextmanager
def staging_directory(home: Path) -> Iterator[Path]:
    staging = home / "skills" / "staging"
    if staging.resolve() != staging:
        raise ValueError("安装目录不能使用符号链接")
    staging.mkdir(parents=True, exist_ok=True, mode=0o700)
    with TemporaryDirectory(dir=staging) as tmp:
        yield Path(tmp)


@dataclass(frozen=True)
class PackageFile:
    path: str
    size: int
    executable: bool


@dataclass(frozen=True)
class TextPackage:
    source: str
    subdir: str | None
    files: tuple[PackageFile, ...]
    archive_hash: str | None = None

    @property
    def manifest(self) -> str:
        return json.dumps(sorted((f.path, f.size, f.executable) for f in self.files))

    @property
    def digest(self) -> str:
        # Bind static checks to all inputs, including executable flags and sidecars.
        return text_hash(
            json.dumps([text_hash(self.source), self.manifest, self.archive_hash])
        )

    def with_source(self, source: str) -> TextPackage:
        return TextPackage(source, self.subdir, self.files, self.archive_hash)


class _Inventory:
    """Validate all declared paths and sizes, including ignored sidecars."""

    def __init__(self):
        self.files: dict[str, PackageFile] = {}
        self.total = 0
        self._targets: dict[str, bool] = {}
        self._parents: set[str] = set()

    def add(self, path: str, size: int, mode: int, *, directory: bool) -> None:
        key = unicodedata.normalize("NFC", _relative(path)).casefold()
        if len(self._targets) >= MAX_ENTRIES or self.total + size > MAX_UNPACKED:
            raise ValueError("技能包条目数或总大小超过限制")
        if size > MAX_FILE_BYTES:
            raise ValueError("技能包中的单个文件超过大小限制")
        if stat.S_IFMT(mode) not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
            raise ValueError("技能包不允许链接、特殊文件或类型冲突")
        if key in self._targets or (not directory and key in self._parents):
            raise ValueError("技能包存在重复目标或目录冲突")
        # A file must not also serve as an implicit parent, in either input order.
        for index, char in enumerate(key):
            if char == "/":
                parent = key[:index]
                if self._targets.get(parent) is False:
                    raise ValueError("技能包存在文件与目录冲突")
                self._parents.add(parent)
                if len(self._parents) > MAX_ENTRIES:
                    raise ValueError("技能包目录数超过限制")
        self._targets[key] = directory
        self.total += size
        if not directory:
            self.files[path] = PackageFile(path, size, bool(mode & 0o111))


def _inventory_directory(root: Path, home: Path, inventory: _Inventory) -> None:
    pending = [root]
    while pending:
        folder = pending.pop()
        if folder.resolve(strict=True) != folder:
            raise ValueError("技能目录不能使用链接")
        with os.scandir(folder) as entries:
            for entry in entries:
                path = Path(entry.path)
                if (
                    path == home
                    or entry.name in {".git", ".lepus", ".env", ".venv"}
                    or entry.name.startswith(".env.")
                ):
                    continue
                info = entry.stat(follow_symlinks=False)
                directory = stat.S_ISDIR(info.st_mode)
                if not directory and info.st_nlink != 1:
                    raise ValueError("技能包不允许硬链接")
                inventory.add(
                    path.relative_to(root).as_posix(),
                    0 if directory else info.st_size,
                    info.st_mode,
                    directory=directory,
                )
                if directory:
                    pending.append(path)


def _read_archive(
    archive: ZipFile, subdir: str | None, *, github_root: bool, archive_hash: str
) -> TextPackage:
    inventory = _Inventory()
    candidates = []
    root = None
    for entry in archive.infolist():
        path = entry.orig_filename.removesuffix("/")
        if entry.flag_bits & 1:
            raise ValueError("ZIP 不允许加密条目")
        inventory.add(
            path, entry.file_size, entry.external_attr >> 16, directory=entry.is_dir()
        )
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
    prefix = entry.filename.removesuffix("SKILL.md")
    files = tuple(
        PackageFile(item.path.removeprefix(prefix), item.size, item.executable)
        for item in inventory.files.values()
        if item.path.startswith(prefix)
    )
    with archive.open(entry) as file:
        return TextPackage(read_source(file), folder or None, files, archive_hash)
