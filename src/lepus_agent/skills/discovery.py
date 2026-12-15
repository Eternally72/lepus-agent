"""Only the package and the two explicitly managed profile directories are scanned."""

import os
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from lepus_agent.workspace import open_regular_file

from .frontmatter import SkillFormatError, validate_name
from .loader import read_source
from .models import text_hash

PACKAGE = Path(__file__).resolve().parent


@dataclass(frozen=True)
class SkillDirectory:
    root: Path
    relative: Path
    allow_hardlinks: bool = False

    @property
    def path(self) -> Path:
        return self.root / self.relative

    def _check(self) -> None:
        if self.path.resolve() != self.path or self.path.is_symlink():
            raise SkillFormatError("技能目录不能使用符号链接或越界路径")

    def names(self) -> list[str]:
        self._check()
        try:
            entries = sorted(self.path.iterdir())
        except FileNotFoundError:
            return []
        return [
            entry.name
            for entry in entries
            if not entry.name.startswith(".")
            and (entry.is_symlink() or entry.is_dir(follow_symlinks=False))
        ]

    def read(self, name: str) -> str:
        validate_name(name)
        self._check()
        relative = self.relative / name / "SKILL.md"
        path = self.root / relative
        if path.parent.is_symlink() or path.is_symlink() or path.resolve() != path:
            raise SkillFormatError("技能及其文件不能使用符号链接或越界路径")
        with open_regular_file(self.root, relative) as stream:
            # Package managers may hard-link installed wheel resources.
            if not self.allow_hardlinks and os.fstat(stream.fileno()).st_nlink != 1:
                raise SkillFormatError("技能文件不能使用硬链接")
            return read_source(stream)

    def write(
        self, name: str, source: str, *, expected: str | None, token: str
    ) -> None:
        """Publish a checked snapshot without editing the existing inode in place."""
        validate_name(name)
        path = self.path / name / "SKILL.md"
        if self.allow_hardlinks or path.resolve() != path:
            raise SkillFormatError("不能写入随附技能或链接")
        pending = path.with_name(f".pending-{token}")
        with ExitStack() as cleanup:
            with os.fdopen(
                os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
            ) as f:
                cleanup.callback(pending.unlink, missing_ok=True)
                f.write(source.encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            if expected is not None:
                pending.chmod(path.stat().st_mode & 0o777)
                if text_hash(self.read(name)) != expected:
                    raise SkillFormatError("技能文件已变化，请重新扫描并确认版本")
            elif path.exists() or path.is_symlink() or path.resolve() != path:
                raise SkillFormatError("安装目录已有同名内容，不能覆盖")
            os.replace(pending, path)
            cleanup.pop_all()


def directories(home: Path, workspace: str) -> dict[str, SkillDirectory]:
    home = home.absolute()
    key = uuid5(NAMESPACE_URL, workspace).hex
    return {
        "project": SkillDirectory(home, Path("skills", "projects", key)),
        "global": SkillDirectory(home, Path("skills", "global")),
        "bundled": SkillDirectory(PACKAGE, Path("bundled"), allow_hardlinks=True),
    }
