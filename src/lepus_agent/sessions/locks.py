"""One active writer per resolved workspace and conversation."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from lepus_agent.storage.locks import exclusive_lock


@contextmanager
def session_lock(home: Path, session_id: str, workspace: Path | None) -> Iterator[None]:
    if not session_id.strip():
        raise ValueError("会话名称不能为空")
    scope = str(workspace.resolve()) if workspace is not None else None
    key = json.dumps([scope, session_id])
    with exclusive_lock(
        home, uuid5(NAMESPACE_URL, key).hex, busy="该会话正在运行，请在完成后续聊"
    ):
        yield
