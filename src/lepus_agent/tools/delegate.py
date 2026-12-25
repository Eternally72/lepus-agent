"""Define the tool boundary for a single, user-approved delegation."""

from collections.abc import Awaitable, Callable

from .base import Permission, Tool, ToolDefinition
from .permissions import ToolPolicy

_READ_ONLY = frozenset(
    {
        "read_file",
        "list_files",
        "search_files",
        "search_text",
        "current_time",
        "git_status",
        "git_diff",
    }
)


def delegation_tool(
    tools: tuple[Tool, ...],
    policy: ToolPolicy,
    run: Callable[[str, tuple[Tool, ...], str], Awaitable[str]],
) -> Tool:
    async def delegate(task: str, call_id: str) -> str:
        if not isinstance(task, str) or not task.strip() or len(task) > 4000:
            raise ValueError("请提供不超过 4000 字的独立子任务")
        if policy.optional_permission("delegate_task") != Permission.ASK:
            raise ValueError("子代理授权已撤销")
        # Select after approval. An ASK grant never becomes ALLOW in a child.
        available = tuple(
            t
            for t in tools
            if t.definition.name in _READ_ONLY
            and policy.permission_for(t) == Permission.ALLOW
        )
        answer = await run(task, available, call_id)
        return (
            "子代理返回的参考信息\n"
            + answer[:6000]
            + ("\n[已截断]" if len(answer) > 6000 else "")
        )

    return Tool(
        ToolDefinition(
            "delegate_task",
            "仅在需要独立分析或核查时单独调用。子代理只看到 task 与获准的只读工具，不继承对话，不能再委派。需用户批准并消耗额外模型额度。不要传递无关私密信息。",
            {
                "type": "object",
                "properties": {"task": {"type": "string", "maxLength": 4000}},
                "required": ["task"],
                "additionalProperties": False,
            },
        ),
        delegate,
        standalone=True,
        include_call_id=True,
        final_answer_on_limit=True,
        effect="model",
    )
