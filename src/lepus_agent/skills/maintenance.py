"""Host-only library decisions. Archival never moves a skill or rewrites a version."""

from collections import Counter

from lepus_agent.storage.transaction import write_transaction

from .audit import recording
from .management import plain, state_label
from .store import SkillInfo, SkillRegistry

ACTIONS = {
    "pin": "固定技能，防止归档",
    "unpin": "取消固定",
    "archive": "归档并停用，保留文件和历史",
    "restore": "从归档恢复，保持停用",
    "importance": "标注重要性，独立于使用频率和反馈",
}


def _undo(item: SkillInfo, action: str) -> str:
    reverse = {
        "pin": "unpin",
        "unpin": "pin",
        "archive": "restore",
        "restore": "archive",
        "importance": "importance",
    }
    cmd = f"/skills {reverse[action]} {item.ref} v{item.version}"
    if action == "importance":
        cmd += " " + ("clear" if item.importance is None else str(item.importance))
    return cmd


def change(
    registry: SkillRegistry,
    action: str,
    ref: str,
    version: int,
    value: str | None = None,
) -> str:
    if action not in ACTIONS:
        raise ValueError("请指定操作和 project/名称 或 global/名称")
    with recording(registry, action) as run, write_transaction(registry.db):
        if "/" not in ref:
            raise ValueError("请指定 project/名称 或 global/名称")
        item = registry.get(ref)
        run.note(item)
        registry._editable(ref, version)
        if action == "restore":
            if not item.archived:
                raise ValueError("技能尚未归档")
            if registry.withdrawn(skill_id=item.id):
                raise ValueError("来源记忆已纠正或遗忘，不能恢复")
            registry.db.execute("UPDATE skills SET archived=0 WHERE id=?", (item.id,))
        elif item.archived:
            raise ValueError("技能已归档，请先恢复")
        elif action == "archive":
            if item.pinned:
                raise ValueError("已固定，请先取消固定再归档")
            registry.db.execute(
                "UPDATE skills SET enabled=0,archived=1 WHERE id=?", (item.id,)
            )
        elif action == "importance":
            try:
                rating = None if value == "clear" else float(value)
            except ValueError, TypeError:
                raise ValueError("重要性须为 0～1 或 clear") from None
            if rating is not None and not 0 <= rating <= 1:
                raise ValueError("重要性须为 0～1 或 clear")
            registry.db.execute(
                "UPDATE skills SET importance=? WHERE id=?", (rating, item.id)
            )
        else:
            registry.db.execute(
                "UPDATE skills SET pinned=? WHERE id=?", (action == "pin", item.id)
            )
        current = registry.get(item.id)
        run.note(item, "变为 " + state_label(current))
        if current == item:
            number = run.save("unchanged")
        else:
            number = run.save("ok", undo=_undo(item, action))
        message = (
            f"已恢复 {ref} v{version}（未启用），请核对文件后再启用"
            if action == "restore"
            else f"{ref} v{version} · {state_label(current)}"
        )
        return f"{message} · 维护 #{number}"


def merge_preview(registry: SkillRegistry, ref: str, other: str) -> str:
    """Group source rules under their original headings. Never invent an executable merge."""
    with recording(registry, "merge-preview") as run:
        if "/" not in ref or "/" not in other or ref == other:
            raise ValueError("请指定两个不同的完整技能名称")
        target = registry.get(ref)
        run.note(target, "保留")
        source = registry.get(other)
        run.note(source, "参考")
        summary, preview = _preview(registry, target, source)
        with write_transaction(registry.db):
            if registry.get(ref) != target or registry.get(other) != source:
                raise ValueError("技能状态已变化，请重新预览")
            run.note(source, "参考 · " + summary)
            number = run.save("ok")
        return f"{preview}\n维护 #{number}"


def _preview(
    registry: SkillRegistry, target: SkillInfo, source: SkillInfo
) -> tuple[str, str]:
    ref, other = target.ref, source.ref
    for item in (target, source):
        registry._check_file(item)
    base, incoming = (
        registry.snapshot(i.id, version=i.version).document for i in (target, source)
    )

    def key(title, rule):
        return title, rule.text.replace("\r\n", "\n").strip()

    existing = Counter(key(s.title, r) for s in base.sections for r in s.rules)
    additions = []
    common = 0
    for section in incoming.sections:
        for rule in section.rules:
            identity = key(section.title, rule)
            if existing[identity]:
                common += 1
                existing[identity] -= 1
            else:
                additions.append(
                    f"+ [{section.title[:100] or '正文'} · L{rule.start_line}] {rule.text.rstrip()}"
                )
    fields = sorted(
        k
        for k in set(base.frontmatter) | set(incoming.frontmatter)
        if k != "name" and base.frontmatter.get(k) != incoming.frontmatter.get(k)
    )
    summary = f"同节重复 {common} 条 · 可选补充 {len(additions)} 条"
    lines = [
        f"合并预览 · 保留 {ref} v{target.version} ← 参考 {other} v{source.version}",
        summary + " · 顺序、依赖与冲突需人工核对",
        "元数据有差异的字段   " + ("、".join(fields) or "无"),
        "保留的正文",
        base.body.rstrip(),
        "来源中待核对的规则",
        *additions,
        "仅预览，未修改或归档技能。请用 /learn edit 逐条处理。",
    ]
    return summary, plain("\n".join(lines))
