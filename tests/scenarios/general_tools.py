"""Offline tool-discovery comparison through the public Agent API."""

import asyncio
import json
import os
import shutil
import subprocess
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


def selections(workspace: Path):
    yield "none", "none", None
    yield "workspace", "workspace", None
    yield "auto-directory", "auto", None
    yield "workspace-unattended", "workspace", None
    yield "auto-unattended", "auto", None
    yield "workspace,git", "workspace,git", None
    if git := shutil.which("git", path=os.defpath):
        subprocess.run(
            [git, "init", "-q"],
            cwd=workspace,
            check=True,
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
        )
        yield "auto-repository", "auto", None
    yield "workspace,git,web", "workspace,git,web", "https://search.example.org/search"


async def compare(root: Path) -> None:
    async def unexpected_approval(call):
        raise AssertionError(f"本地只读任务无需审批 {call.name}")

    workspace = root / "project"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "README.md").write_text("示例项目\n启动命令为 ./launch.sh\n")
    (workspace / "launch.sh").write_text("echo demo\n")
    (workspace / "tests/test_launch.py").write_text("def test_launch():\n    pass\n")
    sizes = {}
    for label, group, search_url in selections(workspace):
        grants = api.tool_grants(group, workspace=workspace, search_url=search_url)
        events = []
        answer = await api.run_agent(
            "请核对 README 的启动命令和对应测试位置，给出行号。",
            Reader(),
            home=root / label,
            workspace=workspace,
            tool_policy=api.ToolPolicy(
                grants,
                confirm=None if label.endswith("-unattended") else unexpected_approval,
                search_url=search_url,
            ),
            on_trace=events.append,
        )
        first = next(e for e in events if e.kind == "context.prepare")
        sizes[label] = first.data["estimated_bytes"]["tools"]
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
            label,
            f"{sizes[label]} B",
            f"requests={requests}",
            f"tools={successes}/{len(outcomes)}",
            f"evidence={evidence}/2",
        )
    assert (
        sizes["none"]
        < sizes["workspace"]
        < sizes["workspace,git"]
        < sizes["workspace,git,web"]
    )
    assert sizes["auto-directory"] > sizes["workspace"]
    assert sizes["auto-unattended"] == sizes["workspace-unattended"]
    assert sizes["auto-unattended"] < sizes["auto-directory"]
    if "auto-repository" in sizes:
        assert (
            sizes["auto-repository"] - sizes["auto-directory"]
            == sizes["workspace,git"] - sizes["workspace"]
        )


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        asyncio.run(compare(Path(temp)))
