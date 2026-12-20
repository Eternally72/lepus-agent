"""Offline tool-discovery comparison through the public Agent API."""

import asyncio
import json
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api

COMMAND = "README.md:2: 启动命令为 ./launch.sh"
TEST = "tests/test_launch.py:1: def test_launch():"


class Reader:
    """Use the README when no search is available. Never guess the test path."""

    async def complete(self, messages, *, tools=()):
        def call(name, **kwargs):
            return api.ToolCall(name, name, json.dumps(kwargs))

        names = {tool.name for tool in tools}
        results = {
            m.tool_call_id: m.content for m in messages if isinstance(m, api.ToolResult)
        }
        if not results:
            if "search_text" in names:
                calls = (
                    call("search_text", query="启动命令", pattern="*.md"),
                    call("search_files", pattern="test_*.py"),
                )
            else:
                calls = (call("read_file", path="README.md"),)
            return api.AssistantMessage(tool_calls=calls)
        if "search_files" in results and "read_file" not in results:
            return api.AssistantMessage(
                tool_calls=(call("read_file", path=results["search_files"]),)
            )
        return api.AssistantMessage("\n".join(results.values()))


async def compare(root: Path) -> None:
    workspace = root / "project"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "README.md").write_text("示例项目\n启动命令为 ./launch.sh\n")
    (workspace / "launch.sh").write_text("echo demo\n")
    (workspace / "tests/test_launch.py").write_text("def test_launch():\n    pass\n")
    search_url = "https://search.example.org/search"
    sizes = []
    for group in ("none", "workspace", "workspace,git", "workspace,git,web"):
        grants = api.tool_grants(group, search_url=search_url)
        events = []
        answer = await api.run_agent(
            "请核对 README 的启动命令和对应测试位置，给出行号。",
            Reader(),
            home=root / group,
            workspace=workspace,
            tool_policy=api.ToolPolicy(grants, search_url=search_url),
            on_trace=events.append,
        )
        first = next(e for e in events if e.kind == "context.prepare")
        sizes.append(first.data["estimated_bytes"]["tools"])
        requests = sum(
            e.kind == "model.request" and e.data["purpose"] == "main" for e in events
        )
        outcomes = [e.data["outcome"] for e in events if e.kind == "tool.execute"]
        successes = outcomes.count("tool.succeeded")
        evidence = sum(line in answer for line in (COMMAND, TEST))
        assert COMMAND in answer and (TEST in answer) == bool(grants)
        assert successes == len(outcomes) == (3 if grants else 1)
        assert requests == (3 if grants else 2)
        print(
            group,
            f"{sizes[-1]} B",
            f"requests={requests}",
            f"tools={successes}/{len(outcomes)}",
            f"evidence={evidence}/2",
        )
    assert all(a < b for a, b in pairwise(sizes))


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        asyncio.run(compare(Path(temp)))
