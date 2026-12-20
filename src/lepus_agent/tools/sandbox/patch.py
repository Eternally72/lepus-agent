"""Validate both sides of text changes and render a local, terminal-safe diff."""

import difflib
import os
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from lepus_agent.workspace import open_workspace_directory

from .snapshot import Source, checked_text, permitted, read_source


@dataclass(frozen=True)
class Change:
    name: str
    before: str | None
    after: str | None
    mode: int

    def validate(self, root: Path, home: Path) -> int:
        if (
            not isinstance(self.name, str)
            or not permitted(root, home, self.name)
            or type(self.mode) is not int
            or not 0 <= self.mode <= 0o777
            or self.before == self.after
        ):
            raise ValueError("变更路径或权限无效")
        size = 0
        for text in (self.before, self.after):
            if text is not None:
                if not isinstance(text, str):
                    raise ValueError("只支持文本变更")
                raw = text.encode()
                checked_text(raw)
                size += len(raw)
        return size

    def check_current(self, root: Path, home: Path) -> None:
        path = Path(self.name)
        try:
            if self.before is None:
                with open_workspace_directory(root, home, path.parent) as fd:
                    try:
                        os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        return
            elif (
                read_source(root, self.name) == Source(self.before, self.mode)
                and (root / path).lstat().st_uid == os.getuid()
                and self.mode & 0o200
            ):
                return
        except OSError, ValueError:
            pass
        raise ValueError(f"工作区已变化或路径不安全，请重新生成变更：{self.name}")

    def inverse(self) -> Change:
        return Change(self.name, self.after, self.before, self.mode)

    def write(self, root: Path, home: Path) -> None:
        path = Path(self.name)
        with open_workspace_directory(root, home, path.parent) as fd:
            if not isinstance(fd, int):
                raise OSError("当前系统不支持安全写回")
            if self.after is None:
                self.check_current(root, home)
                os.unlink(path.name, dir_fd=fd)
                return
            temp = ".lepus-" + uuid4().hex
            handle = os.open(
                temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd
            )
            try:
                with os.fdopen(handle, "wb") as out:
                    out.write(self.after.encode())
                    out.flush()
                    os.fchmod(handle, self.mode)
                    os.fsync(handle)
                self.check_current(root, home)
                if self.before is None:
                    # link fails atomically if a new file has appeared since approval.
                    os.link(temp, path.name, src_dir_fd=fd, dst_dir_fd=fd)
                else:
                    os.replace(temp, path.name, src_dir_fd=fd, dst_dir_fd=fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass

    def preview(self) -> str:
        action = (
            "新增" if self.before is None else "删除" if self.after is None else "修改"
        )
        lines = [f"{action} {self.name}  ({self.mode:04o})"]
        delta = difflib.unified_diff(
            (self.before or "").splitlines(keepends=True),
            (self.after or "").splitlines(keepends=True),
            "a/" + self.name if self.before is not None else "/dev/null",
            "b/" + self.name if self.after is not None else "/dev/null",
        )
        for line in delta:
            value = line.removesuffix("\n")
            lines.append(
                "".join(c if c.isprintable() else ascii(c)[1:-1] for c in value)
            )
            if not line.endswith("\n"):
                lines.append(r"\ 行尾无换行")
        return "\n".join(lines)


def validate(root: Path, home: Path, patch: list[Change]) -> None:
    if (
        not 1 <= len(patch) <= 12
        or sum(item.validate(root, home) for item in patch) > 65536
        or len({item.name for item in patch}) != len(patch)
    ):
        raise ValueError("仅接受 12 个文件以内、原文与新文本合计不超过 64 KiB 的变更")
