from typing import TYPE_CHECKING

from lepus_agent.memory.display import describe, describe_recall, timestamp
from lepus_agent.memory.domains import describe_domains, domains
from lepus_agent.memory.profiles import profiles
from lepus_agent.memory.provenance import statement_times
from lepus_agent.memory.retrieval import recall
from lepus_agent.memory.routes import routes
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


def atomic_tools(engine: MemoryEngine) -> list[Tool]:
    store = engine.store
    policy = engine.policy
    tools = []
    string = {"type": "string"}

    def search(query: str, history: bool = False, at: str | None = None) -> str:
        with engine.trace.span("memory.search") as info:
            return lookup(query, history, at, info)

    async def hybrid(query: str, history: bool = False, at: str | None = None) -> str:
        with engine.trace.span("memory.search") as info:
            dense = (
                await engine.semantic_scores(query) if not history and not at else None
            )
            return lookup(query, history, at, info, dense=dense)

    def lookup(
        query: str, history: bool, at: str | None, info: dict, dense=None
    ) -> str:
        def track(level, items):
            if engine.trace:
                items = tuple(items)
                info.update(level=level, sources=[(m.id, m.version) for m in items])
            engine.track(items, search=True)

        if (
            not isinstance(query, str)
            or type(history) is not bool
            or (at is not None and history)
        ):
            raise ValueError("提供检索词，history 与 at 不能同时指定")
        if policy.architecture == "session" and query.startswith(
            ("entity:", "domain:", "topic:")
        ):
            if not query.startswith("entity:") or history or at is not None:
                raise ValueError("请用 entity:名称 查询当前跨会话线索")
            found = routes(
                store, query.removeprefix("entity:"), limit=policy.retrieval.max_sources
            )
            if not found:
                return "暂无明确的跨会话线索"
            group = found[0]
            track("L1", group.members)
            return group.render(group.members, statement_times(store, group.members))
        if query.startswith(("topic:", "domain:", "profile:")):
            if history or at is not None:
                raise ValueError("主题、领域和画像仅支持当前有效记忆")
            if query.startswith("domain:"):
                groups = domains(store, query.removeprefix("domain:") or None)
                track("L2", (m for group in groups for m in group.members))
                return describe_domains(
                    groups,
                    lifecycle=policy.lifecycle,
                    config=policy.retrieval,
                    expand_index=True,
                )
            if query.startswith("profile:"):
                user = engine.notes.read("user", bounded=True)
                key = query.removeprefix("profile:").strip().casefold()
                selected = [
                    p
                    for p in profiles(store, user, discover=False)
                    if p.active and (not key or p.key == key)
                ]
                track(policy.profile_level, (m for p in selected for m in p.sources))
                return (
                    "\n".join(p.reference(level=policy.profile_level) for p in selected)
                    or "暂无生效的结构化画像"
                )
            groups = topics(store, query.removeprefix("topic:"))
            track("L1", (m for group in groups for m in group.members))
            return describe_topics(
                groups, lifecycle=policy.lifecycle, config=policy.retrieval
            )
        if query in ("USER.md", "MEMORY.md"):
            info.update(level="fixed", sources=[])
            return (
                engine.notes.read(
                    "user" if query == "USER.md" else "memory", bounded=True
                )
                or "暂无内容"
            )
        instant = timestamp(at)
        if len(query) == 32 and all(ch in "0123456789abcdef" for ch in query):
            item = store.get(query, history=history, at=instant)
            track("L0", [item])
            return describe(
                item,
                at=instant,
                ratings=policy.lifecycle and not history,
                config=policy.retrieval,
            )
        result = recall(
            store,
            query,
            history=history,
            at=instant,
            graph=policy.retrieval_graph,
            dense=dense,
            config=policy.retrieval,
            lifecycle=policy.lifecycle,
        )
        track("L0", (hit.memory for hit in result.hits))
        return describe_recall(result)

    if policy.read != "off":
        tools.append(
            Tool(
                ToolDefinition(
                    "memory_search",
                    "查关键词、ID、entity:跨会话实体名称、profile:画像键、USER.md 或 MEMORY.md。history 含旧记录，at 查 ISO 时间。"
                    if policy.architecture == "session"
                    else "查关键词、ID、topic:主题、domain:领域、profile:画像键、USER.md 或 MEMORY.md。history 含旧记录，at 查 ISO 时间。",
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
                hybrid
                if policy.architecture == "session"
                and (engine.home / "models").is_dir()
                else search,
                Permission.ASK if policy.read == "manual" else Permission.ALLOW,
                final_answer_on_limit=True,
                effect="read",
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
        domain: str | None = None,
        signal: str = "",
        valid_until: str | None = None,
    ) -> str:
        if action == "add" and policy.write != "explicit":
            raise ValueError("此模式下新增由会话整理处理，工具仅供修改或遗忘已有记忆")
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
                domain=domain if domain is not None else "",
                signal=signal,
                valid_until=timestamp(valid_until),
                operation=call_id,
                card_session=engine.session_id
                if policy.architecture == "session"
                else None,
            )
        else:
            if policy.read == "off" or not memory_id or type(version) is not int:
                raise ValueError("修改需要开启读取并指定 ID 和版本")
            if action == "forget":
                store.forget(memory_id, version)
                engine.invalidate()
                return "已删除该结构化记忆及历史版本。关联的技能提案失效，派生技能暂停。原始会话和手写文件仍保留。"
            if action not in ("update", "correct"):
                raise ValueError("未知写入操作")
            item = store.revise(
                memory_id,
                version,
                content,
                correction=action == "correct",
                aliases=aliases,
                domain=domain,
                signal=signal,
                valid_until=timestamp(valid_until),
                operation=call_id,
            )
            engine.invalidate()
        return f"已保存项目记忆 {item.id} v{item.version}"

    if policy.write == "explicit" or policy.collects_sessions:
        actions = ["add"] if policy.write == "explicit" else []
        if policy.read != "off":
            actions.extend(["update", "correct", "forget"])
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
                            "domain": {"type": "string", "description": "所属领域"},
                            "signal": {
                                "type": "string",
                                "description": "可选偏好线索 键=值，仍须用户另行确认",
                            },
                            "valid_until": string,
                        },
                        "required": ["action"],
                        "additionalProperties": False,
                    },
                ),
                write,
                include_call_id=True,
                effect="write",
            )
        )
    return tools
