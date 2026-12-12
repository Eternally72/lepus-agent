from typing import TYPE_CHECKING

from lepus_agent.memory.display import describe, describe_recall, timestamp
from lepus_agent.memory.retrieval import recall
from lepus_agent.memory.store import KINDS, RELATIONS
from lepus_agent.memory.topics import describe_topics, topics

from .base import Permission, Tool, ToolDefinition

if TYPE_CHECKING:
    from lepus_agent.memory.engine import MemoryEngine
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


def atomic_tools(engine: MemoryEngine) -> list[Tool]:
    store = engine.store
    policy = engine.policy
    tools = []
    string = {"type": "string"}

    def search(query: str, history: bool = False, at: str | None = None) -> str:
        if (
            not isinstance(query, str)
            or type(history) is not bool
            or (at is not None and history)
        ):
            raise ValueError("提供检索词，history 与 at 不能同时指定")
        if query.startswith("topic:"):
            if history or at is not None:
                raise ValueError("主题仅支持当前有效记忆")
            return describe_topics(topics(store, query.removeprefix("topic:")))
        if query in ("USER.md", "MEMORY.md"):
            return (
                engine.notes.read(
                    "user" if query == "USER.md" else "memory", bounded=True
                )
                or "暂无内容"
            )
        instant = timestamp(at)
        if len(query) == 32 and all(ch in "0123456789abcdef" for ch in query):
            return describe(store.get(query, history=history, at=instant))
        return describe_recall(
            recall(store, query, history=history, at=instant, graph=policy.graph)
        )

    if policy.read != "off":
        tools.append(
            Tool(
                ToolDefinition(
                    "memory_search",
                    "查关键词、ID、topic:主题名、USER.md 或 MEMORY.md。history 含旧记录，at 查 ISO 时间。",
                    {
                        "type": "object",
                        "properties": {
                            "query": string,
                            "history": {"type": "boolean"},
                            "at": string,
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                ),
                search,
                Permission.ASK if policy.read == "manual" else Permission.ALLOW,
            )
        )

    def write(
        *,
        call_id: str,
        action: str,
        content: str = "",
        memory_id: str | None = None,
        version: int | None = None,
        kind: str = "fact",
        related_id: str | None = None,
        relation: str = "related_event",
        aliases: list[str] | None = None,
        valid_until: str | None = None,
    ) -> str:
        if action == "add":
            if memory_id is not None or version is not None:
                raise ValueError("新增无需 ID 或版本")
            if policy.read == "off" and related_id is not None:
                raise ValueError("已关闭长期记忆读取")
            item = store.record(
                content,
                kind=kind,
                related_id=related_id,
                relation=relation,
                aliases=aliases,
                valid_until=timestamp(valid_until),
                operation=call_id,
            )
        else:
            if policy.read == "off" or not memory_id or type(version) is not int:
                raise ValueError("修改需要开启读取并指定 ID 和版本")
            if action == "forget":
                store.forget(memory_id, version)
                engine.invalidate()
                return "已删除该结构化记忆及历史版本。原始会话和手写文件仍保留。"
            if action not in ("update", "correct"):
                raise ValueError("未知写入操作")
            item = store.revise(
                memory_id,
                version,
                content,
                correction=action == "correct",
                aliases=aliases,
                valid_until=timestamp(valid_until),
                operation=call_id,
            )
            engine.invalidate()
        return f"已保存项目记忆 {item.id} v{item.version}"

    if policy.write == "explicit":
        actions = (
            ["add"] if policy.read == "off" else ["add", "update", "correct", "forget"]
        )
        tools.append(
            Tool(
                ToolDefinition(
                    "memory_write",
                    "项目事实。update 改变状态，correct 纠错，forget 删全部版本。修改需 ID 和版本。",
                    {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": actions},
                            "content": string,
                            "memory_id": string,
                            "version": {"type": "integer"},
                            "kind": {"type": "string", "enum": list(KINDS)},
                            "related_id": string,
                            "relation": {"type": "string", "enum": list(RELATIONS)},
                            "aliases": {"type": "array", "items": string},
                            "valid_until": string,
                        },
                        "required": ["action"],
                        "additionalProperties": False,
                    },
                ),
                write,
                include_call_id=True,
            )
        )
    return tools
