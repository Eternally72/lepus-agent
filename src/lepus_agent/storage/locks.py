"""Non-blocking, profile-local file locks."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock, Timeout


def lock_held(home: Path, name: str) -> bool:
    """Observe an existing local lock. Never create a profile or truncate the file."""
    try:
        file = home / "locks" / f"{name}.lock"
        if os.name != "posix":
            return file.exists()
        import fcntl

        fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
        finally:
            os.close(fd)
    except FileNotFoundError:
        return False
    except OSError:
        # If the OS can't verify a lock, never recommend resuming a live writer.
        return True


@contextmanager
def exclusive_lock(home: Path, name: str, *, busy: str) -> Iterator[None]:
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    locks = home / "locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    lock = FileLock(locks / f"{name}.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout as exc:
        raise ValueError(busy) from exc
    try:
        yield
    finally:
        lock.release()
