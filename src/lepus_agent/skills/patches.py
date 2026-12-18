"""Workspace-scoped, reviewable edits. Approval never publishes a skill."""

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from time import time

from lepus_agent.learning.sources import sensitive
from lepus_agent.storage.transaction import write_transaction

from .drafting import Material
from .edits import ACTIONS, LABELS, Edit, Suggestion, apply_edit, parse_edit, rule_parts
from .learning import draft_version, read_draft
from .loader import parse_skill
from .management import plain, source_diff
from .models import SkillDocument, text_hash
from .policy import DEFAULT_SKILL_POLICY, SkillPolicy
from .store import SkillRegistry
from .versions import RuleRevision

type Generator = Callable[[Material], Awaitable[Suggestion]]
_STATUS = {
    "pending": "待审核",
    "approved": "已批准",
    "rejected": "已拒绝",
    "superseded": "已被修订",
}
_CHECKS = {
    "replace": "核对新规则满足修改要求，原有约束仍能遵守。",
    "insert": "核对新增规则紧随指定规则，原有规则顺序不变。",
    "move": "核对目标位置正确，规则总数和各条正文不变。",
    "delete": "确认移除该规则不会丢失必要条件，其余规则正文和相对顺序不变。",
}


@dataclass(frozen=True)
class _Base:
    ref: str
    doc: SkillDocument
    origin: str
    owner: str
    skill_id: int | None = None
    version: int | None = None
    draft_id: int | None = None
    rules: tuple[RuleRevision, ...] = ()

    @property
    def title(self) -> str:
        return (
            f"{self.ref} v{self.version}"
            if self.version
            else f"{self.ref} · {self.doc.name}（草稿）"
        )

    def binding(self, edit: Edit) -> str:
        rule = edit.locate(self.doc)
        if rule.start_line != rule.end_line:
            raise ValueError("多行或嵌套规则不可自动拆分，请手动编辑原文")
        if self.skill_id is not None:
            rev = self.rules[self.doc.rules.index(rule)]
            if (rev.start_line, rev.end_line, rev.kind, rev.content_hash) != (
                rule.start_line,
                rule.end_line,
                rule.kind,
                rule.content_hash,
            ) or sum(r.id == rev.id for r in self.rules) != 1:
                raise ValueError("规则映射校验失败，请重新扫描")
        else:
            # Drafts have no stable published IDs. Their line map is valid only
            # for this particular draft ID and document hash.
            rev = RuleRevision(
                f"{self.ref}/{rule.start_line}",
                1,
                rule.kind,
                rule.start_line,
                rule.end_line,
                rule.content_hash,
            )
        return json.dumps(
            {
                "ref": self.ref,
                "origin": self.origin,
                "owner": self.owner,
                "skill_id": self.skill_id,
                "version": self.version,
                "draft_id": self.draft_id,
                "base_hash": self.doc.content_hash,
                "rule": asdict(rev),
            },
            sort_keys=True,
        )


def _base(registry: SkillRegistry, ref: str) -> _Base:
    if match := re.fullmatch(r"draft/([1-9][0-9]{0,18})", ref):
        draft_id = int(match[1])
        if draft_id >= 2**63:
            raise ValueError("无效的草稿编号")
        name, _, _, source = read_draft(registry, draft_id)
        if draft_version(registry, draft_id):
            raise ValueError(f"草稿已发布，请改用 project/{name}")
        return _Base(
            ref,
            parse_skill(source, directory_name=name),
            "draft",
            "user",
            draft_id=draft_id,
        )
    if not ref.startswith(("project/", "global/")):
        raise ValueError("请明确指定 project/名称、global/名称 或 draft/编号")
    item = registry.get(ref)
    registry._check_file(item)
    snap = registry.snapshot(item.id, version=item.version)
    if len(snap.rules) != len(snap.document.rules):
        raise ValueError("规则映射校验失败")
    return _Base(
        ref,
        snap.document,
        item.origin,
        item.owner,
        item.id,
        item.version,
        rules=snap.rules,
    )


def rule_list(registry: SkillRegistry, ref: str) -> str:
    base = _base(registry, ref)
    counts = Counter()
    lines = [base.title]
    for rule in base.doc.rules:
        if rule.kind in LABELS:
            counts[rule.kind] += 1
            body = "[含疑似凭据，已隐藏]" if sensitive(rule.text) else rule.text.strip()
            lines.append(
                f"{LABELS[rule.kind]} #{counts[rule.kind]} · 第 {rule.start_line} 行  {body}"
            )
    return plain("\n".join(lines if len(lines) > 1 else lines + ["没有可定位的规则"]))


def _row(registry: SkillRegistry, patch_id: int) -> sqlite3.Row:
    cursor = registry.db.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        "SELECT * FROM skill_patches WHERE workspace=? AND id=?",
        (registry.workspace, patch_id),
    ).fetchone()
    if row is None:
        raise ValueError("当前项目未找到该补丁")
    if registry.withdrawn(skill_id=row["skill_id"], draft_id=row["draft_id"]):
        raise ValueError("补丁的来源记忆已纠正或遗忘，候选已失效")
    return row


