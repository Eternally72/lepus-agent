"""Render an explicitly requested archive search without adding it to a turn."""

from datetime import datetime
from pathlib import Path

from lepus_agent.application.session_memory import read_history_matches
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.transcript import excerpt


def search(home: Path, query: str, policy: MemoryPolicy) -> str:
    hits = read_history_matches(
        query, home=home, workspace=Path.cwd(), policy=policy, limit=8
    )
    if not hits:
        return "没有匹配的已授权对话。可尝试更具体的关键词。"
    lines = ["历史原文 · 仅本地查看 · 未发送给模型"]
    for i, hit in enumerate(hits, 1):
        stamp = datetime.fromtimestamp(hit.match.stated_at)
        lines.append(f"\n{i}. {stamp:%Y-%m-%d %H:%M} · 第 {hit.match.number} 轮")
        for label, part in (
            ("上轮", hit.previous),
            ("命中", hit.match),
            ("下轮", hit.following),
        ):
            if part is None:
                continue
            size = 220 if part is hit.match else 100
            lines.append(f"  {label} · 你 › {excerpt(part.user, query, size)}")
            if part.assistant:
                lines.append(f"         Lepus › {excerpt(part.assistant, query, size)}")
    return "\n".join(lines)
