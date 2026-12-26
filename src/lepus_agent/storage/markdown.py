"""Serialize manual edits and tool writes to the same local Markdown file."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import FileLock, Timeout


@contextmanager
def markdown_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    if path.is_symlink() or lock.is_symlink():
        raise ValueError(f"{path.name} 或其锁文件不能使用符号链接")
    try:
        guard = FileLock(lock).acquire(timeout=0)
    except Timeout:
        raise ValueError(f"{path.name} 正在写入，请稍后重试") from None
    with guard:
        yield


def replace_markdown(path: Path, text: str) -> None:
    with TemporaryDirectory(dir=path.parent) as folder:
        staged = Path(folder) / path.name
        staged.write_text(text + "\n" if text else "", encoding="utf-8")
        staged.chmod(0o600)
        staged.replace(path)
