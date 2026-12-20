"""One active writer per resolved workspace and conversation."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from lepus_agent.storage.locks import exclusive_lock


def session_lock_name(session_id: str, workspace: Path | None) -> str:
    if not session_id.strip():
        raise ValueError("会话名称不能为空")
    scope = str(workspace.resolve()) if workspace is not None else None
    key = json.dumps([scope, session_id])
    return uuid5(NAMESPACE_URL, key).hex


@contextmanager
def session_lock(home: Path, session_id: str, workspace: Path | None) -> Iterator[None]:
    with exclusive_lock(
        home,
        session_lock_name(session_id, workspace),
        busy="该会话正在运行，请在完成后续聊",
    ):
        yield
