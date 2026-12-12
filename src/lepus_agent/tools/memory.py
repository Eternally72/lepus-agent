from typing import TYPE_CHECKING

from .base import Tool, ToolDefinition

if TYPE_CHECKING:
    from lepus_agent.memory.notes import MemoryStore


def memory_tool(store: MemoryStore) -> Tool:
    return Tool(
        ToolDefinition(
            name="memory",
            description="增删改跨会话记忆。memory 保存工作约定，user 保存用户事实和偏好。",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": ["memory", "user"]},
                    "action": {"type": "string", "enum": ["add", "replace", "remove"]},
                    "content": {
                        "type": "string",
                        "description": "add 或 replace 的新条目全文",
                    },
                    "old_text": {
                        "type": "string",
                        "description": "replace 或 remove 的原条目全文",
                    },
                },
                "required": ["target", "action"],
                "additionalProperties": False,
            },
        ),
        store.update,
    )
