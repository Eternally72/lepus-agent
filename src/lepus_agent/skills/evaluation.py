"""Offline routing benchmark with fictional skills and a scripted first choice."""

import asyncio
import json
import math
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from lepus_agent.config import profile_home
from lepus_agent.core.loop import run_turn
from lepus_agent.memory.history import SessionHistory
from lepus_agent.provider.base import AssistantMessage, Message
from lepus_agent.tools import ToolCall, ToolDefinition, ToolPolicy

from .engine import ActiveSkill, SkillChoices, suggest
from .store import SkillRegistry

_VARIANTS = ("名称和描述", "+正文", "+双语别名", "+分类")
# Name, description, body, aliases, category. The two scan workflows overlap.
_DOCUMENTS = (
    (
        "project-guide",
        "阅读项目文档，说明用途和启动步骤。",
        "列出依赖版本并标注文档行号。",
        ["新手上路", "getting started"],
        "engineering/docs",
    ),
    (
        "release-notes",
        "Summarize changes between releases.",
        "Group breaking API changes by package.",
        ["版本速览", "changelog"],
        "engineering/release",
    ),
    (
        "invoice",
        "Extract tables from scanned pages.",
        "核对发票金额和日期。",
        ["提取表格", "receipt totals"],
        "finance",
    ),
    (
        "paper",
        "Extract tables from scanned pages.",
        "从扫描版论文中标注数据来源。",
        ["提取表格", "study results"],
        "research",
    ),
)
# Expected name, prompt. The last two cases bridge document processing and research.
_POSITIVE = (
    ("project-guide", "请用 project-guide 整理说明"),
    ("project-guide", "阅读项目文档并说明启动步骤"),
    ("release-notes", "Summarize changes between releases"),
    ("project-guide", "列出依赖版本"),
    ("invoice", "核对发票金额和日期"),
    ("release-notes", "Group breaking API changes by package"),
    ("release-notes", "帮我做一份版本速览"),
    ("project-guide", "Getting started for newcomers"),
    ("invoice", "Calculate receipt totals"),
    ("invoice", "Finance: extract tables from scanned pages"),
)
_CROSS = (
    ("paper", "请从扫描版论文提取表格"),
    ("paper", "Research: extract tables from scanned pages"),
)
_NEGATIVE = (
    "你好",
    "计算 19 加 7",
    "What is a changelog?",
    "什么是提取表格？",
    "不要使用技能，解释启动步骤",
    "Translate the word scanned",
    "写一首关于兔子的诗",
    "Convert miles to km",
)


def _populate(registry: SkillRegistry, stage: int) -> None:
    for name, description, body, aliases, category in _DOCUMENTS:
        fields = {"name": name, "description": description}
        if stage >= 2:
            fields["aliases"] = aliases
        if stage >= 3:
            fields["categories"] = [category]
        path = registry.project_dir / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        # A nonempty, nonmatching placeholder keeps the metadata baseline valid.
        path.write_text(
            f"---\n{json.dumps(fields, ensure_ascii=False)}\n---\n{body if stage else '…'}",
            encoding="utf-8",
        )
        item = registry.register(f"project/{name}")
        registry.set_enabled(item.ref, True, version=item.version)


@dataclass
class _Replay:
    requests: int = 0
    description_bytes: int = 0
    body_bytes: int = 0

    async def complete(
        self, messages: Sequence[Message], *, tools: Sequence[ToolDefinition] = ()
    ) -> AssistantMessage:
        self.requests += 1
        for tool in tools:
            if tool.name == "skill_view":
                summaries = json.loads(tool.description.splitlines()[-1])
                self.description_bytes += sum(
                    len(text.encode()) for text in summaries.values()
                )
                call = ToolCall(
                    "pick", "skill_view", json.dumps({"ref": next(iter(summaries))})
                )
                return AssistantMessage(tool_calls=(call,))
        return AssistantMessage("完成")


async def _measure(registry: SkillRegistry, variant: str) -> str:
    replay = _Replay()
    latencies = []
    top = recalled = missed = false_starts = false_offers = 0
    positives = _POSITIVE + _CROSS
    for expected, query in positives + tuple((None, q) for q in _NEGATIVE):
        start = perf_counter()
        choice = suggest(query, registry, (), ToolPolicy())
        latencies.append((perf_counter() - start) * 1000)
        names = []
        if isinstance(choice, ActiveSkill):
            names = [choice.snapshot.document.name]
        elif isinstance(choice, SkillChoices):
            names = [s.snapshot.document.name for s in choice.candidates[:3]]
        if expected:
            top += names[:1] == [expected]
            recalled += expected in names
            missed += (expected, query) in _CROSS and expected not in names
        else:
            false_starts += isinstance(choice, ActiveSkill)
            false_offers += isinstance(choice, SkillChoices)
        await run_turn(query, replay, skill=choice)
        selected = choice.selected if isinstance(choice, SkillChoices) else choice
        if selected:
            replay.body_bytes += len(selected.snapshot.document.body.encode())
    p95 = sorted(latencies)[math.ceil(0.95 * len(latencies)) - 1]
    return (
        f"{variant}  Top-1 {top}/{len(positives)}  Recall@3 {recalled}/{len(positives)}  "
        f"跨类漏选 {missed}/{len(_CROSS)}  误激活 {false_starts}/{len(_NEGATIVE)}  "
        f"误候选 {false_offers}/{len(_NEGATIVE)}  P95 {p95:.2f} ms  "
        f"简介 {replay.description_bytes} B  正文 {replay.body_bytes} B  模拟请求 {replay.requests}"
    )


async def evaluate() -> list[str]:
    parent = profile_home()
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    rows = []
    with TemporaryDirectory(dir=parent, prefix="skills-eval-") as tmp:
        for stage, variant in enumerate(_VARIANTS):
            with closing(sqlite3.connect(":memory:")) as db:
                SessionHistory(db, "benchmark")
                registry = SkillRegistry(db, Path(tmp), Path(tmp) / str(stage))
                _populate(registry, stage)
                rows.append(await _measure(registry, variant))
    return rows


if __name__ == "__main__":
    print(
        f"Skills 评测集 v1 · 离线检索与首选回放，每组 {len(_DOCUMENTS)} 项技能、"
        f"{len(_POSITIVE) + len(_CROSS) + len(_NEGATIVE)} 个问题"
    )
    print(*asyncio.run(evaluate()), sep="\n")
