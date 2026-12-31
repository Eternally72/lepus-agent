"""Non-blocking, profile-local file locks."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock, Timeout, lock_descriptor, unlock_descriptor


def lock_held(home: Path, name: str) -> bool:
    """Observe an existing local lock. Never create a profile or truncate the file."""
    try:
        file = home / "locks" / f"{name}.lock"
        if os.name == "nt":
            # A crashed Windows process leaves its marker behind. Only the OS
            # lock establishes ownership. Never create, truncate or delete it.
            if file.is_symlink() or file.is_junction():
                return True
            with file.open("rb") as marker:
                if not lock_descriptor(marker.fileno(), blocking=False):
                    return True
                unlock_descriptor(marker.fileno())
                return False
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
    with try_exclusive_lock(home, name) as acquired:
        if not acquired:
            raise ValueError(busy)
        yield


@contextmanager
def try_exclusive_lock(home: Path, name: str) -> Iterator[bool]:
    """A competing scheduler may skip one pass instead of treating contention as an error."""
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    locks = home / "locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    lock = FileLock(locks / f"{name}.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()
