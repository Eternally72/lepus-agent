"""Revalidate the original context before giving a resumed turn any tools."""

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path

from lepus_agent.memory.engine import MemoryEngine
from lepus_agent.provider.base import Message
from lepus_agent.sessions.history import encode_message
from lepus_agent.skills.engine import ActiveSkill, SkillChoices
from lepus_agent.tasks.snapshots import Journal
from lepus_agent.tools import Tool, ToolPolicy, ToolRegistry
from lepus_agent.tools.replay import verify_read


def _fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def bind_context(
    journal: Journal,
    workspace: Path,
    system: str,
    history: Sequence[Message],
    tools: Sequence[Tool],
    policy: ToolPolicy,
    memory: MemoryEngine,
    skill: ActiveSkill | SkillChoices | None,
) -> None:
    root = workspace.stat()
    candidates = (
        skill.candidates
        if isinstance(skill, SkillChoices)
        else ([skill] if skill else [])
    )
    stamps = {
        "工作区": [root.st_dev, root.st_ino],
        "系统或项目说明": _fingerprint(system),
        "会话历史": _fingerprint([encode_message(message) for message in history]),
        "记忆读取权限": memory.policy.read,
        "技能版本或授权": [
            [
                s.ref,
                s.snapshot.skill_id,
                s.snapshot.version,
                s.revocations,
                s.reason,
                s.snapshot.document.content_hash,
            ]
            for s in candidates
        ],
    }
    if memory.policy.summaries:
        stamps["会话索引"] = _fingerprint([memory.index.headings, memory.index.details])

    def capture():
        notes = {}
        if memory.policy.read == "auto":
            for key in ("user", "memory"):
                if text := memory.notes.read(key, bounded=True):
                    notes[key] = _fingerprint(text)
        return {"versions": memory.source_versions(), "notes": notes}

    journal.capture = capture
    saved = journal.data.get("context")
    if saved is None:
        journal.data["context"] = stamps
        journal.save()
        return
    for source, value in stamps.items():
        if saved.get(source) != value:
            raise ValueError(f"{source}已变化，不能继续原任务")

    registry = ToolRegistry(tools)
    for (step, identifier), receipt in journal.receipts.items():
        if receipt.outcome == "denied":
            continue
        if (
            receipt.tool == "workflow_propose"
            and receipt.effect == "write"
            and receipt.outcome in {"succeeded", "confirmed", "skipped"}
            and receipt.approved
        ):
            # Saving a pending candidate consumes its suggestion. Journal.reuse
            # only replays the acknowledgement, never the write.
            continue
        if receipt.tool == "skill_view" and isinstance(skill, SkillChoices):
            if receipt.outcome == "succeeded" and journal.batches[step - 1]["results"]:
                ref = json.loads(journal.reply(step).tool_calls[0].arguments)["ref"]
                skill.selected = next(s for s in candidates if s.ref == ref)
                skill.selected.check_active()
            continue
        tool = registry.get(receipt.tool)
        if not tool or not policy.can_request(tool) or tool.effect != receipt.effect:
            raise ValueError(f"{receipt.tool} 权限或能力已变化，无法恢复任务")
        if tool.effect == "read" and receipt.outcome == "succeeded":
            for call, result in zip(
                journal.reply(step).tool_calls,
                journal.batches[step - 1]["results"],
                strict=False,
            ):
                if call.id == identifier:
                    await verify_read(tool, policy, call, result["content"])

    sources = journal.data["sources"]
    memory.restore_sources(sources["versions"])
    for key, digest in sources["notes"].items():
        if digest != _fingerprint(memory.notes.read(key, bounded=True)):
            raise ValueError("固定记忆已变化，不能继续原任务")
