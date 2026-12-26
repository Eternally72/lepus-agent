"""Read-only cross-domain index. Review and execution stay in their original domains."""

from dataclasses import dataclass
from pathlib import Path

from lepus_agent.memory.candidates import pending as pending_memories
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.skills.management import plain
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.proposals import proposals
from lepus_agent.skills.store import SkillRegistry

from .sources import source_locations

_MAX_PER_KIND = 10
_MAX_SOURCES = 3


@dataclass(frozen=True)
class ReviewEntry:
    kind: str
    identifier: str
    turns: tuple[str, ...]

    def describe(self, locations: dict[str, str]) -> str:
        labels = [locations.get(key, "来源不可用") for key in self.turns[:_MAX_SOURCES]]
        if len(self.turns) > _MAX_SOURCES:
            labels.append(f"共 {len(self.turns)} 条依据")
        return f"{self.kind} {self.identifier} · " + "、".join(labels)


def describe_inbox(
    registry: SkillRegistry,
    memory: MemoryPolicy,
    skills: SkillPolicy,
    *,
    show_ids: bool = True,
) -> str:
    """Only show entries visible through the corresponding host-side review."""
    pending = (
        pending_memories(registry.db, Path(registry.workspace), memory)
        if memory.read != "off"
        else []
    )
    pending_skills = proposals(registry, pending_only=True) if skills.observing else []
    if not show_ids:
        lines = ["当前项目 · 待审"]
        if pending:
            lines.append(f"记忆候选  {len(pending)} 项    Ctrl+R")
        if pending_skills:
            lines.append(f"技能提案  {len(pending_skills)} 项    Ctrl+P")
        if not pending and not pending_skills:
            lines.append("暂无可见的待审项")
        return "\n".join(lines)
    entries = []
    hints = []
    if memory.read != "off":
        entries.extend(
            ReviewEntry("记忆候选", item.id, (item.turn_id,))
            for item in pending[:_MAX_PER_KIND]
        )
        hints.append("记忆详情   /review 或 Ctrl+R")
    if skills.observing:
        entries.extend(
            ReviewEntry(
                "技能提案",
                item.snapshot(registry)[:20],
                tuple(e.turn_id for e in item.procedure.evidence),
            )
            for item in pending_skills[:_MAX_PER_KIND]
        )
        hints.append("技能详情   /learn review 或 Ctrl+P")
    locations = source_locations(
        registry.db,
        registry.workspace,
        [turn for item in entries for turn in item.turns[:_MAX_SOURCES]],
    )
    lines = [f"当前项目 · 每类最多显示 {_MAX_PER_KIND} 项 · 只读"]
    lines.extend(item.describe(locations) for item in entries)
    if not entries:
        lines.append("暂无可见的待审项")
    return plain("\n".join([*lines, *hints]))
