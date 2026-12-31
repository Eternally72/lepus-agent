"""Project-only, explicitly requested skill drafts, outside the activation registry."""

import json
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from time import time

from lepus_agent.learning.sources import sensitive
from lepus_agent.sessions.history import require_chat_session
from lepus_agent.shared.lexical import normalize, query_terms, terms
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import write_transaction
from lepus_agent.workspace import open_workspace_file

from .drafting import MAX_MATERIAL_BYTES, Material, local_draft, validate_draft
from .frontmatter import validate_name
from .management import label, plain
from .models import SkillDocument, text_hash
from .policy import DEFAULT_SKILL_POLICY, SkillPolicy
from .retrieval import VISIBLE_LIMIT, search_skills
from .store import SkillInfo, SkillRegistry

type Generator = Callable[[Material, str | None], Awaitable[SkillDocument]]


def from_file(registry: SkillRegistry, path: str) -> Material:
    relative = Path(path)
    if ".." in relative.parts or any(
        p.startswith(".env") or p in {".aws", ".ssh", ".gnupg"} for p in relative.parts
    ):
        raise ValueError("请指定项目内的普通文本文件")
    with open_workspace_file(Path(registry.workspace), registry.home, path) as (
        resolved,
        stream,
    ):
        if resolved != relative or os.fstat(stream.fileno()).st_nlink != 1:
            raise ValueError("学习材料不能使用链接")
        data = stream.read(MAX_MATERIAL_BYTES + 1)
    if len(data) > MAX_MATERIAL_BYTES:
        raise ValueError("学习材料超过 16 KiB，请缩小选择范围")
    return Material(data.decode("utf-8-sig"), "file", relative.as_posix())


# Workspace-less legacy turns cannot be safely attributed to this project.
_TURNS = """WITH scoped AS (
    SELECT id, row_number() OVER (ORDER BY id) AS n FROM turns
    WHERE workspace=? AND session_id=?
) SELECT n, turns.id, turns.turn_id, json_extract(messages,'$[0].content')"""


def turn_list(registry: SkillRegistry, session_id: str) -> str:
    require_chat_session(registry.db, session_id, Path(registry.workspace))
    rows = registry.db.execute(
        _TURNS + " FROM scoped JOIN turns USING(id) ORDER BY n DESC LIMIT 20",
        (registry.workspace, session_id),
    ).fetchall()
    return (
        "\n".join(
            f"{n}  {'[含疑似凭据，已隐藏]' if sensitive(question) else plain(' '.join(question.split())[:90])}"
            for n, _, _, question in reversed(rows)
        )
        or "当前项目的本会话暂无已完成轮次"
    )


def _numbers(selector: str, total: int) -> list[int]:
    numbers = set()
    for part in selector.split(","):
        if part == "last":
            start = end = total
        elif re.fullmatch(r"[1-9][0-9]{0,8}(?:-[1-9][0-9]{0,8})?", part):
            start, _, end = part.partition("-")
            start, end = int(start), int(end or start)
        else:
            raise ValueError("轮次请使用 1、2-4、1,3 或 last")
        if not 1 <= start <= end <= total or len(numbers) + end - start + 1 > 8:
            raise ValueError("请从当前会话明确选择 1～8 个已完成轮次")
        for n in range(start, end + 1):
            if n in numbers:
                raise ValueError("轮次不能重复")
            numbers.add(n)
    return sorted(numbers)


