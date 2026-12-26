"""Best-effort preference shared by interactive terminals. Never save a draft."""

import json
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile

from lepus_agent.application.migrations import validate_home
from lepus_agent.storage.locks import try_exclusive_lock

from .registry import COMMANDS, canonical_name

PREFERENCE = "command-usage.json"
_NAMES = {cmd.name for cmd in COMMANDS} - {"/exit", "/home"}


def counts(home: Path | None) -> Counter[str]:
    if home is None:
        return Counter()
    try:
        validate_home(home)
        path = home / PREFERENCE
        if not path.is_symlink() and path.is_file() and path.stat().st_size <= 4096:
            data = json.loads(path.read_bytes())
            if isinstance(data, dict):
                saved = Counter()
                for key, value in data.items():
                    # Keep standalone CLI commands such as /review distinct.
                    name = canonical_name(key, "cli")
                    if name in _NAMES and type(value) is int and 0 < value <= 10**9:
                        saved[name] += value
                return saved
    except OSError, ValueError, RecursionError:
        pass
    return Counter()


def record(current: Counter[str], home: Path | None, name: str) -> None:
    if name not in _NAMES:
        return
    current[name] += 1
    if home is None:
        return
    try:
        validate_home(home)
        with try_exclusive_lock(home, "command-usage") as acquired:
            if not acquired or (home / PREFERENCE).is_symlink():
                return
            saved = counts(home)
            saved[name] += 1
            current |= saved
            with NamedTemporaryFile(dir=home, delete_on_close=False) as temp:
                temp.write(json.dumps(dict(current)).encode())
                temp.close()
                Path(temp.name).replace(home / PREFERENCE)
    except OSError, ValueError:
        # A read-only profile can still rank commands within this terminal.
        pass
