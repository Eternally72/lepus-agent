from typing import TYPE_CHECKING

from lepus_agent.memory.session_index import headings, outline, related

from .base import Permission, Tool, ToolDefinition

if TYPE_CHECKING:
    from lepus_agent.memory.engine import MemoryEngine
    from lepus_agent.memory.notes import MemoryStore


def memory_tool(store: MemoryStore) -> Tool:
    return Tool(
        ToolDefinition(
            name="memory",
            description="按要求改手写笔记。memory 存工作约定，user 存用户事实和偏好。",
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
        effect="write",
    )


def summary_tools(engine: MemoryEngine) -> list[Tool]:
    policy = engine.policy
    if policy.read == "off":
        return []

    def search(query: str) -> str:
        if not isinstance(query, str) or not 0 < len(query.strip()) <= 4000:
            raise ValueError("请提供有效检索词")
        db, workspace = engine.db, engine.workspace
        query = query.strip()
        with engine.trace.span("memory.search") as info:
            if query in ("USER.md", "MEMORY.md"):
                info["level"] = "fixed"
                target = "user" if query == "USER.md" else "memory"
                return engine.read_note(target) or "暂无内容"
            if query == "index":
                info["level"] = "index"
                items = headings(db, workspace, profiles=policy.profiles)
                engine.track_search(items)
                return outline(items, profiles=policy.profiles) or "暂无会话索引"
            items = related(
                db, workspace, query, limit=min(5, policy.retrieval.max_sources)
            )
            engine.track_search(items)
            info.update(level="summary", count=len(items))
            return "\n\n".join(s.render() for s in items) or "没有匹配的会话摘要"

    return [
        Tool(
            ToolDefinition(
                "memory_search",
                "按关键词或 #编号查会话摘要。index 查长期索引，USER.md 和 MEMORY.md 查手写笔记。不能读取原始对话。",
                {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
            ),
            search,
            Permission.ASK if policy.read == "manual" else Permission.ALLOW,
            final_answer_on_limit=True,
            effect="read",
        )
    ]
