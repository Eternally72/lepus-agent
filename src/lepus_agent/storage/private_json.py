"""Small private JSON documents stored outside the conversation database."""

import json
import os
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile


def read(path: Path, label: str) -> dict | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > 1024 * 1024
    ):
        raise ValueError(f"{label}须为普通文件，不能使用链接")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError(f"{label}必须仅限本人读写，请检查 {path.name} 的权限（600）")
    try:
        with open(
            path,
            "rb",
            opener=lambda name, flags: os.open(
                name,
                flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            ),
        ) as source:
            if not os.path.samestat(info, os.fstat(source.fileno())):
                raise ValueError
            doc = json.load(source)
            if not isinstance(doc, dict):
                raise TypeError
            return doc
    except TypeError, ValueError, RecursionError:
        raise ValueError(f"{label}无效，请检查本地资料目录") from None


def write(path: Path, data: dict) -> None:
    with NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=path.name + "-", delete=False
    ) as f:
        draft = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            draft.replace(path)
        finally:
            draft.unlink(missing_ok=True)
