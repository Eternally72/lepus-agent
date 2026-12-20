"""Approval-gated command execution for the model. No workspace mutation tools."""

from collections.abc import Callable
from pathlib import Path

from ..base import Tool, ToolDefinition, ToolExecutionError
from .backend import SandboxUnavailable
from .runner import run_job


def sandbox_tool(
    root: Path, profile: Path, tool_event_id: Callable[[], int] | None = None
) -> Tool:
    async def execute(
        argv: list[str], files: list[str] | None = None, timeout: float = 15
    ) -> str:
        try:
            result = await run_job(
                argv,
                workspace=root,
                home=profile,
                files=files,
                timeout=timeout,
                event_id=tool_event_id() if tool_event_id else None,
            )
        except SandboxUnavailable as exc:
            raise ToolExecutionError(str(exc)) from exc
        report = f"沙箱退出码 {result.exit_code}"
        if result.truncated or len(result.output) > 8192:
            report += "（输出已截断）"
        if result.changes:
            report += (
                f"\n{len(result.changes)} 个文件尚未写回。请用户在本地用 /sandbox diff 预览，"
                "/sandbox apply 确认写回或 /sandbox discard 放弃。"
            )
        if result.notice:
            report += "\n" + result.notice
        report += "\n" + result.output[:8192]
        if result.exit_code or result.truncated:
            raise ToolExecutionError(report)
        return report

    return Tool(
        ToolDefinition(
            "sandbox_run",
            "单独调用。经确认，在断网临时副本执行命令，例如 python3 -m unittest。无宿主虚拟环境，不自动写回。输出仅供参考。",
            {
                "type": "object",
                "properties": {
                    "argv": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 64,
                        "description": "命令及各参数，默认不经过 shell",
                    },
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "相对文件名，省略复制可见文本，[] 为空工作区",
                    },
                    "timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 30},
                },
                "required": ["argv"],
                "additionalProperties": False,
            },
        ),
        execute,
        standalone=True,
        effect="sandbox",
        final_answer_on_limit=True,
    )