def _checked(
    registry: SkillRegistry, row: sqlite3.Row
) -> tuple[_Base, Edit, SkillDocument]:
    base = _base(registry, row["ref"])
    try:
        edit = Edit(**json.loads(row["edit"]))
        if (
            edit.kind not in LABELS
            or edit.action not in ACTIONS
            or type(edit.number) is not int
            or type(edit.destination) is not int
            or not isinstance(edit.text, str)
        ):
            raise ValueError
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("补丁格式校验失败") from exc
    if (base.skill_id, base.version, base.draft_id, base.binding(edit)) != (
        row["skill_id"],
        row["base_version"],
        row["draft_id"],
        row["binding"],
    ):
        raise ValueError("补丁已过期，技能版本、维护权或目标规则已变化")
    doc = apply_edit(base.doc, edit)
    if doc.content_hash != row["candidate_hash"]:
        raise ValueError("候选内容校验失败")
    return base, edit, doc


def patch_list(registry: SkillRegistry) -> str:
    rows = registry.db.execute(
        """SELECT p.id,p.ref,p.status,p.base_version,r.version,
                  d.id IS NOT NULL OR s.version!=p.base_version
           FROM skill_patches p LEFT JOIN skill_releases r ON r.patch_id=p.id
           LEFT JOIN skill_releases d ON d.draft_id=p.draft_id
           LEFT JOIN skills s ON s.id=p.skill_id
           WHERE p.workspace=? ORDER BY p.id DESC""",
        (registry.workspace,),
    )
    lines = []
    for number, ref, status, version, published, stale in rows:
        target = f"{ref} v{version}" if version else ref
        state = f"已发布 v{published}" if published else _STATUS[status]
        if stale and not published and status in {"pending", "approved"}:
            state += " · 已过期"
        lines.append(f"补丁 #{number} · {target} · {state}")
    return plain("\n".join(lines)) or "当前项目暂无技能补丁"


def approved_patch(
    registry: SkillRegistry, patch_id: int
) -> tuple[sqlite3.Row, _Base, Edit, SkillDocument]:
    row = _row(registry, patch_id)
    if row["status"] != "approved" or row["reviewed_at"] is None:
        raise ValueError("只能发布用户已批准的补丁")
    return row, *_checked(registry, row)


def show_patch(registry: SkillRegistry, patch_id: int, *, review: str = "") -> str:
    row = _row(registry, patch_id)
    if review and row["status"] != "pending":
        raise ValueError("补丁已处理，请查看 /learn patches")
    if row["status"] == "approved":
        published = registry.db.execute(
            "SELECT skill_id,version FROM skill_releases WHERE patch_id=? AND workspace=?",
            (patch_id, registry.workspace),
        ).fetchone()
        if published:
            item = registry.get(published[0])
            doc = registry.snapshot(item.id, version=published[1]).document
            original = (
                read_draft(registry, row["draft_id"])[3]
                if row["draft_id"]
                else registry.snapshot(
                    row["skill_id"], version=row["base_version"]
                ).document.source
            )
            title = f"{item.ref} v{published[1]}"
            return plain(
                f"补丁 #{patch_id} · 已发布 · {title}\n要求   {row['instruction']}\n"
                f"理由   {row['reason']}\n验证条件   {row['verification']}\n\n"
            ) + source_diff(original, doc.source, row["ref"], title)
    try:
        base, edit, doc = _checked(registry, row)
    except ValueError as exc:
        if review != "reject":
            raise
        return plain(f"补丁 #{patch_id} · {row['ref']}\n{exc}\n仍可拒绝该补丁。")
    rule = edit.locate(base.doc)
    scope = (
        "全局技能，可能影响所有项目" if base.ref.startswith("global/") else "仅当前项目"
    )
    if base.origin in ("imported", "bundled"):
        scope += " · 仅本地覆盖，保留上游原件"
    if edit.action != "replace":
        scope += " · 同列表内相邻条目的位置或编号可能变化"
    lines = [
        f"补丁 #{patch_id} · {_STATUS[row['status']]} · {base.title} · {row['method']}",
        f"范围   {scope} · 维护者 {base.owner} · {ACTIONS[edit.action]} {edit.label}",
        f"原文   第 {rule.start_line} 行  {rule.text.rstrip()}",
        f"要求   {row['instruction']}",
        f"理由   {row['reason']}",
        f"验证条件（待核对）   {row['verification']}",
        "批准仅针对本次补丁，不会发布、启用或授予持续维护权。",
    ]
    if row["status"] == "pending":
        lines.append(f"/learn approve {patch_id}    /learn reject {patch_id}")
        if edit.action in {"insert", "replace"}:
            lines.append(f"/learn revise {patch_id} 新正文")
    elif row["status"] == "approved":
        lines.append(f"预览发布   /learn publish patch/{patch_id}")
    diff = source_diff(base.doc.source, doc.source, base.title, "候选")
    return plain("\n".join(lines)) + "\n\n" + diff