def from_turns(registry: SkillRegistry, session_id: str, selector: str) -> Material:
    require_chat_session(registry.db, session_id, Path(registry.workspace))
    scope = (registry.workspace, session_id)
    total = registry.db.execute(
        "SELECT count(*) FROM turns WHERE workspace=? AND session_id=?", scope
    ).fetchone()[0]
    numbers = _numbers(selector, total)
    marks = ",".join("?" for _ in numbers)
    # Only the user's question and final assistant answer can become material.
    rows = registry.db.execute(
        _TURNS
        + f""", json_extract(messages,'$[#-1].content')
        FROM scoped JOIN turns USING(id) WHERE n IN ({marks})
        AND json_extract(messages,'$[0].role')='user'
        AND json_extract(messages,'$[#-1].role')='assistant'
        AND coalesce(json_array_length(messages,'$[#-1].tool_calls'),0)=0 ORDER BY n""",
        (*scope, *numbers),
    ).fetchall()
    if len(rows) != len(numbers) or any(
        not question or not answer for _, _, _, question, answer in rows
    ):
        raise ValueError("所选轮次缺少用户问题或最终回答")
    evidence = json.dumps([{"id": row, "turn_id": turn} for _, row, turn, _, _ in rows])
    _check_turns(registry, evidence)
    return Material(
        "\n".join(
            f"用户要求  {question}\n最终回答  {answer}"
            for _, _, _, question, answer in rows
        ),
        "turns",
        evidence,
        rows[0][3].splitlines()[0],
    )


def _check_turns(registry: SkillRegistry, evidence: str) -> None:
    if schema_version(registry.db) < 18:
        return
    if registry.db.execute(
        """SELECT 1 FROM json_each(?) e JOIN skill_invalid_turns i
           ON i.turn_id=json_extract(e.value,'$.turn_id') LIMIT 1""",
        (evidence,),
    ).fetchone():
        raise ValueError("所选轮次的来源记忆已纠正或遗忘，请重新选择")
    if (
        schema_version(registry.db) >= 77
        and registry.db.execute(
            """SELECT 1 FROM json_each(?) e
           WHERE json_extract(e.value,'$.turn_id') IN (SELECT turn_id FROM learning_held_turns)
           LIMIT 1""",
            (evidence,),
        ).fetchone()
    ):
        raise ValueError("来源示范收到负面评价，不能用于学习。请核对原任务的评价。")


def draft_list(registry: SkillRegistry) -> str:
    rows = registry.db.execute(
        """SELECT id,name,kind,method FROM skill_candidates c WHERE workspace=? AND
           NOT EXISTS(SELECT 1 FROM skill_withdrawals w WHERE w.draft_id=c.id) AND
           NOT EXISTS(SELECT 1 FROM skill_releases r WHERE r.draft_id=c.id) ORDER BY id DESC""",
        (registry.workspace,),
    )
    return (
        "\n".join(
            f"草稿 #{i} · {name} · {kind} · {method}" for i, name, kind, method in rows
        )
        or "当前项目暂无技能草稿"
    )


def read_draft(registry: SkillRegistry, draft_id: int) -> tuple[str, str, str, str]:
    row = registry.db.execute(
        """SELECT name,kind,method,source,content_hash,evidence FROM skill_candidates WHERE workspace=? AND id=?""",
        (registry.workspace, draft_id),
    ).fetchone()
    if not row:
        raise ValueError("当前项目未找到该草稿")
    name, kind, method, source, digest, evidence = row
    if kind == "turns" and registry.withdrawn(draft_id=draft_id):
        raise ValueError("草稿的来源记忆已纠正或遗忘，候选已失效")
    if kind == "turns":
        _check_turns(registry, evidence)
    if text_hash(source) != digest:
        raise ValueError("草稿校验失败")
    return name, kind, method, source


def draft_version(registry: SkillRegistry, draft_id: int) -> int | None:
    if schema_version(registry.db) < 14:
        return None
    row = registry.db.execute(
        "SELECT version FROM skill_releases WHERE workspace=? AND draft_id=?",
        (registry.workspace, draft_id),
    ).fetchone()
    return row[0] if row else None


def show_draft(registry: SkillRegistry, draft_id: int) -> str:
    name, kind, method, source = read_draft(registry, draft_id)
    version = draft_version(registry, draft_id)
    state = f"已发布 v{version} · 原始草稿存档" if version else "未发布"
    return plain(
        f"草稿 #{draft_id} · project/{name} · {kind} · {method} · {state}\n\n{source}"
    )


