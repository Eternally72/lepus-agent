"""Isolated reference or candidate arm. Only return comparison metrics."""

import asyncio
import hashlib
import inspect
import json
import sys
from pathlib import Path


async def main():
    sys.path.insert(0, str(Path("lib").resolve()))
    from lepus_agent.tools.files import file_tools
    from lepus_agent.tools.read_file import read_file_tool
    from lepus_agent.tools.workflows.runner import run_steps

    job = json.loads(Path("input.json").read_text())
    root = Path("fixture").resolve()
    root.mkdir()
    for name, content in job["inputs"].items():
        path = root / name
        if not path.resolve().is_relative_to(root):
            raise ValueError
        if content is None:
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode())

    profile = root / ".lepus"
    tools = {
        tool.definition.name: tool
        for tool in (read_file_tool(root, profile), *file_tools(root, profile))
    }
    steps = job["steps"]
    if job["arm"] == "baseline":
        outputs = []
        for name, args in steps:
            response = tools[name].handler(**args)
            if inspect.isawaitable(response):
                response = await response
            outputs.append({"tool": name, "output": response})
        calls = len(outputs)
    else:
        outputs = json.loads(await run_steps(steps, tools))
        calls = 1
    encoded = json.dumps(outputs, sort_keys=True).encode()
    print(
        json.dumps(
            {
                "calls": calls,
                "digest": hashlib.sha256(encoded).hexdigest(),
                "steps": len(outputs),
            }
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
