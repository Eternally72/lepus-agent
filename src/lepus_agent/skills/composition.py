"""Build one local, text-only candidate from already checked S34 proposals."""

import re

from lepus_agent.shared.lexical import normalize

from .drafting import build_document, validate_draft
from .edits import Edit, apply_edit, check_text, rule_parts
from .models import SkillDocument
from .proposals import Proposal, step_bodies
from .versions import SkillVersion

# A similarity match must not turn a mandatory check into an ordinary action.
_GUARD = re.compile(
    r"必须|务必|不得|禁止|不可|严禁|不要|不能|切勿|不允许|不应|仅在|审批|批准|授权|权限|"
    r"\b(?:must|never|not|no|cannot|\w+n['’]t|required|only|approvals?|permissions?|authoriz\w*)\b"
)


def new_document(item: Proposal) -> SkillDocument:
    """Never infer a wider trigger from the source session or its answer."""
    group = item.procedure
    for text in group.steps:
        check_text(text)
    if group.topic:
        check_text(group.topic)
        description = f"按约定流程完成{group.topic}。"
        when = f"仅用于用户指明的「{group.topic}」场景。"
        checks = ["按顺序核对每一步的结果，说明未完成的部分。"]
    else:
        first, second = group.steps
        description = f"先{first}，再{second}。"
        when = f"仅当用户明确要求依次完成「{first}」和「{second}」时使用。"
        checks = ["核对两项操作均已按顺序完成，说明未完成的部分。"]
    doc = build_document(
        name="procedure-" + group.key,
        description=description,
        when=when,
        steps=list(group.steps),
        constraints=["若输入不足或需要额外权限，先向用户确认。"],
        checks=checks,
        topic=group.topic,
    )
    validate_draft(doc)
    actual = tuple(rule_parts(r)[1] for r in doc.rules if r.kind == "step")
    if actual != group.steps or tuple(r.kind for r in doc.rules) != (
        "prerequisite",
        *("step" for _ in group.steps),
        "constraint",
        "verification",
    ):
        raise ValueError("生成的草稿不能完整保留已采纳流程")
    return doc


def _check_map(base: SkillVersion) -> None:
    rules = base.rules
    if len(rules) != len(base.document.rules) or len({r.id for r in rules}) != len(
        rules
    ):
        raise ValueError("基础版本规则映射不完整或 ID 重复")
    for rev, rule in zip(rules, base.document.rules, strict=True):
        if (
            not isinstance(rev.id, str)
            or not re.fullmatch("[a-f0-9]{32}", rev.id)
            or type(rev.revision) is not int
            or rev.revision < 1
            or (rev.kind, rev.start_line, rev.end_line, rev.content_hash)
            != (rule.kind, rule.start_line, rule.end_line, rule.content_hash)
        ):
            raise ValueError("基础版本规则 ID、修订或原文校验失败")


def _protected(doc: SkillDocument, count: int) -> set[int]:
    config = doc.frontmatter.get("metadata", {}).get("lepus", {})
    numbers = config.get("protected-steps", []) if isinstance(config, dict) else None
    if not isinstance(numbers, list) or any(
        type(n) is not int or not 1 <= n <= count for n in numbers
    ):
        raise ValueError("protected-steps 必须是当前版本有效的步骤编号列表")
    return set(numbers)


def _scope(doc: SkillDocument) -> tuple:
    # All non-step sections, including unknown ones, are read-only.
    return (
        doc.source[: len(doc.source) - len(doc.body)],
        tuple((section.title, section.level) for section in doc.sections),
        tuple((r.kind, r.text) for r in doc.rules if r.kind != "step"),
    )


def compose_edits(
    base: SkillVersion, items: tuple[Proposal, ...]
) -> tuple[SkillDocument, tuple[Edit, ...]]:
    """All positions refer to the same base. Reject the entire batch on conflict."""
    _check_map(base)
    original = base.document
    steps = [r for r in base.rules if r.kind == "step"]
    literal = any(item.procedure.topic for item in items)
    bodies = step_bodies(original, literal=literal)
    protected = _protected(original, len(steps))
    changes: dict[int, Edit] = {}
    for item in items:
        n = item.number
        if (
            item.version != base.version
            or item.procedure.skill_id not in (None, base.skill_id)
            or not n
            or not 1 <= n <= len(steps)
            or steps[n - 1] != item.rule
            or item.action not in {"replace", "insert"}
        ):
            raise ValueError("基础版本或目标规则已变化，请重新审核")
        edit = Edit("step", n, item.action, item.change)
        _, old, _ = rule_parts(edit.locate(original))
        if n in protected or (
            edit.action == "replace" and _GUARD.search(normalize(old))
        ):
            raise ValueError(f"步骤 #{n} 是受保护规则，不能生成该修改")
        if edit.action == "insert" and any(pos > n for pos in protected):
            raise ValueError("插入会改变受保护步骤的编号，请手动核对")
        if changes.setdefault(n, edit) != edit:
            raise ValueError(f"步骤 #{n} 有互斥修改，请按提案标识选择兼容的变更")

    # Editing back to front keeps every earlier base position unchanged.
    edits = tuple(changes[n] for n in sorted(changes, reverse=True))
    if len({edit.text for edit in edits}) != len(edits):
        raise ValueError("合并会在不同位置重复加入同一步骤，请单独核对提案")
    result = original
    expected = list(bodies)
    for edit in edits:
        result = apply_edit(result, edit)
        if edit.action == "replace":
            expected[edit.number - 1] = edit.text
        else:
            expected.insert(edit.number, edit.text)
    if (
        not edits
        or _scope(result) != _scope(original)
        or step_bodies(result, literal=literal) != tuple(expected)
    ):
        raise ValueError("候选超出了已采纳的修改范围")

    # Two individually valid edits may remove each other's anchor or split a
    # required pair. Never join steps across different Markdown sections.
    sections = [
        i for i, s in enumerate(result.sections) for r in s.rules if r.kind == "step"
    ]
    normalized = step_bodies(result)
    for item in items:
        group = item.procedure
        if group.topic:
            complete = group.steps == tuple(expected) and len(set(sections)) == 1
        else:
            complete = any(
                normalized[i - 1 : i + 1] == group.steps
                for i in range(1, len(normalized))
                if sections[i - 1] == sections[i]
            )
        if not complete:
            raise ValueError("修改相互冲突或跨章节，无法保留完整流程")
    return result, edits