def _existing(registry: SkillRegistry, fingerprint: str) -> int | None:
    row = registry.db.execute(
        """SELECT id FROM skill_patches WHERE workspace=? AND fingerprint=?
        AND status IN ('pending','approved')""",
        (registry.workspace, fingerprint),
    ).fetchone()
    return row[0] if row else None


def _save(
    registry: SkillRegistry,
    base: _Base,
    edit: Edit,
    instruction: str,
    method: str,
    reason: str,
    verification: str,
    fingerprint: str,
    previous: int | None = None,
) -> str:
    for value in (reason, verification):
        if (
            not value.strip()
            or not value.isprintable()
            or len(value.encode()) > 4096
            or sensitive(value)
        ):
            raise ValueError("修改理由或验证条件不符合要求")
    doc = apply_edit(base.doc, edit)
    with write_transaction(registry.db):
        if duplicate := _existing(registry, fingerprint):
            return show_patch(registry, duplicate)
        if previous:
            registry.db.execute(
                "UPDATE skill_patches SET status='superseded',reviewed_at=? WHERE id=?",
                (time(), previous),
            )
        patch_id = registry.db.execute(
            """INSERT INTO skill_patches(workspace,ref,skill_id,base_version,draft_id,binding,
                instruction,method,edit,reason,verification,candidate_hash,fingerprint,previous_id,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                registry.workspace,
                base.ref,
                base.skill_id,
                base.version,
                base.draft_id,
                base.binding(edit),
                instruction,
                method,
                json.dumps(asdict(edit)),
                reason,
                verification,
                doc.content_hash,
                fingerprint,
                previous,
                time(),
            ),
        ).lastrowid
        # Re-read the actual file and current version after any model await.
        # A stale or invalid preview rolls back the entire transaction.
        return show_patch(registry, patch_id)


async def propose_edit(
    registry: SkillRegistry,
    ref: str,
    instruction: str,
    *,
    generate: Generator | None = None,
    policy: SkillPolicy = DEFAULT_SKILL_POLICY,
) -> str:
    policy.require_learning()
    if registry.db.in_transaction:
        raise ValueError("请在事务外生成补丁")
    if (
        not instruction.isprintable()
        or len(instruction.encode()) > 4096
        or sensitive(instruction)
    ):
        raise ValueError("请提供不含凭据的单行编辑要求，最多 4 KiB")
    edit = parse_edit(instruction, model=generate is not None)
    base = _base(registry, ref)
    if sensitive(base.doc.source):
        raise ValueError("技能中含有疑似凭据，请先移除")
    method = "model" if generate else "local"
    fingerprint = text_hash(json.dumps([base.binding(edit), instruction, method]))
    if duplicate := _existing(registry, fingerprint):
        return show_patch(registry, duplicate)
    reason, verification = (
        f"按用户要求{ACTIONS[edit.action]}指定规则。",
        _CHECKS[edit.action],
    )
    if generate:
        marker, body, _ = rule_parts(edit.locate(base.doc))
        result = await generate(Material(body, request=instruction))
        # Some providers echo the list marker. Never accept a different number.
        text = result.text.strip().removeprefix(marker.lstrip()).strip()
        edit = replace(edit, text=text)
        reason, verification = result.reason, result.verification
    return _save(
        registry, base, edit, instruction, method, reason, verification, fingerprint
    )


def review_patch(
    registry: SkillRegistry,
    patch_id: int,
    action: str,
    *,
    text: str = "",
    policy: SkillPolicy = DEFAULT_SKILL_POLICY,
) -> str:
    if action not in ("approve", "reject", "revise"):
        raise ValueError("无效的审核操作")
    if action != "reject":
        policy.require_learning()
    with write_transaction(registry.db):
        row = _row(registry, patch_id)
        if row["status"] != "pending":
            raise ValueError("补丁已处理，请查看 /learn patches")
        if action != "reject":
            base, edit, _ = _checked(registry, row)
            if action == "revise":
                if edit.action not in ("replace", "insert"):
                    raise ValueError("仅能修订替换或新增的正文，请拒绝后重新提交")
                if edit.text == text.strip():
                    raise ValueError("补丁正文没有变化")
                edit = replace(edit, text=text.strip())
                return _save(
                    registry,
                    base,
                    edit,
                    row["instruction"],
                    "user",
                    f"用户修订补丁 #{patch_id} 的正文",
                    _CHECKS[edit.action],
                    text_hash(json.dumps([patch_id, edit.text])),
                    patch_id,
                )
        status = "approved" if action == "approve" else "rejected"
        registry.db.execute(
            "UPDATE skill_patches SET status=?,reviewed_at=? WHERE id=?",
            (status, time(), patch_id),
        )
        result = f"补丁 #{patch_id} · {_STATUS[status]} · 未发布，原文不变"
        if status == "approved":
            result += f"\n预览发布   /learn publish patch/{patch_id}"
        return result