def discard_draft(registry: SkillRegistry, draft_id: int) -> str:
    with write_transaction(registry.db):
        if draft_version(registry, draft_id):
            raise ValueError("已发布草稿保留为审核记录，不能删除")
        removed = registry.db.execute(
            "DELETE FROM skill_candidates WHERE workspace=? AND id=?",
            (registry.workspace, draft_id),
        )
        if not removed.rowcount:
            raise ValueError("当前项目未找到该草稿")
    return f"已删除草稿 #{draft_id}"


def _reuse(registry: SkillRegistry, item: SkillInfo, query: str) -> str:
    doc = registry.snapshot(item.id, version=item.version).document
    words = set(query_terms(query))
    steps = [rule for rule in doc.rules if rule.kind == "step"]
    lines = ["已有相关技能，建议先复用，或在现有规则上补充、修正。", label(item)]
    if steps:
        scores = [len(words.intersection(terms(rule.text))) for rule in steps]
        if max(scores):
            i = scores.index(max(scores))
            lines.append(f"相关步骤 {i + 1} · {' '.join(steps[i].text.split())[:160]}")
    lines.append(f"查看原文   /skills show {item.ref}")
    return plain("\n".join(lines))


def _existing(
    registry: SkillRegistry,
    material: Material,
    name: str | None,
    doc: SkillDocument | None = None,
) -> str | None:
    query = material.request or material.text
    requested = normalize(query)
    digest = text_hash(material.text)
    for item in registry.list(include_disabled=True):
        if item.archived:
            if item.name == name and item.workspace:
                raise ValueError("同名项目技能已归档，请先恢复或另选名称")
            continue
        if item.held or (
            item.status == "invalid" and registry.withdrawn(skill_id=item.id)
        ):
            continue
        if (
            item.name == name
            or requested
            in {
                normalize(x)
                for x in (
                    item.name,
                    item.description,
                    *item.aliases,
                    *item.local_aliases,
                )
            }
            or item.content_hash == digest
            or (doc and doc.content_hash == item.content_hash)
        ):
            return _reuse(registry, item, query)
    row = registry.db.execute(
        """SELECT id FROM skill_candidates WHERE workspace=? AND (input_hash=? OR name=?)
           ORDER BY input_hash=? DESC LIMIT 1""",
        (registry.workspace, material.digest, name, material.digest),
    ).fetchone()
    if row:
        return "已有相同材料或同名草稿，本次未新建。\n" + show_draft(registry, row[0])
    return None


def insert_draft(
    registry: SkillRegistry, material: Material, doc: SkillDocument, *, method: str
) -> int:
    """Record a checked draft in the same transaction as its source validation."""
    if material.kind == "turns":
        _check_turns(registry, material.evidence)
    return registry.db.execute(
        """INSERT INTO skill_candidates(workspace,name,source,content_hash,input_hash,kind,evidence,method,created_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            registry.workspace,
            doc.name,
            doc.source,
            doc.content_hash,
            material.digest,
            material.kind,
            material.evidence,
            method,
            time(),
        ),
    ).lastrowid


async def create_draft(
    registry: SkillRegistry,
    material: Material,
    *,
    name: str | None = None,
    generate: Generator | None = None,
    policy: SkillPolicy = DEFAULT_SKILL_POLICY,
) -> str:
    policy.require_learning()
    if material.kind == "turns":
        _check_turns(registry, material.evidence)
    if name is not None:
        validate_name(name)
    if existing := _existing(registry, material, name):
        return existing
    query = material.request or material.text
    matches = search_skills(registry, query)[:VISIBLE_LIMIT]
    if matches and matches[0].strong and not name:
        return _reuse(registry, matches[0].item, query)
    if registry.db.in_transaction:
        raise ValueError("请在事务外生成草稿")
    doc = await generate(material, name) if generate else local_draft(material, name)
    validate_draft(doc)
    with write_transaction(registry.db):
        if existing := _existing(registry, material, doc.name, doc):
            return existing
        draft_id = insert_draft(
            registry, material, doc, method="model" if generate else "local"
        )
        result = show_draft(registry, draft_id)
    if matches:
        return (
            "可先核对相关技能\n"
            + "\n".join(label(m.item) for m in matches)
            + "\n\n"
            + result
        )
    return result
