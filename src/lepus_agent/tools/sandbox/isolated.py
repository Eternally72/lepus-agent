"""Execute a bundled worker on private inputs. Never copy a workspace or stage edits."""

import json
from pathlib import Path

from .backend import exchange


async def run_worker(
    worker: Path, payload: dict, timeout: float, *, plugin: str | None = None
) -> dict:
    files = {
        "worker.py": worker.read_text(encoding="utf-8"),
        "input.json": json.dumps(payload, ensure_ascii=False, allow_nan=False),
    }
    if plugin is not None:
        files["plugin.py"] = plugin
    request = {
        "argv": ["/usr/bin/python3", "-I", "-B", "-S", "worker.py"],
        "files": files,
        "executable": [],
    }
    raw = await exchange(json.dumps(request, ensure_ascii=False).encode(), timeout)
    try:
        reply = json.loads(raw)
        if reply["exit_code"] != 0 or reply["truncated"] is not False:
            raise ValueError
        result = json.loads(reply["output"])
        if not isinstance(result, dict):
            raise TypeError
        return result
    except ValueError, KeyError, TypeError, RecursionError:
        raise ValueError("隔离进程返回无效或过大的结果") from None
